"""Compiler-exact references from a SCIP index (``index.scip``).

Skyhook binds a call to a definition by name (:mod:`skyhook.resolve`), and the
lower rungs of that ladder are guesses. A language's own indexer (scip-typescript,
scip-python, scip-java, rust-analyzer, scip-go, ...) writes a SCIP index that says
which definition each reference names, as the compiler sees it. With one
configured (``graph.scip``), a call the index covers takes the index's binding and
the ``scip`` grade, ahead of every rung of the ladder.

Skyhook never runs an indexer: it reads the file one wrote. The index is decoded
here, with no protobuf dependency, only when its size or mtime changes, and only
references into a definition the index also holds are kept (``scip_refs``), plus
references to a library symbol whose name a repo symbol shares. A reference binds
a call on the same line with the same name; a library reference keeps the name
ladder from binding the call to a repo symbol the index also covered
(``line.trim()`` is ``String#trim``, not the repo's own ``trim``). A source file changed
after the index was written is left to the ladder, since its lines may have moved:
a file newer than the index when it is read, or whose content has changed since.

What the index says a symbol implements (``Relationship.is_implementation``: a
type's supertypes, a method's overridden method or protocol requirement) is kept
too (``scip_rels``), when both ends are defined in it; :mod:`skyhook.links` turns
those into links.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Dict, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple
from urllib.parse import unquote, urlparse

_ROLE_DEFINITION = 1
_IDENT = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_+-$")
_SUFFIX = {"/": "namespace", "#": "type", ".": "term", ":": "meta", "!": "macro"}
_META_KEY = "scipIndexes"

# One decoded document: (relative path, definitions, references), each a list of
# (symbol, 0-based line).
Document = Tuple[str, List[Tuple[str, int]], List[Tuple[str, int]]]


# --- protobuf wire format ---------------------------------------------------------------

def _varint(buf: bytes, i: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    while True:
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, i
        shift += 7
        if shift > 63:
            raise ValueError("varint longer than 10 bytes")


def _fields(buf: bytes, start: int, end: int) -> Iterator[Tuple[int, int, object]]:
    """``(field number, wire type, value)`` for each field in ``buf[start:end]``. A
    varint is its int; a length-delimited value is its ``(start, end)``."""
    i = start
    while i < end:
        key, i = _varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 2:
            length, i = _varint(buf, i)
            value = (i, i + length)
            i += length
        elif wire == 1:
            value, i = None, i + 8
        elif wire == 5:
            value, i = None, i + 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
        if i > end:
            raise ValueError("field runs past its message")
        yield field, wire, value


def _text(buf: bytes, span) -> str:
    return buf[span[0]:span[1]].decode("utf-8", "replace")


def _int32(value: int) -> int:
    """A varint read as protobuf ``int32``: a negative one is sent as 64 bits."""
    value &= 0xFFFFFFFF
    return value - (1 << 32) if value >= 1 << 31 else value


def _first_varint(buf: bytes, span, field_number: int) -> int:
    """Field ``field_number`` of the message at ``span`` (proto3: absent is 0)."""
    for field, wire, value in _fields(buf, span[0], span[1]):
        if field == field_number and wire == 0:
            return value  # type: ignore[return-value]
    return 0


def _occurrence(buf: bytes, start: int, end: int) -> Optional[Tuple[str, int, bool]]:
    """``(symbol, 0-based start line, is a definition)``, or None for a local."""
    symbol = ""
    roles = 0
    line: Optional[int] = None
    typed: Optional[int] = None
    for field, wire, value in _fields(buf, start, end):
        if field == 2 and wire == 2:
            symbol = _text(buf, value)
        elif field == 3 and wire == 0:
            roles = value  # type: ignore[assignment]
        elif field == 1 and line is None:
            # The deprecated `repeated int32 range`, packed or not: its first
            # element is the start line.
            if wire == 2:
                span = value
                line = _varint(buf, span[0])[0] if span[0] < span[1] else 0  # type: ignore[index]
            elif wire == 0:
                line = value  # type: ignore[assignment]
        elif field in (8, 9) and wire == 2:
            # single_line_range.line / multi_line_range.start_line: field 1 in both.
            typed = _first_varint(buf, value, 1)
    if not symbol or symbol.startswith("local "):
        return None
    start_line = typed if typed is not None else line
    if start_line is None:
        return None
    start_line = _int32(start_line)
    if start_line < 0:
        return None
    return symbol, start_line, bool(roles & _ROLE_DEFINITION)


#: ``(symbol, the symbol it implements, is also a reference)``: a SymbolInformation's
#: relationship with ``is_implementation`` set.
Relationship = Tuple[str, str, bool, str]  # symbol, the one it implements, is_reference, the document saying so


def _implements(buf: bytes, start: int, end: int, out: List[Relationship]) -> None:
    """The implementation relationships of the ``SymbolInformation`` in ``buf[start:end]``."""
    symbol = ""
    found: List[Tuple[str, bool]] = []
    for field, wire, value in _fields(buf, start, end):
        if field == 1 and wire == 2:
            symbol = _text(buf, value)
        elif field == 4 and wire == 2:
            parent, reference, implementation = "", False, False
            for sub, sub_wire, sub_value in _fields(buf, value[0], value[1]):  # type: ignore[index]
                if sub == 1 and sub_wire == 2:
                    parent = _text(buf, sub_value)
                elif sub == 2 and sub_wire == 0:
                    reference = bool(sub_value)
                elif sub == 3 and sub_wire == 0:
                    implementation = bool(sub_value)
            if parent and implementation and not parent.startswith("local "):
                found.append((parent, reference))
    if symbol and not symbol.startswith("local "):
        out.extend((symbol, parent, reference, "") for parent, reference in found)


def _document(buf: bytes, start: int, end: int, relationships: Optional[List[Relationship]] = None) -> Document:
    path = ""
    defs: List[Tuple[str, int]] = []
    refs: List[Tuple[str, int]] = []
    said: List[Relationship] = []  # this document's, until its path is known
    for field, wire, value in _fields(buf, start, end):
        if field == 1 and wire == 2:
            path = _text(buf, value)
        elif field == 2 and wire == 2:
            occurrence = _occurrence(buf, value[0], value[1])  # type: ignore[index]
            if occurrence is not None:
                (defs if occurrence[2] else refs).append((occurrence[0], occurrence[1]))
        elif field == 3 and wire == 2 and relationships is not None:
            _implements(buf, value[0], value[1], said)  # type: ignore[index]
    if relationships is not None:
        relationships.extend((symbol, parent, reference, path) for symbol, parent, reference, _doc in said)
    return path, defs, refs


def read_index(data: bytes, relationships: Optional[List[Relationship]] = None) -> Tuple[str, List[Document]]:
    """``(metadata.project_root, documents)`` of a SCIP ``Index``. Several indexes
    concatenated into one file read as one, as protobuf merges them. With
    ``relationships``, each symbol's implementation relationships are added to it,
    from whichever document holds them (scip-swift writes one for an extension in
    the extension's document)."""
    project_root = ""
    documents: List[Document] = []
    for field, wire, value in _fields(data, 0, len(data)):
        if field == 1 and wire == 2:
            for sub, sub_wire, sub_value in _fields(data, value[0], value[1]):  # type: ignore[index]
                if sub == 3 and sub_wire == 2:
                    project_root = _text(data, sub_value)
        elif field == 2 and wire == 2:
            documents.append(_document(data, value[0], value[1], relationships))  # type: ignore[index]
    return project_root, documents


# --- symbols ----------------------------------------------------------------------------

def symbol_name(symbol: str) -> Optional[str]:
    """The name a SCIP symbol's last descriptor gives (``bar`` for
    ``scip-python python pkg 1.0 mod/Foo#bar().``), or None for a local, a
    parameter or a symbol this cannot read."""
    if symbol.startswith("local "):
        return None
    # Four space-separated fields (scheme, manager, package, version) come first;
    # a double space is a space inside one.
    i = 0
    fields = 0
    while fields < 4:
        j = symbol.find(" ", i)
        if j < 0:
            return None
        if symbol.startswith("  ", j):
            i = j + 2
            continue
        fields += 1
        i = j + 1
    last: Optional[Tuple[str, str]] = None
    text = symbol[i:]
    pos = 0
    while pos < len(text):
        if text[pos] in "[(":
            # A type parameter `[T]` or a parameter `(x)`: not a callable.
            close = "]" if text[pos] == "[" else ")"
            name, pos = _name(text, pos + 1)
            if name is None or pos >= len(text) or text[pos] != close:
                return None
            last = (name, "parameter")
            pos += 1
            continue
        name, pos = _name(text, pos)
        if name is None or pos >= len(text):
            return None
        mark = text[pos]
        if mark == "(":
            close = text.find(").", pos)
            if close < 0:
                return None
            last = (name, "method")
            pos = close + 2
        elif mark in _SUFFIX:
            last = (name, _SUFFIX[mark])
            pos += 1
        else:
            return None
    if last is None or last[1] == "parameter":
        return None
    return last[0]


def _name(text: str, pos: int) -> Tuple[Optional[str], int]:
    if pos < len(text) and text[pos] == "`":
        out = []
        pos += 1
        while pos < len(text):
            if text[pos] == "`":
                if text.startswith("``", pos):
                    out.append("`")
                    pos += 2
                    continue
                return "".join(out), pos + 1
            out.append(text[pos])
            pos += 1
        return None, pos
    start = pos
    while pos < len(text) and text[pos] in _IDENT:
        pos += 1
    return (text[start:pos], pos) if pos > start else (None, pos)


# --- the cache in graph.db ----------------------------------------------------------------

def _stamp(root: Path, paths: Sequence[str]) -> Dict[str, List[int]]:
    """``{index path: [size, mtime_ns]}`` for each configured index that exists."""
    stamp: Dict[str, List[int]] = {}
    for rel in paths:
        path = root / rel
        try:
            stat = path.stat()
        except OSError:
            continue
        if path.is_file():
            stamp[str(rel)] = [stat.st_size, stat.st_mtime_ns]
    return stamp


def _recorded(store) -> Dict[str, List[int]]:
    try:
        row = store.conn.execute("SELECT value FROM meta WHERE key=?", (_META_KEY,)).fetchone()
    except Exception:
        return {}
    try:
        return json.loads(row[0]) if row else {}
    except ValueError:
        return {}


def changed(store, root: Path, paths: Sequence[str]) -> bool:
    """Whether the configured indexes differ from the ones last read into ``store``."""
    return _stamp(Path(root), paths) != _recorded(store)


def sync(store, root: Path, paths: Sequence[str]) -> bool:
    """Read the configured indexes into ``scip_refs`` when any of them changed
    (does not commit). An index that cannot be read contributes nothing, and is
    not read again until it changes. True if the table changed."""
    root = Path(root)
    stamp = _stamp(root, paths)
    if stamp == _recorded(store):
        _cover_late_files(store, root)
        return False
    docs, rows, rels = _read(store, root, stamp)
    conn = store.conn
    conn.execute("DELETE FROM scip_refs")
    conn.execute("DELETE FROM scip_docs")
    conn.execute("DELETE FROM scip_rels")
    conn.executemany("INSERT INTO scip_docs(path, content_hash, index_mtime) VALUES(?, ?, ?)", docs)
    conn.executemany(
        "INSERT INTO scip_refs(path, line, name, def_path, def_line) VALUES(?, ?, ?, ?, ?)", rows
    )
    conn.executemany(
        "INSERT INTO scip_rels(path, line, name, parent_path, parent_line, parent_name, is_type, is_reference, doc_path)"
        " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)", rels
    )
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_META_KEY, json.dumps(stamp, sort_keys=True)),
    )
    return True


def _read(store, root: Path, stamp: Dict[str, List[int]]):
    """The ``scip_docs``, ``scip_refs`` and ``scip_rels`` rows the indexes in ``stamp`` give."""
    conn = store.conn
    hashes = {row[0]: row[1] for row in conn.execute("SELECT path, content_hash FROM files")}
    known = set(hashes)
    repo_names = {row[0] for row in conn.execute("SELECT DISTINCT name FROM symbols")}
    decoded = []
    for number, (rel, (_size, mtime)) in enumerate(sorted(stamp.items())):
        relationships: List[Relationship] = []
        try:
            project_root, documents = read_index((root / rel).read_bytes(), relationships)
            prefix = _prefix(root, rel, project_root, [doc[0] for doc in documents], known)
        except Exception:  # never let a bad index stop the graph refreshing
            continue
        decoded.append((number, prefix, mtime, documents, relationships))
    # Definitions from every index, so one package's index can bind a call into
    # another package that was indexed on its own.
    defined: Dict[str, Dict[int, Dict[str, int]]] = {}
    for number, prefix, _mtime, documents, _rels in decoded:
        for path, defs, _refs in documents:
            for symbol, line in defs:
                lines = defined.setdefault(symbol, {}).setdefault(number, {})
                lines[prefix + path] = min(line + 1, lines.get(prefix + path, line + 1))
    names: Dict[str, Optional[str]] = {}
    docs: Dict[str, Tuple[Optional[str], int]] = {}
    rows: List[Tuple[str, int, str, Optional[str], Optional[int]]] = []
    for number, prefix, mtime, documents, _rels in decoded:
        for path, _defs, refs in documents:
            full = prefix + path
            # The content the index saw: the file as it is now, unless it changed
            # after the index was written (then nothing in it is trusted).
            fresh = _unchanged_since(root / full, mtime)
            earlier = docs.get(full)
            seen = hashes.get(full) if fresh and (earlier is None or earlier[0] is not None) else None
            docs[full] = (seen, mtime)
            for symbol, line in refs:
                if symbol not in names:
                    names[symbol] = symbol_name(symbol)
                name = names[symbol]
                if not name:
                    continue
                where = defined.get(symbol)
                if where is None:
                    if name in repo_names:
                        rows.append((full, line + 1, name, None, None))  # a library symbol a repo name shadows
                    continue
                # A symbol defined in more than one file (two copies of a package
                # indexed apart) is the one in the referring index, if it has one.
                lines = where.get(number) or (next(iter(where.values())) if len(where) == 1 else {})
                if len(lines) == 1:
                    def_path, def_line = next(iter(lines.items()))
                    rows.append((full, line + 1, name, def_path, def_line))

    def place(symbol: str, number: int) -> Optional[Tuple[str, int]]:
        where = defined.get(symbol)
        lines = (where.get(number) or (next(iter(where.values())) if len(where) == 1 else {})) if where else {}
        return next(iter(lines.items())) if len(lines) == 1 else None

    rels: Dict[Tuple, None] = {}
    for number, at, _mtime, _documents, relationships in decoded:
        for symbol, parent, reference, document in relationships:
            child_at, parent_at = place(symbol, number), place(parent, number)
            child_name, parent_name = symbol_name(symbol), symbol_name(parent)
            if child_at and parent_at and child_name and parent_name and child_at != parent_at:
                is_type = symbol.endswith("#") and parent.endswith("#")
                rels[(*child_at, child_name, *parent_at, parent_name, int(is_type), int(reference), at + document)] = None
    return [(path, seen, mtime) for path, (seen, mtime) in docs.items()], rows, list(rels)


def _unchanged_since(path: Path, mtime_ns: int) -> bool:
    try:
        return path.stat().st_mtime_ns <= mtime_ns
    except OSError:
        return False


def _cover_late_files(store, root: Path) -> None:
    """Vouch for a file the index describes that was not in the graph when the
    index was read, once it arrives no newer than the index (does not commit)."""
    conn = store.conn
    late = conn.execute(
        "SELECT d.path, d.index_mtime, f.content_hash FROM scip_docs d JOIN files f ON f.path=d.path "
        "WHERE d.content_hash IS NULL AND d.index_mtime IS NOT NULL"
    ).fetchall()
    found = [(seen, path) for path, mtime, seen in late if _unchanged_since(root / path, mtime)]
    if found:
        conn.executemany("UPDATE scip_docs SET content_hash=? WHERE path=?", found)


def _prefix(root: Path, index_rel: str, project_root: str, doc_paths: Sequence[str], known: Set[str]) -> str:
    """What to put before an index's document paths to make them repo paths.

    Documents are relative to ``metadata.project_root``: the indexer's working
    directory, usually the package it ran in, which is also where it wrote the
    index. Built on another machine (CI), the root names that machine's path, so
    the prefix that makes the most documents files Skyhook knows wins. So may the
    end of that root (``web`` of ``/ci/build/web``): an index copied from another
    checkout of the commit, made in a package of it, names that checkout.
    """
    candidates: List[str] = []
    ends: List[str] = []
    real_root = os.path.realpath(root)
    if project_root:
        parsed = urlparse(project_root)
        local = unquote(parsed.path) if parsed.scheme == "file" else ""
        if local:
            real = os.path.realpath(local)
            if real == real_root or real.startswith(real_root + os.sep):
                candidates.append(os.path.relpath(real, real_root))
            else:
                parts = [part for part in local.split("/") if part]
                ends = ["/".join(parts[-n:]) for n in range(1, len(parts))]
    candidates.append(os.path.dirname(str(index_rel)))
    candidates.append("")
    # After those, so that an end wins only by naming more files.
    candidates.extend(ends)
    best, best_hits = "", -1
    for candidate in candidates:
        prefix = "" if candidate in ("", ".") else candidate.rstrip("/") + "/"
        hits = sum(1 for path in doc_paths if prefix + path in known)
        if hits > best_hits:
            best, best_hits = prefix, hits
    return best


# --- bindings for the resolver --------------------------------------------------------------

#: What a field declared with a function type says: ``() -> Void``, ``(Int) => void``,
#: ``func(int)``, ``Callable[[], None]``.
_HOLDS_A_FUNCTION = re.compile(r"->|=>|\bfunc\s*\(|\bCallable\b")

class Bindings(NamedTuple):
    #: call id -> symbol id, for each call an index binds.
    bound: Dict[int, int]
    #: calls an index says name a library symbol.
    library: Set[int]
    #: repo paths whose index entries are current.
    covered: Set[str]


def bindings(store, root: Path) -> Bindings:
    """What the current SCIP references say about the graph's calls.

    A reference binds the call on its line with its name. A call with references
    to more than one definition (``a.get(b.get())`` on one line), to both a repo
    and a library symbol, on a line with more calls of its name than references,
    or whose file or target file changed after its index was written, gets
    nothing from the index. Nor does a call to a field whose type is no function:
    the reference is the label of an argument (``Lane(history: history())``).
    """
    conn = store.conn
    rows = conn.execute(
        "SELECT d.path, d.content_hash, f.content_hash FROM scip_docs d LEFT JOIN files f ON f.path=d.path"
    ).fetchall()
    if not rows:
        return Bindings({}, set(), set())
    covered = {path for path, seen, now in rows if seen is not None and seen == now}
    targets: Dict[int, Set[Tuple[str, int, str]]] = {}
    library: Set[int] = set()
    refused: Set[int] = set()
    # The calls on each line with each name, and how many references each saw.
    site_calls: Dict[Tuple[str, int, str], Set[int]] = {}
    references: Dict[int, int] = {}
    called: Set[int] = set()
    for call_id, path, line, def_path, def_line, name, kind in conn.execute(
        "SELECT c.id, r.path, r.line, r.def_path, r.def_line, r.name, c.kind FROM calls c "
        "JOIN files f ON c.src_file_id=f.id "
        "JOIN scip_refs r ON r.path=f.path AND r.line=c.line AND r.name=c.callee_name"
    ):
        site_calls.setdefault((path, line, name), set()).add(call_id)
        references[call_id] = references.get(call_id, 0) + 1
        if kind == "call":
            called.add(call_id)
        if path not in covered or (def_path is not None and def_path not in covered):
            refused.add(call_id)
        elif def_path is None:
            library.add(call_id)
        else:
            targets.setdefault(call_id, set()).add((def_path, def_line, name))
    refused |= library & set(targets)
    for calls in site_calls.values():
        if len(calls) > references[next(iter(calls))]:
            # `repo.save(); x.save()` with a reference for one: which is unknown.
            refused |= calls
    library -= refused
    if not targets:
        return Bindings({}, library, covered)
    # Each definition is the innermost symbol of its name around its line.
    spans: Dict[Tuple[str, str], List[Tuple[int, int, int]]] = {}
    uncallable: Set[int] = set()
    for sid, path, name, start, end, kind, signature in conn.execute(
        "SELECT s.id, f.path, s.name, s.start_line, s.end_line, s.structural_kind, s.signature "
        "FROM symbols s JOIN files f ON s.file_id=f.id"
    ):
        spans.setdefault((path, name), []).append((start or 0, end or start or 0, sid))
        if kind == "field" and not _HOLDS_A_FUNCTION.search(signature or ""):
            uncallable.add(sid)
    found: Dict[int, int] = {}
    for call_id, wanted in targets.items():
        if call_id in refused or len(wanted) != 1:
            continue
        def_path, def_line, name = next(iter(wanted))
        inside = [(end - start, sid) for start, end, sid in spans.get((def_path, name), ()) if start <= def_line <= end]
        if inside and not (call_id in called and min(inside)[1] in uncallable):
            found[call_id] = min(inside)[1]
    return Bindings(found, library, covered)
