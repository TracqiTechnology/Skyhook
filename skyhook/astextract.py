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
from typing import Dict, List, Optional

from . import endpoints as _endpoints
from . import grammars, terms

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


@dataclass
class CallSite:
    callee_name: str
    line: int
    enclosing: Optional[str] = None  # name of the symbol containing the call
    qualifier: Optional[str] = None  # receiver/qualifier text ("foo" in foo.bar())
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


def extract_file(path: str, language: str, source: bytes,
                 topics: Optional["_endpoints.TopicNames"] = None) -> FileAST:
    """Parse ``source`` and return a :class:`FileAST`. Never raises. ``topics``
    says which calls and symbols publish or subscribe to message topics."""
    result = FileAST(language=language)
    lang_dir = _LANG_DIR.get(language)
    if lang_dir is None:
        return result

    ext = "." + path.rsplit(".", 1)[-1] if "." in path else ""
    parser = grammars.get_parser(language, ext)
    if parser is None:
        return result

    try:
        tree = parser.parse(source)
    except Exception:
        return result
    result.parsed = True
    root = tree.root_node
    result.had_error = bool(getattr(root, "has_error", False))

    # Where each definition's own name sits, so a later pass never takes the
    # name in `def run(x)` or `class Foo` for a call to, or a use of, itself.
    def_name_starts: set = set()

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
                )
            )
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
    calls_src = _query_source(lang_dir, "calls", ext)
    if calls_src:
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
                    qualifier=qualifier,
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
                if enc is None or enc.name == name or (enc.name, name) in seen_refs:
                    continue
                seen_refs.add((enc.name, name))
                result.calls.append(
                    CallSite(callee_name=name, line=node.start_point[0] + 1, enclosing=enc.name, kind="ref")
                )
                count += 1
            if count >= _REFS_CAP:
                break

    # --- endpoints served and called, for wire edges (see skyhook.endpoints) ---
    result.endpoints = _endpoints.extract(language, root, source, result.defs, ext,
                                          topics or _endpoints.DEFAULT_TOPICS)

    # --- words, for ranking where a task lands (see skyhook.terms) ---
    try:
        result.units = terms.unit_terms(source.decode("utf-8", "replace"), result.defs)
    except Exception:
        result.units = []

    return result
