from __future__ import annotations

import hashlib
import json
import os
import pickle
import re
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .config import DEFAULT_MAX_FILE_BYTES, SkyhookConfig
from .schema import digest_records


SOURCE_EXTENSIONS = {
    ".c": "C",
    ".cc": "C++",
    ".cpp": "C++",
    ".cs": "C#",
    ".css": "CSS",
    ".dart": "Dart",
    ".ex": "Elixir",
    ".exs": "Elixir",
    ".go": "Go",
    ".groovy": "Groovy",
    ".h": "C/C++",
    ".hpp": "C++",
    ".html": "HTML",
    ".java": "Java",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".kt": "Kotlin",
    ".kts": "Kotlin",
    ".m": "Objective-C",
    ".mm": "Objective-C++",
    ".php": "PHP",
    ".py": "Python",
    ".rb": "Ruby",
    ".rs": "Rust",
    ".scala": "Scala",
    ".sh": "Shell",
    ".sql": "SQL",
    ".swift": "Swift",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
}

# Generated one-line bundles: over this size with lines this long on average.
_MINIFIED_MIN_BYTES = 100_000
_MINIFIED_AVG_LINE = 1000

DOC_EXTENSIONS = {".md", ".mdx", ".rst", ".adoc", ".txt"}
MANIFEST_NAMES = {
    "AGENTS.md",
    "CLAUDE.md",
    "CODEOWNERS",
    "Dockerfile",
    "Gemfile",
    "Makefile",
    "Package.swift",
    "README.md",
    "build.gradle",
    "build.gradle.kts",
    "composer.json",
    "go.mod",
    "mix.exs",
    "package.json",
    "pom.xml",
    "pyproject.toml",
    "requirements.txt",
    "settings.gradle",
    "settings.gradle.kts",
}


@dataclass
class FileRecord:
    path: str
    kind: str
    language: str = ""
    size: int = 0
    title: str = ""
    doc_kind: str = ""
    snippet: str = ""
    symbols: List[Dict[str, str]] = field(default_factory=list)
    imports: List[str] = field(default_factory=list)
    is_test: bool = False
    file_ast: Optional[object] = None  # astextract.FileAST (runtime only; not in digest)
    content_hash: str = ""  # sha1 of source bytes; for incremental graph rebuilds

    def digest_view(self) -> Dict[str, object]:
        return {
            "path": self.path,
            "kind": self.kind,
            "language": self.language,
            "size": self.size,
            "title": self.title,
            "docKind": self.doc_kind,
            "symbols": self.symbols,
            "imports": self.imports,
            "isTest": self.is_test,
        }


@dataclass
class RepoScan:
    root: Path
    repo_name: str
    files: List[FileRecord] = field(default_factory=list)
    language_counts: Dict[str, int] = field(default_factory=dict)
    frameworks: List[str] = field(default_factory=list)
    top_dirs: Dict[str, int] = field(default_factory=dict)
    digest: str = ""
    dropped: int = 0  # files left out because the repo exceeds scan.maxFiles
    #: ``{directory: source files}`` an exclude entry hid, most first. A name like
    #: ``build`` or ``coverage`` can be a module; ``scan.keep`` scans one.
    excluded_source: Dict[str, int] = field(default_factory=dict)
    #: The ``wire.topics`` and ``graph.fields`` the files were extracted under (:func:`topics_key`).
    topics_key: str = ""

    @property
    def docs(self) -> List[FileRecord]:
        return [f for f in self.files if f.kind == "doc"]

    @property
    def sources(self) -> List[FileRecord]:
        return [f for f in self.files if f.kind == "source"]

    @property
    def manifests(self) -> List[FileRecord]:
        return [f for f in self.files if f.kind == "manifest"]


def scan_repo(repo_root: Path, config: SkyhookConfig) -> RepoScan:
    root = repo_root.resolve()
    paths, dropped, excluded_source = _scan_paths(root, config)
    if dropped:
        _report_dropped(root, config, dropped)
    records: List[FileRecord] = []
    language_counts: Dict[str, int] = {}
    top_dirs: Dict[str, int] = {}

    for rel, record in zip(paths, _scan_files(root, paths, config)):
        if record is None:
            continue
        if record.kind == "source" and record.language:
            language_counts[record.language] = language_counts.get(record.language, 0) + 1
        if "/" in rel:
            top = rel.split("/", 1)[0]
        else:
            top = "."
        top_dirs[top] = top_dirs.get(top, 0) + 1
        records.append(record)

    frameworks = detect_frameworks({r.path for r in records})
    scan = RepoScan(
        root=root,
        repo_name=root.name,
        files=records,
        language_counts=dict(sorted(language_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        frameworks=frameworks,
        top_dirs=dict(sorted(top_dirs.items(), key=lambda kv: (-kv[1], kv[0]))),
        dropped=dropped,
        excluded_source=excluded_source,
    )
    scan.digest = digest_records(r.digest_view() for r in records)
    scan.topics_key = topics_key(config)
    return scan


#: Files each worker must have before a scan shares them out: starting a worker (a new
#: interpreter that loads the grammars) costs about what parsing this many files does.
_FILES_PER_WORKER = 150


def scan_workers(config: SkyhookConfig) -> int:
    """How many processes a full scan may parse files in: ``SKYHOOK_SCAN_WORKERS`` when it
    is a positive count, else ``scan.workers``, and never more than the machine's CPUs."""
    wanted = config.scan.workers
    given = os.environ.get("SKYHOOK_SCAN_WORKERS", "").strip()
    if given.isdigit() and int(given) > 0:
        wanted = int(given)
    return max(1, min(wanted, os.cpu_count() or 1))


def _scan_files(root: Path, paths: List[str], config: SkyhookConfig) -> List[Optional[FileRecord]]:
    """:func:`scan_file` for each path, in order. A source file whose record the parse cache
    holds (:mod:`skyhook.parsecache`) is not parsed again."""
    from . import parsecache

    cache = parsecache.open_cache(config)
    if cache is None:
        return _parse_files(root, paths, config)
    try:
        keys = _cache_keys(root, paths, config)
        try:
            held = cache.get(key for key, _hash in keys.values())
        except parsecache.CacheUnusable as error:
            parsecache.report(error, "parsing every file")
            held = {}
        found = {key: record for key, record in held.items() if isinstance(record, FileRecord)}
        todo = [i for i in range(len(paths)) if i not in keys or keys[i][0] not in found]
        records: List[Optional[FileRecord]] = [None] * len(paths)
        for i, (key, _hash) in keys.items():
            records[i] = found.get(key)
        fresh: Dict[str, FileRecord] = {}
        for i, record in zip(todo, _parse_files(root, [paths[i] for i in todo], config)):
            records[i] = record
            # Kept only as the bytes its key hashed: not a file that changed while it was parsed.
            if i in keys and record is not None and record.content_hash == keys[i][1]:
                fresh[keys[i][0]] = record
        if fresh:
            try:
                cache.put(fresh)
            except parsecache.CacheUnusable as error:
                parsecache.report(error, "this scan's records are not kept")
        return records
    finally:
        cache.close()


def _cache_keys(root: Path, paths: List[str], config: SkyhookConfig) -> Dict[int, Tuple[str, str]]:
    """``{index: (key, content hash)}`` of each of ``paths`` that :func:`scan_file` parses: its
    parse cache key, from what the record depends on, and the hash of the bytes it reads."""
    from .parsecache import record_key

    settings = f"{topics_key(config)}\0{config.scan.max_file_bytes}"
    top = str(root)
    keys: Dict[int, Tuple[str, str]] = {}
    for i, rel in enumerate(paths):
        if classify_path(rel) != "source":
            continue
        ext = Path(rel).suffix.lower()
        language = SOURCE_EXTENSIONS.get(ext, "")
        if not language:
            continue
        full = os.path.join(top, rel)
        try:
            info = os.stat(full)
            if not stat.S_ISREG(info.st_mode):
                continue  # scan_file says what it makes of it
            with open(full, "rb") as handle:
                raw = handle.read(config.scan.max_file_bytes)
        except OSError:
            continue
        size = info.st_size
        content_hash = hashlib.sha1(raw).hexdigest()
        keys[i] = (record_key(rel, size, content_hash, language, ext, settings), content_hash)
    return keys


def _parse_files(root: Path, paths: List[str], config: SkyhookConfig) -> List[Optional[FileRecord]]:
    """:func:`scan_file` for each path, in order. Parsed in worker processes when there are
    enough files; where they cannot start, here."""
    workers = min(scan_workers(config), len(paths) // _FILES_PER_WORKER)
    if workers >= 2 and sys.executable:
        # Each worker takes every n-th path, so the big files and the small spread evenly.
        shares = [paths[i::workers] for i in range(workers)]
        _load_grammars(paths)
        parsed = _parse_in_workers(root, shares, config)
        if parsed is not None:
            records: List[Optional[FileRecord]] = [None] * len(paths)
            for i, share in enumerate(parsed):
                records[i::workers] = share
            return records
    return [scan_file(root, rel, config) for rel in paths]


#: A worker: a fresh interpreter that takes this one's import path (first, so that it imports
#: this Skyhook), then parses its share of the files and writes back their records. Not
#: multiprocessing, which imports the caller's main module again in each worker: a script
#: that scans without a ``__main__`` guard would run again.
_WORKER_MAIN = (
    "import pickle, sys; sys.path[:] = pickle.load(sys.stdin.buffer); "
    "from skyhook.scanner import _work; _work(pickle.load(sys.stdin.buffer))"
)


def _start_worker() -> "subprocess.Popen[bytes]":
    return subprocess.Popen([sys.executable, "-I", "-c", _WORKER_MAIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE)


def _parse_in_workers(root: Path, shares: List[List[str]], config: SkyhookConfig) -> Optional[List[List[Optional[FileRecord]]]]:
    """Each share's records, parsed in a worker of its own; None when the workers cannot start.
    A share whose worker fails is parsed here."""
    from . import grammars

    procs: List["subprocess.Popen[bytes]"] = []
    try:
        try:
            for _share in shares:
                procs.append(_start_worker())
        except OSError:
            return None
        for proc, share in zip(procs, shares):
            job = {"root": str(root), "config": config, "paths": share, "warned": sorted(grammars._WARNED)}
            if proc.stdin is not None:
                try:
                    pickle.dump(list(sys.path), proc.stdin, protocol=pickle.HIGHEST_PROTOCOL)
                    pickle.dump(job, proc.stdin, protocol=pickle.HIGHEST_PROTOCOL)
                except OSError:  # it has already exited: its share is parsed below
                    pass
                _close_pipe(proc.stdin)
        parsed: List[List[Optional[FileRecord]]] = []
        for proc, share in zip(procs, shares):
            data = proc.stdout.read() if proc.stdout is not None else b""
            records: Optional[List[Optional[FileRecord]]] = None
            code = proc.wait()
            if code == 0:
                try:
                    records = pickle.loads(data)
                except Exception:
                    records = None
            if not isinstance(records, list) or len(records) != len(share):
                print(f"skyhook: a scan worker failed (exit {code}); parsing its {len(share)} files here",
                      file=sys.stderr)
                records = [scan_file(root, rel, config) for rel in share]
            parsed.append(records)
        return parsed
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    _close_pipe(stream)


def _end_with_parent() -> None:
    """End this worker when the process that started it is gone, killed by a timeout, say:
    nothing else would tell it, as it has read its whole job. (Where a process left by its
    parent keeps the parent's id, as on Windows, it parses its share and ends.)"""
    import threading
    import time

    parent = os.getppid()

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(0.25)
        os._exit(1)

    threading.Thread(target=watch, name="skyhook-parent-watch", daemon=True).start()


def _close_pipe(stream: Any) -> None:
    """Close a pipe to or from a worker. One to a worker that has exited holds bytes it can no
    longer take, and flushing them fails: that worker's share is parsed here, and said so."""
    try:
        stream.close()
    except OSError:
        pass


def _load_grammars(paths: Sequence[str]) -> None:
    """Load the grammars ``paths`` need here, so that a missing one is reported once, by this
    process, and not by every worker (each is told what this process has reported)."""
    from . import grammars

    wanted = set()
    for rel in paths:
        ext = Path(rel).suffix.lower()
        if ext in SOURCE_EXTENSIONS and classify_path(rel) == "source":
            wanted.add((SOURCE_EXTENSIONS[ext], ext))
    for language, ext in sorted(wanted):
        grammars.get_language(language, ext)


def _work(job: Dict[str, Any]) -> None:
    """A worker's part: parse ``job["paths"]`` and write their records to standard output, which
    nothing else in this process may write to (whatever prints goes to standard error)."""
    from . import grammars

    _end_with_parent()
    grammars._WARNED.update(job["warned"])  # reported by the process that started this one
    results = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    root, config = Path(job["root"]), job["config"]
    records = [scan_file(root, rel, config) for rel in job["paths"]]
    with results:
        pickle.dump(records, results, protocol=pickle.HIGHEST_PROTOCOL)


def scan_file(root: Path, rel: str, config: SkyhookConfig) -> Optional[FileRecord]:
    """Scan one repo-relative path the way :func:`scan_repo` does, or None if it is
    not a readable file. Lets a graph refresh re-parse only the files that changed."""
    abs_path = root / rel
    if not abs_path.is_file():
        return None
    try:
        size = abs_path.stat().st_size
    except OSError:
        return None
    kind = classify_path(rel)
    language = SOURCE_EXTENSIONS.get(Path(rel).suffix.lower(), "")
    record = FileRecord(path=rel, kind=kind, language=language, size=size)
    record.is_test = is_test_path(rel)
    if kind == "source" and language:
        _enrich_source(abs_path, record, config.scan.max_file_bytes, topic_names(config), config.graph.fields)
    if kind == "doc":
        _enrich_doc(abs_path, record, config.scan.max_doc_bytes)
    return record


def source_file_stats(root: Path, config: SkyhookConfig) -> Dict[str, Tuple[int, int]]:
    """``{path: (size, mtime_ns)}`` for every source file a scan would index.

    A change detector that parses nothing: on a 5,000-file repo it costs a
    fraction of a second, against several seconds for a scan.
    """
    stats: Dict[str, Tuple[int, int]] = {}
    top = str(root)
    for rel in _scan_paths(root, config)[0]:
        if classify_path(rel) != "source":
            continue
        try:
            info = os.stat(os.path.join(top, rel))
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            stats[rel] = (info.st_size, info.st_mtime_ns)
    return stats


def source_hash(abs_path: Path, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> str:
    """The content hash a scan records for a source file (over the bytes it reads)."""
    try:
        raw = abs_path.read_bytes()[:max_bytes]
    except OSError:
        raw = b""
    return hashlib.sha1(raw).hexdigest()


def classify_path(path: str) -> str:
    # The name and suffix as pathlib reads them, without making a path: a freshness check
    # classifies every file in the repository.
    name = path.rstrip("/").rpartition("/")[2]
    dot = name.rfind(".")
    ext = name[dot:].lower() if 0 < dot < len(name) - 1 else ""
    if ext in DOC_EXTENSIONS:
        return "doc"
    if name in MANIFEST_NAMES or path.endswith(".xcodeproj/project.pbxproj"):
        return "manifest"
    if ext in SOURCE_EXTENSIONS:
        return "source"
    if ext in {".json", ".yaml", ".yml", ".toml", ".xml"}:
        return "config"
    return "other"


def classify_doc(path: str, text: str) -> str:
    lowered = path.lower()
    body = text[:2000].lower()
    if Path(path).name.lower() == "code_map.md":
        return "architecture"
    if Path(path).name.lower().startswith("readme"):
        return "readme"
    if Path(path).name.lower() in {"claude.md", "agents.md"}:
        return "readme"
    if "adr" in lowered or "architecture decision" in body:
        return "adr"
    if "c4" in lowered or "context diagram" in body or "container diagram" in body:
        return "c4"
    if "architecture" in lowered or "architecture" in body:
        return "architecture"
    if "design" in lowered or "design" in body:
        return "design"
    if (
        "runbook" in lowered
        or "setup" in lowered
        or "pre_submit" in lowered
        or "pre-submit" in lowered
        or "checklist" in lowered
        or "operational" in body
        or "build commands" in body
    ):
        return "runbook"
    if "api" in lowered:
        return "api"
    if "test" in lowered or "testing" in body:
        return "test"
    return "unknown"


def is_test_path(path: str) -> bool:
    lowered = path.lower()
    name = Path(lowered).name
    test_parts = {
        "__tests__",
        "androidtest",
        "commontest",
        "integrationtest",
        "ios_test",
        "iostest",
        "jvmtest",
        "spec",
        "test",
        "tests",
    }
    if any(part in test_parts for part in lowered.replace("-", "_").split("/")):
        return True
    return (
        name.startswith("test_")
        or name.endswith("_test.go")
        or name.endswith("_test.py")
        or name.endswith(".spec.js")
        or name.endswith(".spec.jsx")
        or name.endswith(".spec.ts")
        or name.endswith(".spec.tsx")
        or name.endswith(".test.js")
        or name.endswith(".test.jsx")
        or name.endswith(".test.ts")
        or name.endswith(".test.tsx")
        or name.endswith("test.kt")
        or name.endswith("tests.kt")
        or name.endswith("test.java")
        or name.endswith("tests.java")
        or name.endswith("test.swift")
        or name.endswith("tests.swift")
    )


def detect_frameworks(paths: Iterable[str]) -> List[str]:
    path_set = set(paths)
    frameworks: List[str] = []
    if "package.json" in path_set:
        frameworks.append("Node.js")
    if any(p.startswith("src/app/") for p in path_set) or any("next.config" in p for p in path_set):
        frameworks.append("Next.js")
    if "pyproject.toml" in path_set or "requirements.txt" in path_set:
        frameworks.append("Python")
    if "go.mod" in path_set:
        frameworks.append("Go")
    if "mix.exs" in path_set:
        frameworks.append("Elixir")
    if "Package.swift" in path_set or any(p.endswith(".xcodeproj/project.pbxproj") for p in path_set):
        frameworks.append("Swift/Xcode")
    if "build.gradle" in path_set or "build.gradle.kts" in path_set or "settings.gradle" in path_set:
        frameworks.append("Gradle")
    if any(p.endswith(".kt") for p in path_set):
        frameworks.append("Kotlin")
    if any(p.endswith(".swift") for p in path_set):
        frameworks.append("Swift")
    if "pom.xml" in path_set:
        frameworks.append("Maven")
    if any("spring" in p.lower() for p in path_set) or any(p.endswith("Application.kt") for p in path_set):
        frameworks.append("Spring")
    return sorted(set(frameworks))


def _scan_paths(root: Path, config: SkyhookConfig) -> Tuple[List[str], int, Dict[str, int]]:
    """The paths a scan covers, in path order; how many the file cap dropped; and
    the source files each excluded directory hid.

    Over the cap, source, docs and manifests are kept ahead of everything else:
    cutting in path order drops whichever directories sort last, code included.
    """
    paths, excluded_source = _discover_paths(root, config)
    cap = config.scan.max_files
    if len(paths) <= cap:
        return paths, 0, excluded_source
    wanted = [p for p in paths if classify_path(p) in ("source", "doc", "manifest")]
    if len(wanted) < cap:
        chosen = set(wanted)
        for path in paths:
            if len(chosen) >= cap:
                break
            chosen.add(path)
    else:
        chosen = set(wanted[:cap])
    return [p for p in paths if p in chosen], len(paths) - len(chosen), excluded_source


_REPORTED_DROPS: set = set()


def _report_dropped(root: Path, config: SkyhookConfig, dropped: int) -> None:
    key = (str(root), config.scan.max_files, dropped)
    if key in _REPORTED_DROPS:
        return
    _REPORTED_DROPS.add(key)
    print(
        f"skyhook: {root.name} has more files than scan.maxFiles ({config.scan.max_files}); "
        f"{dropped} were left out of the map and graph. Raise maxFiles or add excludes in "
        ".skyhook/config.yaml.",
        file=sys.stderr,
    )


def _discover_paths(root: Path, config: SkyhookConfig) -> Tuple[List[str], Dict[str, int]]:
    """The included, non-excluded paths, and ``{excluded directory: source files}``.

    The count comes from the paths that were listed. Git lists every file; a
    walk prunes excluded directories, so outside git it counts nothing in them.
    """
    rules = _Excludes(config.scan.exclude, config.scan.keep)
    git_paths = _git_paths(root)
    paths = git_paths if git_paths is not None else _walk_paths(root, rules)
    kept: set = set()
    hidden: Dict[str, int] = {}
    for path in set(paths):
        if not _is_included(path, config.scan.include):
            continue
        at = rules.excluded_at(path)
        if at is None:
            kept.add(path)
        elif classify_path(path) == "source":
            hidden[at] = hidden.get(at, 0) + 1
    return sorted(kept), dict(sorted(hidden.items(), key=lambda kv: (-kv[1], kv[0])))


def _git_paths(root: Path) -> Optional[List[str]]:
    try:
        result = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=str(root),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _walk_paths(root: Path, rules: "_Excludes") -> List[str]:
    paths: List[str] = []
    for current, dirs, files in os.walk(root):
        rel_dir = Path(current).relative_to(root).as_posix()
        dirs[:] = [d for d in dirs if not rules.prunes(d if rel_dir == "." else f"{rel_dir}/{d}")]
        for file_name in files:
            rel = file_name if rel_dir == "." else f"{rel_dir}/{file_name}"
            paths.append(rel)
    return paths


class _Excludes:
    """The ``scan.exclude`` and ``scan.keep`` entries, compiled once for a scan.

    An exclude entry is a name, matched against every path component, or a path
    prefix. A keep entry cancels a match: a name cancels the exclude of that
    name; a path cancels every match at or above it, so the excludes still
    apply to what lies below a kept directory.
    """

    def __init__(self, excludes: Sequence[str], keep: Sequence[str] = ()) -> None:
        kept = [entry.strip("/") for entry in keep if entry.strip("/")]
        entries = [entry.strip("/") for entry in excludes if entry.strip("/")]
        self._kept_paths = [entry for entry in kept if "/" in entry]
        self._names = frozenset(e for e in entries if "/" not in e) - {e for e in kept if "/" not in e}
        self._paths = [entry for entry in entries if "/" in entry]

    def excluded_at(self, path: str) -> Optional[str]:
        """The shallowest prefix of ``path`` an exclude entry rejects, or None."""
        parts = path.split("/")
        kept_to = -1  # deepest component index covered by a kept path
        for entry in self._kept_paths:
            if path == entry or path.startswith(entry + "/"):
                kept_to = max(kept_to, entry.count("/"))
        shallowest: Optional[int] = None
        if not self._names.isdisjoint(parts):
            shallowest = next((i for i, part in enumerate(parts) if i > kept_to and part in self._names), None)
        for entry in self._paths:
            if path == entry or path.startswith(entry + "/"):
                hit = entry.count("/")
                if hit > kept_to and (shallowest is None or hit < shallowest):
                    shallowest = hit
        return None if shallowest is None else "/".join(parts[: shallowest + 1])

    def prunes(self, rel_dir: str) -> bool:
        """Whether a walk can skip ``rel_dir``: excluded, with no kept path inside it."""
        if self.excluded_at(rel_dir) is None:
            return False
        return not any(entry.startswith(rel_dir + "/") for entry in self._kept_paths)


def _is_included(path: str, includes: Sequence[str]) -> bool:
    if not includes or "." in includes:
        return True
    for included in includes:
        included = included.strip("/")
        if not included:
            continue
        if path == included or path.startswith(included + "/") or fnmatch(path, included):
            return True
    return False


def _enrich_doc(abs_path: Path, record: FileRecord, max_bytes: int) -> None:
    try:
        raw = abs_path.read_bytes()[:max_bytes]
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        text = ""
    record.title = _extract_title(text) or Path(record.path).name
    record.doc_kind = classify_doc(record.path, text)
    record.snippet = _snippet(text)


# Canonical extension per Skyhook language string — lets the AST extractor pick
# the right grammar (and TS-vs-TSX variant) when only a language is known.
_CANONICAL_EXT = {
    "Python": ".py",
    "Swift": ".swift",
    "Kotlin": ".kt",
    "Java": ".java",
    "JavaScript": ".js",
    "TypeScript": ".ts",
    "Go": ".go",
    "Elixir": ".ex",
}


def _is_generated(raw: bytes, size: int, max_bytes: int) -> bool:
    """A file over the size limit, or a minified one-line bundle."""
    if size > max_bytes:
        return True
    return size > _MINIFIED_MIN_BYTES and size / (raw.count(b"\n") + 1) > _MINIFIED_AVG_LINE


def topic_names(config: SkyhookConfig):
    """The configured ``wire.topics`` as extraction takes them (an
    :class:`skyhook.endpoints.TopicNames`)."""
    from .endpoints import TopicNames

    topics = config.wire.topics
    return TopicNames(tuple(topics.publish), tuple(topics.subscribe))


def topics_key(config: SkyhookConfig) -> str:
    """What extraction depends on in the config: a graph built under another
    ``wire.topics`` or ``graph.fields`` is rebuilt."""
    topics = config.wire.topics
    key = {"publish": list(topics.publish), "subscribe": list(topics.subscribe)}
    if not config.graph.fields:
        key["fields"] = False
    return json.dumps(key, sort_keys=True)


def _enrich_source(abs_path: Path, record: FileRecord, max_bytes: int = DEFAULT_MAX_FILE_BYTES,
                   topics=None, fields: bool = True) -> None:
    try:
        raw = abs_path.read_bytes()[:max_bytes]
    except OSError:
        raw = b""
    from . import astextract

    record.content_hash = hashlib.sha1(raw).hexdigest()
    if _is_generated(raw, record.size, max_bytes):
        # Indexed as a file, with no symbols: a bundle is not something to route to.
        file_ast = astextract.FileAST(language=record.language)
    else:
        file_ast = astextract.extract_file(record.path, record.language, raw, topics, fields=fields)
    record.file_ast = file_ast

    symbols: List[Dict[str, object]] = []
    for d in [d for d in file_ast.defs if d.structural_kind != "field"][:50]:
        symbols.append(
            {
                "name": d.name,
                "kind": _symbol_kind(record.path, d.name, d.kind_fallback),
                "structuralKind": d.structural_kind,
                "line": d.start_line,
                "endLine": d.end_line,
                "scope": d.scope or "",
                "signature": d.signature,
            }
        )
    record.symbols = symbols  # type: ignore[assignment]

    seen: set = set()
    imports: List[str] = []
    for ref in file_ast.imports:
        if ref.target and ref.target not in seen:
            seen.add(ref.target)
            imports.append(ref.target)
            if len(imports) >= 80:
                break
    record.imports = imports


def extract_symbols(path: str, language: str, text: str) -> List[Dict[str, str]]:
    """Backward-compatible shim: AST-derived ``[{name, kind}]`` for a source string."""
    from . import astextract

    file_ast = astextract.extract_file(path, language, text.encode("utf-8", "replace"), fields=False)
    out: List[Dict[str, str]] = []
    for d in file_ast.defs[:50]:
        out.append({"name": d.name, "kind": _symbol_kind(path, d.name, d.kind_fallback)})
    return out


def extract_imports(language: str, text: str) -> List[str]:
    """Backward-compatible shim: AST-derived import targets for a source string."""
    from . import astextract

    synthetic = "_source" + _CANONICAL_EXT.get(language, "")
    file_ast = astextract.extract_file(synthetic, language, text.encode("utf-8", "replace"))
    seen: set = set()
    out: List[str] = []
    for ref in file_ast.imports:
        if ref.target and ref.target not in seen:
            seen.add(ref.target)
            out.append(ref.target)
            if len(out) >= 80:
                break
    return out


_NAME_PART = re.compile(r"[A-Za-z][a-z0-9]*|[A-Z]+(?![a-z])|[0-9]+")
_TEST_WORDS = {"test", "tests", "spec", "specs"}


def _is_test_name(name: str) -> bool:
    """Whether a symbol is named as a test: `test_lookup`, `FooTest`, `FooSpec`.

    Matched on whole words, at the start or end of the name. `ProductSpecService`,
    `inspector` and `latest` contain the letters but are not tests.
    """
    parts = [part.lower() for part in _NAME_PART.findall(name)]
    return bool(parts) and (parts[0] in _TEST_WORDS or parts[-1] in _TEST_WORDS)


def _symbol_kind(path: str, name: str, fallback: str) -> str:
    lowered = f"{path}/{name}".lower()
    if is_test_path(path) or _is_test_name(name):
        return "test"
    if "route" in lowered or "controller" in lowered or "endpoint" in lowered:
        return "route"
    if "service" in lowered or "client" in lowered:
        return "service"
    if "repository" in lowered or "repo" in lowered or "dao" in lowered:
        return "repository"
    if "viewmodel" in lowered or "model" in lowered or "entity" in lowered or "dto" in lowered:
        return "model"
    if "component" in lowered or name[:1].isupper() and path.endswith((".tsx", ".jsx")):
        return "component"
    return fallback


def _extract_title(text: str) -> str:
    for line in text.splitlines()[:80]:
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
        if stripped:
            return stripped[:100]
    return ""


def _snippet(text: str) -> str:
    lines = []
    for line in text.splitlines():
        stripped = re.sub(r"\s+", " ", line.strip())
        if not stripped or stripped.startswith("#"):
            continue
        lines.append(stripped)
        if len(" ".join(lines)) > 500:
            break
    return " ".join(lines)[:700]
