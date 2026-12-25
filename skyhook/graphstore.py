"""SQLite-backed symbol + call graph (``.skyhook/graph.db``).

Stores AST-derived symbols, call sites, and imports for fast structural queries
(callers, callees, blast-radius, symbol lookup) that let agents skip
grep-exploration. Built from :class:`scanner.RepoScan` records that carry an
``astextract.FileAST`` and a ``content_hash`` (incremental rebuilds skip
unchanged files).

Pure stdlib ``sqlite3``. The binary ``graph.db`` is regenerable and meant to be
gitignored; the diffable JSON export (:func:`export_json`) and ``map.json`` are
what gets committed.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from bisect import bisect_right
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .resolve import STAGES, grade_rank, weakest

# Bump whenever extraction or the schema changes what a build produces: an
# existing graph.db only re-parses files whose content changed, so without a
# bump old worktrees would keep the old edges.
SCHEMA_VERSION = 13
# The oldest schema whose graphs this Skyhook reads as they were built (`--no-rebuild`): every schema
# since added only nullable columns, tables and indexes its queries do without. A bump that changes or
# drops what an older graph has, or adds a column that cannot be null, moves this up to the new schema.
READS_FROM = 12


def reads_schema(version: Optional[str]) -> bool:
    """Whether a graph recorded as built in schema ``version`` is one this Skyhook reads as it is."""
    return version is not None and version.isdigit() and READS_FROM <= int(version) <= SCHEMA_VERSION

# Structural kinds a type reference can bind to.
TYPE_KINDS = ("class", "struct", "protocol", "interface", "enum", "object", "module", "type", "record")

# Kinds that hold other symbols rather than run: a change inside one of them is
# attributed to the callable around it.
CONTAINER_KINDS = frozenset(TYPE_KINDS) | {"impl", "trait"}
TOP_LEVEL = "(top level)"  # the caller of a call outside every named function

# Links a caller walk follows into a symbol as it does a call (see skyhook.links).
CALLER_LINKS = ("event", "message", "reads")

# Resolution stages the resolver considers precise (vs heuristic "global"). "scip"
# is a binding a SCIP index gave (skyhook.scip).
PRECISE_STAGES = frozenset({"scip", "same_file", "qualified", "imported", "same_package"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    language TEXT,
    content_hash TEXT,
    is_test INTEGER DEFAULT 0,
    package TEXT
);
CREATE TABLE IF NOT EXISTS symbols (
    id INTEGER PRIMARY KEY,
    symbol_uid TEXT UNIQUE NOT NULL,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    kind TEXT,
    structural_kind TEXT,
    scope TEXT,
    start_line INTEGER,
    end_line INTEGER,
    signature TEXT,
    receiver TEXT,
    private INTEGER NOT NULL DEFAULT 0,
    pattern TEXT,  -- an Elixir message handler clause: the tag it takes, or '*'
    abstract INTEGER NOT NULL DEFAULT 0,  -- an interface or protocol, or a member with no body of its own in one
    arity INTEGER,  -- the arguments an Elixir function takes (`create/1`); NULL where not counted
    arity_min INTEGER  -- the fewest, when defaults let it take fewer (`open(c, opts \\ [])`: 1)
);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    src_symbol_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    src_file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    callee_name TEXT NOT NULL,
    qualifier TEXT,
    qualifier_type TEXT,
    resolved_symbol_id INTEGER REFERENCES symbols(id) ON DELETE SET NULL,
    resolution TEXT,
    line INTEGER,
    kind TEXT DEFAULT 'call',  -- call, ref, value; field (reads or writes one); message (Elixir)
    role TEXT,  -- what a reference ties together: super, impl, bound, listens, publishes, message:<tag>
    arity INTEGER  -- the arguments an Elixir call passes; NULL elsewhere
);
CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    target TEXT NOT NULL,
    line INTEGER,
    opens INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS call_candidates (
    call_id INTEGER NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
    symbol_id INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    rank INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS file_stats (path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER);
CREATE TABLE IF NOT EXISTS term_units (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    symbol_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    length INTEGER NOT NULL,
    start_line INTEGER,
    end_line INTEGER
);
CREATE TABLE IF NOT EXISTS terms (
    unit_id INTEGER NOT NULL REFERENCES term_units(id) ON DELETE CASCADE,
    term TEXT NOT NULL,
    tf INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS endpoints (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    symbol_id INTEGER REFERENCES symbols(id) ON DELETE SET NULL,
    role TEXT NOT NULL,
    method TEXT,
    path TEXT NOT NULL,
    line INTEGER,
    handler TEXT,
    types TEXT
);
-- A file a SCIP index describes: the content it saw (NULL: not known to match
-- the index) and when the index was written.
CREATE TABLE IF NOT EXISTS scip_docs (path TEXT PRIMARY KEY, content_hash TEXT, index_mtime INTEGER);
CREATE TABLE IF NOT EXISTS scip_refs (
    path TEXT NOT NULL,
    line INTEGER NOT NULL,
    name TEXT NOT NULL,
    def_path TEXT,  -- NULL: a library symbol (the index holds no definition for it)
    def_line INTEGER
);
CREATE INDEX IF NOT EXISTS idx_scip_refs_site ON scip_refs(path, line, name);
-- What a SCIP index says one symbol implements or overrides (Relationship.is_implementation).
CREATE TABLE IF NOT EXISTS scip_rels (
    path TEXT NOT NULL,
    line INTEGER NOT NULL,
    name TEXT NOT NULL,
    parent_path TEXT NOT NULL,
    parent_line INTEGER NOT NULL,
    parent_name TEXT NOT NULL,
    is_type INTEGER NOT NULL,  -- both are types (`Child#` implements `Base#`), else members
    is_reference INTEGER NOT NULL,
    doc_path TEXT NOT NULL  -- the document that says so (an extension's, for scip-swift)
);
-- Ties between symbols that are no call, recomputed by every resolve (skyhook.links):
-- inherits (type -> supertype), overrides (member -> the one it implements),
-- binds (implementation -> the type a production binding binds it to), event
-- (publisher -> listener), message (sender -> handler clause) and reads (code -> field).
CREATE TABLE IF NOT EXISTS links (
    kind TEXT NOT NULL,
    src_symbol_id INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    dst_symbol_id INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    line INTEGER,
    resolution TEXT,
    exclusive INTEGER NOT NULL DEFAULT 0  -- overrides: the one implementation a call of the base runs
);
CREATE INDEX IF NOT EXISTS idx_links_dst ON links(dst_symbol_id, kind);
CREATE INDEX IF NOT EXISTS idx_links_src ON links(src_symbol_id, kind);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_endpoints_role ON endpoints(role);
CREATE INDEX IF NOT EXISTS idx_endpoints_file ON endpoints(file_id);
CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_id);
CREATE INDEX IF NOT EXISTS idx_calls_callee ON calls(callee_name);
CREATE INDEX IF NOT EXISTS idx_calls_resolved ON calls(resolved_symbol_id);
CREATE INDEX IF NOT EXISTS idx_calls_src ON calls(src_symbol_id);
CREATE INDEX IF NOT EXISTS idx_calls_resolution ON calls(resolution);
CREATE INDEX IF NOT EXISTS idx_imports_file ON imports(file_id);
CREATE INDEX IF NOT EXISTS idx_term_units_file ON term_units(file_id);
CREATE INDEX IF NOT EXISTS idx_term_units_symbol ON term_units(symbol_id);
CREATE INDEX IF NOT EXISTS idx_calls_src_file ON calls(src_file_id);
CREATE INDEX IF NOT EXISTS idx_call_candidates_call ON call_candidates(call_id);
CREATE INDEX IF NOT EXISTS idx_call_candidates_symbol ON call_candidates(symbol_id);
CREATE INDEX IF NOT EXISTS idx_terms_term ON terms(term);
CREATE INDEX IF NOT EXISTS idx_terms_unit ON terms(unit_id);
"""

_TABLES = ("links", "scip_rels", "scip_refs", "scip_docs", "endpoints", "terms", "term_units", "call_candidates", "calls", "imports", "symbols", "files", "file_stats", "meta")


def _symbol_uid(path: str, structural_kind: str, scope: Optional[str], name: str, occ: int) -> str:
    raw = f"{path}\0{structural_kind}\0{scope or ''}\0{name}\0{occ}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def _derive_package(path: str, language: Optional[str]) -> Optional[str]:
    """Fallback namespace for languages without a parsed package declaration.

    Python: dotted module path; Go: directory; JS/TS: path sans extension.
    Languages with declared packages (Kotlin/Java/Go via package.scm) normally
    carry ``FileAST.package`` and never reach this.
    """
    if language == "Python":
        mod = path[: -len(".py")] if path.endswith(".py") else path
        if mod.endswith("/__init__"):
            mod = mod[: -len("/__init__")]
        return mod.replace("/", ".")
    if language == "Go":
        return path.rsplit("/", 1)[0] if "/" in path else ""
    if language in ("JavaScript", "TypeScript"):
        return path.rsplit(".", 1)[0] if "." in path else path
    return None


class GraphStore:
    """Owns a connection to a graph database (file or ``:memory:``)."""

    def __init__(self, db_path: str = ":memory:", read_only: bool = False, older: bool = False):
        """``older``: a graph of an older schema this Skyhook reads keeps its rows and the schema it
        records, its tables given what this schema added, instead of being emptied for a rebuild."""
        self.db_path = db_path
        self.read_only = read_only
        if read_only and db_path != ":memory:":
            uri = f"file:{Path(db_path).as_posix()}?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True)
        else:
            if db_path != ":memory:":
                # Ensure the output dir (e.g. a fresh .skyhook/) exists before
                # sqlite tries to create the db file — otherwise connect raises
                # "unable to open database file" on a never-initialized worktree.
                Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        if not read_only:
            self._invalidate_on_schema_mismatch(older)
            self.conn.executescript(_SCHEMA)
            self.conn.commit()

    @classmethod
    def read_as_built(cls, db_path: str) -> "GraphStore":
        """A graph of an older schema this Skyhook reads (:func:`reads_schema`), left as it is
        on disk: read into memory and given what this schema added there, as a read-only
        open cannot give it."""
        store = cls.__new__(cls)
        store.db_path = db_path
        store.read_only = True
        source = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
        store.conn = sqlite3.connect(":memory:")
        try:
            source.backup(store.conn)
        except BaseException:
            store.conn.close()
            raise
        finally:
            source.close()
        store.conn.row_factory = sqlite3.Row
        store.conn.execute("PRAGMA foreign_keys=ON")
        store._add_columns()
        store.conn.executescript(_SCHEMA)
        store.conn.commit()
        return store

    def _invalidate_on_schema_mismatch(self, older: bool = False) -> None:
        """Drop everything when the on-disk schema version differs.

        ``CREATE TABLE IF NOT EXISTS`` cannot alter existing tables, so a db
        written by an older Skyhook would otherwise keep its old columns and
        crash newer queries. graph.db is regenerable by design: on a version
        mismatch we reset to empty, and the next :meth:`build` — even an
        "incremental" one — naturally repopulates everything (no files rows
        means nothing gets skipped).
        """
        try:
            row = self.conn.execute(
                "SELECT value FROM meta WHERE key='schemaVersion'"
            ).fetchone()
        except sqlite3.OperationalError:
            return  # fresh db: no meta table yet
        if row is not None and row["value"] == str(SCHEMA_VERSION):
            return
        if older and row is not None and reads_schema(row["value"]):
            self._add_columns()
            return
        self.conn.execute("PRAGMA foreign_keys=OFF")
        for table in _TABLES:
            self.conn.execute(f"DROP TABLE IF EXISTS {table}")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.commit()

    def _add_columns(self) -> None:
        """Give an older graph's tables the columns this schema added since (each one nullable);
        the tables and indexes it lacks are made with the rest of the schema. What it lacks is
        read under the write lock: another reader may be adding the same columns."""
        wanted = sqlite3.connect(":memory:")
        try:
            wanted.executescript(_SCHEMA)
            self.conn.commit()
            self.conn.execute("BEGIN IMMEDIATE")
            for (table,) in wanted.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                have = {row[1] for row in self.conn.execute(f'PRAGMA table_info("{table}")')}
                if not have:
                    continue
                for _cid, column, kind, _notnull, default, _pk in wanted.execute(f'PRAGMA table_info("{table}")'):
                    if column not in have:
                        self.conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {kind}'
                                          + ("" if default is None else f" DEFAULT {default}"))
            self.conn.commit()
        finally:
            wanted.close()

    # ------------------------------------------------------------------ build

    def _meta_get(self, key: str) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def _meta_set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def build(self, scan, full: bool = False) -> Dict[str, int]:
        """(Re)build the graph from a scan. Incremental unless ``full``.

        Returns a summary dict ``{files, symbols, calls, imports, skipped}``.
        Call :meth:`resolve_calls` afterwards to populate ``resolved_symbol_id``.
        """
        summary = {"files": 0, "symbols": 0, "calls": 0, "imports": 0, "skipped": 0}
        existing: Dict[str, str] = {}
        topics_key = getattr(scan, "topics_key", "") or ""
        if not full and self._meta_get("topicsConfig") not in (None, topics_key):
            full = True  # read under another `wire.topics` or `graph.fields`: re-extract every file
        if not full:
            for row in self.conn.execute("SELECT path, content_hash FROM files"):
                existing[row["path"]] = row["content_hash"]

        # Into an empty graph, the rows go in first and the indexes are made over them after,
        # which takes half the time of keeping each one up to date row by row. In one
        # transaction, so that a build that fails leaves the indexes where they were. It takes
        # the write lock before it reads: SQLite fails a transaction that has read and then
        # writes at once if another writer holds the lock, rather than waiting for it.
        deferred: List[str] = []
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
        if self.conn.execute("SELECT 1 FROM files LIMIT 1").fetchone() is None:
            for name, sql in self.conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL ORDER BY name"
            ).fetchall():
                self.conn.execute(f'DROP INDEX "{name}"')
                deferred.append(sql)

        seen_paths = set()
        for record in scan.sources:
            seen_paths.add(record.path)
            if record.file_ast is None:
                continue
            if not full and existing.get(record.path) == record.content_hash:
                summary["skipped"] += 1
                continue
            self._replace_file(record, summary)

        # Drop files no longer present (deletions) on a full or incremental pass.
        placeholders = ",".join("?" for _ in seen_paths) or "''"
        self.conn.execute(
            f"DELETE FROM files WHERE path NOT IN ({placeholders})", tuple(seen_paths)
        )
        for sql in deferred:
            self.conn.execute(sql)

        self._prune_unbound_refs()
        self._meta_set("schemaVersion", str(SCHEMA_VERSION))
        self._meta_set("scanDigest", getattr(scan, "digest", "") or "")
        self._meta_set("topicsConfig", topics_key)
        self.conn.commit()
        return summary

    def _prune_unbound_refs(self, paths: Optional[Sequence[str]] = None) -> None:
        """Drop type references to names no type in the repo has, and values nothing in it has.

        Every `String` and `List` in a signature is extracted as a reference;
        only the ones naming a repo type can ever resolve. With ``paths``, only
        those files' rows: another file's row may name what a later change puts back.
        """
        kinds = ",".join("?" * len(TYPE_KINDS))
        names = set()
        for (name,) in self.conn.execute(
            f"SELECT DISTINCT name FROM symbols WHERE structural_kind IN ({kinds})", TYPE_KINDS
        ):
            names.add(name)
            names.add(name.rsplit(".", 1)[-1])  # an Elixir module is used by its alias
        self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS type_names (name TEXT PRIMARY KEY)")
        self.conn.execute("DELETE FROM type_names")
        self.conn.executemany("INSERT INTO type_names(name) VALUES(?)", [(name,) for name in names])
        within = ""
        if paths is not None:
            self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS pruned_files (id INTEGER PRIMARY KEY)")
            self.conn.execute("DELETE FROM pruned_files")
            self.conn.executemany("INSERT OR IGNORE INTO pruned_files(id) SELECT id FROM files WHERE path=?",
                                  [(path,) for path in paths])
            within = " AND src_file_id IN (SELECT id FROM pruned_files)"
        self.conn.execute(
            "DELETE FROM calls WHERE kind='ref' AND callee_name NOT IN (SELECT name FROM type_names)" + within
        )
        self.conn.execute(
            "DELETE FROM calls WHERE kind='value' AND callee_name NOT IN "
            "(SELECT name FROM symbols WHERE structural_kind IS NOT 'field')" + within
        )
        self.conn.execute(
            "DELETE FROM calls WHERE kind='field' AND callee_name NOT IN "
            "(SELECT name FROM symbols WHERE structural_kind='field')" + within
        )

    def _replace_file(self, record, summary: Optional[Dict[str, int]] = None) -> None:
        """Replace one scanned source file's rows (cascade clears its symbols/calls/imports)."""
        summary = summary if summary is not None else {"files": 0, "symbols": 0, "calls": 0, "imports": 0}
        fa = record.file_ast
        self.conn.execute("DELETE FROM files WHERE path=?", (record.path,))
        package = getattr(fa, "package", None) or _derive_package(record.path, record.language)
        cur = self.conn.execute(
            "INSERT INTO files(path, language, content_hash, is_test, package) VALUES(?,?,?,?,?)",
            (record.path, record.language, record.content_hash, 1 if record.is_test else 0, package),
        )
        file_id = cur.lastrowid
        summary["files"] += 1

        # Symbols (stable uid; occurrence index disambiguates collisions).
        name_to_id: Dict[str, int] = {}
        def_ids: List[int] = []
        occ: Dict[tuple, int] = {}
        for d in fa.defs:
            key = (d.structural_kind, d.scope, d.name)
            occ[key] = occ.get(key, 0)
            uid = _symbol_uid(record.path, d.structural_kind, d.scope, d.name, occ[key])
            occ[key] += 1
            kind = self._record_symbol_kind(record, d.name)
            scur = self.conn.execute(
                "INSERT OR IGNORE INTO symbols"
                "(symbol_uid, file_id, name, kind, structural_kind, scope, start_line, end_line, signature, receiver,"
                " private, pattern, abstract, arity, arity_min) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uid, file_id, d.name, kind, d.structural_kind, d.scope,
                 d.start_line, d.end_line, d.signature, getattr(d, "receiver", None), int(getattr(d, "private", False)),
                 getattr(d, "pattern", None), int(getattr(d, "abstract", False)), getattr(d, "arity", None),
                 getattr(d, "arity_min", None)),
            )
            sid = scur.lastrowid or self.conn.execute(
                "SELECT id FROM symbols WHERE symbol_uid=?", (uid,)
            ).fetchone()["id"]
            if d.structural_kind != "field":
                name_to_id.setdefault(d.name, sid)
            def_ids.append(sid)
            summary["symbols"] += 1

        # Ranking units: each symbol's own lines with the comment above it, and
        # runs of a container's (or the file's) own lines (see terms.unit_terms).
        # The rows of each table go in one statement per file, in the order they are made,
        # so that each row has the id it would have had inserted alone.
        terms: List[tuple] = []
        for index, counts, length, first, last in getattr(fa, "units", None) or ():
            symbol_id = def_ids[index] if index is not None and index < len(def_ids) else None
            ucur = self.conn.execute(
                "INSERT INTO term_units(file_id, symbol_id, length, start_line, end_line) VALUES(?,?,?,?,?)",
                (file_id, symbol_id, length, first, last),
            )
            unit_id = ucur.lastrowid
            terms.extend((unit_id, term, tf) for term, tf in counts.items())
        self.conn.executemany("INSERT INTO terms(unit_id, term, tf) VALUES(?,?,?)", terms)

        # Imports.
        self.conn.executemany(
            "INSERT INTO imports(file_id, target, line, opens) VALUES(?,?,?,?)",
            [(file_id, imp.target, imp.line, int(imp.opens)) for imp in fa.imports],
        )
        summary["imports"] += len(fa.imports)

        # Endpoints the file serves or calls (wire edges join them across repos).
        self.conn.executemany(
            "INSERT INTO endpoints(file_id, symbol_id, role, method, path, line, handler, types)"
            " VALUES(?,?,?,?,?,?,?,?)",
            [(file_id, name_to_id.get(e.enclosing) if e.enclosing else None, e.role, e.method, e.path,
              e.line, e.handler, ",".join(e.types) if e.types else None)
             for e in getattr(fa, "endpoints", None) or ()],
        )

        # Calls (unresolved; resolve_calls fills resolved_symbol_id later).
        calls: List[tuple] = []
        for c in fa.calls:
            index = getattr(c, "enclosing_index", None)
            if index is not None and 0 <= index < len(def_ids):
                src_id = def_ids[index]
            else:
                src_id = name_to_id.get(c.enclosing) if c.enclosing else None
            calls.append((src_id, file_id, c.callee_name, getattr(c, "qualifier", None), getattr(c, "qualifier_type", None),
                          c.line, getattr(c, "kind", "call"), getattr(c, "role", None), getattr(c, "arity", None)))
        self.conn.executemany(
            "INSERT INTO calls(src_symbol_id, src_file_id, callee_name, qualifier, qualifier_type, line, kind, role,"
            " arity) VALUES(?,?,?,?,?,?,?,?,?)", calls,
        )
        summary["calls"] += len(calls)

    def apply_changes(self, records, removed_paths) -> None:
        """Replace the rows of re-scanned source files and drop removed ones.

        Does not commit, so readers never see the files updated but unresolved:
        follow with ``resolve_calls``, which commits both together.
        """
        for path in removed_paths:
            self.conn.execute("DELETE FROM files WHERE path=?", (path,))
        for record in records:
            if record.file_ast is not None:
                self._replace_file(record)
        self._prune_unbound_refs([record.path for record in records if record.file_ast is not None])

    def content_hashes(self) -> Dict[str, str]:
        """``{path: content_hash}`` for every indexed file."""
        return {r["path"]: r["content_hash"] for r in self.conn.execute("SELECT path, content_hash FROM files")}

    def file_stats(self) -> Dict[str, tuple]:
        """``{path: (size, mtime_ns)}`` as last recorded by :meth:`set_file_stats`."""
        try:
            rows = self.conn.execute("SELECT path, size, mtime_ns FROM file_stats").fetchall()
        except sqlite3.OperationalError:  # a db written before file_stats existed, opened read-only
            return {}
        return {r["path"]: (r["size"], r["mtime_ns"]) for r in rows}

    def set_file_stats(self, stats: Mapping[str, tuple], removed_paths=()) -> None:
        """Record ``{path: (size, mtime_ns)}`` (does not commit)."""
        self.conn.executemany(
            "INSERT INTO file_stats(path, size, mtime_ns) VALUES(?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime_ns=excluded.mtime_ns",
            [(path, size, mtime) for path, (size, mtime) in stats.items()],
        )
        self.conn.executemany("DELETE FROM file_stats WHERE path=?", [(path,) for path in removed_paths])

    def static_map(self) -> Optional[Dict]:
        """The static map generated when this graph was built, or None.

        Lets ``route`` work in a repo that keeps ``map.json`` out of git.
        """
        cached = getattr(self, "_static_map_cache", None)
        if cached is None:
            raw = self._meta_get("staticMap")
            if not raw:
                return None
            try:
                cached = json.loads(raw)
            except ValueError:
                return None
            if self.read_only:
                self._static_map_cache = cached
        return cached

    def set_static_map(self, data: Mapping) -> None:
        self._meta_set("staticMap", json.dumps(data, separators=(",", ":")))
        self.conn.commit()

    @staticmethod
    def _record_symbol_kind(record, name: str) -> str:
        # The scanner already computed the human kind onto record.symbols; reuse it.
        for s in record.symbols:
            if s.get("name") == name:
                return str(s.get("kind") or "")
        return ""

    # --------------------------------------------------------------- queries

    def file_exists(self, path: str) -> bool:
        return (
            self.conn.execute("SELECT 1 FROM files WHERE path=? LIMIT 1", (path,)).fetchone()
            is not None
        )

    def file_source(self, path: str) -> Tuple[str, str]:
        """The language of an indexed file and the ``content_hash`` it was read at."""
        row = self.conn.execute("SELECT language, content_hash FROM files WHERE path=?", (path,)).fetchone()
        return (row["language"] or "", row["content_hash"] or "") if row else ("", "")

    def symbols_in_file(self, path: str) -> List[Dict]:
        rows = self.conn.execute(
            "SELECT s.* FROM symbols s JOIN files f ON s.file_id=f.id "
            "WHERE f.path=? ORDER BY s.start_line",
            (path,),
        ).fetchall()
        return [self._symbol_row(r) for r in rows]

    def file_symbols(self) -> List[tuple]:
        """``(path, is_test, [symbol names])`` for every indexed file, in path order.

        The whole-repo index `skyhook route` ranks over. Unlike map.json's symbol
        list it is not capped, so every indexed file is a candidate.
        """
        files: Dict[str, tuple] = {}
        for r in self.conn.execute(
            "SELECT f.path AS path, f.is_test AS is_test, s.name AS name "
            "FROM files f LEFT JOIN symbols s ON s.file_id=f.id AND s.structural_kind IS NOT 'field' "
            "ORDER BY f.path, s.start_line"
        ):
            entry = files.setdefault(r["path"], (bool(r["is_test"]), []))
            if r["name"]:
                entry[1].append(r["name"])
        return [(path, is_test, names) for path, (is_test, names) in files.items()]

    def find_symbol(self, name: str, limit: int = 50) -> List[Dict]:
        ids = self._symbol_ids_named(name)
        if not ids:
            return []
        ph = ",".join("?" * len(ids))
        rows = self.conn.execute(
            "SELECT s.*, f.path AS path FROM symbols s JOIN files f ON s.file_id=f.id "
            f"WHERE s.id IN ({ph}) ORDER BY f.path, s.start_line LIMIT ?",
            (*ids, limit),
        ).fetchall()
        return [self._symbol_row(r) for r in rows]

    def _symbol_ids_named(self, target: str) -> List[int]:
        """Ids of the symbols called ``target``.

        ``target`` is a bare name, or a name qualified the way the code writes it:
        ``Shop.Billing.Invoice.total``, ``Invoice.total``, ``BillingService.retry``.
        A qualified target that is itself a symbol's name (an Elixir module) wins.
        """
        ids = [r["id"] for r in self.conn.execute("SELECT id FROM symbols WHERE name=?", (target,))]
        if ids:
            return ids
        for separator in ("::", "#", "."):
            if separator in target:
                scope, name = target.rsplit(separator, 1)
                break
        else:
            return []
        if not scope or not name:
            return []
        short = scope.rsplit(".", 1)[-1]
        return [
            r["id"]
            for r in self.conn.execute(
                "SELECT id FROM symbols WHERE name=? AND (scope=? OR scope=? OR scope LIKE ?)",
                (name, scope, short, f"%.{scope}"),
            )
        ]

    def search(self, query: str, limit: int = 50) -> List[Dict]:
        """Symbols whose name contains every word of ``query``, shortest names first.

        Words match in any order and any case, so "retry policy" finds
        ``retry_policy`` and ``PolicyRetryCheck``.
        """
        words = query.split() or [query]
        where = " AND ".join("s.name LIKE ? ESCAPE '\\'" for _ in words)
        patterns = ["%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for w in words]
        rows = self.conn.execute(
            "SELECT s.*, f.path AS path FROM symbols s JOIN files f ON s.file_id=f.id "
            f"WHERE {where} ORDER BY length(s.name), f.path LIMIT ?",
            (*patterns, limit),
        ).fetchall()
        return [self._symbol_row(r) for r in rows]

    def call_precision(self) -> Tuple[int, int]:
        """``(resolved, precise)`` call sites, as :meth:`stats` counts them, in one pass."""
        marks = ",".join("?" * len(PRECISE_STAGES))
        row = self.conn.execute(
            f"SELECT COALESCE(SUM(resolved_symbol_id IS NOT NULL), 0), COALESCE(SUM(resolution IN ({marks})), 0) "
            "FROM calls WHERE kind='call'", sorted(PRECISE_STAGES),
        ).fetchone()
        return int(row[0]), int(row[1])

    def stats(self) -> Dict[str, int]:
        def count(table: str) -> int:
            return self.conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]

        # Call metrics count call sites only; type references are reported apart.
        resolved = self.conn.execute(
            "SELECT COUNT(*) AS n FROM calls WHERE kind='call' AND resolved_symbol_id IS NOT NULL"
        ).fetchone()["n"]
        calls = self.conn.execute("SELECT COUNT(*) AS n FROM calls WHERE kind='call'").fetchone()["n"]
        references = self.conn.execute("SELECT COUNT(*) AS n FROM calls WHERE kind='ref'").fetchone()["n"]
        resolved_references = self.conn.execute(
            "SELECT COUNT(*) AS n FROM calls WHERE kind='ref' AND resolved_symbol_id IS NOT NULL"
        ).fetchone()["n"]
        by_resolution: Dict[str, int] = {}
        precise = 0
        for row in self.conn.execute(
            "SELECT resolution, COUNT(*) AS n FROM calls "
            "WHERE kind='call' AND resolution IS NOT NULL GROUP BY resolution"
        ):
            by_resolution[row["resolution"]] = row["n"]
            if row["resolution"] in PRECISE_STAGES:
                precise += row["n"]
        return {
            "files": count("files"),
            "symbols": count("symbols"),
            "calls": calls,
            "imports": count("imports"),
            "resolved_calls": resolved,
            "resolved_pct": round(100 * resolved / calls, 1) if calls else 0,
            "precise_calls": precise,
            "precise_pct": round(100 * precise / calls, 1) if calls else 0,
            "byResolution": by_resolution,
            "references": references,
            "resolved_references": resolved_references,
        }

    def _symbol_ids_for(self, target: str) -> List[int]:
        """Symbol ids for a target: every symbol in a file path, or all named `target`."""
        if self.file_exists(target) or "/" in target or target.endswith(
            (".py", ".swift", ".kt", ".java", ".js", ".ts", ".go", ".ex")
        ):
            rows = self.conn.execute(
                "SELECT s.id FROM symbols s JOIN files f ON s.file_id=f.id WHERE f.path=?",
                (target,),
            ).fetchall()
        else:
            return self._symbol_ids_named(target)
        return [r["id"] for r in rows]

    @staticmethod
    def _edge(
        name: str, path: Optional[str], line: Optional[int], resolution: Optional[str], kind: Optional[str] = None
    ) -> Dict:
        """Row shape for edges: graded ``resolution`` + derived ``approximate``.
        ``kind`` is ``"call"``, ``"value"`` when the symbol passes the function
        on without calling it, or ``"ref"`` when it names the type (a parameter,
        property or supertype)."""
        return {
            "name": name,
            "path": path,
            "line": line,
            "resolution": resolution,
            "approximate": resolution not in PRECISE_STAGES,
            "kind": kind or "call",
        }

    def callers_of(self, name: str, strict: bool = False) -> List[Dict]:
        """Symbols that call or reference `name`, with per-edge ``resolution`` grading.

        Resolved edges carry their resolution stage (precise stages clear the
        ``approximate`` flag); candidate-derived edges (skipped when ``strict``)
        carry ``resolution: "candidate"``.

        Calls outside every named function (in a test's callback, a property's
        initializer) come last, one edge for each file, named ``TOP_LEVEL``.
        """
        target_ids = self._symbol_ids_named(name)
        if not target_ids:
            return []
        ph = ",".join("?" * len(target_ids))
        out: Dict[tuple, Dict] = {}
        for r in self.conn.execute(
            f"SELECT DISTINCT COALESCE(s.name, ?) AS name, f.path AS path, c.line AS line, c.resolution AS resolution, "
            f"c.kind AS kind "
            f"FROM calls c JOIN files f ON c.src_file_id=f.id LEFT JOIN symbols s ON c.src_symbol_id=s.id "
            f"WHERE c.resolved_symbol_id IN ({ph})",
            (TOP_LEVEL, *target_ids),
        ):
            key = (r["name"], r["path"])
            edge = self._edge(r["name"], r["path"], r["line"], r["resolution"], r["kind"])
            # Keep the most precise edge when the same caller hits multiple times,
            # and a call over a bare reference at the same precision.
            current = out.get(key)
            if (
                current is None
                or (current["approximate"] and not edge["approximate"])
                or (current["approximate"] == edge["approximate"] and current["kind"] == "ref" and edge["kind"] != "ref")
            ):
                out[key] = edge
        if not strict:
            for r in self.conn.execute(
                f"SELECT DISTINCT COALESCE(s.name, ?) AS name, f.path AS path, c.line AS line "
                f"FROM call_candidates cc JOIN calls c ON cc.call_id=c.id "
                f"JOIN files f ON c.src_file_id=f.id LEFT JOIN symbols s ON c.src_symbol_id=s.id "
                f"WHERE cc.symbol_id IN ({ph})",
                (TOP_LEVEL, *target_ids),
            ):
                out.setdefault((r["name"], r["path"]), self._edge(r["name"], r["path"], r["line"], "candidate"))
        # What a framework or a field ties to it, and calls of the methods it overrides.
        for edge in self.callers_of_ids(target_ids):
            if edge["kind"] not in CALLER_LINKS and not edge.get("via"):
                continue
            key = (edge["name"] or TOP_LEVEL, edge["path"])
            if key not in out or (out[key]["approximate"] and not edge["approximate"]):
                found = self._edge(key[0], edge["path"], edge["line"], edge["resolution"], edge["kind"])
                found["approximate"] = edge["approximate"]
                if edge.get("via"):
                    found["via"] = edge["viaName"]
                out[key] = found
        return sorted(out.values(), key=lambda edge: edge["name"] == TOP_LEVEL)

    def callees_of(self, name: str) -> List[Dict]:
        """Symbols/names that `name` calls (resolved targets + unresolved names)."""
        src_ids = self._symbol_ids_named(name)
        if not src_ids:
            return []
        ph = ",".join("?" * len(src_ids))
        out: Dict[str, Dict] = {}
        for r in self.conn.execute(
            f"SELECT DISTINCT t.name AS name, f.path AS path, c.resolution AS resolution, c.kind AS kind "
            f"FROM calls c "
            f"JOIN symbols t ON c.resolved_symbol_id=t.id JOIN files f ON t.file_id=f.id "
            f"WHERE c.src_symbol_id IN ({ph})",
            src_ids,
        ):
            edge = self._edge(r["name"], r["path"], None, r["resolution"], r["kind"])
            edge.pop("line", None)
            edge["resolved"] = True
            if r["name"] not in out or (out[r["name"]]["approximate"] and not edge["approximate"]):
                out[r["name"]] = edge
        for r in self.conn.execute(
            f"SELECT DISTINCT t.name AS name, f.path AS path, l.resolution AS resolution, l.kind AS kind "
            f"FROM links l JOIN symbols t ON l.dst_symbol_id=t.id JOIN files f ON t.file_id=f.id "
            f"WHERE l.src_symbol_id IN ({ph}) AND l.kind IN ({','.join('?' * len(CALLER_LINKS))})",
            (*src_ids, *CALLER_LINKS),
        ):
            edge = self._edge(r["name"], r["path"], None, r["resolution"], r["kind"])
            edge.pop("line", None)
            edge["resolved"] = True
            out.setdefault(r["name"], edge)
        for r in self.conn.execute(
            f"SELECT DISTINCT callee_name AS name FROM calls "
            f"WHERE src_symbol_id IN ({ph}) AND resolved_symbol_id IS NULL AND kind='call'",
            src_ids,
        ):
            out.setdefault(
                r["name"],
                {"name": r["name"], "path": None, "resolved": False, "resolution": None, "approximate": True},
            )
        return list(out.values())

    def blast_radius(self, target: str, depth: int = 3) -> Dict:
        """Transitive reverse-call closure: who is (in)directly impacted by `target`.

        Tracks how many traversed edges were precise-stage resolutions vs
        heuristic (global) or candidate guesses; ``approximate`` is true only
        when heuristic edges contributed to the closure.
        """
        seed = set(self._symbol_ids_for(target))
        if not seed:
            return {
                "target": target,
                "approximate": True,
                "impacted": [],
                "resolutionSummary": {"preciseEdges": 0, "heuristicEdges": 0},
            }
        impacted: Dict[int, int] = {}  # symbol_id -> distance
        frontier = set(seed)
        precise_edges = 0
        heuristic_edges = 0
        precise_ph = ",".join("?" * len(PRECISE_STAGES))
        precise_args = tuple(PRECISE_STAGES)
        for dist in range(1, max(1, depth) + 1):
            if not frontier:
                break
            ph = ",".join("?" * len(frontier))
            callers = set()
            for r in self.conn.execute(
                f"SELECT DISTINCT c.src_symbol_id AS sid, "
                f"(c.resolution IN ({precise_ph})) AS precise "
                f"FROM calls c "
                f"WHERE c.resolved_symbol_id IN ({ph}) AND c.src_symbol_id IS NOT NULL",
                precise_args + tuple(frontier),
            ):
                callers.add(r["sid"])
                if r["precise"]:
                    precise_edges += 1
                else:
                    heuristic_edges += 1
            for r in self.conn.execute(
                f"SELECT DISTINCT c.src_symbol_id AS sid FROM call_candidates cc "
                f"JOIN calls c ON cc.call_id=c.id "
                f"WHERE cc.symbol_id IN ({ph}) AND c.src_symbol_id IS NOT NULL",
                tuple(frontier),
            ):
                callers.add(r["sid"])
                heuristic_edges += 1
            for edge in self.callers_of_ids(frontier):
                if (edge["kind"] in CALLER_LINKS or edge.get("via")) and edge["callerId"]:
                    callers.add(edge["callerId"])
                    if edge["approximate"]:
                        heuristic_edges += 1
                    else:
                        precise_edges += 1
            new = {sid for sid in callers if sid not in impacted and sid not in seed}
            for sid in new:
                impacted[sid] = dist
            frontier = new
        rows = []
        if impacted:
            ph = ",".join("?" * len(impacted))
            for r in self.conn.execute(
                f"SELECT s.id AS id, s.name AS name, f.path AS path FROM symbols s "
                f"JOIN files f ON s.file_id=f.id WHERE s.id IN ({ph})",
                tuple(impacted),
            ):
                rows.append({"name": r["name"], "path": r["path"], "distance": impacted[r["id"]]})
        rows.sort(key=lambda x: (x["distance"], x["path"], x["name"]))
        files = sorted({r["path"] for r in rows})
        return {
            "target": target,
            "approximate": heuristic_edges > 0,
            "impacted": rows,
            "impactedFiles": files,
            "resolutionSummary": {"preciseEdges": precise_edges, "heuristicEdges": heuristic_edges},
        }

    # ------------------------------------------------------- ranking units + impact

    def unit_stats(self) -> Tuple[int, float]:
        """``(number of ranking units, their average token count)``."""
        try:
            row = self.conn.execute("SELECT COUNT(*) AS n, AVG(length) AS avg FROM term_units").fetchone()
        except sqlite3.OperationalError:  # a db written before term_units existed
            return 0, 0.0
        return int(row["n"] or 0), float(row["avg"] or 0.0)

    def term_postings(self, terms: Sequence[str]) -> Tuple[Dict[str, List[Tuple[int, int]]], Dict[int, int]]:
        """``({term: [(unit id, tf)]}, {unit id: length})`` for the terms that occur."""
        postings: Dict[str, List[Tuple[int, int]]] = {}
        lengths: Dict[int, int] = {}
        for term in terms:
            rows = self.conn.execute(
                "SELECT t.unit_id AS unit, t.tf AS tf, u.length AS length "
                "FROM terms t JOIN term_units u ON u.id=t.unit_id WHERE t.term=?",
                (term,),
            ).fetchall()
            if rows:
                postings[term] = [(r["unit"], r["tf"]) for r in rows]
                for r in rows:
                    lengths[r["unit"]] = r["length"]
        return postings, lengths

    def source_file_lengths(self) -> Dict[int, int]:
        """``{file id: token count}`` for every non-test file with ranking units."""
        return {
            r["file_id"]: r["n"]
            for r in self.conn.execute(
                "SELECT u.file_id AS file_id, SUM(u.length) AS n FROM term_units u JOIN files f ON f.id=u.file_id "
                "WHERE f.is_test=0 GROUP BY u.file_id"
            )
        }

    def unit_rows(self, unit_ids: Iterable[int]) -> Dict[int, Dict]:
        """Where each ranking unit is: path, whether it is a test, and its symbol."""
        ids = list(dict.fromkeys(unit_ids))
        out: Dict[int, Dict] = {}
        for chunk in _chunks(ids):
            ph = ",".join("?" * len(chunk))
            for r in self.conn.execute(
                "SELECT u.id AS id, u.file_id AS file_id, f.path AS path, f.is_test AS is_test, "
                "s.id AS symbol_id, s.name AS name, s.structural_kind AS structural_kind, "
                "s.start_line AS start_line, s.end_line AS end_line, u.start_line AS unit_start, u.end_line AS unit_end "
                "FROM term_units u JOIN files f ON u.file_id=f.id LEFT JOIN symbols s ON u.symbol_id=s.id "
                f"WHERE u.id IN ({ph})",
                chunk,
            ):
                out[r["id"]] = {
                    "path": r["path"],
                    "fileId": r["file_id"],
                    "isTest": bool(r["is_test"]),
                    "symbolId": r["symbol_id"],
                    "name": r["name"],
                    "structuralKind": r["structural_kind"],
                    "startLine": r["start_line"],
                    "endLine": r["end_line"],
                    "unitStart": r["unit_start"],
                    "unitEnd": r["unit_end"],
                }
        return out

    def symbols_at(self, path: str, lines: Iterable[int], callable_first: bool = False) -> List[Dict]:
        """The symbol around each of ``lines`` in ``path``, each once, in line order.

        The innermost one by default. With ``callable_first``, the outermost
        symbol that is not a type or module (the function other code calls, not
        a closure or local inside it), falling back to the innermost type."""
        lines = list(lines)
        rows = self.conn.execute(
            "SELECT s.id AS id, s.name AS name, s.structural_kind AS structural_kind, "
            "s.start_line AS start_line, s.end_line AS end_line "
            "FROM symbols s JOIN files f ON s.file_id=f.id WHERE f.path=? AND s.start_line<=? AND s.end_line>=?",
            (path, max(lines), min(lines)),
        ).fetchall() if lines else []
        found: Dict[int, Dict] = {}
        # Between two places where a symbol starts or ends, every line has the same ones around it.
        rows.sort(key=lambda r: r["start_line"])
        edges = sorted({r["start_line"] for r in rows} | {r["end_line"] + 1 for r in rows})
        open_: List[sqlite3.Row] = []
        at = 0
        for line in sorted({bisect_right(edges, line): line for line in lines}.values()):
            while at < len(rows) and rows[at]["start_line"] <= line:
                open_.append(rows[at])
                at += 1
            open_ = [r for r in open_ if r["end_line"] >= line]
            around = list(open_)
            # A field a method assigns (`self.items = []`) is that method's line.
            if any((r["structural_kind"] or "") not in CONTAINER_KINDS and r["structural_kind"] != "field" for r in around):
                around = [r for r in around if r["structural_kind"] != "field"]
            if not around:
                continue
            around.sort(key=lambda r: r["end_line"] - r["start_line"])
            best = around[0]
            if callable_first:
                callables = [r for r in around if (r["structural_kind"] or "") not in CONTAINER_KINDS]
                if callables:
                    best = callables[-1]
            # `data class Vehicle(val make: String, val model: String)`: the line is each field's.
            picked = [r for r in around if r["structural_kind"] == "field"] if best["structural_kind"] == "field" else [best]
            for best in picked:
                if best["id"] not in found:
                    found[best["id"]] = {
                        "id": best["id"],
                        "name": best["name"],
                        "path": path,
                        "structuralKind": best["structural_kind"],
                        "startLine": best["start_line"],
                        "endLine": best["end_line"],
                    }
        return sorted(found.values(), key=lambda item: item["startLine"])

    def field_owners(self, ids: Iterable[int]) -> Dict[int, Dict]:
        """``{field id: the type it is a field of}`` (as :meth:`symbol_rows` gives it). A
        changed field is a changed type too: what makes one or names it is reached."""
        kinds = ",".join("?" * len(TYPE_KINDS))
        owners: Dict[int, int] = {}
        for field in dict.fromkeys(ids):
            row = self.conn.execute(
                f"SELECT t.id FROM symbols s JOIN symbols t ON t.name=s.scope AND t.structural_kind IN ({kinds}) "
                f"WHERE s.id=? AND s.structural_kind='field' ORDER BY t.file_id IS NOT s.file_id, "
                f"NOT (t.start_line<=s.start_line AND t.end_line>=s.end_line), t.end_line-t.start_line LIMIT 1",
                (*TYPE_KINDS, field),
            ).fetchone()
            if row is not None:
                owners[field] = row["id"]
        rows = self.symbol_rows(owners.values())
        return {field: rows[owner] for field, owner in owners.items() if owner in rows}

    def symbol_rows(self, ids: Iterable[int]) -> Dict[int, Dict]:
        """``{symbol id: name, path, kind, lines}``."""
        out: Dict[int, Dict] = {}
        for chunk in _chunks(list(dict.fromkeys(ids))):
            ph = ",".join("?" * len(chunk))
            for r in self.conn.execute(
                "SELECT s.id AS id, s.name AS name, s.structural_kind AS structural_kind, s.scope AS scope, s.start_line AS start_line, "
                f"s.end_line AS end_line, f.path AS path, f.is_test AS is_test FROM symbols s JOIN files f ON s.file_id=f.id "
                f"WHERE s.id IN ({ph})",
                chunk,
            ):
                out[r["id"]] = {
                    "id": r["id"],
                    "name": r["name"],
                    "path": r["path"],
                    "isTest": bool(r["is_test"]),
                    "structuralKind": r["structural_kind"],
                    "scope": r["scope"],
                    "startLine": r["start_line"],
                    "endLine": r["end_line"],
                }
        return out

    def callers_of_ids(self, ids: Iterable[int], dispatch: bool = True) -> List[Dict]:
        """Resolved call/reference edges into the symbols ``ids``.

        Unlike :meth:`callers_of`, which takes a name and so matches every
        ``handle_info`` in the repo, this follows the edges of these exact symbols.
        A call to a function of several clauses leads to each of them, and one that
        may be a member of several types its file names, to each of those. Other
        candidate (name-only) matches are left out. A call outside any symbol
        reports ``callerId`` None.

        The links a framework or a field makes count as calls (``kind`` "event",
        "message" or "reads"). With ``dispatch``, a call of a method that a target
        overrides or implements is a call of the target too, with ``via`` the
        method it named (see :meth:`dispatch_bases`): ``approximate`` unless the
        call is sure and the target is the one implementation it runs.
        """
        ids = list(dict.fromkeys(ids))
        out = self._direct_callers(ids)
        bases = self.dispatch_bases(ids) if dispatch else {}
        if bases:
            through: Dict[int, List[Tuple[int, bool]]] = {}
            for target, found in bases.items():
                for base, sure in found:
                    through.setdefault(base, []).append((target, sure))
            rows = self.symbol_rows(through)
            for edge in self._direct_callers(list(through)):
                if edge["qualifier"] == "super":
                    continue  # `super.save()` runs the base's own, whatever overrides it
                for target, sure in through[edge["target"]]:
                    if edge["callerId"] == target:
                        continue
                    base = rows.get(edge["target"], {})
                    out.append({**edge, "target": target, "via": edge["target"],
                                "viaName": f"{base['scope']}.{base['name']}" if base.get("scope") else base.get("name"),
                                "approximate": edge["approximate"] or not sure})
        return out

    def _direct_callers(self, ids: List[int]) -> List[Dict]:
        out: List[Dict] = []
        for chunk in _chunks(ids):
            ph = ",".join("?" * len(chunk))
            columns = (
                "c.src_symbol_id AS caller_id, s.name AS name, "
                "f.path AS path, f.is_test AS is_test, c.line AS line, c.resolution AS resolution, c.kind AS kind, "
                "c.callee_name AS callee, c.qualifier AS qualifier "
            )
            tables = "calls c JOIN files f ON c.src_file_id=f.id LEFT JOIN symbols s ON c.src_symbol_id=s.id "
            for r in self.conn.execute(
                f"SELECT c.resolved_symbol_id AS target, {columns} FROM {tables} WHERE c.resolved_symbol_id IN ({ph}) "
                f"UNION ALL SELECT k.symbol_id AS target, {columns} FROM {tables}JOIN call_candidates k ON k.call_id=c.id "
                f"WHERE k.symbol_id IN ({ph}) AND k.symbol_id IS NOT c.resolved_symbol_id AND (c.resolved_symbol_id IS NOT NULL OR k.rank={STAGES.index('named')}) "
                f"UNION ALL SELECT l.dst_symbol_id AS target, l.src_symbol_id AS caller_id, s.name AS name, f.path AS path, "
                f"f.is_test AS is_test, l.line AS line, l.resolution AS resolution, l.kind AS kind, t.name AS callee, NULL AS qualifier "
                f"FROM links l JOIN symbols s ON l.src_symbol_id=s.id JOIN files f ON s.file_id=f.id "
                f"JOIN symbols t ON l.dst_symbol_id=t.id WHERE l.dst_symbol_id IN ({ph}) "
                f"AND l.kind IN ({','.join('?' * len(CALLER_LINKS))})",
                [*chunk, *chunk, *chunk, *CALLER_LINKS],
            ):
                out.append(
                    {
                        "target": r["target"],
                        "callerId": r["caller_id"],
                        "name": r["name"],
                        "path": r["path"],
                        "isTest": bool(r["is_test"]),
                        "line": r["line"],
                        "resolution": r["resolution"],
                        "approximate": r["resolution"] not in PRECISE_STAGES,
                        "kind": r["kind"] or "call",
                        "callee": r["callee"],
                        "qualifier": r["qualifier"],
                    }
                )
        return out

    def dispatch_bases(self, ids: Iterable[int]) -> Dict[int, List[Tuple[int, bool]]]:
        """``{symbol: [(method it overrides or implements, sure)]}``, each base up the
        overrides links once. ``sure``: every link on the way is precise and the one
        implementation that a call of the base runs (``links.exclusive``)."""
        # (start, symbol on the way, sure so far), a level at a time for all of them
        found: Dict[int, Dict[int, bool]] = {}
        frontier = [(start, start, True) for start in dict.fromkeys(ids)]
        while frontier:
            by_symbol: Dict[int, List[Tuple[int, bool]]] = {}
            for start, symbol, sure in frontier:
                by_symbol.setdefault(symbol, []).append((start, sure))
            step = []
            for chunk in _chunks(list(by_symbol)):
                ph = ",".join("?" * len(chunk))
                for r in self.conn.execute(
                    f"SELECT src_symbol_id AS symbol, dst_symbol_id AS base, resolution, exclusive FROM links "
                    f"WHERE src_symbol_id IN ({ph}) AND kind='overrides'",
                    chunk,
                ):
                    for start, sure in by_symbol[r["symbol"]]:
                        now = sure and bool(r["exclusive"]) and r["resolution"] in PRECISE_STAGES
                        known = found.setdefault(start, {})
                        if r["base"] != start and (r["base"] not in known or (now and not known[r["base"]])):
                            known[r["base"]] = now
                            step.append((start, r["base"], now))
            frontier = step
        return {start: list(bases.items()) for start, bases in found.items() if bases}

    def implementations(self, name: str) -> List[Dict]:
        """The types that extend or implement the type ``name``, or the members that
        override or implement the method ``name`` (``Repository.save``), at any depth."""
        return self._linked(name, "dst_symbol_id", "src_symbol_id")

    def supertypes(self, name: str) -> List[Dict]:
        """The types that the type ``name`` extends or implements, or the methods that
        the member ``name`` overrides or implements, at any depth."""
        return self._linked(name, "src_symbol_id", "dst_symbol_id")

    def _linked(self, name: str, start: str, end: str) -> List[Dict]:
        seed = self._symbol_ids_named(name)
        found: Dict[int, Tuple[int, str]] = {}  # id -> (depth, the weakest link on the way to it)
        frontier = {id: "scip" for id in seed}
        depth = 0
        while frontier:
            depth += 1
            step: Dict[int, str] = {}
            for chunk in _chunks(list(frontier)):
                ph = ",".join("?" * len(chunk))
                for r in self.conn.execute(
                    f"SELECT {start} AS via, {end} AS id, resolution FROM links "
                    f"WHERE {start} IN ({ph}) AND kind IN ('inherits', 'overrides')",
                    chunk,
                ):
                    grade = weakest(frontier[r["via"]], r["resolution"])
                    if r["id"] in seed or (r["id"] in found and grade_rank(found[r["id"]][1]) <= grade_rank(grade)):
                        continue
                    if r["id"] not in found or found[r["id"]][0] == depth:
                        found[r["id"]] = (depth, grade)
                        step[r["id"]] = grade
            frontier = step
        rows = self.symbol_rows(found)
        out = [{"name": row["name"], "scope": row["scope"], "path": row["path"], "line": row["startLine"],
                "structuralKind": row["structuralKind"], "isTest": row["isTest"], "depth": found[id][0],
                "resolution": found[id][1], "approximate": found[id][1] not in PRECISE_STAGES}
               for id, row in rows.items()]
        return sorted(out, key=lambda r: (r["depth"], r["path"], r["line"] or 0))

    def endpoints(self, role: Optional[str] = None) -> List[Dict]:
        """The HTTP routes this repo serves and the paths it calls, and the topics
        it publishes and subscribes to (see skyhook.endpoints), with the symbol
        each sits in. Empty for a graph built before endpoints were extracted."""
        try:
            rows = self.conn.execute(
                "SELECT e.role AS role, e.method AS method, e.path AS path, e.line AS line, e.handler AS handler, "
                "e.types AS types, e.symbol_id AS symbol_id, s.name AS name, s.structural_kind AS structural_kind, "
                "f.path AS file, f.is_test AS is_test FROM endpoints e JOIN files f ON e.file_id=f.id "
                "LEFT JOIN symbols s ON e.symbol_id=s.id" + (" WHERE e.role=?" if role else "")
                + " ORDER BY f.path, e.line",
                (role,) if role else (),
            ).fetchall()
        except sqlite3.Error:
            return []
        return [
            {
                "role": r["role"], "method": r["method"], "path": r["path"], "line": r["line"],
                "handler": r["handler"], "types": [t for t in (r["types"] or "").split(",") if t],
                "symbolId": r["symbol_id"], "name": r["name"], "structuralKind": r["structural_kind"],
                "file": r["file"], "isTest": bool(r["is_test"]),
            }
            for r in rows
        ]

    def test_files(self) -> List[str]:
        return [r["path"] for r in self.conn.execute("SELECT path FROM files WHERE is_test=1 ORDER BY path")]

    @staticmethod
    def _symbol_row(row: sqlite3.Row) -> Dict:
        data = {
            "name": row["name"],
            "kind": row["kind"],
            "structuralKind": row["structural_kind"],
            "scope": row["scope"],
            "startLine": row["start_line"],
            "endLine": row["end_line"],
            "signature": row["signature"],
            "symbolUid": row["symbol_uid"],
        }
        if "path" in row.keys():
            data["path"] = row["path"]
        return data

    # ---------------------------------------------------------------- export

    def export_dict(self) -> Dict:
        """Deterministic, diffable snapshot (no timestamps) for committing."""
        files = self.conn.execute(
            "SELECT path, language, is_test FROM files ORDER BY path"
        ).fetchall()
        symbols = self.conn.execute(
            "SELECT s.symbol_uid, f.path AS path, s.name, s.kind, s.structural_kind, "
            "s.scope, s.start_line, s.end_line FROM symbols s JOIN files f ON s.file_id=f.id "
            "ORDER BY f.path, s.start_line, s.name"
        ).fetchall()
        imports = self.conn.execute(
            "SELECT f.path AS path, i.target, i.line FROM imports i JOIN files f ON i.file_id=f.id "
            "ORDER BY f.path, i.line, i.target"
        ).fetchall()
        calls = self.conn.execute(
            "SELECT f.path AS path, c.callee_name, c.qualifier, c.line, c.kind, c.role FROM calls c "
            "JOIN files f ON c.src_file_id=f.id ORDER BY f.path, c.line, c.callee_name, c.kind, c.role"
        ).fetchall()
        call_entries = []
        for r in calls:
            entry = {"path": r["path"], "callee_name": r["callee_name"], "line": r["line"]}
            if r["qualifier"]:
                entry["qualifier"] = r["qualifier"]
            if r["kind"] != "call":
                entry["kind"] = r["kind"]
            if r["role"]:
                entry["role"] = r["role"]
            call_entries.append(entry)
        links = [
            dict(r) for r in self.conn.execute(
                "SELECT l.kind, sf.path AS path, s.name, s.scope, tf.path AS target_path, t.name AS target, "
                "t.scope AS target_scope, l.line FROM links l JOIN symbols s ON l.src_symbol_id=s.id "
                "JOIN files sf ON s.file_id=sf.id JOIN symbols t ON l.dst_symbol_id=t.id JOIN files tf ON t.file_id=tf.id "
                "ORDER BY l.kind, sf.path, s.start_line, s.name, tf.path, t.start_line, t.name"
            )
        ]
        stats = self.stats()
        return {
            "schemaVersion": SCHEMA_VERSION,
            "scanDigest": self._meta_get("scanDigest") or "",
            # Informational only: popped by digest()/check so it never churns CI.
            "resolutionSummary": {
                "resolvedPct": stats["resolved_pct"],
                "precisePct": stats["precise_pct"],
                "byStage": stats["byResolution"],
            },
            "files": [dict(r) for r in files],
            "symbols": [dict(r) for r in symbols],
            "imports": [dict(r) for r in imports],
            "calls": call_entries,
            "links": links,
        }

    def export_json(self, path: Path) -> None:
        path.write_text(json.dumps(self.export_dict(), indent=2, sort_keys=False) + "\n")

    def digest(self) -> str:
        payload = self.export_dict()
        payload.pop("scanDigest", None)  # digest the structure, not the upstream digest
        payload.pop("resolutionSummary", None)  # informational; must not churn checks
        blob = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha1(blob).hexdigest()

    def close(self) -> None:
        self.conn.close()


def graph_db_version(db_path: Path) -> Optional[str]:
    """The ``schemaVersion`` recorded in an existing graph.db, or None."""
    return graph_db_meta(db_path, "schemaVersion")


def graph_db_meta(db_path: Path, key: str) -> Optional[str]:
    """A value recorded in an existing graph.db's ``meta``, or None."""
    try:
        conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    except sqlite3.OperationalError:
        return None
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()


def build_graph(
    scan, db_path: Path, full: bool = False, resolve: bool = True, export_json: bool = True,
    scip: Optional[Sequence[str]] = None,
) -> Dict[str, int]:
    """Convenience: open/build/(resolve)/export at ``db_path`` + sibling ``graph.json``.

    ``export_json=False`` skips the diffable JSON export — used by transient
    self-bootstrap builds (``skyhook mcp``/``graph query``) that only need the
    queryable db and must not drop a commit-artifact into an un-adopted tree.
    ``scip`` lists the SCIP indexes (``graph.scip``) whose references bind calls.
    """
    store = GraphStore(str(db_path))
    summary = store.build(scan, full=full)
    if resolve:
        try:
            from .resolve import resolve_calls  # Stage 3 (optional until present)

            resolve_calls(store, repo_root=scan.root, scip=scip)
        except Exception:
            pass
    if export_json:
        store.export_json(db_path.with_suffix(".json"))
    store.close()
    return summary


def _chunks(items: List, size: int = 500):
    """``items`` in slices small enough for SQLite's bound-parameter limit."""
    for start in range(0, len(items), size):
        yield items[start : start + size]
