"""AST extraction via tree-sitter.

Parses a source file once and runs its queries (``tags``, ``calls``, ``refs``,
``imports``) to produce a :class:`FileAST`: symbol definitions (with kind,
line range, enclosing scope, signature), call sites (callee name + line +
enclosing symbol), type references, and imports. This replaces Skyhook's
former regex symbol extraction.

Queries live in ``skyhook/queries/<lang_dir>/{tags,calls,refs,imports}.scm`` and
are loaded from package data. ``<name><ext>.scm`` beside one (``calls.tsx.scm``)
adds patterns for that extension only, for node types one grammar variant
lacks. A language with no query directory or no installed grammar yields an
empty :class:`FileAST` (graceful skip).

Capture conventions: ``@name`` is the symbol; ``@qualifier`` its receiver;
``@prefix`` a module path to join onto an import's ``@name``; ``@skip`` marks a
node that must not count as a call even if another pattern captured it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from importlib import resources
from typing import Dict, List, Optional, Tuple

from . import endpoints as _endpoints
from . import grammars, kotlin, terms

# Skyhook language string -> query subdirectory name.
_LANG_DIR: Dict[str, str] = {
    "Python": "python",
    "Swift": "swift",
    "Kotlin": "kotlin",
    "Java": "java",
    "JavaScript": "javascript",
    "TypeScript": "typescript",
    "Go": "go",
    "Elixir": "elixir",
}

# structural kind (from the @definition.<x> capture) -> fallback kind handed to
# scanner._symbol_kind, preserving today's human vocabulary ("model"/"other"/...).
_KIND_FALLBACK: Dict[str, str] = {
    "class": "model",
    "struct": "model",
    "protocol": "model",
    "interface": "model",
    "enum": "model",
    "object": "model",
    "record": "model",
    "module": "module",
    "function": "other",
    "method": "other",
    "constant": "other",
    "type": "model",
}

# Backstops against pathological input, not budgets: hitting the defs cap
# silently truncates a file and breaks byte-range scope assignment for later
# symbols, so they sit well above any hand-written file (a 10,000-line module
# has a few hundred definitions).
_DEFS_CAP = 5000
_IMPORTS_CAP = 80
_CALLS_CAP = 50000
_REFS_CAP = 20000

def _normalize_qualifier(text: Optional[str]) -> Optional[str]:
    """Keep qualifiers usable for name matching: dotted identifier chains and
    the self-reference keywords. Lambda receivers, call chains, literals etc.
    normalize to None."""
    if not text:
        return None
    text = text.strip()
    if not text or len(text) > 80:
        return None
    if text in ("this", "self", "super"):
        return text
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", text):
        return text
    return None


@dataclass
class SymbolDef:
    name: str
    structural_kind: str  # function | class | method | ...
    kind_fallback: str  # fed to scanner._symbol_kind
    start_line: int  # 1-indexed
    end_line: int
    scope: Optional[str] = None  # enclosing symbol name, or None at top level
    signature: str = ""
    start_byte: int = 0
    end_byte: int = 0
    # The type an extension function extends ("Vehicle" in `fun Vehicle.toJson()`);
    # one declared inside a class (``scope`` set) is callable only within it.
    receiver: Optional[str] = None
    # Only its own file can use it.
    private: bool = False


@dataclass
class CallSite:
    callee_name: str
    line: int
    enclosing: Optional[str] = None  # name of the symbol containing the call
    # Its index in FileAST.defs: a file may define several symbols of one name
    # (`fun Vehicle.toJson()`, `fun Trip.toJson()`), and each keeps its own calls.
    enclosing_index: Optional[int] = None
    qualifier: Optional[str] = None  # receiver/qualifier text ("foo" in foo.bar())
    # The qualifier's type, when it is a variable whose declaration says it
    # ("Vehicle" for `entity.toJson()` after `val entity = x as Vehicle`).
    qualifier_type: Optional[str] = None
    # "call", or "ref" for a type named in a signature, property or supertype.
    # A type that is only ever injected or annotated has no call site; without
    # its references, "who uses this?" comes back empty.
    kind: str = "call"


@dataclass
class ImportRef:
    target: str
    line: int


@dataclass
class FileAST:
    language: str = ""
    defs: List[SymbolDef] = field(default_factory=list)
    calls: List[CallSite] = field(default_factory=list)
    imports: List[ImportRef] = field(default_factory=list)
    package: Optional[str] = None  # declared package/namespace (kotlin/java/go)
    # Ranking units: (index into ``defs`` or None for top-level lines, term counts,
    # token count). See :mod:`skyhook.terms`.
    units: List[tuple] = field(default_factory=list)
    # HTTP routes the file serves and paths it calls (see skyhook.endpoints).
    endpoints: List["_endpoints.Endpoint"] = field(default_factory=list)
    had_error: bool = False
    parsed: bool = False  # True when tree-sitter actually ran

    def empty(self) -> bool:
        return not (self.defs or self.calls or self.imports)


_QUERY_CACHE: Dict[str, Optional[str]] = {}


def _load_query(lang_dir: str, name: str) -> Optional[str]:
    key = f"{lang_dir}/{name}"
    if key in _QUERY_CACHE:
        return _QUERY_CACHE[key]
    try:
        text = (
            resources.files("skyhook").joinpath("queries", lang_dir, f"{name}.scm").read_text()
        )
    except (FileNotFoundError, ModuleNotFoundError, OSError):
        text = None
    _QUERY_CACHE[key] = text
    return text


def _query_source(lang_dir: str, name: str, ext: str) -> Optional[str]:
    """The ``name`` query for a language, plus its extension-only patterns if any."""
    base = _load_query(lang_dir, name)
    extra = _load_query(lang_dir, f"{name}{ext}") if ext else None
    if base and extra:
        return base + "\n" + extra
    return base or extra


def _structural_kind(capture_name: str) -> str:
    # "definition.function" -> "function"; "definition.class" -> "class".
    return capture_name.split(".", 1)[1] if "." in capture_name else capture_name


def _is_private(language: str, node) -> bool:
    """Whether only its own file can use what ``node`` declares. TypeScript's ``private`` is not
    counted: a test gets round it."""
    if language in ("Kotlin", "Java", "Swift"):
        return any(word.text in (b"private", b"fileprivate")
                   for child in node.children if child.type == "modifiers" for word in child.children)
    if language != "Elixir" or not node.children or node.children[0].text not in (b"defp", b"defmacrop"):
        return False
    while node := node.parent:  # what a macro quotes belongs to the module that uses it
        if node.type == "call" and node.children[0].text == b"quote":
            return False
    return True


def _signature(node, source: bytes) -> str:
    text = source[node.start_byte : node.end_byte].decode("utf-8", "replace")
    first = text.splitlines()[0].strip() if text else ""
    return first[:160]


def _enclosing(byte_pos: int, defs: List[SymbolDef], exclude: Optional[SymbolDef] = None) -> Optional[SymbolDef]:
    """Smallest def whose byte range strictly contains ``byte_pos`` (not ``exclude``)."""
    best: Optional[SymbolDef] = None
    for d in defs:
        if d is exclude:
            continue
        if d.start_byte <= byte_pos < d.end_byte:
            if best is None or (d.end_byte - d.start_byte) < (best.end_byte - best.start_byte):
                best = d
    return best


# Per language: the nodes a declared name is visible inside, and of those, the
# ones whose names are visible throughout (a class's properties, a function's
# parameters) rather than from the declaration on (a local in a block).
_SCOPE_NODES = {
    "Kotlin": frozenset({
        "source_file", "class_declaration", "object_declaration", "class_body", "function_declaration",
        "secondary_constructor", "anonymous_function", "lambda_literal", "block", "statements",
        "for_statement", "catch_block", "control_structure_body", "when_entry", "getter", "setter",
        "anonymous_initializer",
    }),
}
_WHOLE_SCOPES = {
    "Kotlin": frozenset({"source_file", "class_declaration", "object_declaration", "class_body",
                         "function_declaration", "secondary_constructor", "anonymous_function"}),
}
_CLASS_SCOPES = frozenset({"class_declaration", "object_declaration", "class_body"})


def _type_name(node) -> Optional[str]:
    """The simple name of a written type: ``Vehicle`` for ``Vehicle``,
    ``com.x.Vehicle``, ``Vehicle?`` and ``Vehicle<T>``."""
    if node is None:
        return None
    if node.type == "nullable_type":
        node = next((c for c in node.named_children if c.type == "user_type"), None)
        if node is None:
            return None
    names = [c for c in node.named_children if c.type in ("identifier", "type_identifier", "simple_identifier")]
    if not names:
        return None
    return names[-1].text.decode("utf-8", "replace") or None


class _VarTypes:
    """The declared names of one file and their types, to say what type the
    variable a call is made on has."""

    def __init__(self, language: str, root, source: bytes, query_src: Optional[str], ext: str):
        self.scopes = _SCOPE_NODES.get(language, frozenset())
        self.whole = _WHOLE_SCOPES.get(language, frozenset())
        # name -> [(visible_from, scope_start, scope_end, scope_type, type)], in source order
        self.decls: Dict[str, List[Tuple[int, int, int, str, Optional[str]]]] = {}
        if not query_src or not self.scopes:
            return
        query = grammars.compile_query(language, query_src, ext)
        found: Dict[int, list] = {}  # var node start -> [node, type]
        for _pat, caps in grammars.run_matches(query, root):
            var_nodes = caps.get("var") or []
            if not var_nodes:
                continue
            var = var_nodes[0]
            parent = var.parent
            first = next((c for c in parent.named_children if c.type == var.type), None) if parent else None
            if first is None or first.start_byte != var.start_byte:
                continue  # an identifier in a default value or an initializer, not the name declared
            entry = found.setdefault(var.start_byte, [var, None])
            type_nodes = caps.get("type") or []
            ctor_nodes = caps.get("ctor") or []
            if type_nodes and entry[1] is None:
                entry[1] = _type_name(type_nodes[0])
            elif ctor_nodes and entry[1] is None:
                ctor = ctor_nodes[0].text.decode("utf-8", "replace")
                if ctor[:1].isupper():
                    entry[1] = ctor
        for var, type_name in found.values():
            scope = var.parent
            while scope is not None and scope.type not in self.scopes:
                scope = scope.parent
            # A companion object's members are visible throughout the class around
            # it, behind the class's own members of the same name (a body property
            # is in a narrower scope; a constructor parameter comes first).
            while scope is not None and scope.parent is not None and scope.parent.type == "companion_object":
                scope = scope.parent.parent
                while scope is not None and scope.type not in ("class_declaration", "object_declaration"):
                    scope = scope.parent
            if scope is None:
                continue
            # A local is visible after its whole declaration (`val x = x.y()` uses the
            # outer x); a lambda, loop, catch or setter parameter right after its name.
            holder = var.parent
            if scope.type in self.whole:
                visible_from = scope.start_byte
            elif holder is not None and holder.type == "variable_declaration" and holder.parent is not None \
                    and holder.parent.type == "property_declaration":
                visible_from = holder.parent.end_byte
            else:
                visible_from = var.end_byte
            name = var.text.decode("utf-8", "replace")
            self.decls.setdefault(name, []).append(
                (visible_from, scope.start_byte, scope.end_byte, scope.type, type_name))

    def of(self, qualifier) -> Optional[str]:
        """The type of the variable ``qualifier`` (a call's receiver node) names
        where it is used: ``entity``, ``entity!!`` or ``this.client``."""
        if qualifier is None or not self.decls:
            return None
        members_only = False
        node = qualifier
        if node.type == "unary_expression" and node.named_child_count == 1 and \
                node.text.decode("utf-8", "replace").endswith("!!"):
            node = node.named_children[0]
        elif node.type == "navigation_expression" and node.named_child_count == 2 and \
                node.named_children[0].type == "this_expression":
            node = node.named_children[1]
            members_only = True
        if node.type != "identifier":
            return None
        at = qualifier.start_byte
        best = None
        for visible_from, start, end, scope_type, type_name in self.decls.get(node.text.decode("utf-8", "replace"), ()):
            if not (start <= at < end and visible_from <= at):
                continue
            if members_only and scope_type not in _CLASS_SCOPES:
                continue
            # The innermost scope declaring it wins; in a tie, the first declared.
            if best is None or end - start < best[0]:
                best = (end - start, type_name)
        return best[1] if best else None


def _joined(found: FileAST, first: FileAST) -> FileAST:
    """``found`` with all that only ``first`` has, another parse of the same file."""
    index = {}  # a def's place in ``first`` -> its place in the result
    for i, d in enumerate(first.defs):
        index[i] = next((j for j, o in enumerate(found.defs)
                         if o.name == d.name and o.start_line <= d.end_line and d.start_line <= o.end_line), None)
        if index[i] is None:
            index[i] = len(found.defs)
            found.defs.append(d)
    have = {(c.callee_name, c.kind, c.line if c.kind == "call" else c.enclosing) for c in found.calls}
    for c in first.calls:
        if (c.callee_name, c.kind, c.line if c.kind == "call" else c.enclosing) not in have:
            c.enclosing_index = index.get(c.enclosing_index)
            found.calls.append(c)
    imports = {i.target for i in found.imports}
    found.imports += [i for i in first.imports if i.target not in imports]
    routes = {(e.role, e.method, e.path, e.line) for e in found.endpoints}
    found.endpoints += [e for e in first.endpoints if (e.role, e.method, e.path, e.line) not in routes]
    found.package = found.package or first.package
    return found


def extract_file(path: str, language: str, source: bytes,
                 topics: Optional["_endpoints.TopicNames"] = None, parsed_as: Optional[bytes] = None) -> FileAST:
    """Parse ``source`` and return a :class:`FileAST`. Never raises. ``topics``
    says which calls and symbols publish or subscribe to message topics.
    ``parsed_as`` is the same source spelled so that the grammar takes it."""
    result = FileAST(language=language)
    lang_dir = _LANG_DIR.get(language)
    if lang_dir is None:
        return result

    ext = "." + path.rsplit(".", 1)[-1] if "." in path else ""
    parser = grammars.get_parser(language, ext)
    if parser is None:
        return result

    try:
        tree = parser.parse(parsed_as or source)
    except Exception:
        return result
    result.parsed = True
    root = tree.root_node
    result.had_error = bool(getattr(root, "has_error", False))

    # Where each definition's own name sits, so a later pass never takes the
    # name in `def run(x)` or `class Foo` for a call to, or a use of, itself.
    def_name_starts: set = set()
    def_by_name_start: Dict[int, SymbolDef] = {}

    # --- definitions (tags) ---
    tags_src = _query_source(lang_dir, "tags", ext)
    if tags_src:
        query = grammars.compile_query(language, tags_src, ext)
        for _pat, caps in grammars.run_matches(query, root):
            name_nodes = caps.get("name") or []
            if not name_nodes:
                continue
            def_node = None
            structural = "function"
            for cap_name, nodes in caps.items():
                if cap_name.startswith("definition") and nodes:
                    def_node = nodes[0]
                    structural = _structural_kind(cap_name)
                    break
            name_node = name_nodes[0]
            def_name_starts.add(name_node.start_byte)
            anchor = def_node or name_node
            result.defs.append(
                SymbolDef(
                    name=name_node.text.decode("utf-8", "replace"),
                    structural_kind=structural,
                    kind_fallback=_KIND_FALLBACK.get(structural, "other"),
                    start_line=anchor.start_point[0] + 1,
                    end_line=anchor.end_point[0] + 1,
                    signature=_signature(anchor, source),
                    start_byte=anchor.start_byte,
                    end_byte=anchor.end_byte,
                    private=_is_private(language, anchor),
                )
            )
            def_by_name_start[name_node.start_byte] = result.defs[-1]
            if len(result.defs) >= _DEFS_CAP:
                break

    # A top-level `const x = make(() => ...)` is a function; the constant
    # pattern matching the same declaration is dropped.
    functions = {(d.name, d.start_byte) for d in result.defs if d.structural_kind != "constant"}
    if functions:
        result.defs = [d for d in result.defs if d.structural_kind != "constant" or (d.name, d.start_byte) not in functions]

    # Second pass: scope + method-vs-function (needs the full def set).
    for d in result.defs:
        parent = _enclosing(d.start_byte, result.defs, exclude=d)
        if parent is not None:
            d.scope = parent.name
            if d.structural_kind == "function" and parent.structural_kind in (
                "class",
                "struct",
                "protocol",
                "interface",
                "enum",
                "object",
            ):
                d.structural_kind = "method"

    # --- extension receivers (optional per-language query) ---
    receivers_src = _load_query(lang_dir, "receivers")
    if receivers_src:
        query = grammars.compile_query(language, receivers_src, ext)
        for _pat, caps in grammars.run_matches(query, root):
            names = caps.get("name") or []
            receivers = caps.get("receiver") or []
            d = def_by_name_start.get(names[0].start_byte) if names else None
            if d is not None and receivers:
                d.receiver = _type_name(receivers[0])

    # --- package/namespace declaration (optional per-language query) ---
    package_src = _load_query(lang_dir, "package")
    if package_src:
        query = grammars.compile_query(language, package_src, ext)
        for _pat, caps in grammars.run_matches(query, root):
            nodes = caps.get("name") or []
            if nodes:
                result.package = nodes[0].text.decode("utf-8", "replace").strip() or None
                break

    # --- imports ---
    imports_src = _load_query(lang_dir, "imports")
    if imports_src:
        query = grammars.compile_query(language, imports_src, ext)
        seen = set()
        for _pat, caps in grammars.run_matches(query, root):
            prefix_nodes = caps.get("prefix") or []
            prefix = prefix_nodes[0].text.decode("utf-8", "replace").strip() if prefix_nodes else ""
            for node in caps.get("name") or []:
                target = node.text.decode("utf-8", "replace").strip()
                if target and prefix:
                    target = f"{prefix}.{target}"  # elixir `alias A.{B, C}` -> A.B, A.C
                if target and target not in seen:
                    seen.add(target)
                    result.imports.append(ImportRef(target=target, line=node.start_point[0] + 1))
                    if len(result.imports) >= _IMPORTS_CAP:
                        break
            if len(result.imports) >= _IMPORTS_CAP:
                break

    # --- calls ---
    def_index = {id(d): i for i, d in enumerate(result.defs)}

    calls_src = _query_source(lang_dir, "calls", ext)
    if calls_src:
        var_types = _VarTypes(language, root, source, _load_query(lang_dir, "vartypes"), ext)
        query = grammars.compile_query(language, calls_src, ext)
        matches = list(grammars.run_matches(query, root))
        skipped = {node.start_byte for _pat, caps in matches for node in caps.get("skip") or []}
        for _pat, caps in matches:
            name_nodes = caps.get("name") or []
            if not name_nodes:
                continue
            node = name_nodes[0]
            if node.start_byte in skipped or node.start_byte in def_name_starts:
                continue
            enc = _enclosing(node.start_byte, result.defs)
            qual_nodes = caps.get("qualifier") or []
            qualifier = (
                _normalize_qualifier(qual_nodes[0].text.decode("utf-8", "replace"))
                if qual_nodes
                else None
            )
            result.calls.append(
                CallSite(
                    callee_name=node.text.decode("utf-8", "replace"),
                    line=node.start_point[0] + 1,
                    enclosing=enc.name if enc else None,
                    enclosing_index=def_index.get(id(enc)) if enc else None,
                    qualifier=qualifier,
                    qualifier_type=var_types.of(qual_nodes[0]) if qual_nodes else None,
                )
            )
            if len(result.calls) >= _CALLS_CAP:
                break

    # --- type references ---
    refs_src = _query_source(lang_dir, "refs", ext)
    if refs_src:
        query = grammars.compile_query(language, refs_src, ext)
        seen_refs: set = set()
        count = 0
        for _pat, caps in grammars.run_matches(query, root):
            for node in caps.get("name") or []:
                if node.start_byte in def_name_starts:
                    continue
                enc = _enclosing(node.start_byte, result.defs)
                name = node.text.decode("utf-8", "replace")
                # One edge per (symbol, type): a reference outside any symbol has
                # no source to hang an edge on, and a type naming itself is noise.
                if enc is None or enc.name == name or (id(enc), name) in seen_refs:
                    continue
                seen_refs.add((id(enc), name))
                result.calls.append(
                    CallSite(callee_name=name, line=node.start_point[0] + 1, enclosing=enc.name,
                             enclosing_index=def_index.get(id(enc)), kind="ref")
                )
                count += 1
            if count >= _REFS_CAP:
                break

    if parsed_as is not None:
        for d in result.defs:
            d.name, d.scope = kotlin.named(d.name), d.scope and kotlin.named(d.scope)
        for c in result.calls:
            c.callee_name, c.enclosing, c.qualifier = kotlin.named(c.callee_name), c.enclosing and kotlin.named(c.enclosing), c.qualifier and kotlin.named(c.qualifier)

    # --- endpoints served and called, for wire edges (see skyhook.endpoints) ---
    result.endpoints = _endpoints.extract(language, root, source, result.defs, ext,
                                          topics or _endpoints.DEFAULT_TOPICS)

    if parsed_as is None and result.had_error and language == "Kotlin":
        repaired = kotlin.repaired(source)
        if repaired != source:
            result = _joined(extract_file(path, language, source, topics, repaired), result)

    # --- words, for ranking where a task lands (see skyhook.terms) ---
    try:
        result.units = terms.unit_terms(source.decode("utf-8", "replace"), result.defs)
    except Exception:
        result.units = []

    return result
