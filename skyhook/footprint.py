"""The files a large change touches: ``skyhook route --wide`` and ``impact``'s alsoChange.

A route lists at most 20 files: where the task's words land. A refactor or a
plan member touches far more. On four MxT plan members that changed 25 to 81
existing files each, the 20-file route found 18% of them on average.

Two signals reach further. Files that changed together in past commits keep
changing together (a screen and its view model, a parser and its contract),
and files whose code calls into or imports the ones being changed often have
to follow. Ranked together with the task's words and no 20-file cap
(:func:`wide_files`), recall rose to 44% in 100 files, at 20% precision. Seeded
instead by files the agent has already changed (:func:`next_files`), five
changed files found 46% of the rest in 50, at 37% precision.
"""
from __future__ import annotations

import subprocess
from collections import Counter
from pathlib import Path
from typing import Any, List, Optional, Sequence, Set

#: Commits read back from the ref. Enough history to see a coupling repeat.
HISTORY_COMMITS = 1500
#: A commit touching more files than this is a sweep (a rename, a reformat,
#: a migration): everything in it changed together once, for one reason.
MAX_COMMIT_FILES = 40
#: Route files that seed the history and call-graph signals.
SEED_LIMIT = 20
WIDE_FILES = 100
NEXT_FILES = 50


def _graph_paths(store: Any) -> Set[str]:
    return {row[0] for row in store.conn.execute("SELECT path FROM files")}


def co_changed(store: Any, root: Optional[Path], seeds: Sequence[str], ref: str = "HEAD",
               history: int = HISTORY_COMMITS, max_commit_files: int = MAX_COMMIT_FILES) -> List[str]:
    """Files in the graph that past commits changed alongside ``seeds``, most
    often first. A commit counts once per seed it touched; sweeps are skipped."""
    seeds = list(dict.fromkeys(seeds))
    if root is None or not seeds:
        return []
    try:
        result = subprocess.run(
            ["git", "log", "--no-merges", "--relative", "--name-only", "--pretty=format:%x00", f"-n{history}", ref, "--"],
            cwd=str(root), text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
        )
    except OSError:
        return []
    if result.returncode != 0:
        return []
    known = _graph_paths(store)
    wanted = set(seeds)
    score: Counter = Counter()
    first_seen: dict = {}
    for chunk in result.stdout.split("\x00"):
        files = {line.strip() for line in chunk.splitlines() if line.strip()}
        if not files or len(files) > max_commit_files:
            continue
        hits = len(files & wanted)
        if not hits:
            continue
        for path in files - wanted:
            if path in known:
                score[path] += hits
                first_seen.setdefault(path, len(first_seen))
    # Ties go to the coupling seen most recently: git log reads newest first.
    return sorted(score, key=lambda path: (-score[path], first_seen[path]))


def reaching_files(store: Any, seeds: Sequence[str]) -> List[str]:
    """Files whose calls resolve into ``seeds``, or that import from a seed's
    module or package, most edges first."""
    seeds = list(dict.fromkeys(seeds))
    if not seeds:
        return []
    marks = ",".join("?" * len(seeds))
    score: Counter = Counter()
    for (path,) in store.conn.execute(
        f"SELECT sf.path FROM calls c JOIN symbols s ON s.id = c.resolved_symbol_id "
        f"JOIN files tf ON tf.id = s.file_id JOIN files sf ON sf.id = c.src_file_id "
        f"WHERE tf.path IN ({marks}) AND sf.path NOT IN ({marks})",
        seeds + seeds,
    ):
        score[path] += 1
    # An import of anything in a seed's package (a Python module, a Go or Kotlin
    # package): a Kotlin file imports the package's classes and top-level
    # functions by name, so matching the seed's own class name misses most of
    # them. On the MxT plan members, the package match lifted next_files' recall
    # from 36% to 46%.
    packages = {package for (package,) in store.conn.execute(
        f"SELECT DISTINCT package FROM files WHERE path IN ({marks})", seeds) if package}
    for package in packages:
        for (path,) in store.conn.execute(
            f"SELECT f.path FROM imports i JOIN files f ON f.id = i.file_id "
            f"WHERE (i.target = ? OR i.target LIKE ? ESCAPE '\\') AND f.path NOT IN ({marks})",
            [package, _like_prefix(package)] + seeds,
        ):
            score[path] += 1
    return sorted(score, key=lambda path: (-score[path], path))


def _like_prefix(package: str) -> str:
    """A LIKE pattern for ``package.<anything>``."""
    escaped = package.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + ".%"


def wide_files(store: Any, root: Optional[Path], task: str, start: Sequence[str], limit: int = WIDE_FILES) -> List[str]:
    """Up to ``limit`` files a large task is likely to change: the route's own
    files first, then the task's words over every file fused with the files
    that history changed alongside the route's."""
    from .route import _rrf, rank_files

    start = list(dict.fromkeys(start))
    ranked = _rrf(rank_files(store, task), co_changed(store, root, start[:SEED_LIMIT]))
    return list(dict.fromkeys(start + ranked))[:limit]


def next_files(store: Any, root: Optional[Path], changed: Sequence[str], limit: int = NEXT_FILES) -> List[str]:
    """Up to ``limit`` files likely to change next, given the files that already
    did: history's co-changes fused with the code that reaches them."""
    from .route import _rrf

    known = _graph_paths(store)
    changed = [path for path in dict.fromkeys(changed) if path in known]
    if not changed:
        return []
    done = set(changed)
    ranked = _rrf(co_changed(store, root, changed), reaching_files(store, changed))
    return [path for path in ranked if path not in done][:limit]
