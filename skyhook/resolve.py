"""Call-name resolution (staged, graded).

Tree-sitter yields call *sites* (callee name + optional receiver/qualifier),
not which definition they bind to. This binds ``calls.resolved_symbol_id``
through a ladder of narrowing stages and records which stage won in
``calls.resolution`` so consumers can grade confidence instead of treating
every edge as equally approximate. Ambiguous calls keep their candidates in
``call_candidates`` with the stage index as ``rank``.

A call a SCIP index covers (:mod:`skyhook.scip`) takes the index's binding and the
``scip`` grade before the ladder runs; one the index says names a library symbol
binds to nothing when the index also covers every repo symbol of that name. The ladder, best-first (first stage whose
pool is exactly one candidate wins):

  qualified     ``Foo.bar()`` -> symbols named ``bar`` scoped inside ``Foo``
  same_file     defined in the call's own file (same-class methods preferred)
  qualified     ``foo.bar()`` on a variable whose declaration gives its type
                (``foo: Foo``, ``val foo = x as Foo``, ``val foo = Foo()``) ->
                ``bar`` scoped inside ``Foo``, or an extension ``fun Foo.bar()``
  imported      defined in a file the caller imports
  same_package  defined in the caller's declared package/namespace
  global        unique repo-wide name match (heuristic)
  named         a member of a type that the caller's file names, or is in itself
                (heuristic: ``store.save()`` with a ``Store`` and a ``Cart`` that
                both have a ``save``)

Two things narrow what a name can mean before the ladder. A bare name in Elixir is
a function of its own module or of one that is imported, itself or by what is used,
and ``Path.join`` is no function of the repo unless one of its modules is a ``Path``.
And a function passed on without a call (``xs.map(parse)``) is written like any
property (``row.total``), so in another file it is only a function of the module
or a member of a type that the caller's file names.

A function's clauses or overloads in one place count as one candidate. The call is
bound to the first and has them all in ``call_candidates``. When the file names
several types with such a member, the call stays ambiguous between those, whatever
the ladder says: ``store.save()`` in a ``save`` of the caller's own class is most
often another class's. ``super.save()`` is never the caller's own.

Production code does not call into its tests, and a call does not cross into
another language family. So ``same_package`` leaves test files out of a
production call's pool (Kotlin and Java tests share their package with the code
they test, and a test double there would make the match ambiguous), and a
``global`` match that lands in a test file or another family is refused.
``global`` still counts every namesake when it asks for a unique one: dropping
some first makes common names unique (``Optional.get()``, ``Array.push``) and
binds library calls to whatever repo function shares the name.

Everything is resolved from in-memory dict indexes — no per-call SQL — so a
full pass over ~100k calls stays well under a second.
"""

from __future__ import annotations

import posixpath
import re
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

# structural kinds a call can bind to (functions/methods + constructor-style class calls).
_STATIC = re.compile(r"(?:\w+ )*?(?:static|class func)\b")
_CALLABLE = ("function", "method", "class", "struct", "constant", "module")
# structural kinds a type reference can bind to.
_TYPES = ("class", "struct", "protocol", "interface", "enum", "object", "module", "type", "record")

# Ladder order; index doubles as the candidate rank for ambiguous calls.
STAGES = ("same_file", "qualified", "imported", "same_package", "global", "named")
# How sure a resolution is, surest first: an index's, then the ladder's stages.
GRADES = ("scip", *STAGES)


def grade_rank(grade: Optional[str]) -> int:
    """Where ``grade`` is in :data:`GRADES` (anything else is less sure than all of them)."""
    return GRADES.index(grade) if grade in GRADES else len(GRADES)


def weakest(*grades: Optional[str]) -> str:
    """The least sure of resolutions, as what is made of them all is (none known: ``global``)."""
    return max((g or "global" for g in grades), key=grade_rank)

_SELF_QUALIFIERS = {"this", "self", "super", "__MODULE__"}
_BY_RECEIVER = ("Python", "TypeScript", "JavaScript", "Go")  # a bare name is no method there, not even of its own class

# Languages that call each other's code with no binding Skyhook can see. Any
# other language is a family of its own for the global rung.
_FAMILIES = {"JavaScript": "js", "TypeScript": "js", "Kotlin": "jvm", "Java": "jvm"}


def _family(language: Optional[str]) -> Optional[str]:
    return _FAMILIES.get(language or "", language)


def _reachable(idx: "_Indexes", caller_file: int, target_file: int, production: bool) -> bool:
    """Whether a name match from ``caller_file`` may land in ``target_file``."""
    if production and target_file in idx.file_test:
        return False
    return _family(idx.file_lang.get(caller_file)) == _family(idx.file_lang.get(target_file))


class _Indexes:
    """All lookup structures for one resolution pass, built in a single sweep."""

    def __init__(self, conn):
        self.by_name: Dict[str, List[Tuple[int, int]]] = {}
        self.by_type_name: Dict[str, List[Tuple[int, int]]] = {}
        self.by_scope_name: Dict[Tuple[str, str], List[Tuple[int, int]]] = {}
        self.sym_scope: Dict[int, Optional[str]] = {}
        # (type, name) -> extension functions of that type (`fun Vehicle.toJson()`).
        self.by_receiver_name: Dict[Tuple[str, str], List[Tuple[int, int]]] = {}
        self.sym_name: Dict[int, str] = {}
        self.private: Set[int] = set()
        self.file_pkg: Dict[int, Optional[str]] = {}
        self.file_path: Dict[int, str] = {}
        self.file_lang: Dict[int, Optional[str]] = {}
        self.file_test: Set[int] = set()
        self.pkg_files: Dict[str, Set[int]] = {}
        self.imports_by_file: Dict[int, List[str]] = {}
        self.opens: Dict[int, Set[str]] = {}  # the Elixir modules a file imports or uses
        self.modules: Dict[str, Set[Tuple[str, int]]] = {}  # by its last name: the name written, and the file
        self.modules_in: Dict[int, List[str]] = {}
        self.with_macros: Set[int] = set()
        self.sym_receiver: Dict[int, str] = {}
        self.methods: Set[int] = set()
        self.static: Set[int] = set()
        self.types_in: Dict[int, Set[str]] = {}  # the types a file names, or has members of
        self._open_cache: Dict[int, Dict[str, Set[str]]] = {}
        self._imported_files_cache: Dict[int, Set[int]] = {}

        # Object/companion parents, so `Car.create()` also matches a method
        # scoped to a named companion/object nested in class Car.
        object_parent: Dict[str, str] = {}

        for row in conn.execute("SELECT id, path, language, package, is_test FROM files"):
            if row["is_test"]:
                self.file_test.add(row["id"])
            self.file_pkg[row["id"]] = row["package"]
            self.file_path[row["id"]] = row["path"]
            self.file_lang[row["id"]] = row["language"]
            if row["package"]:
                self.pkg_files.setdefault(row["package"], set()).add(row["id"])

        # A Python module is imported by its place in the outermost package, wherever that is (`src/shop`).
        python = {path: id for id, path in self.file_path.items() if self.file_lang[id] == "Python"}
        inits = {posixpath.dirname(path) for path in python if posixpath.basename(path) == "__init__.py"}
        for path, id in python.items():
            top = posixpath.dirname(path)
            while top and top in inits and posixpath.dirname(top) in inits:
                top = posixpath.dirname(top)
            above = posixpath.dirname(top) if top in inits else top
            if above and self.file_pkg[id]:
                self.pkg_files.setdefault(self.file_pkg[id][len(above) + 1:], set()).add(id)

        rows = conn.execute(
            "SELECT id, name, file_id, structural_kind, scope, receiver, private, signature FROM symbols"
        ).fetchall()
        for row in rows:
            if row["structural_kind"] == "object" and row["scope"]:
                object_parent[row["name"]] = row["scope"]
        for row in rows:
            if (row["signature"] or "").startswith(("@callback", "@macrocallback")):
                continue  # an Elixir callback has no code to call: `Mod.f(...)` runs a `def` (see links)
            self.sym_scope[row["id"]] = row["scope"]
            self.sym_name[row["id"]] = row["name"]
            if row["private"]:
                self.private.add(row["id"])
            if _STATIC.match(row["signature"] or ""):
                self.static.add(row["id"])
            if row["structural_kind"] == "module":
                self.modules.setdefault(row["name"].rpartition(".")[2], set()).add((row["name"], row["file_id"]))
                self.modules_in.setdefault(row["file_id"], []).append(row["name"])
            if (row["signature"] or "").startswith("defmacro"):
                self.with_macros.add(row["file_id"])
            if row["structural_kind"] == "method":
                self.methods.add(row["id"])
            entry = (row["id"], row["file_id"])
            if row["structural_kind"] in _TYPES:
                self.by_type_name.setdefault(row["name"], []).append(entry)
                if "." in row["name"]:
                    # An Elixir module is named in full and used by its alias.
                    self.by_type_name.setdefault(row["name"].rsplit(".", 1)[-1], []).append(entry)
            if row["structural_kind"] not in _CALLABLE:
                continue
            self.by_name.setdefault(row["name"], []).append(entry)
            if row["receiver"]:
                self.sym_receiver[row["id"]] = row["receiver"]
                self.by_receiver_name.setdefault((row["receiver"], row["name"]), []).append(entry)
            scope = row["scope"]
            if scope:
                self.by_scope_name.setdefault((scope, row["name"]), []).append(entry)
                if "." in scope:
                    # Elixir scopes are full module names; a call names the module
                    # by its alias, `Invoice.total()` for Shop.Billing.Invoice.
                    self.by_scope_name.setdefault((scope.rsplit(".", 1)[-1], row["name"]), []).append(entry)
                grandparent = object_parent.get(scope)
                if grandparent:
                    self.by_scope_name.setdefault((grandparent, row["name"]), []).append(entry)

        for row in conn.execute("SELECT file_id, target, opens FROM imports"):
            self.imports_by_file.setdefault(row["file_id"], []).append(row["target"])
            if row["opens"]:
                self.opens.setdefault(row["file_id"], set()).add(row["target"])

        types = {name.rpartition(".")[2] for name in self.by_type_name}
        # What an extension conforms (`extension Scanner: Radio {}`, a supertype's row outside
        # any symbol) is skyhook.links' to know: it names nothing the file's calls can mean.
        for file_id, name, qualifier in conn.execute(
            "SELECT src_file_id, callee_name, qualifier FROM calls WHERE role IS NOT 'super' OR src_symbol_id IS NOT NULL"
        ):
            for each in (name, qualifier and qualifier.partition(".")[0]):
                if each and each.rpartition(".")[2] in types:
                    self.types_in.setdefault(file_id, set()).add(each.rpartition(".")[2])
        for file_id, targets in self.imports_by_file.items():
            self.types_in.setdefault(file_id, set()).update(types.intersection(target.rpartition(".")[2] for target in targets))
        for row in rows:
            if row["scope"]:
                self.types_in.setdefault(row["file_id"], set()).add(row["scope"].rpartition(".")[2])

    def open_modules(self, file_id: int) -> Dict[str, Set[str]]:
        """The modules, by last name, whose functions this Elixir file may call by their bare name:
        those it imports or uses, and those that these do, for a `use` brings what its module imports."""
        if file_id not in self._open_cache:
            out: Dict[str, Set[str]] = {}
            files, seen = [file_id], {file_id}
            while files:
                for target in self.opens.get(files.pop(), ()):
                    last = target.rpartition(".")[2]
                    out.setdefault(last, set()).add(target)
                    new = {fid for name, fid in self.modules.get(last, ()) if _same_module(name, target)} - seen
                    seen |= new
                    files.extend(new)
            self._open_cache[file_id] = out
        return self._open_cache[file_id]

    def may_mean(self, call, symbol: int, target: int) -> bool:
        """Whether the function ``symbol``, of the file ``target``, can be what a name written like this stands for."""
        file_id, qualifier, scope = call["src_file_id"], call["qualifier"], self.sym_scope.get(symbol) or ""
        if call["kind"] == "ref":
            return True
        type_name = scope.rpartition(".")[2]
        last = (qualifier or "").rpartition(".")[2]
        if self.file_lang.get(file_id) == "Elixir":
            if not qualifier or qualifier in _SELF_QUALIFIERS:
                return target == file_id or self.opened(file_id, scope) or self.quoted_into(file_id, target)
            return _same_module(scope, qualifier) if target == file_id else last in self.by_type_name
        if target == file_id or call["kind"] == "call":
            return True
        if not qualifier:
            return not scope
        if not scope:
            return self.in_module(file_id, qualifier, symbol, target)
        return type_name in (last, call["qualifier_type"]) or symbol not in self.static and type_name in self.types_in.get(file_id, ())

    def is_member(self, symbol: int) -> bool:
        return bool(self.sym_scope.get(symbol) or self.sym_receiver.get(symbol))

    def in_module(self, file_id: int, qualifier: str, symbol: int, target: int) -> bool:
        """Whether this is what the module ``qualifier``, which the file imports, has at its top: `handlers.run`.
        An object may well have the name of a module that the file does not import."""
        name, path = qualifier.rpartition(".")[2], self.file_path.get(target, "")
        return (bool(name) and not self.is_member(symbol) and self.file_lang.get(file_id) in _BY_RECEIVER
                and name in (posixpath.basename(path).partition(".")[0], posixpath.basename(posixpath.dirname(path)))
                and any(name in re.split(r"[./]", each)[-2:] for each in self.imports_by_file.get(file_id, ())))

    def opened(self, file_id: int, module: str) -> bool:
        return any(_same_module(module, each) for each in self.open_modules(file_id).get(module.rpartition(".")[2], ()))

    def quoted_into(self, file_id: int, target: int) -> bool:
        """Whether what this Elixir file quotes may run in the file ``target``, which uses one of its modules."""
        return file_id in self.with_macros and any(self.opened(target, module) for module in self.modules_in.get(file_id, ()))

    def at_hand(self, file_id: int, symbol: int, target: int) -> bool:
        """Whether this is a member or an extension of a type that the file names, or has members of."""
        types = self.types_in.get(file_id, ())
        if self.file_lang.get(file_id) == "Elixir" and self.quoted_into(file_id, target):
            return True
        return (self.sym_scope.get(symbol) or "").rpartition(".")[2] in types or self.sym_receiver.get(symbol) in types

    def imported_files(self, file_id: int) -> Set[int]:
        """File ids this file's imports point at (package/module/path matching)."""
        cached = self._imported_files_cache.get(file_id)
        if cached is not None:
            return cached
        out: Set[int] = set()
        src_dir = posixpath.dirname(self.file_path.get(file_id, ""))
        for target in self.imports_by_file.get(file_id, ()):
            if target.startswith(".") and self.file_lang.get(file_id) == "Python":
                # `from ..shop import cart`: one dot is the folder of the file, each other one its parent.
                rest = target.lstrip(".")
                folder = posixpath.normpath(posixpath.join(src_dir, *[".."] * (len(target) - len(rest) - 1)))
                target = ".".join([*(p for p in folder.split("/") if p != "."), *([rest] if rest else [])])
            elif self.file_lang.get(file_id) == "Python" and src_dir:  # a script's neighbour
                beside = src_dir.replace("/", ".") + "."
                out |= self.pkg_files.get(beside + target, set()) | self.pkg_files.get(beside + target.rpartition(".")[0], set())
            if target.startswith("."):
                # JS/TS relative import: resolve against the importing file's dir
                # and match the path-derived package (path sans extension).
                resolved = posixpath.normpath(posixpath.join(src_dir, target))
                out |= self.pkg_files.get(resolved, set())
                continue
            # Exact package/module match (python `import a.b`, kotlin star pkg).
            out |= self.pkg_files.get(target, set())
            # Exact-symbol import (kotlin/java `import com.acme.engine.Engine`,
            # python `from a.b import c` stores `a.b` already): drop the last
            # segment and match the remaining package.
            if "." in target:
                out |= self.pkg_files.get(target.rsplit(".", 1)[0], set())
        self._imported_files_cache[file_id] = out
        return out


def _unique(idx: "_Indexes", pool: List[Tuple[int, int]]) -> Optional[int]:
    """The one function in ``pool``: the first of its clauses, or of overloads in one place."""
    return pool[0][0] if len({(fid, idx.sym_scope.get(sid), idx.sym_receiver.get(sid)) for sid, fid in pool}) == 1 else None


def _same_module(one: str, other: str) -> bool:
    """Whether two names can be of one Elixir module: in full, by its alias, or as it is nested in another."""
    return one == other or one.endswith("." + other) or other.endswith("." + one)


def resolve_calls(store, repo_root=None, scip: Optional[Sequence[str]] = None) -> Dict[str, object]:
    """Resolve calls in a :class:`graphstore.GraphStore`. Returns counts.

    With ``repo_root`` and ``scip`` (the configured index paths, possibly none),
    the indexes are read into the graph when they changed and bind the calls
    they cover first.
    """
    conn = store.conn
    exact: Dict[int, int] = {}
    library: Set[int] = set()
    covered: Set[str] = set()
    if repo_root is not None and scip is not None:
        from . import scip as _scip

        _scip.sync(store, repo_root, scip)
        exact, library, covered = _scip.bindings(store, repo_root)
    idx = _Indexes(conn)

    # Every call is resolved again, so the indexes over what resolving writes are made again
    # after it rather than kept up to date row by row, which takes twice as long. In the
    # transaction the resolution commits in, so that one that fails leaves them as they were,
    # with the write lock taken before this transaction reads which indexes to drop (see
    # GraphStore.build).
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    rebuilt: List[str] = []
    for name, sql in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL AND (tbl_name='call_candidates'"
        " OR (tbl_name='calls' AND (sql LIKE '%resolved_symbol_id%' OR sql LIKE '%resolution%'))) ORDER BY name"
    ).fetchall():
        conn.execute(f'DROP INDEX "{name}"')
        rebuilt.append(sql)
    conn.execute("DELETE FROM call_candidates")
    conn.execute("UPDATE calls SET resolved_symbol_id=NULL, resolution=NULL")

    resolved_rows: List[Tuple[int, str, int]] = []  # (symbol_id, stage, call_id)
    candidate_rows: List[Tuple[int, int, int]] = []  # (call_id, symbol_id, rank)
    by_stage: Dict[str, int] = {}
    ambiguous = 0
    external = 0

    calls = conn.execute(
        "SELECT c.id, c.src_file_id, c.src_symbol_id, c.callee_name, c.qualifier, c.qualifier_type, c.kind"
        " FROM calls c"
    ).fetchall()
    for call in calls:
        if call["id"] in exact:
            resolved_rows.append((exact[call["id"]], "scip", call["id"]))
            by_stage["scip"] = by_stage.get("scip", 0) + 1
            continue
        if call["kind"] in ("field", "message"):
            continue  # bound by skyhook.links, from types and tags the ladder does not know
        name = call["callee_name"]
        file_id = call["src_file_id"]

        def usable(found: Iterable[Tuple[int, int]]) -> List[Tuple[int, int]]:
            """Those that are not private to another file, and that a name written like this can mean."""
            return [c for c in found if (c[0] not in idx.private or c[1] == file_id) and idx.may_mean(call, *c)]

        # A type reference binds to a type; a call to anything callable.
        candidates = usable((idx.by_type_name if call["kind"] == "ref" else idx.by_name).get(name, ()))
        if not candidates:
            external += 1
            continue
        if call["id"] in library and all(idx.file_path.get(fid) in covered for _sid, fid in candidates):
            # The index says this names a library symbol, and it covers every repo
            # symbol of the name: had the call meant one of them, it would say so.
            external += 1
            continue

        qualifier = call["qualifier"]
        production = file_id not in idx.file_test
        caller_scope = idx.sym_scope.get(call["src_symbol_id"])
        if call["kind"] != "ref":
            if qualifier == "super":  # the one it overrides, never itself
                candidates = [c for c in candidates if c[1] != file_id or idx.sym_scope.get(c[0]) != caller_scope]
            elif qualifier is None and idx.file_lang.get(file_id) in _BY_RECEIVER:
                candidates = [c for c in candidates if c[0] not in idx.methods] or candidates
            if not candidates:
                external += 1
                continue
        pools: List[Tuple[str, List[Tuple[int, int]]]] = []

        # A call on a variable of a known type can only reach that type's own
        # `name` or an extension of it, when the repo has one: every stage picks
        # among those. Otherwise (an inherited or a library method) the ladder
        # runs as for any call.
        typed = call["qualifier_type"] if call["kind"] != "ref" else None
        qualified: List[Tuple[int, int]] = []
        of_type: List[Tuple[int, int]] = []
        if typed:
            # An extension declared in a class is callable only inside that class,
            # so only from the class's own file.
            extensions = [c for c in idx.by_receiver_name.get((typed, name), ())
                          if idx.sym_scope.get(c[0]) is None or c[1] == file_id]
            of_type = [c for c in usable(dict.fromkeys(idx.by_scope_name.get((typed, name), []) + extensions))
                       if _reachable(idx, file_id, c[1], production)]
            if of_type:
                candidates = of_type

        if call["kind"] == "ref":
            # A type written out in full, or named by an alias/import this file
            # declares, is as certain as a qualified call.
            full = [c for c in candidates if idx.sym_name.get(c[0]) == name] if "." in name else []
            if full:
                pools.append(("qualified", full))
            declared = set(idx.imports_by_file.get(file_id, ()))
            pools.append(("imported", [c for c in candidates if idx.sym_name.get(c[0]) in declared]))

        # 1. qualified — Foo.bar() binds to `bar` scoped inside Foo/object Foo,
        # and foo.bar() on a `foo: Foo` to Foo's `bar` or an extension Foo.bar().
        # It goes before the file itself: Foo.bar() in a `bar` of its own is Foo's.
        on_other = qualifier is not None and qualifier not in _SELF_QUALIFIERS and call["kind"] != "ref"
        if of_type or on_other:
            if of_type:
                qualified = candidates
            else:
                q_last = qualifier.rsplit(".", 1)[-1]
                # The whole qualifier first: a full module name identifies one scope.
                qualified = usable(idx.by_scope_name.get((qualifier, name), ())) or usable(idx.by_scope_name.get((q_last, name), ()))
            if len(qualified) > 1:
                # Several scopes named Foo: prefer the one this file aliases or
                # imports by name, then any the caller can see.
                named = set(idx.imports_by_file.get(file_id, ()))
                narrowed = [c for c in qualified if idx.sym_scope.get(c[0]) in named]
                if not narrowed:
                    visible = idx.imported_files(file_id) | {file_id} | idx.pkg_files.get(
                        idx.file_pkg.get(file_id) or "", set()
                    )
                    narrowed = [c for c in qualified if c[1] in visible]
                if narrowed:
                    qualified = narrowed
            if on_other and not of_type:
                pools.append(("qualified", qualified))

        # `helpers.load()` is what the module of that name has at its top, also in a `load` of the caller's own.
        module = [c for c in candidates if idx.in_module(file_id, qualifier, *c)] if on_other and not of_type and not qualified else []
        module = [c for c in module if c[1] in idx.imported_files(file_id)] or module
        pools.append(("imported" if module and module[0][1] in idx.imported_files(file_id) else "global", module))

        imported = [c for c in candidates if c[1] in idx.imported_files(file_id)]
        pkg_fids = idx.pkg_files.get(idx.file_pkg.get(file_id) or "", set())
        same_pkg = [c for c in candidates if c[1] in pkg_fids and c[1] != file_id and not (production and c[1] in idx.file_test)]

        # Members of a type that this file names, or has members of. `store.save()` in a
        # `save` of the caller's own class may be any of them, so when there are several,
        # being in the same file or package does not decide between them.
        named = [c for c in candidates if idx.at_hand(file_id, *c) and _reachable(idx, file_id, c[1], production)] if call["kind"] != "ref" else []
        if (on_other or qualifier == "super") and not (of_type or qualified or module) and named:
            # Where a module can be imported whole, the type of what it makes may never be named.
            near = [c for c in imported if idx.is_member(c[0]) and idx.file_lang.get(file_id) in _BY_RECEIVER] + (same_pkg if _unique(idx, same_pkg) is not None else [])
            near = list(dict.fromkeys(named + near))
            if _unique(idx, near) is None:
                pools.append(("named", near))
                candidates = named = imported = same_pkg = []

        # 2. same_file — prefer methods of the caller's own class.
        same_file = [c for c in candidates if c[1] == file_id and not (on_other and named and c not in named)]
        if same_file and caller_scope:
            same_file = [c for c in same_file if idx.sym_scope.get(c[0]) == caller_scope] or same_file
        pools.append(("same_file", same_file))
        if of_type:
            pools.append(("qualified", qualified))

        # 3. imported — defined in a file the caller imports.
        pools.append(("imported", imported))

        # 4. same_package — same declared package/namespace (no import needed).
        pools.append(("same_package", same_pkg))

        # 5. global — unique repo-wide match (heuristic), within reach of the caller.
        refused = len(candidates) == 1 and not _reachable(idx, file_id, candidates[0][1], production)
        pools.append(("global", [] if refused else candidates))

        # 6. named — a member of a type this file names, when no stage before could tell.
        pools.append(("named", named))

        resolved_here = False
        for stage, pool in pools:
            sid = _unique(idx, pool)
            if sid is not None:
                if len(pool) > 1:
                    candidate_rows.extend((call["id"], each, STAGES.index(stage)) for each, _fid in pool)
                resolved_rows.append((sid, stage, call["id"]))
                by_stage[stage] = by_stage.get(stage, 0) + 1
                resolved_here = True
                break
        if resolved_here:
            continue
        if refused:
            external += 1  # its one namesake is out of reach: a library call
            continue

        # Ambiguous: record the earliest non-empty pool at its stage rank.
        ambiguous += 1
        for stage, pool in [("named", named), *pools]:
            if pool:
                rank = STAGES.index(stage)
                candidate_rows.extend((call["id"], sid, rank) for sid, _fid in pool)
                break

    conn.executemany(
        "UPDATE calls SET resolved_symbol_id=?, resolution=? WHERE id=?", resolved_rows
    )
    conn.executemany(
        "INSERT INTO call_candidates(call_id, symbol_id, rank) VALUES(?,?,?)", candidate_rows
    )
    for sql in rebuilt:
        conn.execute(sql)
    from . import links as _links

    linked = _links.compute(store, covered)
    conn.commit()
    return {
        "resolved": len(resolved_rows),
        "ambiguous": ambiguous,
        "external": external,
        "byStage": by_stage,
        "links": linked,
    }
