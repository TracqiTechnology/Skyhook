from __future__ import annotations

import hashlib
import math
import re
import weakref
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from . import terms as _terms_mod


STOP_WORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "how",
    "i",
    "in",
    "into",
    "is",
    "it",
    "of",
    "on",
    "or",
    "that",
    "the",
    "this",
    "to",
    "we",
    "with",
}


# Shared, agent-facing navigation protocol appended to the profile guidance below.
# The whole point of Skyhook is a smaller, righter context, and that only pays off if
# the agent asks the graph before it grep-explores. These bullets encode that, and
# keep it honest: trust the precise edges, fall back to grep for the rest.
_GRAPH_FIRST = [
    "Ask the graph before grep-exploring: query callers, callees, and blast-radius "
    "(`skyhook graph query ...`, or the Skyhook MCP tools) for the symbols and files below.",
    "Trust precise edges (same_file/qualified/imported/same_package); grep only for edges "
    "marked global/approximate, or when the graph returns nothing. An empty result means "
    "verify by hand, not that nothing is there.",
]
_GRAPH_SCOPING = [
    "Use the graph (callers, blast-radius) to scope impact before estimating, but prefer open "
    "questions and boundaries over edit targets.",
]


ROUTE_PROFILES: Dict[str, Dict[str, Any]] = {
    "product_planning": {
        "label": "Product Planning",
        "guidance": [
            "Start with product-facing docs, existing user flows, domain language, and public contracts.",
            "Prefer questions, scope boundaries, and user outcomes over edit targets.",
            *_GRAPH_SCOPING,
        ],
        "docKinds": ["readme", "design", "api", "architecture"],
        "includeEdits": False,
        "includeTests": False,
        "extraSearchTerms": ["user", "workflow", "persona", "story", "value", "problem"],
    },
    "requirements_planning": {
        "label": "Requirements Planning",
        "guidance": [
            "Find existing requirements, domain contracts, acceptance criteria, and testing guidance.",
            "Capture open questions before proposing implementation details.",
            *_GRAPH_SCOPING,
        ],
        "docKinds": ["readme", "design", "api", "test", "architecture"],
        "includeEdits": False,
        "includeTests": True,
        "extraSearchTerms": ["requirement", "acceptance", "criteria", "contract", "constraint"],
    },
    "technical_breakdown": {
        "label": "Technical Breakdown",
        "guidance": [
            "Identify affected code areas, architecture boundaries, integration points, tests, and likely issue slices.",
            "Prefer dependency order and verification strategy before implementation details.",
            *_GRAPH_FIRST,
        ],
        "docKinds": ["architecture", "adr", "design", "runbook", "test"],
        "includeEdits": True,
        "includeTests": True,
        "extraSearchTerms": ["boundary", "dependency", "integration", "migration", "test"],
    },
    "implementation": {
        "label": "Implementation",
        "guidance": [
            "Read the route pack, then inspect likely edit targets and relevant tests before changing files.",
            "Preserve architecture constraints and run the narrowest useful verification commands.",
            *_GRAPH_FIRST,
        ],
        "docKinds": ["architecture", "adr", "design", "test", "runbook"],
        "includeEdits": True,
        "includeTests": True,
        "extraSearchTerms": ["service", "repository", "controller", "viewmodel", "test"],
    },
    "code_review": {
        "label": "Code Review",
        "guidance": [
            "Prioritize changed or named files, nearby tests, public contracts, and architecture rules.",
            "Look for behavioral regressions, missing verification, and boundary violations.",
            *_GRAPH_FIRST,
        ],
        "docKinds": ["architecture", "adr", "test", "runbook"],
        "includeEdits": True,
        "includeTests": True,
        "extraSearchTerms": ["regression", "risk", "contract", "test", "boundary"],
    },
    "bug_hunt": {
        "label": "Bug Hunt",
        "guidance": [
            "Prioritize symptoms, failing tests, logs, public contracts, and the smallest reproducible path.",
            "Use route evidence as a starting point, then verify against runtime or test failure data.",
            *_GRAPH_FIRST,
        ],
        "docKinds": ["runbook", "test", "architecture", "api"],
        "includeEdits": True,
        "includeTests": True,
        "extraSearchTerms": ["error", "failure", "bug", "exception", "regression", "log"],
    },
}


DEFAULT_PROFILE = "implementation"


def profile_names() -> List[str]:
    return sorted(ROUTE_PROFILES)


def normalize_profile(profile: str | None) -> str:
    if not profile:
        return DEFAULT_PROFILE
    normalized = profile.strip().lower().replace("-", "_")
    aliases = {
        "bug_fix": "bug_hunt",
        "bugfix": "bug_hunt",
        "breakdown": "technical_breakdown",
        "implement": "implementation",
        "planning": "product_planning",
        "review": "code_review",
        "requirements": "requirements_planning",
        "story": "product_planning",
        "technical": "technical_breakdown",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in ROUTE_PROFILES:
        raise ValueError(f"unsupported route profile: {profile}. Supported profiles: {', '.join(profile_names())}")
    return normalized


def build_route(
    data: Mapping[str, Any], task: str, profile: str | None = None, graph: Any = None, repo_root: Any = None,
    wide: int = 0,
) -> Dict[str, Any]:
    """The route pack for ``task``. ``wide`` > 0 adds ``footprint``: up to that
    many files a large change (a refactor, a plan member) is likely to touch."""
    cleaned_task = task.strip()
    if not cleaned_task:
        raise ValueError("skyhook route requires non-empty task text")
    route_profile = normalize_profile(profile)
    profile_cfg = ROUTE_PROFILES[route_profile]
    tokens = task_tokens(cleaned_task)
    query = _TaskQuery(tokens, cleaned_task)
    areas = _rank_items(data.get("codeAreas", []) or [], query, _area_text)
    docs = _rank_items(data.get("docs", []) or [], query, lambda item: _doc_text(item, profile_cfg))
    arch = _rank_items(data.get("architecture", []) or [], query, _arch_text)
    symbols = _rank_items(data.get("symbols", []) or [], query, _symbol_text)
    tests = _rank_items(data.get("tests", []) or [], query, _test_text)

    top_areas = [item for score, item in areas if score > 0][:3]
    if not top_areas and data.get("codeAreas"):
        top_areas = list(data.get("codeAreas", []) or [])[:1]
    top_area_ids = {str(area.get("id") or area.get("name") or "") for area in top_areas}

    read_first = _read_first(data, top_areas, docs, arch, route_profile)
    # With a graph, rank every indexed file. map.json keeps only the first 1,000
    # symbols in path order, so the map alone cannot see most of a large repo.
    ranked_files = _rank_graph_files(graph, cleaned_task) if graph is not None else None
    code = None
    if graph is not None and profile_cfg["includeEdits"]:
        try:
            code = _rank_code(graph, cleaned_task, repo_root)
            parts = task_parts(cleaned_task)
            if code is not None and parts:
                code = _merge_parts(code, [_rank_code(graph, part, repo_root) for part in parts])
        except Exception:
            code = None
    if not profile_cfg["includeEdits"]:
        likely_edits = []
    elif code is not None and code["files"]:
        likely_edits = list(code["files"])
    elif ranked_files is not None:
        likely_edits = [path for path, _names in ranked_files]
    else:
        likely_edits = _likely_edit_targets(top_areas, symbols, top_area_ids)
    relevant_tests: List[str] = []
    if profile_cfg["includeTests"]:
        # The map lists an area's first twenty tests whatever the task, and is as
        # old as its last commit. Prefer tests the graph can tie to this route.
        from_graph = _graph_tests(graph, cleaned_task, likely_edits or [p for p, _n in ranked_files or []]) if graph is not None else None
        relevant_tests = from_graph or _relevant_tests(top_areas, tests, top_area_ids)
        if code is not None:
            try:
                reaching = _tests_for(graph, code, _start_symbol_ids(code), likely_edits)
            except Exception:
                reaching = []
            relevant_tests = _unique(reaching + relevant_tests)
    architecture = _architecture_paths(top_areas, arch)
    constraints = _constraints(data, top_areas)
    evidence = _evidence(top_areas, docs, arch, symbols, tests)
    confidence = _confidence(areas, docs, symbols, tests)
    search_terms = _search_terms(tokens, symbols, likely_edits, profile_cfg.get("extraSearchTerms", []))

    route = {
        "schemaVersion": 1,
        "id": _route_id(cleaned_task, route_profile),
        "profile": route_profile,
        "profileLabel": profile_cfg["label"],
        "profileGuidance": profile_cfg["guidance"],
        "task": cleaned_task,
        "confidence": confidence,
        "readFirst": read_first[:12],
        "likelyEditTargets": likely_edits[:20],
        "relevantTests": relevant_tests[:20],
        "architecture": architecture[:12],
        "constraints": constraints[:16],
        "searchTerms": search_terms[:16],
        "evidence": evidence[:30],
    }
    if code is not None and code["startHere"]:
        route["startHere"] = code["startHere"]
        shown = {entry["path"] for entry in code["startHere"]}
        also_at = code.get("alsoAt") or {}
        also = {path: also_at[path] for path in likely_edits if path not in shown and path in also_at}
        if also:
            route["alsoLikelyAt"] = dict(list(also.items())[:_ALSO_FILES])
        try:
            callers = _external_callers(graph, code)
        except Exception:
            callers = {}
        if callers:
            route["callers"] = callers
    if repo_root is not None and profile_cfg["includeEdits"]:
        from .quoted import find_quoted

        try:
            quoted = find_quoted(Path(repo_root), cleaned_task)
        except Exception:
            quoted = []
        if quoted:
            route["quoted"] = quoted
    if graph is not None:
        try:
            st = graph.stats()
            resolved = st.get("resolved_calls") or 0
            precise = st.get("precise_calls") or 0
            route["graphCoverage"] = {
                "precisionOfResolvedPct": round(100 * precise / resolved, 1) if resolved else None,
                "note": "Call edges carry confidence grades. Precise edges are reliable; the graph "
                        "does not bind every in-repo call, so treat thin or missing callers as a "
                        "prompt to verify, not proof there are none.",
            }
        except Exception:
            pass
        matched_names = [name for _path, names in ranked_files or [] for name in names]
        enrichment = _graph_enrichment(graph, symbols, likely_edits, matched_names)
        if enrichment.get("callChains"):
            route["callChains"] = enrichment["callChains"]
        if enrichment.get("blastRadius"):
            route["blastRadius"] = enrichment["blastRadius"]
        if wide > 0 and profile_cfg["includeEdits"]:
            from pathlib import Path as _Path

            from .footprint import wide_files

            start = [entry["path"] for entry in route.get("startHere") or []] + list(route["likelyEditTargets"])
            try:
                files = wide_files(graph, _Path(repo_root) if repo_root is not None else None, cleaned_task, start, wide)
            except Exception:
                files = []
            if files:
                route["footprint"] = {
                    "files": files,
                    "note": "Files a change this size is likely to touch: the route's files, then the task's words "
                            "across the repo fused with files history changed alongside them. Expect about one in "
                            "five to change; files the change creates are not listed.",
                }
    return route


_IDENT_PART = re.compile(r"[A-Za-z][a-z0-9]+|[A-Z]+(?![a-z])|[0-9]+")
_PATH_SPLIT = re.compile(r"[/._-]+")
_WORD = re.compile(r"[A-Za-z0-9_]+")
_MAX_RANKED_FILES = 20


def _ident_parts(value: str) -> List[str]:
    """Lowercased camelCase / snake_case pieces: ``ProductSpecService`` -> product, spec, service."""
    return [part.lower() for part in _IDENT_PART.findall(value) if len(part) >= 2]


def _query_terms(task: str) -> Set[str]:
    terms: Set[str] = set()
    for word in _WORD.findall(task):
        if len(word) < 2:
            continue
        terms.add(word.lower())
        terms.update(_ident_parts(word))
    return {term for term in terms if len(term) >= 3 and term not in STOP_WORDS}


class _FileIndex:
    """Inverted index of whole terms from each file's path and symbol names:
    the non-test files, or with ``tests=True`` the test files.

    Path components weigh most, then full symbol names, then identifier pieces.
    Terms are matched whole, never as substrings, and scored by inverse document
    frequency so a rare identifier outranks a word half the repo contains.
    """

    def __init__(self, files: Iterable[Tuple[str, bool, Sequence[str]]], tests: bool = False):
        self.paths: List[str] = []
        self.names: List[Sequence[str]] = []
        self.postings: Dict[str, List[Tuple[int, int]]] = {}
        for path, is_test, names in files:
            if bool(is_test) != tests:
                continue
            weights: Dict[str, int] = {}
            for component in _PATH_SPLIT.split(path):
                if len(component) >= 3:
                    weights[component.lower()] = weights.get(component.lower(), 0) + 3
                for part in _ident_parts(component):
                    weights[part] = weights.get(part, 0) + 3
            for name in names:
                weights[name.lower()] = weights.get(name.lower(), 0) + 2
                for part in _ident_parts(name):
                    weights[part] = weights.get(part, 0) + 1
            index = len(self.paths)
            self.paths.append(path)
            self.names.append(names)
            for term, weight in weights.items():
                self.postings.setdefault(term, []).append((index, weight))

    def rank(self, task: str, limit: int = _MAX_RANKED_FILES) -> List[Tuple[str, List[str]]]:
        """Best-matching files for ``task`` as ``(path, [symbol names the task matched])``."""
        terms = _query_terms(task)
        total = len(self.paths)
        scores: Dict[int, float] = {}
        for term in terms:
            posting = self.postings.get(term)
            if not posting:
                continue
            idf = math.log(1 + total / len(posting))
            for index, weight in posting:
                scores[index] = scores.get(index, 0.0) + idf * weight / (weight + 2.0)
        best = sorted(scores, key=lambda index: (-scores[index], self.paths[index]))[:limit]
        return [(self.paths[index], _matched_names(self.names[index], terms)) for index in best]


def _matched_names(names: Sequence[str], terms: Set[str]) -> List[str]:
    """Symbols the task names outright first, then symbols sharing a piece with it."""
    exact = [name for name in names if name.lower() in terms]
    partial = [name for name in names if name.lower() not in terms and terms.intersection(_ident_parts(name))]
    return _unique(exact + partial)


_FILE_INDEX_CACHE: "weakref.WeakKeyDictionary[Any, Tuple[int, Tuple[_FileIndex, _FileIndex]]]" = weakref.WeakKeyDictionary()


def _file_indexes(graph: Any) -> Optional[Tuple[_FileIndex, _FileIndex]]:
    """``(source index, test index)`` for a graph."""
    loader = getattr(graph, "file_symbols", None)
    if loader is None:
        return None
    # A read-only store cannot change under us (the MCP server holds one for its
    # whole life), so build its index once. A writable store is rebuilt per call.
    # A live graph (the MCP server's) bumps ``generation`` when it refreshed.
    cacheable = bool(getattr(graph, "read_only", False))
    generation = getattr(graph, "generation", 0)
    if cacheable:
        try:
            cached = _FILE_INDEX_CACHE.get(graph)
        except TypeError:
            cached, cacheable = None, False
        if cached is not None and cached[0] == generation:
            return cached[1]
    files = loader()
    index = (_FileIndex(files), _FileIndex(files, tests=True))
    if cacheable:
        _FILE_INDEX_CACHE[graph] = (generation, index)
    return index


def _rank_graph_files(graph: Any, task: str) -> Optional[List[Tuple[str, List[str]]]]:
    """Graph-ranked edit targets, or None when the graph has no files to rank
    (callers then fall back to the map-derived list)."""
    try:
        indexes = _file_indexes(graph)
    except Exception:
        return None
    if indexes is None or not indexes[0].paths:
        return None
    return indexes[0].rank(task)


_TEST_AFFIX = re.compile(r"^(test_|test-)|(_test|_spec|tests?|spec)$", re.I)


def _subject(path: str) -> str:
    """What a file is about, as a comparable key: ``ProductSpecServiceTest.kt``,
    ``test_product_spec_service.py`` and ``product_spec_service.py`` all give
    ``productspecservice``."""
    stem = path.rsplit("/", 1)[-1].split(".", 1)[0]
    stem = _TEST_AFFIX.sub("", stem)
    return _normalize(stem)


def _graph_tests(graph: Any, task: str, targets: Sequence[str]) -> Optional[List[str]]:
    """Tests for a route, from the graph: the test file of each edit target first,
    then the test files that best match the task. None when the graph has no
    tests to offer (callers then fall back to the map's list)."""
    try:
        indexes = _file_indexes(graph)
    except Exception:
        return None
    if indexes is None or not indexes[1].paths:
        return None
    by_subject: Dict[str, List[str]] = {}
    for path in indexes[1].paths:
        by_subject.setdefault(_subject(path), []).append(path)
    paired: List[str] = []
    for target in targets:
        paired.extend(by_subject.get(_subject(target), []))
    ranked = [path for path, _names in indexes[1].rank(task)]
    return _unique(paired + ranked) or None


# Structural kinds that contain other symbols. Their own lines are module
# attributes, fields and top-level statements, so they are shown as a window of
# the lines that matched rather than as the whole (file-sized) symbol.
_CONTAINERS = _terms_mod.CONTAINERS
_RRF_K = 3
_START_FILES = 3
_START_PER_FILE = 2
_ALSO_FILES = 3  # files after the starts that the brief names with a line range
_WINDOW = 24
_REGION_GAP = 30
_REGION_SPAN = 160


def _rrf(*rankings: Sequence[str], k: int = _RRF_K) -> List[str]:
    """Reciprocal-rank fusion: a file ranked high by either signal rises."""
    scores: Dict[str, float] = {}
    for ranking in rankings:
        for index, item in enumerate(ranking):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + index)
    return sorted(scores, key=lambda item: (-scores[item], item))


def _rank_code(graph: Any, task: str, repo_root: Any = None) -> Optional[Dict[str, Any]]:
    """``_rank_text`` over the whole task, with the starts its sentences agree on.

    As one bag of words, a report's rarest words win, and those are usually the
    incident's (who parked where, for how long), not the cause's. Ranked alone,
    the sentence that states the cause lands on the code it names."""
    whole = _rank_text(graph, task, repo_root)
    if whole is None or task_parts(task):
        return whole
    sentences = task_sentences(task)
    if len(sentences) < _MIN_SENTENCES:
        return whole
    return _fuse_sentences(whole, [_rank_text(graph, sentence, repo_root) for sentence in sentences])


def _files_by_code(graph: Any, query: Sequence[str], postings: Mapping[str, Sequence[Tuple[int, int]]],
                   rows: Mapping[int, Mapping[str, Any]]) -> List[str]:
    """Source files by BM25 over their code. A bug report has several facets,
    and a file that holds all of them beats a one-line function that holds one."""
    from . import terms as _terms

    file_postings: Dict[str, Dict[int, int]] = {}
    file_path: Dict[int, str] = {}
    for term, posting in postings.items():
        per_file = file_postings.setdefault(term, {})
        for unit, tf in posting:
            row = rows.get(unit)
            if row is None or row["isTest"]:
                continue
            per_file[row["fileId"]] = per_file.get(row["fileId"], 0) + tf
            file_path[row["fileId"]] = row["path"]
    file_len = graph.source_file_lengths()
    avg_file = (sum(file_len.values()) / len(file_len)) if file_len else 1.0
    file_scores, _m, _i = _terms.bm25(
        query, {t: list(p.items()) for t, p in file_postings.items()}, file_len, max(len(file_len), 1), avg_file
    )
    return [file_path[f] for f in sorted(file_scores, key=lambda f: (-file_scores[f], file_path[f]))]


def rank_files(graph: Any, task: str) -> List[str]:
    """Every source file the task's words reach, best first, with no cap: BM25
    over the code fused with the path and symbol-name index. ``[]`` without a
    term index."""
    from . import terms as _terms

    if not hasattr(graph, "term_postings"):
        return []
    try:
        indexes = _file_indexes(graph)
    except Exception:
        indexes = None
    query = _terms.query_terms(task)
    if not query:
        return []
    postings, _lengths = graph.term_postings(query)
    units = {unit for posting in postings.values() for unit, _tf in posting}
    rows = graph.unit_rows(units)
    by_name = [path for path, _names in indexes[0].rank(task, limit=len(indexes[0].paths))] if indexes else []
    return _rrf(_files_by_code(graph, query, postings, rows), by_name)


def _rank_text(graph: Any, task: str, repo_root: Any = None) -> Optional[Dict[str, Any]]:
    """Where a task lands, from the words in the code and the names of things.

    Files are ranked by fusing BM25 over each file's code (string literals,
    comments, atoms and names, which is where a bug report's words live) with
    the whole-term path and symbol-name index. Inside the top files, the units
    (a function's own lines, or the lines a container holds directly) that
    best match the task become ``startHere`` entries with a line range.

    None when the graph has no term index (a db built before it existed).
    """
    from . import terms as _terms

    if not hasattr(graph, "term_postings"):
        return None
    try:
        total_units, avg_units = graph.unit_stats()
    except Exception:
        return None
    query = _terms.query_terms(task)
    if not total_units or not query:
        return None
    postings, lengths = graph.term_postings(query)
    unit_scores, matched, idf = _terms.bm25(query, postings, lengths, total_units, avg_units)
    rows = graph.unit_rows(unit_scores)
    by_code = _files_by_code(graph, query, postings, rows)[:200]
    by_name = [path for path, _names in (_rank_graph_files(graph, task) or [])]
    files = _rrf(by_code, by_name)[:20]

    # A symbol the task names outright (`record_sync_state`, `useMatchPreview`)
    # is where it starts, however many callers repeat the name.
    named = _named_symbols(graph, task)
    if named:
        files = _unique([row["path"] for row in named] + files)[:20]
        top = max(unit_scores.values(), default=0.0)
        named_keys = {(row["path"], row["name"]) for row in named}
        for unit, row in rows.items():
            if (row["path"], row["name"]) in named_keys:
                unit_scores[unit] = unit_scores.get(unit, 0.0) + top + 1.0

    by_file: Dict[str, List[int]] = {}
    for unit, row in rows.items():
        if not row["isTest"] and unit_scores.get(unit, 0) > 0:
            by_file.setdefault(row["path"], []).append(unit)

    def ranked_terms(units: Sequence[int]) -> List[str]:
        found = {term for unit in units for term in matched.get(unit, [])}
        return sorted(found, key=lambda term: -idf.get(term, 0.0))[:5]

    def file_regions(path: str) -> List[Dict[str, Any]]:
        units = sorted(by_file.get(path, []), key=lambda u: -unit_scores[u])
        leaves = [u for u in units if rows[u]["symbolId"] and (rows[u]["structuralKind"] or "") not in _CONTAINERS]
        regions = _regions(leaves[:8], rows, unit_scores)
        # A container's own lines (module attributes, top-level code) earn a
        # region only when they outscore every function in the file.
        if units and units[0] not in leaves and (not regions or unit_scores[units[0]] > regions[0]["score"]):
            row = rows[units[0]]
            window = _hit_window(graph, repo_root, path, row, set(matched.get(units[0], [])), idf)
            regions.insert(0, {"units": [units[0]], "lines": window, "score": unit_scores[units[0]]})
        return regions

    start: List[Dict[str, Any]] = []
    start_ids: List[List[int]] = []
    # The files after the starts, with the lines of their best region.
    also_at: Dict[str, List[int]] = {}
    for path in files[_START_FILES : _START_FILES + _ALSO_FILES]:
        regions = file_regions(path)
        if regions and regions[0].get("lines"):
            also_at[path] = list(regions[0]["lines"])
    for rank, path in enumerate(files[:_START_FILES]):
        regions = file_regions(path)
        if regions and regions[0].get("lines"):
            also_at[path] = list(regions[0]["lines"])  # in case parts reorder the starts
        if not regions:
            start.append({"path": path})
            start_ids.append([])
            continue
        for region in regions[: (_START_PER_FILE if rank == 0 else 1)]:
            entry: Dict[str, Any] = {"path": path}
            if region.get("lines"):
                entry["lines"] = region["lines"]
            names = [rows[u]["name"] for u in sorted(region["units"], key=lambda u: rows[u]["startLine"] or 0) if rows[u]["name"]]
            if names:
                entry["symbols"] = list(dict.fromkeys(names))[:4]
            entry["matched"] = ranked_terms(region["units"])
            start.append(entry)
            start_ids.append([rows[u]["symbolId"] for u in region["units"] if rows[u]["symbolId"]])
    return {
        "files": files, "startHere": start, "startIds": start_ids, "alsoAt": also_at,
        "unitScores": unit_scores, "unitRows": rows, "idf": idf,
    }


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*[?!]?")


def _named_symbols(graph: Any, task: str) -> List[Dict[str, Any]]:
    """Source definitions of the identifiers a task names outright: words with an
    underscore or an inner capital (``record_sync_state``, ``useMatchPreview``),
    never plain English. Skipped when a name is defined in more than three files."""
    out: List[Dict[str, Any]] = []
    for word in dict.fromkeys(_IDENTIFIER.findall(task)):
        bare = word.rstrip("?!")
        if len(bare) < 4 or not ("_" in bare.strip("_") or re.search(r"[a-z][A-Z]", bare)):
            continue
        try:
            rows = [row for row in graph.find_symbol(word)
                    if not _is_test_path(row.get("path", "")) and row.get("structuralKind") != "field"]
        except Exception:
            continue
        if rows and len({row["path"] for row in rows}) <= 3:
            out.extend(rows)
    return out


def _is_test_path(path: str) -> bool:
    lowered = path.lower()
    return "/test/" in lowered or "/tests/" in lowered or "__tests__" in lowered or bool(_TEST_AFFIX.search(path.rsplit("/", 1)[-1].split(".", 1)[0]))


def _regions(units: Sequence[int], rows: Mapping[int, Mapping[str, Any]], scores: Mapping[int, float]) -> List[Dict[str, Any]]:
    """Merge matching functions that sit near each other into one line range:
    the code a task is about is usually a run of neighbouring helpers."""
    ordered = sorted(units, key=lambda u: rows[u].get("unitStart") or rows[u]["startLine"] or 0)
    regions: List[Dict[str, Any]] = []
    for unit in ordered:
        # A unit's own range starts at the comment above its def.
        first = rows[unit].get("unitStart") or rows[unit]["startLine"] or 0
        last = max(rows[unit].get("unitEnd") or 0, rows[unit]["endLine"] or 0)
        current = regions[-1] if regions else None
        if current and first - current["lines"][1] <= _REGION_GAP and max(last, current["lines"][1]) - current["lines"][0] <= _REGION_SPAN:
            current["units"].append(unit)
            current["lines"][1] = max(last, current["lines"][1])
        else:
            regions.append({"units": [unit], "lines": [first, last]})
    for region in regions:
        ranked = sorted((scores[u] for u in region["units"]), reverse=True)
        region["score"] = ranked[0] + 0.3 * sum(ranked[1:])
    return sorted(regions, key=lambda r: -r["score"])



def _hit_window(graph: Any, repo_root: Any, path: str, row: Mapping[str, Any], wanted: Set[str], idf: Mapping[str, float]):
    """The densest run of lines (at most ``_WINDOW``) where a container's own
    lines match the task, as ``[first, last]``; None when the file can't be read."""
    from pathlib import Path

    from . import terms as _terms

    if repo_root is None or not wanted:
        return None
    try:
        lines = (Path(repo_root) / path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if row.get("unitStart"):  # a run of a container's own lines holds no def
        first, last, nested = row["unitStart"], row.get("unitEnd") or row["unitStart"], []
    else:
        first = row.get("startLine") or 1
        last = row.get("endLine") or len(lines)
        nested = [
            (s.get("startLine") or 0, s.get("endLine") or 0)
            for s in graph.symbols_in_file(path)
            if s.get("structuralKind") != "field"  # a type's properties are its own lines
            and (s.get("startLine"), s.get("endLine")) != (row.get("startLine"), row.get("endLine"))
            and first <= (s.get("startLine") or 0) <= last
        ]

    def own(number: int) -> bool:
        return not any(start <= number <= end for start, end in nested)

    hits: List[Tuple[int, Set[str]]] = []
    for number in range(first, min(last, len(lines)) + 1):
        if not own(number):
            continue
        found = set(_terms.tokens(lines[number - 1])) & wanted
        if found:
            hits.append((number, found))
    if not hits:
        return None
    best: Tuple[float, int, int] = (-1.0, hits[0][0], hits[0][0])
    for i, (start_line, _found) in enumerate(hits):
        covered: Set[str] = set()
        end_line = start_line
        for number, found in hits[i:]:
            if number - start_line >= _WINDOW:
                break
            covered |= found
            end_line = number
        score = sum(idf.get(term, 0.0) for term in covered)
        if score > best[0]:
            best = (score, start_line, end_line)
    return [best[1], best[2]]


_PART = re.compile(r"(?:^|(?<=\s))\((\d)\)\s+")
_PER_PART = 2
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z`#\"(])")
_MIN_SENTENCES = 3
_PER_SENTENCE = 2  # each sentence's top starts get a vote
_WHOLE_WEIGHT = 3.0  # the whole task's starts outweigh any one sentence's


def task_sentences(task: str) -> List[str]:
    """The sentences of a task that hold at least one query term (instructions
    such as "Keep the change minimal." hold none)."""
    pieces = (piece.strip() for piece in _SENTENCE_END.split(task.strip()))
    return [piece for piece in pieces if piece and _terms_mod.query_terms(piece)]


def _fuse_sentences(whole: Dict[str, Any], ranked: Sequence[Optional[Mapping[str, Any]]]) -> Dict[str, Any]:
    """``whole`` with its starts re-ranked by reciprocal-rank votes: its own starts
    at ``_WHOLE_WEIGHT``, each sentence's top ``_PER_SENTENCE`` at 1. Starts that
    overlap pool their votes. A start one sentence ranks first does not displace
    any of the whole task's; one that two sentences rank first displaces the
    whole task's last start when no sentence holds that one."""
    lists = [(_WHOLE_WEIGHT, list(zip(whole["startHere"], whole["startIds"])))]
    lists += [(1.0, list(zip(code["startHere"], code["startIds"]))[:_PER_SENTENCE]) for code in ranked if code]
    picks: List[List[Any]] = []
    for weight, entries in lists:
        for rank, (entry, entry_ids) in enumerate(entries):
            vote = weight / (_RRF_K + 1 + rank)
            for pick in picks:
                if _overlaps(pick[0], entry):
                    pick[2] += vote
                    break
            else:
                picks.append([entry, list(entry_ids), vote])
    picks.sort(key=lambda pick: -pick[2])
    keep = picks[: len(whole["startHere"]) or _START_FILES + 1]
    start = [pick[0] for pick in keep]
    files = _unique([entry["path"] for entry in start] + list(whole["files"]))[:20]
    return {**whole, "files": files, "startHere": start, "startIds": [pick[1] for pick in keep]}


def task_parts(task: str) -> List[str]:
    """The numbered parts of a request for several changes ("(1) ... (2) ..."),
    without the text before "(1)". [] for a single request.

    A bug report with two problems ranks as one bag of words, and the problem
    with the rarer words takes every start. Ranked one at a time, each problem
    gets its own. The preamble is left out: it is usually the incident's story,
    and repeated in every part it pulls them all back to the same code."""
    run: List[Any] = []
    for mark in _PART.finditer(task):
        if int(mark.group(1)) == len(run) + 1:
            run.append(mark)
    if len(run) < 2:
        return []
    parts = []
    for index, mark in enumerate(run):
        end = run[index + 1].start() if index + 1 < len(run) else len(task)
        parts.append(task[mark.end():end].strip())
    return parts


def _merge_parts(whole: Dict[str, Any], parts: Sequence[Optional[Mapping[str, Any]]]) -> Dict[str, Any]:
    """``whole`` with its starts replaced by each part's own: up to ``_PER_PART``
    per part, taken in turn, labelled with the part's number, never repeating a
    range another part already holds."""
    queues = [list(zip(code["startHere"], code["startIds"])) if code else [] for code in parts]
    start: List[Dict[str, Any]] = []
    ids: List[List[int]] = []
    for _round in range(_PER_PART):
        for number, queue in enumerate(queues, start=1):
            while queue:
                entry, entry_ids = queue.pop(0)
                if not any(_overlaps(entry, kept) for kept in start):
                    start.append({**entry, "part": number})
                    ids.append(list(entry_ids))
                    break
    if not start:
        return whole
    files = _unique([entry["path"] for entry in start] + list(whole["files"]))[:20]
    return {**whole, "files": files, "startHere": start, "startIds": ids}


def _overlaps(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    if a["path"] != b["path"]:
        return False
    la, lb = a.get("lines"), b.get("lines")
    return not la or not lb or (la[0] <= lb[1] and lb[0] <= la[1])


def _start_symbol_ids(code: Mapping[str, Any]) -> List[int]:
    return [sid for ids in code.get("startIds") or [] for sid in ids]


def _reach_within(graph: Any, seeds: Sequence[int], depth: int = 2) -> List[int]:
    """``seeds`` plus the symbols that call them, up to ``depth`` hops, staying in
    source files: a private helper is reached through its public callers."""
    reached = list(dict.fromkeys(seeds))
    frontier = list(reached)
    for _ in range(depth):
        if not frontier or len(reached) > 200:
            break
        nxt = []
        for edge in graph.callers_of_ids(frontier):
            caller = edge.get("callerId")
            if caller and not edge.get("isTest") and caller not in reached:
                reached.append(caller)
                nxt.append(caller)
        frontier = nxt
    return reached


def _tests_for(graph: Any, code: Mapping[str, Any], seeds: Sequence[int], targets: Sequence[str], limit: int = 6) -> List[str]:
    """Tests most likely to exercise the start symbols: test files whose calls
    reach them (directly or through a caller), test code that matches the task,
    and the test named after a target, fused by rank."""
    by_edges: List[str] = []
    if seeds:
        direct: Dict[str, int] = {}
        reach = _reach_within(graph, seeds)
        for edge in graph.callers_of_ids(reach):
            if edge.get("isTest"):
                weight = 3 if edge["target"] in seeds else 1
                direct[edge["path"]] = direct.get(edge["path"], 0) + weight
        by_edges = sorted(direct, key=lambda p: (-direct[p], p))
    scores = code.get("unitScores") or {}
    rows = code.get("unitRows") or {}
    best: Dict[str, float] = {}
    for unit, score in scores.items():
        row = rows.get(unit)
        if row and row["isTest"]:
            best[row["path"]] = max(best.get(row["path"], 0.0), score)
    by_words = sorted(best, key=lambda p: (-best[p], p))[:50]
    paired: List[str] = []
    try:
        test_paths = graph.test_files()
    except Exception:
        test_paths = []
    subjects = {_subject(t) for t in targets[:_START_FILES]}
    paired = [p for p in test_paths if _subject(p) in subjects]
    return _rrf(by_edges, by_words, paired)[:limit]


def _external_callers(graph: Any, code: Mapping[str, Any], limit: int = 4) -> Dict[str, List[str]]:
    """Other files' code that reaches the top start regions, precise edges first,
    keyed by ``path:first-last``."""
    out: Dict[str, List[str]] = {}
    for entry, ids in list(zip(code.get("startHere") or [], code.get("startIds") or []))[:2]:
        if not ids:
            continue
        reach = _reach_within(graph, ids)
        seen: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for edge in graph.callers_of_ids(reach):
            if edge.get("isTest") or edge["path"] == entry["path"]:
                continue
            key = (edge["path"], edge.get("name") or "")
            if key not in seen or (seen[key]["approximate"] and not edge["approximate"]):
                seen[key] = edge
        ranked = sorted(seen.values(), key=lambda e: (e["approximate"], e["path"], e.get("line") or 0))
        labels = [f"{e['path']}:{e.get('line') or '?'} {e.get('name') or '(top level)'}" for e in ranked[:limit]]
        if labels:
            out[_entry_label(entry)] = labels
    return out


def _entry_label(entry: Mapping[str, Any]) -> str:
    lines = entry.get("lines")
    return f"{entry['path']}:{lines[0]}-{lines[1]}" if lines else str(entry["path"])


def _graph_enrichment(graph: Any, symbols, likely_edits, matched_names: Sequence[str] = ()) -> Dict[str, Any]:
    """Use the AST graph to embed precise call chains + blast radius in the route,
    so the agent gets structural context without grep-exploring. Best-effort."""
    seeds: List[str] = list(_unique(matched_names))[:5]
    for score, symbol in symbols:
        if len(seeds) >= 5:
            break
        if score <= 0:
            continue
        name = symbol.get("name")
        if name and name not in seeds:
            seeds.append(name)
        if len(seeds) >= 5:
            break

    call_chains = []
    for name in seeds:
        try:
            callers = graph.callers_of(name)
            callees = graph.callees_of(name)
        except Exception:
            continue
        if callers or callees:
            edges = callers[:8] + callees[:8]
            call_chains.append(
                {
                    "symbol": name,
                    "callers": [
                        {"name": c["name"], "path": c.get("path"), "resolution": c.get("resolution")}
                        for c in callers[:8]
                    ],
                    "callees": [
                        {"name": c["name"], "path": c.get("path"), "resolution": c.get("resolution")}
                        for c in callees[:8]
                    ],
                    "approximate": any(c.get("approximate", True) for c in edges),
                }
            )

    blast = None
    edit_paths = [e for e in likely_edits if isinstance(e, str) and e]
    if edit_paths:
        try:
            br = graph.blast_radius(edit_paths[0], depth=2)
            if br.get("impactedFiles"):
                blast = {
                    "target": br["target"],
                    "impactedFiles": br["impactedFiles"][:20],
                    "approximate": br.get("approximate", True),
                    "resolutionSummary": br.get("resolutionSummary"),
                }
        except Exception:
            blast = None

    return {"callChains": call_chains, "blastRadius": blast}


def task_tokens(task: str) -> List[str]:
    raw_tokens = re.findall(r"[A-Za-z0-9_./:-]+", task.lower())
    tokens: List[str] = []
    for token in raw_tokens:
        pieces = [token]
        if "/" in token or "." in token or ":" in token or "-" in token or "_" in token:
            pieces.extend(re.split(r"[/.:_-]+", token))
        for piece in pieces:
            piece = piece.strip()
            if len(piece) < 2 or piece in STOP_WORDS:
                continue
            tokens.append(piece)
    return _unique(tokens)


class _TaskQuery:
    """The task, analysed once. Scoring runs per map item (about 1,600 of them), and a
    task can be a whole workflow prompt: re-normalising it per item cost seconds."""

    def __init__(self, tokens: Sequence[str], task: str):
        self.tokens = [(token, _normalize(token)) for token in tokens]
        self.fragments = [fragment.lower() for fragment in _path_fragments(task) if fragment]
        self.normalized_task = _normalize(task)


def _rank_items(
    items: Sequence[Mapping[str, Any]],
    query: _TaskQuery,
    text_fn,
) -> List[tuple[int, Mapping[str, Any]]]:
    ranked = []
    for item in items:
        text = text_fn(item).lower()
        score = _score(text, query)
        ranked.append((score, item))
    return sorted(ranked, key=lambda pair: (-pair[0], _stable_label(pair[1])))


def _score(text: str, query: _TaskQuery) -> int:
    score = 0
    normalized_text = _normalize(text)
    for token, normalized_token in query.tokens:
        if token in text:
            score += 3
        if normalized_token and normalized_token in normalized_text:
            score += 1
    for fragment in query.fragments:
        if fragment in text:
            score += 12
    if query.normalized_task and query.normalized_task in normalized_text:
        score += 20
    return score


def _read_first(
    data: Mapping[str, Any],
    top_areas: List[Mapping[str, Any]],
    docs: List[tuple[int, Mapping[str, Any]]],
    arch: List[tuple[int, Mapping[str, Any]]],
    profile: str,
) -> List[str]:
    values: List[str] = []
    values.extend(doc.get("path", "") for score, doc in docs if score > 0)
    for _score_value, item in arch:
        values.extend(item.get("paths", []) or [])
    for area in top_areas:
        values.extend(area.get("relatedDocs", []) or [])
        if profile not in {"product_planning", "requirements_planning"}:
            values.extend(area.get("entrypoints", []) or [])
    values.extend((data.get("orientation") or {}).get("agentStartHere", []) or [])
    return _unique(values)


def _likely_edit_targets(
    top_areas: List[Mapping[str, Any]],
    symbols: List[tuple[int, Mapping[str, Any]]],
    top_area_ids: set[str],
) -> List[str]:
    values: List[str] = []
    for score, symbol in symbols:
        if score <= 0 and symbol.get("areaId") not in top_area_ids:
            continue
        if symbol.get("kind") == "test":
            continue
        values.append(str(symbol.get("path", "")))
    for area in top_areas:
        values.extend(area.get("publicContracts", []) or [])
        values.extend(area.get("entrypoints", []) or [])
    return _unique(values)


def _relevant_tests(
    top_areas: List[Mapping[str, Any]],
    tests: List[tuple[int, Mapping[str, Any]]],
    top_area_ids: set[str],
) -> List[str]:
    values: List[str] = []
    for area in top_areas:
        values.extend(area.get("relevantTests", []) or [])
    for score, test in tests:
        if score > 0:
            values.append(str(test.get("path", "")))
    return _unique(values)


def _architecture_paths(top_areas: List[Mapping[str, Any]], arch: List[tuple[int, Mapping[str, Any]]]) -> List[str]:
    values: List[str] = []
    for score, item in arch:
        if score > 0:
            values.extend(item.get("paths", []) or [])
    for area in top_areas:
        for evidence in area.get("evidence", []) or []:
            if evidence.get("kind") == "architecture":
                values.append(str(evidence.get("path", "")))
    return _unique(values)


def _constraints(data: Mapping[str, Any], top_areas: List[Mapping[str, Any]]) -> List[str]:
    values: List[str] = []
    for area in top_areas:
        values.extend(area.get("changeRules", []) or [])
        values.extend(f"Danger zone: {path}" for path in area.get("dangerZones", []) or [])
    values.extend((data.get("orientation") or {}).get("knownGotchas", []) or [])
    return _unique(values)


def _evidence(
    top_areas: List[Mapping[str, Any]],
    docs: List[tuple[int, Mapping[str, Any]]],
    arch: List[tuple[int, Mapping[str, Any]]],
    symbols: List[tuple[int, Mapping[str, Any]]],
    tests: List[tuple[int, Mapping[str, Any]]],
) -> List[Dict[str, str]]:
    evidence: List[Dict[str, str]] = []
    for area in top_areas:
        for item in area.get("evidence", []) or []:
            evidence.append({"kind": str(item.get("kind", "area")), "path": str(item.get("path", "")), "reason": str(item.get("reason", ""))})
    for score, doc in docs[:8]:
        if score > 0:
            evidence.append({"kind": "doc", "path": str(doc.get("path", "")), "reason": f"Matched task with score {score}"})
    for score, item in arch[:8]:
        if score > 0:
            for path in item.get("paths", []) or []:
                evidence.append({"kind": "architecture", "path": str(path), "reason": f"Matched task with score {score}"})
    for score, symbol in symbols[:12]:
        if score > 0:
            evidence.append({"kind": "symbol", "path": str(symbol.get("path", "")), "reason": f"Matched `{symbol.get('name', '')}`"})
    for score, test in tests[:8]:
        if score > 0:
            evidence.append({"kind": "test", "path": str(test.get("path", "")), "reason": f"Matched task with score {score}"})
    return _unique_evidence(evidence)


def _confidence(
    areas: List[tuple[int, Mapping[str, Any]]],
    docs: List[tuple[int, Mapping[str, Any]]],
    symbols: List[tuple[int, Mapping[str, Any]]],
    tests: List[tuple[int, Mapping[str, Any]]],
) -> str:
    top_area = areas[0][0] if areas else 0
    corroboration = sum(1 for ranked in [docs, symbols, tests] if ranked and ranked[0][0] > 0)
    if top_area >= 12 and corroboration >= 2:
        return "high"
    if top_area >= 6 or corroboration >= 2:
        return "medium"
    return "low"


def _search_terms(
    tokens: Sequence[str],
    symbols: List[tuple[int, Mapping[str, Any]]],
    edits: Sequence[str],
    extra_terms: Sequence[str],
) -> List[str]:
    values = list(tokens)
    for score, symbol in symbols:
        if score > 0:
            values.append(str(symbol.get("name", "")))
    for path in edits:
        name = path.rsplit("/", 1)[-1].split(".", 1)[0]
        values.append(name)
    values.extend(extra_terms)
    return _unique(value for value in values if len(value) >= 3)


def _area_text(area: Mapping[str, Any]) -> str:
    return " ".join(
        [
            str(area.get("id", "")),
            str(area.get("name", "")),
            str(area.get("purpose", "")),
            " ".join(str(value) for value in area.get("paths", []) or []),
            " ".join(str(value) for value in area.get("entrypoints", []) or []),
            " ".join(str(value) for value in area.get("relatedDocs", []) or []),
            " ".join(str(value) for value in area.get("responsibilities", []) or []),
            " ".join(str(value) for value in area.get("publicContracts", []) or []),
        ]
    )


def _doc_text(doc: Mapping[str, Any], profile_cfg: Mapping[str, Any]) -> str:
    parts = [str(doc.get(key, "")) for key in ["path", "kind", "title", "summary", "whenToRead"]]
    if doc.get("kind") in (profile_cfg.get("docKinds") or []):
        parts.extend([str(doc.get("kind", ""))] * 6)
    return " ".join(parts)


def _arch_text(item: Mapping[str, Any]) -> str:
    return " ".join(
        [
            str(item.get("name", "")),
            str(item.get("kind", "")),
            str(item.get("summary", "")),
            " ".join(str(path) for path in item.get("paths", []) or []),
        ]
    )


def _symbol_text(symbol: Mapping[str, Any]) -> str:
    return " ".join(str(symbol.get(key, "")) for key in ["name", "kind", "path", "areaId"])


def _test_text(test: Mapping[str, Any]) -> str:
    return " ".join(
        [
            str(test.get("path", "")),
            str(test.get("framework", "")),
            " ".join(str(value) for value in test.get("targetHints", []) or []),
            " ".join(str(value) for value in test.get("symbols", []) or []),
        ]
    )


def _route_id(task: str, profile: str) -> str:
    digest = hashlib.sha256(f"{profile}\n{task}".encode("utf-8")).hexdigest()[:12]
    slug = "-".join(task_tokens(task)[:6])
    profile_slug = profile.replace("_", "-")
    return f"{profile_slug}-{digest}-{slug}" if slug else f"{profile_slug}-{digest}"


def _path_fragments(task: str) -> List[str]:
    return [fragment for fragment in re.findall(r"[A-Za-z0-9_./:-]+\.[A-Za-z0-9_]+|[A-Za-z0-9_-]+/[A-Za-z0-9_./:-]+", task)]


def _stable_label(item: Mapping[str, Any]) -> str:
    return str(item.get("path") or item.get("id") or item.get("name") or "")


def _normalize(value: str) -> str:
    return "".join(ch.lower() for ch in value if ch.isalnum())


def _unique(values: Iterable[str]) -> List[str]:
    seen = set()
    result: List[str] = []
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def _unique_evidence(values: Iterable[Mapping[str, str]]) -> List[Dict[str, str]]:
    seen = set()
    result: List[Dict[str, str]] = []
    for value in values:
        key = (value.get("kind"), value.get("path"), value.get("reason"))
        if key in seen:
            continue
        seen.add(key)
        result.append(dict(value))
    return result
