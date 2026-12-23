"""Ties between symbols that are no call (the ``links`` table).

A call bound to an interface's method runs one of its implementations, a Spring
listener runs when its event is published, and a GenServer clause runs when its
message is sent; none of those is a call the code writes. Each resolve pass
recomputes them from what extraction found (:mod:`skyhook.astextract`) and, where
an index covers the code, what a SCIP index says (:mod:`skyhook.scip`):

  inherits   type -> a type it extends or implements (``class Room : Repository``,
             ``extension Service: Keychain``, ``@behaviour Crew.SCM``)
  overrides  member -> the member of the nearest supertype that it overrides or
             implements (by name; a SCIP index may name a witness of another name)
  binds      type -> the type a production Dagger/Hilt binding binds it to
  event      publisher -> listener of the event or of one of its supertypes
  message    sender -> the handle_call/handle_cast/handle_info clause of its tag
  reads      code -> the field it reads or writes, as a SCIP index says

``resolution`` grades each like a call: the weakest of the references it is made
of, ``scip`` for an index's, ``global`` for a guess (a GenServer sent to a pid).
``exclusive`` marks an override that is the one implementation, outside tests, a
call of its base runs (or the one a production binding picks): through it a
caller of the base reaches the override for sure.

This also binds the ``field`` call rows (``vehicle.make``, ``this.count``) to the
field of the variable's type, or of its nearest supertype that has one.
"""

from __future__ import annotations

from collections import deque
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .graphstore import TYPE_KINDS
from .resolve import _family, grade_rank, weakest as _weakest

_TYPES = frozenset(TYPE_KINDS)


class _Symbols:
    def __init__(self, conn):
        self.file_path: Dict[int, str] = {}
        self.file_lang: Dict[int, Optional[str]] = {}
        self.file_test: Set[int] = set()
        self.path_file: Dict[str, int] = {}
        for r in conn.execute("SELECT id, path, language, is_test FROM files"):
            self.file_path[r["id"]], self.file_lang[r["id"]] = r["path"], r["language"]
            self.path_file[r["path"]] = r["id"]
            if r["is_test"]:
                self.file_test.add(r["id"])
        self.rows: Dict[int, Tuple] = {}  # id -> (file, name, scope, kind, start, end, pattern)
        self.types_named: Dict[str, List[int]] = {}
        self.types_in: Dict[Tuple[int, str], List[int]] = {}
        self.private: Set[int] = set()  # only its own file uses it (Kotlin, Java, Swift): it overrides nothing
        declared_abstract: Set[int] = set()
        self.arity: Dict[int, Tuple[int, int]] = {}  # an Elixir function's fewest and most: `create/1` is not `create/2`
        for r in conn.execute(
            "SELECT id, file_id, name, scope, structural_kind, start_line, end_line, pattern, private, abstract, arity,"
            " arity_min "
            "FROM symbols"
        ):
            if r["arity"] is not None:
                self.arity[r["id"]] = (r["arity"] if r["arity_min"] is None else r["arity_min"], r["arity"])
            self.rows[r["id"]] = (r["file_id"], r["name"], r["scope"], r["structural_kind"] or "",
                                  r["start_line"] or 0, r["end_line"] or r["start_line"] or 0, r["pattern"])
            if r["private"]:
                self.private.add(r["id"])
            if r["abstract"]:
                declared_abstract.add(r["id"])
            if (r["structural_kind"] or "") in _TYPES:
                self.types_named.setdefault(r["name"], []).append(r["id"])
                self.types_in.setdefault((r["file_id"], r["name"]), []).append(r["id"])
        # type -> {member name: [members]}, and member -> its type
        self.members: Dict[int, Dict[str, List[int]]] = {}
        self.owner: Dict[int, int] = {}
        for sid, (file_id, name, scope, kind, start, end, _pattern) in self.rows.items():
            if not scope or kind in _TYPES:
                continue
            owner = self.type_of(scope, file_id, start, end)
            if owner is not None:
                self.members.setdefault(owner, {}).setdefault(name, []).append(sid)
                self.owner[sid] = owner
        # A head with defaults and its clauses are one function: each clause runs for every arity the head takes.
        fewest: Dict[tuple, int] = {}
        for sid, (least, _most) in self.arity.items():
            key = self.function(sid)
            fewest[key] = min(fewest.get(key, least), least)
        self.arity = {sid: (fewest[self.function(sid)], most) for sid, (_least, most) in self.arity.items()}
        # Members with no body: what a call of one runs is always an override.
        self.abstract: Set[int] = {sid for sid in self.owner if sid in declared_abstract}

    def function(self, sid: int):
        """What names the function ``sid`` is: the clauses of an Elixir function are one."""
        arity = self.arity.get(sid)  # a head with defaults is one with its clauses: both take the most
        return sid if arity is None else (self.owner.get(sid), self.rows[sid][1], arity[1])

    def same_arity(self, a: int, b: int) -> bool:
        """Whether ``a`` can be called with as many arguments as ``b``: ``open/1..2`` is ``open/2``."""
        if a not in self.arity or b not in self.arity:
            return True
        (a_min, a_max), (b_min, b_max) = self.arity[a], self.arity[b]
        return a_min <= b_max and b_min <= a_max

    def family(self, sid: int):
        return _family(self.file_lang.get(self.rows[sid][0]))

    def type_of(self, name: str, file_id: int, start: int = 0, end: int = 0) -> Optional[int]:
        """The type ``name`` that a symbol of ``file_id`` at these lines is in or adds to: the innermost
        of that name around it, else one in its file, else the one of that name in its family."""
        here = self.types_in.get((file_id, name), ())
        around = [t for t in here if self.rows[t][4] <= start and end <= self.rows[t][5]]
        if around:
            return min(around, key=lambda t: self.rows[t][5] - self.rows[t][4])
        if here:
            return here[0]
        family = _family(self.file_lang.get(file_id))
        elsewhere = [t for t in self.types_named.get(name, ()) if self.family(t) == family]
        return elsewhere[0] if len(elsewhere) == 1 else None

    def at(self, path: str, line: int, name: str) -> Optional[int]:
        """The innermost symbol called ``name`` around ``line`` of ``path``."""
        file_id = self.path_file.get(path)
        if file_id is None:
            return None
        spans = self._by_file().get(file_id, ())
        inside = [(row[5] - row[4], sid) for sid, row in spans if row[1] == name and row[4] <= line <= row[5]]
        return min(inside)[1] if inside else None

    def _by_file(self) -> Dict[int, List[Tuple[int, Tuple]]]:
        if not hasattr(self, "_files"):
            self._files: Dict[int, List[Tuple[int, Tuple]]] = {}
            for sid, row in self.rows.items():
                self._files.setdefault(row[0], []).append((sid, row))
        return self._files

    def code_at(self, path: str, line: int) -> Optional[int]:
        """The innermost symbol around ``line`` of ``path`` that is no field."""
        file_id = self.path_file.get(path)
        inside = [(row[5] - row[4], sid) for sid, row in self._by_file().get(file_id, ())
                  if row[3] != "field" and row[4] <= line <= row[5]] if file_id is not None else []
        return min(inside)[1] if inside else None


def compute(store, covered: Iterable[str] = ()) -> Dict[str, int]:
    """Recompute ``links`` (does not commit). ``covered``: the paths whose SCIP entries are current."""
    conn = store.conn
    conn.execute("DELETE FROM links")
    covered = set(covered)
    syms = _Symbols(conn)
    links: Dict[Tuple[str, int, int], List] = {}  # (kind, src, dst) -> [line, resolution, exclusive]

    def add(kind: str, src: int, dst: int, grade: str, line: Optional[int] = None) -> None:
        if src == dst:
            return
        key = (kind, src, dst)
        if key not in links:
            links[key] = [line, grade, 0]
        elif grade_rank(grade) < grade_rank(links[key][1]):
            links[key][1] = grade

    roles: Dict[str, List] = {}
    for r in conn.execute(
        "SELECT src_symbol_id, src_file_id, qualifier, resolved_symbol_id, resolution, role, line FROM calls "
        "WHERE role IS NOT NULL AND kind='ref' AND resolved_symbol_id IS NOT NULL"
    ):
        roles.setdefault(r["role"], []).append(r)

    # --- inherits: what the code says, then what an index does ---
    for r in roles.get("super", ()):
        src, grade = r["src_symbol_id"], r["resolution"]
        if src is None:  # a Swift extension: of the type it names, in its file or the one in the repo
            src = syms.type_of(r["qualifier"] or "", r["src_file_id"])
            if src is not None and syms.rows[src][0] != r["src_file_id"]:
                grade = _weakest(grade, "global")
        if src is not None and syms.rows[src][3] in _TYPES and syms.rows[r["resolved_symbol_id"]][3] in _TYPES:
            add("inherits", src, r["resolved_symbol_id"], grade)
    scip_members: Dict[Tuple[int, int], bool] = {}
    for r in conn.execute(
        "SELECT path, line, name, parent_path, parent_line, parent_name, is_type, is_reference, doc_path FROM scip_rels"
    ) if covered else ():
        if r["path"] not in covered or r["parent_path"] not in covered or r["doc_path"] not in covered:
            continue  # what a file edited since says may be gone (`extension Child: Base {}` taken out)
        child, parent = syms.at(r["path"], r["line"], r["name"]), syms.at(r["parent_path"], r["parent_line"], r["parent_name"])
        if child is None or parent is None:
            continue
        if r["is_type"]:
            if syms.rows[child][3] in _TYPES and syms.rows[parent][3] in _TYPES:
                add("inherits", child, parent, "scip")
        elif syms.rows[child][3] not in _TYPES and syms.rows[parent][3] not in _TYPES:
            scip_members[(child, parent)] = bool(r["is_reference"])
    parents: Dict[int, List[Tuple[int, str]]] = {}
    for (kind, src, dst), (_line, grade, _x) in links.items():
        if kind == "inherits":
            parents.setdefault(src, []).append((dst, grade))

    known_ancestors: Dict[int, Dict[int, str]] = {}

    def ancestors(start: int) -> Dict[int, str]:
        """``{supertype: grade}`` at any depth, the surest way to each."""
        if start in known_ancestors:
            return known_ancestors[start]
        found: Dict[int, str] = known_ancestors.setdefault(start, {})
        todo = deque((p, g) for p, g in parents.get(start, ()))
        while todo:
            parent, grade = todo.popleft()
            if parent == start or (parent in found and grade_rank(found[parent]) <= grade_rank(grade)):
                continue
            found[parent] = grade
            todo.extend((p, _weakest(grade, g)) for p, g in parents.get(parent, ()))
        return found

    # --- overrides: each member to the nearest supertype's member of its name ---
    for type_id in parents:
        own = syms.members.get(type_id, {})
        type_name = syms.rows[type_id][1]
        for name, members in own.items():
            members = [m for m in members if m not in syms.private]
            if name == type_name or not members:
                continue  # a constructor, or what only its file sees
            seen = {type_id}
            todo = deque(parents[type_id])
            while todo:
                parent, grade = todo.popleft()
                if parent in seen:
                    continue
                seen.add(parent)
                bases = [b for b in syms.members.get(parent, {}).get(name, ()) if b not in syms.private]
                pairs = [(m, b) for m in members for b in bases if syms.same_arity(m, b)
                         and (syms.rows[m][3] == "field") == (syms.rows[b][3] == "field")]
                if pairs:
                    for member in {m for m, _b in pairs}:
                        mine = [b for m, b in pairs if m == member]
                        # Overloads: which of them it overrides is a guess. Clauses of one function are one,
                        # and an Elixir function with defaults implements each arity it takes.
                        alike = {syms.function(m) for m in members if syms.same_arity(m, member)}
                        counted = member in syms.arity and all(b in syms.arity for b in mine)
                        one = len(alike) == 1 and (counted or len({syms.function(b) for b in mine}) == 1)
                        for base in mine:
                            add("overrides", member, base, grade if one else _weakest(grade, "global"))
                    continue
                todo.extend((p, _weakest(grade, g)) for p, g in parents.get(parent, ()))
    # An index's, the way round it means: scip-java also writes the overridden method's edge
    # to the one overriding it, and then the types say which is which.
    for (child, parent), _reference in scip_members.items():
        if (parent, child) in scip_members:
            child_type, parent_type = syms.owner.get(child), syms.owner.get(parent)
            if child_type is None or parent_type is None or parent_type not in ancestors(child_type):
                continue
        add("overrides", child, parent, "scip")

    # --- binds: a production @Binds/@Provides ---
    made: Dict[int, Dict[str, Tuple[int, str]]] = {}
    for role in ("impl", "bound"):
        for r in roles.get(role, ()):
            if r["src_symbol_id"] is not None and r["src_file_id"] not in syms.file_test:
                made.setdefault(r["src_symbol_id"], {})[role] = (r["resolved_symbol_id"], r["resolution"])
    bound_to: Dict[int, Set[int]] = {}
    for found in made.values():
        if "impl" in found and "bound" in found:
            (impl, one), (bound, other) = found["impl"], found["bound"]
            add("binds", impl, bound, _weakest(one, other))
            bound_to.setdefault(bound, set()).add(impl)

    # --- exclusive: the one implementation, outside tests, that a call of the base runs ---
    overriders: Dict[int, Set[int]] = {}
    for (kind, src, dst) in links:
        if kind == "overrides":
            overriders.setdefault(dst, set()).add(src)
    beneath: Dict[int, Set[int]] = {}
    for (kind, src, dst), entry in links.items():
        if kind != "overrides":
            continue
        if dst not in beneath:
            below: Set[int] = set()
            todo = [dst]
            while todo:
                for each in overriders.get(todo.pop(), ()):
                    if each not in below:
                        below.add(each)
                        todo.append(each)
            beneath[dst] = {m for m in below if syms.rows[m][0] not in syms.file_test}
        production = beneath[dst]
        picked = bound_to.get(syms.owner.get(dst, -1))
        if picked:  # bound more than once (`@Named`, a type argument): which runs is the caller's binding
            entry[2] = int(picked == {syms.owner.get(src)})
        else:  # a base with a body of its own may run itself
            entry[2] = int({syms.function(m) for m in production} == {syms.function(src)} and dst in syms.abstract)

    # --- event: a publisher to each listener of the event or of a supertype of it ---
    listeners: Dict[int, List] = {}
    for r in roles.get("listens", ()):
        if r["src_symbol_id"] is not None:
            listeners.setdefault(r["resolved_symbol_id"], []).append(r)
    for r in roles.get("publishes", ()) if listeners else ():
        if r["src_symbol_id"] is None:
            continue
        event = r["resolved_symbol_id"]
        for kind, grade in [(event, r["resolution"]), *ancestors(event).items()]:
            for listener in listeners.get(kind, ()):
                add("event", r["src_symbol_id"], listener["src_symbol_id"],
                    _weakest(r["resolution"], grade, listener["resolution"]), r["line"])

    # --- message: a sender to the clauses of its tag ---
    handlers: Dict[Tuple[str, str], List[int]] = {}
    for sid, (_file, name, scope, _kind, _s, _e, pattern) in syms.rows.items():
        if pattern is not None and scope:
            handlers.setdefault((scope, name), []).append(sid)
    for r in conn.execute(
        "SELECT src_symbol_id, src_file_id, callee_name, qualifier, role, line FROM calls "
        "WHERE kind='message' AND src_symbol_id IS NOT NULL"
    ) if handlers else ():
        tag = (r["role"] or "").partition(":")[2]
        module = r["qualifier"]
        if module == "__MODULE__":
            scopes, grade = [syms.rows[r["src_symbol_id"]][2]], "same_file"
        elif module:
            scopes = list(dict.fromkeys(scope for scope, name in handlers
                                        if name == r["callee_name"] and (scope == module or scope.endswith("." + module))))
            scopes, grade = (scopes, "qualified") if len(scopes) == 1 else ([], None)
        else:  # sent to a pid: most often its own module's (a `server \\ __MODULE__`), else the one module of that tag
            scopes, grade = [], "global"
            own = syms.rows[r["src_symbol_id"]][2]
            if tag and any(syms.rows[c][6] == tag for c in handlers.get((own, r["callee_name"]), ())):
                scopes = [own]
            elif tag:
                scopes = [scope for scope, name in handlers if name == r["callee_name"] and any(
                    syms.rows[c][6] == tag and syms.rows[c][0] not in syms.file_test for c in handlers[(scope, name)])]
                scopes = scopes if len(scopes) == 1 else []
        for scope in scopes:
            clauses = [c for c in handlers.get((scope, r["callee_name"]), ())
                       if module or syms.rows[c][0] not in syms.file_test]
            matching = [c for c in clauses if syms.rows[c][6] == tag] or (
                [c for c in clauses if syms.rows[c][6] == "*"] if module else [])
            for clause in matching:
                add("message", r["src_symbol_id"], clause, grade, r["line"])

    # --- field rows: the field of the variable's type, or of its nearest supertype ---
    resolved: List[Tuple[int, str, int]] = []
    for r in conn.execute(
        "SELECT id, src_file_id, callee_name, qualifier_type FROM calls "
        "WHERE kind='field' AND resolved_symbol_id IS NULL AND qualifier_type IS NOT NULL"
    ):
        owner = syms.type_of(r["qualifier_type"], r["src_file_id"])
        if owner is None:
            continue
        found = _field(syms, owner, r["callee_name"])
        for parent, _grade in sorted(ancestors(owner).items(), key=lambda kv: grade_rank(kv[1])) if not found else ():
            found = _field(syms, parent, r["callee_name"])
            if found:
                break
        if len(found) == 1:
            resolved.append((found[0], "same_file" if syms.rows[found[0]][0] == r["src_file_id"] else "qualified", r["id"]))
    conn.executemany("UPDATE calls SET resolved_symbol_id=?, resolution=? WHERE id=?", resolved)

    # --- an Elixir behaviour calling its own callback on a module it is given: `adapter.create(config)` ---
    callbacks: Dict[Tuple[int, str], List[int]] = {}
    for sid in syms.abstract:
        if sid in syms.arity and syms.owner.get(sid) is not None:
            callbacks.setdefault((syms.owner[sid], syms.rows[sid][1]), []).append(sid)
    dynamic: List[Tuple[int, str, int]] = []
    for r in conn.execute(
        "SELECT id, src_symbol_id, src_file_id, callee_name, qualifier, arity FROM calls "
        "WHERE kind='call' AND src_symbol_id IS NOT NULL AND qualifier IS NOT NULL"
    ) if callbacks else ():
        if not r["qualifier"][:1].islower():
            continue  # `Crew.Runtime.create(...)` names the module: a `def` of it, not the callback
        found = [sid for sid in callbacks.get((syms.owner.get(r["src_symbol_id"], -1), r["callee_name"]), ())
                 if r["arity"] is None or syms.arity[sid][1] == r["arity"]]
        if len(found) == 1:  # a guess: what module the variable holds, nothing says
            dynamic.append((found[0], "global", r["id"]))
    conn.executemany("UPDATE calls SET resolved_symbol_id=?, resolution=? WHERE id=?", dynamic)

    # --- reads: what an index says reads a field, where no call row already does ---
    fields_at: Dict[Tuple[str, str], List[Tuple[int, int, int]]] = {}
    for sid, (file_id, name, _scope, kind, start, end, _pattern) in syms.rows.items() if covered else ():
        if kind == "field" and syms.file_path.get(file_id) in covered:
            fields_at.setdefault((syms.file_path[file_id], name), []).append((start, end, sid))
    if fields_at:
        have = {(r[0], r[1]) for r in conn.execute(
            "SELECT src_symbol_id, resolved_symbol_id FROM calls WHERE resolved_symbol_id IS NOT NULL")}
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS field_names (name TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM field_names")
        conn.executemany("INSERT OR IGNORE INTO field_names(name) VALUES(?)", [(name,) for _path, name in fields_at])
        for path, line, name, def_path, def_line in conn.execute(
            "SELECT path, line, name, def_path, def_line FROM scip_refs "
            "WHERE def_path IS NOT NULL AND name IN (SELECT name FROM field_names)"
        ):
            spans = fields_at.get((def_path, name)) if path in covered else None
            field = next((sid for start, end, sid in spans if start <= def_line <= end), None) if spans else None
            reader = syms.code_at(path, line) if field is not None else None
            if reader is not None and (reader, field) not in have:
                add("reads", reader, field, "scip", line)

    conn.executemany(
        "INSERT INTO links(kind, src_symbol_id, dst_symbol_id, line, resolution, exclusive) VALUES(?,?,?,?,?,?)",
        [(kind, src, dst, line, grade, exclusive) for (kind, src, dst), (line, grade, exclusive) in links.items()],
    )
    counts: Dict[str, int] = {}
    for kind, _src, _dst in links:
        counts[kind] = counts.get(kind, 0) + 1
    counts["fields"] = len(resolved)
    return counts


def _field(syms: _Symbols, owner: int, name: str) -> List[int]:
    return [m for m in syms.members.get(owner, {}).get(name, ()) if syms.rows[m][3] == "field"]
