from __future__ import annotations

import re
from typing import Any, Dict, List

from .scanner import RepoScan, is_test_path
from .schema import empty_map


class ModelError(RuntimeError):
    pass


# The map is committed, so it names the repo root relative to itself. The
# checkout's absolute path would put a user name and a local directory layout in it.
REPO_ROOT = "."


def orientation_map(scan: RepoScan) -> Dict[str, Any]:
    """The map of a scanned repository, from its files alone: the same scan always gives the same map."""
    data = empty_map(scan.repo_name, REPO_ROOT)
    data["repo"]["primaryLanguages"] = list(scan.language_counts.keys())[:5]
    data["repo"]["detectedFrameworks"] = scan.frameworks
    data["scan"]["digest"] = scan.digest
    data["scan"]["fileCount"] = len(scan.files)
    data["orientation"] = {
        "summary": _static_summary(scan),
        "agentStartHere": _start_here(scan),
        "knownGotchas": _static_gotchas(scan),
    }
    data["codeAreas"] = _static_code_areas(scan)
    data["docs"] = _static_docs(scan)
    data["architecture"] = _static_architecture(scan)
    data["symbols"] = _static_symbols(scan)
    return data


def _static_summary(scan: RepoScan) -> str:
    languages = ", ".join(list(scan.language_counts.keys())[:3]) or "unknown languages"
    frameworks = ", ".join(scan.frameworks[:5]) or "no specific framework detected"
    return f"{scan.repo_name} contains {len(scan.files)} scanned files. Primary languages: {languages}. Detected frameworks: {frameworks}."


def _start_here(scan: RepoScan) -> List[str]:
    paths: List[str] = []
    for preferred in [
        "AGENTS.md",
        "CLAUDE.md",
        "README.md",
        ".claude/ROUTER.md",
        ".claude/CODE_MAP.md",
        "docs/ARCHITECTURE.md",
        ".claude/context/architecture.md",
        ".claude/context/decisions.md",
        ".claude/patterns/INDEX.md",
        "docs/README.md",
    ]:
        if any(f.path == preferred for f in scan.files):
            paths.append(preferred)
    paths.extend(
        doc.path
        for doc in _ranked_docs(scan)
        if doc.path not in paths and doc.doc_kind in {"readme", "architecture", "adr"}
        and not _is_low_signal_workflow_doc(doc.path)
    )
    if not paths:
        paths = [doc.path for doc in _ranked_docs(scan)[:3]]
    return paths[:8]


def _static_gotchas(scan: RepoScan) -> List[str]:
    gotchas = [
        "This static map is generated without a model; treat summaries as wayfinding hints, not source-of-truth architecture.",
    ]
    if any(".sim-worktrees/" in f.path for f in scan.files):
        gotchas.append("Generated or temporary worktree directories were detected; keep them excluded from orientation scans.")
    if not scan.docs:
        gotchas.append("No documentation files were detected; agents may need to rely on source manifests and directory names.")
    return gotchas


def _static_code_areas(scan: RepoScan) -> List[Dict[str, Any]]:
    areas: List[Dict[str, Any]] = []
    area_candidates = _area_candidates(scan)
    for index, (top, count) in enumerate(area_candidates[:12], start=1):
        if top in {".", ".skyhook"}:
            continue
        related_docs = [doc.path for doc in _ranked_docs(scan) if doc.path.startswith(top + "/")][:5]
        entrypoints = [
            f.path
            for f in sorted(scan.files, key=lambda item: _entrypoint_sort_key(item.path))
            if f.path.startswith(top + "/") and f.kind in {"manifest", "source"}
        ][:8]
        areas.append(
            {
                "id": _area_id(top, index),
                "name": top,
                "purpose": f"Top-level area with {count} scanned files.",
                "paths": [top],
                "entrypoints": entrypoints,
                "relatedDocs": related_docs,
                "confidence": "medium",
            }
        )
    return areas


def _static_docs(scan: RepoScan) -> List[Dict[str, Any]]:
    return [
        {
            "path": doc.path,
            "kind": doc.doc_kind or "unknown",
            "title": doc.title or doc.path,
            "summary": doc.snippet[:220] if doc.snippet else "Documentation file discovered by Skyhook.",
            "whenToRead": _when_to_read(doc.doc_kind),
        }
        for doc in _ranked_docs(scan)[:40]
    ]


def _static_architecture(scan: RepoScan) -> List[Dict[str, Any]]:
    arch_docs = [
        doc
        for doc in _ranked_docs(scan)
        if doc.doc_kind in {"adr", "architecture", "design", "c4"}
        and not _is_low_signal_workflow_doc(doc.path)
    ]
    return [
        {
            "name": doc.title or doc.path,
            "kind": "module-map" if doc.path.endswith("CODE_MAP.md") else doc.doc_kind,
            "paths": [doc.path],
            "summary": doc.snippet[:240] if doc.snippet else "Architecture or design document.",
        }
        for doc in arch_docs[:25]
    ]


def _static_symbols(scan: RepoScan) -> List[Dict[str, str]]:
    from .analysis import project_symbol

    symbols: List[Dict[str, str]] = []
    for area in _static_code_areas(scan):
        area_paths = area.get("paths", []) or []
        for record in scan.sources:
            if not any(record.path == path or record.path.startswith(path + "/") for path in area_paths):
                continue
            if record.symbols:
                for symbol in record.symbols[:6]:
                    symbols.append(project_symbol(symbol, record.path, area["id"]))
            elif record.path in area["entrypoints"][:5]:
                symbols.append(
                    {
                        "name": record.path.split("/")[-1],
                        "kind": _symbol_kind(record.path),
                        "path": record.path,
                        "areaId": area["id"],
                    }
                )
    return symbols[:120]


def _when_to_read(kind: str) -> str:
    if kind == "readme":
        return "Read first for setup, commands, and project overview."
    if kind == "adr":
        return "Read before changing architecture or revisiting design decisions."
    if kind in {"architecture", "c4", "design"}:
        return "Read before changing module boundaries, data flow, or large features."
    if kind == "runbook":
        return "Read when operating, deploying, or debugging production behavior."
    if kind == "test":
        return "Read before adding or changing tests."
    return "Read when its path or title matches the task."


def _symbol_kind(path: str) -> str:
    lower = path.lower()
    if is_test_path(path):
        return "test"
    if "route" in lower or "controller" in lower:
        return "route"
    if "service" in lower:
        return "service"
    if "repository" in lower or "repo" in lower:
        return "repository"
    if "model" in lower or "entity" in lower or "dto" in lower:
        return "model"
    if path.endswith(("package.json", "pyproject.toml", "go.mod", "build.gradle", "build.gradle.kts")):
        return "module"
    return "other"


def _area_id(name: str, index: int) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or f"area-{index}"


def _ranked_docs(scan: RepoScan) -> List[Any]:
    return sorted(scan.docs, key=lambda doc: (_doc_priority(doc.path, doc.doc_kind), doc.path))


def _doc_priority(path: str, kind: str) -> int:
    preferred = {
        "CLAUDE.md": 0,
        "AGENTS.md": 1,
        "README.md": 2,
        ".claude/ROUTER.md": 3,
        ".claude/CODE_MAP.md": 4,
        "docs/ARCHITECTURE.md": 5,
        ".claude/context/architecture.md": 6,
        ".claude/context/decisions.md": 7,
        ".claude/context/stack.md": 8,
        ".claude/context/setup.md": 9,
        ".claude/patterns/INDEX.md": 10,
        ".claude/LESSONS.md": 11,
    }
    if path in preferred:
        return preferred[path]
    if path.startswith("docs/") and kind in {"architecture", "design", "adr", "c4"}:
        return 20
    if path.startswith(".claude/docs/"):
        return 30
    if path.startswith(".claude/patterns/"):
        return 35
    if path.endswith("/README.md") or kind == "readme":
        return 40
    if kind in {"architecture", "adr", "design", "c4"}:
        return 50
    if kind in {"runbook", "test", "api"}:
        return 60
    if _is_low_signal_workflow_doc(path):
        return 90
    return 70


def _is_low_signal_workflow_doc(path: str) -> bool:
    return path.startswith((".claude/agents/", ".claude/teams/", ".claude/skills/", ".claude/tasks/"))


def _is_code_area_top(top: str, scan: RepoScan) -> bool:
    if top in {".", ".skyhook", ".claude", ".github", "docs", "tasks"}:
        return False
    prefix = top + "/"
    return any(record.path.startswith(prefix) and record.kind in {"source", "manifest"} for record in scan.files)


def _area_candidates(scan: RepoScan) -> List[tuple[str, int]]:
    counts: dict[str, int] = {}
    for top, count in scan.top_dirs.items():
        if _is_code_area_top(top, scan):
            counts[top] = max(counts.get(top, 0), count)

    paths = {record.path for record in scan.files}
    manifest_names = {
        "build.gradle",
        "build.gradle.kts",
        "Package.swift",
        "go.mod",
        "mix.exs",
        "package.json",
        "pom.xml",
        "pyproject.toml",
    }
    for record in scan.files:
        name = record.path.rsplit("/", 1)[-1]
        if name not in manifest_names or "/" not in record.path:
            continue
        root = record.path.rsplit("/", 1)[0]
        if root in {".claude", ".github", "docs"}:
            continue
        counts[root] = max(counts.get(root, 0), sum(1 for path in paths if path.startswith(root + "/")))

    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def _entrypoint_sort_key(path: str) -> tuple[int, str]:
    name = path.rsplit("/", 1)[-1]
    if name in {"build.gradle.kts", "build.gradle", "settings.gradle.kts", "settings.gradle", "Package.swift", "go.mod", "pyproject.toml"}:
        return (0, path)
    if "/src/main/" in path:
        if name.endswith(("Application.kt", "Application.java", "Activity.kt", "Activity.java", "NavGraph.kt", "Routes.kt", "Module.kt")):
            return (1, path)
        if name.endswith(("ViewModel.kt", "Repository.kt", "Dao.kt", "Database.kt", "Service.kt")):
            return (2, path)
        return (3, path)
    if "/src/test/" in path or "/src/androidTest/" in path:
        return (6, path)
    return (4, path)
