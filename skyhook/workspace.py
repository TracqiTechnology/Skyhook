"""Open a repository for routing and graph queries.

Two things every consumer needs, and that used to depend on what happened to be on
disk:

* a **graph that follows the working tree**. ``graph.db`` is gitignored and built on
  first use; left alone it would describe the worktree as it was that day.
  :func:`ensure_graph` builds it when missing and otherwise re-parses only the files
  whose size or mtime changed.
* a **map that always exists**. A repo may keep ``map.json`` out of git (it is large
  and churns). The static map is generated when the graph is built and kept inside
  ``graph.db``, so ``route`` works without a committed map.

``skyhook route``, ``skyhook graph query``, ``skyhook mcp`` and tools built on Skyhook
all go through here: :func:`open_workspace` is the public entry point.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .artifacts import load_existing_map, output_dir as resolve_output_dir
from .config import SkyhookConfig, load_config
from .graphstore import (READS_FROM, SCHEMA_VERSION, GraphStore, build_graph, graph_db_meta, graph_db_version,
                         reads_schema)
from .resolve import resolve_calls
from .scanner import scan_file, scan_repo, source_file_stats, source_hash, topics_key
from .schema import validate_map


@dataclass
class Workspace:
    """A repository ready to route against. Close it when done."""

    repo_root: Path
    out_dir: Path
    map: Dict[str, Any]
    graph: GraphStore
    #: ``"committed"`` (``.skyhook/map.json``) or ``"generated"`` (built with the graph).
    map_source: str

    def close(self) -> None:
        self.graph.close()


def open_workspace(
    repo_root: Path, cfg: Optional[SkyhookConfig] = None, out_dir: Optional[Path] = None
) -> Workspace:
    """Return the map and an up-to-date, read-only graph for ``repo_root``.

    Builds ``graph.db`` if it is missing and refreshes it if files changed. Uses the
    committed ``map.json`` when there is a valid one, else the map generated with the
    graph. Writes only gitignored files under the output directory.
    """
    root = Path(repo_root).resolve()
    cfg = cfg or load_config(root, None)
    out = Path(out_dir) if out_dir is not None else resolve_output_dir(root, cfg.output_dir, None)
    exclude_output_dir(root, cfg, out)
    db_path, _changed = ensure_graph(root, cfg, out)
    committed = load_map(root, out)
    if committed is not None and not validate_map(committed):
        data, source = committed, "committed"
    else:
        data, source = generated_map(root, cfg, db_path), "generated"
    return Workspace(root, out, data, GraphStore(str(db_path), read_only=True), source)


def load_map(repo_root: Path, out_dir: Path) -> Optional[Dict[str, Any]]:
    """The committed ``map.json`` without the paths that no longer exist, or None.

    The committed map is as old as its last commit. Its
    summaries age gracefully; a path to a file since deleted or moved does not.
    """
    data = load_existing_map(out_dir)
    if data is None:
        return None
    root = str(repo_root)
    known: Dict[str, bool] = {}

    def exists(path: Any) -> bool:
        key = str(path).strip("/")
        if key not in known:
            known[key] = bool(key) and os.path.exists(os.path.join(root, key))
        return known[key]

    def kept(paths: Any) -> list:
        return [path for path in paths or [] if exists(path)]

    out = dict(data)
    for key in ("docs", "tests", "symbols"):
        out[key] = [item for item in data.get(key) or [] if exists(item.get("path", ""))]
    out["architecture"] = [
        {**item, "paths": kept(item.get("paths"))} for item in data.get("architecture") or [] if kept(item.get("paths"))
    ]
    areas = []
    for area in data.get("codeAreas") or []:
        area = dict(area)
        for key in ("entrypoints", "relatedDocs", "relevantTests", "publicContracts", "dangerZones"):
            if key in area:
                area[key] = kept(area[key])
        if "evidence" in area:
            area["evidence"] = [item for item in area["evidence"] or [] if exists(item.get("path", ""))]
        areas.append(area)
    out["codeAreas"] = areas
    orientation = dict(data.get("orientation") or {})
    if "agentStartHere" in orientation:
        orientation["agentStartHere"] = kept(orientation["agentStartHere"])
    out["orientation"] = orientation
    return out


def exclude_output_dir(repo_root: Path, cfg: SkyhookConfig, out_dir: Path) -> None:
    """Keep Skyhook's own output directory out of the scan."""
    try:
        rel = out_dir.relative_to(repo_root).as_posix()
    except ValueError:
        return
    if rel and rel not in cfg.scan.exclude:
        cfg.scan.exclude.append(rel)


def graph_is_current(db_path: Path, cfg: SkyhookConfig, older: bool = False) -> bool:
    """Whether ``db_path`` holds a graph this Skyhook reads, built under ``cfg``'s
    ``wire.topics`` and ``graph.fields``: one a refresh can keep up to date.
    ``older`` counts one of an older schema it reads as it is."""
    if not db_path.exists():
        return False
    version = graph_db_version(db_path)
    return ((version == str(SCHEMA_VERSION) or (older and reads_schema(version)))
            and graph_db_meta(db_path, "topicsConfig") in (None, topics_key(cfg)))


def ensure_graph(repo_root: Path, cfg: SkyhookConfig, out_dir: Path, no_rebuild: bool = False,
                 no_refresh: bool = False) -> Tuple[Path, bool]:
    """Return ``(graph.db path, whether its content changed)``.

    ``no_rebuild`` (``--no-rebuild``) never builds one: a graph of an older schema this
    Skyhook reads is refreshed as it is, and anything else raises ``ValueError``.
    ``no_refresh`` (``--no-refresh``) uses a current graph as it stands, without looking at
    the files: for a checkout nothing edits. Listing the files is most of a query's time.

    A missing or outdated-schema database, or one built under another
    ``wire.topics`` or ``graph.fields``, is built from a full scan. This is
    transient: db only (no graph.json commit-artifact), and if we create the output
    directory ourselves we gitignore the whole thing so the tree stays clean. An
    existing database is brought up to date with :func:`refresh_graph`.
    """
    db_path = out_dir / "graph.db"
    if graph_is_current(db_path, cfg, older=no_rebuild):
        if no_refresh:
            return db_path, False
        return db_path, refresh_graph(repo_root, cfg, db_path, older=no_rebuild)
    if no_rebuild:
        version = graph_db_version(db_path) if db_path.exists() else None
        found = ("there is none" if not db_path.exists() else f"it is in graph schema {version}"
                 if not reads_schema(version) else "it was built under another wire.topics or graph.fields")
        raise ValueError(f"--no-rebuild: {db_path} holds no graph this Skyhook reads as it is ({found}; "
                         f"it reads graph schema {READS_FROM} to {SCHEMA_VERSION})")
    fresh = not out_dir.exists()
    out_dir.mkdir(parents=True, exist_ok=True)
    ensure_graph_gitignore(out_dir, ignore_all=fresh)
    _exclude_side_files(repo_root, out_dir)
    stats = source_file_stats(repo_root, cfg)  # before the scan: a later edit re-checks
    scan = scan_repo(repo_root, cfg)
    build_graph(scan, db_path, full=True, export_json=False, scip=cfg.graph.scip)
    store = GraphStore(str(db_path))
    try:
        store.set_file_stats(stats)
        store.set_static_map(_static_map(scan))  # commits
    finally:
        store.close()
    return db_path, True


def seed_graph(repo_root: Path, out_dir: Path) -> bool:
    """Start a worktree that has no graph from another worktree's. True if one was copied.

    :func:`ensure_graph` then parses only the files that differ, not the repository."""
    target = out_dir / "graph.db"
    try:
        inside = out_dir.resolve().relative_to(Path(repo_root).resolve())
    except ValueError:
        return False
    if target.exists():
        return False
    listed = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=str(repo_root), text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False).stdout
    found = [Path(line[9:]) / inside / "graph.db" for line in listed.splitlines() if line.startswith("worktree ")]
    usable = [db for db in found if db.exists() and graph_db_version(db) == str(SCHEMA_VERSION)]
    if not usable:
        return False
    fresh = not out_dir.exists()
    out_dir.mkdir(parents=True, exist_ok=True)
    ensure_graph_gitignore(out_dir, ignore_all=fresh)
    _exclude_side_files(repo_root, out_dir)
    # Copied under another name first, so an interrupted copy is never taken for a graph.
    partial = out_dir / f"graph.db-seed-{os.getpid()}"
    source = sqlite3.connect(f"file:{max(usable, key=lambda db: db.stat().st_mtime)}?mode=ro", uri=True)
    try:
        copy = sqlite3.connect(str(partial))
        try:
            source.backup(copy)
        finally:
            copy.close()
        os.replace(partial, target)
    finally:
        source.close()
        partial.unlink(missing_ok=True)
    return True


def refresh_graph(repo_root: Path, cfg: SkyhookConfig, db_path: Path, older: bool = False) -> bool:
    """Bring an existing graph up to date with the files on disk. True if it changed.
    ``older``: one of an older schema it reads keeps the rest of its rows and that schema.

    Files are compared by size and mtime, which parses nothing. A file that differs
    is hashed, and re-parsed only if its content changed; files that are gone are
    dropped. Calls are then re-resolved across the graph and committed with the
    file changes, so a reader never sees one without the other.
    """
    root = Path(repo_root).resolve()
    current = source_file_stats(root, cfg)
    reader = GraphStore(str(db_path), read_only=True)
    try:
        hashes = reader.content_hashes()
        recorded = reader.file_stats()
    finally:
        reader.close()

    from . import scip

    reader = GraphStore(str(db_path), read_only=True)
    try:
        index_changed = scip.changed(reader, root, cfg.graph.scip)
    finally:
        reader.close()

    removed = [path for path in hashes if path not in current]
    seen: Dict[str, Tuple[int, int]] = {}  # stats to record: changed files and ones only touched
    changed = []
    for path, stat in current.items():
        if path in hashes and recorded.get(path) == stat:
            continue
        seen[path] = stat
        if hashes.get(path) != source_hash(root / path, cfg.scan.max_file_bytes):
            record = scan_file(root, path, cfg)
            if record is not None and record.file_ast is not None:
                changed.append(record)
    if not (changed or removed or seen or index_changed):
        return False

    _exclude_side_files(root, db_path.parent)
    store = GraphStore(str(db_path), older=older)
    try:
        store.set_file_stats(seen, removed_paths=removed)
        if changed or removed or index_changed:
            store.apply_changes(changed, removed)
            resolve_calls(store, repo_root=root, scip=cfg.graph.scip)  # commits the file changes with their resolution
        else:
            store.conn.commit()
    finally:
        store.close()
    return bool(changed or removed or index_changed)


def generated_map(repo_root: Path, cfg: SkyhookConfig, db_path: Path, older: bool = False) -> Dict[str, Any]:
    """The static map kept in ``graph.db``, generating it once if the database
    predates it (built by ``skyhook graph build`` or an older Skyhook)."""
    reader = GraphStore(str(db_path), read_only=True)
    try:
        cached = reader.static_map()
    finally:
        reader.close()
    if cached is not None:
        return cached
    data = _static_map(scan_repo(Path(repo_root).resolve(), cfg))
    store = GraphStore(str(db_path), older=older)
    try:
        store.set_static_map(data)
    finally:
        store.close()
    return data


def _static_map(scan) -> Dict[str, Any]:
    from .analysis import enrich_map
    from .model import orientation_map

    return enrich_map(orientation_map(scan), scan)


def ensure_graph_gitignore(out_dir: Path, ignore_all: bool = False) -> None:
    """Gitignore the regenerable binary db.

    ``ignore_all=True`` is for a transiently-created output directory in a repo that
    has not adopted Skyhook: ignore the entire directory (including this
    ``.gitignore``) so the on-demand graph never shows up in the agent's git tree.
    Only written when no ``.gitignore`` already exists (an adopted repo keeps its
    committed one, which ignores just ``graph.db``).
    """
    gitignore = out_dir / ".gitignore"
    if ignore_all:
        if not gitignore.exists():
            gitignore.write_text("*\n")
        return
    lines = []
    if gitignore.exists():
        lines = gitignore.read_text().splitlines()
    if "graph.db" not in lines:
        lines.append("graph.db")
        gitignore.write_text("\n".join(lines) + "\n")


def _exclude_side_files(repo_root: Path, out_dir: Path) -> None:
    """Hide sqlite's side files (``graph.db-journal`` while it writes) from ``git status``.

    An adopted repo's committed ``.gitignore`` lists only ``graph.db``, and editing a
    tracked file would dirty the tree. ``$GIT_DIR/info/exclude`` is local to the
    clone, shared by its worktrees and never committed. Best-effort: outside git, or
    where ``.git`` is read-only, there is nothing to do.
    """
    try:
        rel = out_dir.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return
    pattern = f"/{rel}/graph.db*"
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-path", "info/exclude"],
            cwd=str(repo_root),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        located = result.stdout.strip()
        if result.returncode != 0 or not located:
            return
        exclude = Path(located)
        if not exclude.is_absolute():
            exclude = repo_root / exclude
        existing = exclude.read_text() if exclude.exists() else ""
        if pattern in existing.splitlines():
            return
        exclude.parent.mkdir(parents=True, exist_ok=True)
        prefix = existing if not existing or existing.endswith("\n") else existing + "\n"
        exclude.write_text(prefix + pattern + "\n")
    except OSError:
        return


def live_graph(
    repo_root: Path,
    cfg: Optional[SkyhookConfig] = None,
    out_dir: Optional[Path] = None,
    refresh_interval: Optional[float] = 10.0,
):
    """A graph for a long-lived process: builds in the background on first use and
    re-checks the working tree at most every ``refresh_interval`` seconds."""
    from .mcp_server import LazyGraphStore

    root = Path(repo_root).resolve()
    cfg = cfg or load_config(root, None)
    out = Path(out_dir) if out_dir is not None else resolve_output_dir(root, cfg.output_dir, None)
    exclude_output_dir(root, cfg, out)
    return LazyGraphStore(lambda: ensure_served_graph(root, cfg, out), refresh_interval=refresh_interval)


def ensure_served_graph(repo_root: Path, cfg: SkyhookConfig, out_dir: Path) -> Path:
    """:func:`ensure_graph`, plus the generated map when the repo commits none."""
    db_path, _changed = ensure_graph(repo_root, cfg, out_dir)
    if load_existing_map(out_dir) is None:
        generated_map(repo_root, cfg, db_path)
    return db_path
