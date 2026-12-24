"""Skyhook MCP server.

Exposes the AST code graph (``.skyhook/graph.db``) as read-only MCP tools so any
MCP client (Claude Code, Cursor, Copilot, a pipeline) can query structure
instead of grep-exploring. The ``route`` tool wraps ``skyhook route`` (task ->
orientation pack); the rest mirror ``skyhook graph query`` 1:1.

Protocol for agents: for a coding task, call ``route`` FIRST to get where to start,
likely edit targets, tests, and blast radius, instead of grepping to find them.
Then reach for the graph tools before further grep-exploring. Trust precise edges
(scip/same_file/qualified/imported/same_package); a ``global`` or candidate
``resolution`` is a heuristic guess, and an empty result means verify by hand,
not that nothing is there.

Run via ``skyhook mcp`` (serves the git worktree the client started it for) or
``skyhook mcp --repo <path>``. Requires the optional ``mcp`` extra
(``pip install 'skyhook[mcp]'``, Python >= 3.10); without it, query the graph
with ``skyhook graph query`` instead.

Register with any client:
    {"mcpServers": {"skyhook": {"command": "skyhook", "args": ["mcp"]}}}
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .config import DEFAULT_MCP_MAX_CHARS


class McpUnavailable(RuntimeError):
    pass


class LazyGraphStore:
    """A read-only ``GraphStore`` whose database may still be building.

    The MCP handshake must not wait for a first-time graph build: that takes
    seconds on a large repo, and a client only waits a few seconds for a stdio
    server to connect. ``ensure`` (which returns the graph.db path, building it
    if needed) runs on a background thread once :meth:`start` is called; the
    first tool call that touches the graph waits for it.

    With ``refresh_interval`` set, ``ensure`` is called again when the graph is
    used and that many seconds have passed, so a long-lived server follows the
    working tree. :attr:`generation` goes up each time the database changed.
    """

    read_only = True

    def __init__(self, ensure: Callable[[], Path], refresh_interval: Optional[float] = None):
        self._ensure = ensure
        self._refresh_interval = refresh_interval
        self._checked_at = 0.0
        self._db_stamp: Optional[Tuple[int, int]] = None
        self.generation = 0
        self._db_path: Optional[Path] = None
        self._error: Optional[BaseException] = None
        self._store = None
        self._started = False
        # Not a daemon: if the client disconnects mid-build, the interpreter waits
        # for the build to finish instead of abandoning a half-written graph.db.
        self._thread = threading.Thread(target=self._build, name="skyhook-graph")

    def start(self) -> None:
        """Begin building in the background. Safe to call more than once."""
        if not self._started:
            self._started = True
            self._thread.start()

    def _build(self) -> None:
        try:
            self._db_path = Path(self._ensure())
        except BaseException as exc:  # surfaced to the tool call that needs the graph
            self._error = exc

    def _resolve(self):
        if self._store is None:
            self.start()
            self._thread.join()
            if self._error is not None:
                raise RuntimeError(f"skyhook graph build failed: {self._error}") from self._error
            from .graphstore import GraphStore

            # Opened here, on the thread that serves tool calls: sqlite connections
            # are bound to the thread that created them.
            self._store = GraphStore(str(self._db_path), read_only=True)
            self._db_stamp = self._stamp()
            self._checked_at = time.monotonic()
        elif self._refresh_interval is not None and time.monotonic() - self._checked_at >= self._refresh_interval:
            self._refresh()
        return self._store

    def _stamp(self) -> Optional[Tuple[int, int]]:
        try:
            info = os.stat(self._db_path)
        except OSError:
            return None
        return (info.st_mtime_ns, info.st_size)

    def _refresh(self) -> None:
        from .graphstore import GraphStore

        self._checked_at = time.monotonic()
        try:
            self._db_path = Path(self._ensure())
        except Exception:
            return  # keep serving the graph we have
        stamp = self._stamp()
        if stamp != self._db_stamp:
            self._db_stamp = stamp
            self.generation += 1
            self._store.close()
            self._store = GraphStore(str(self._db_path), read_only=True)

    def refresh(self) -> None:
        """Follow the working tree now, for an answer about the edit just made."""
        self._resolve()
        self._refresh()

    def close(self) -> None:
        if self._started:
            self._thread.join()
        if self._store is not None:
            self._store.close()
            self._store = None

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._resolve(), name)


# --- result sizing ---------------------------------------------------------------------------
#
# A client caps the size of a tool result (Claude Code: MAX_MCP_OUTPUT_TOKENS). Over
# the cap the result is not delivered: it is spilled to a file the agent then has to
# read back in chunks. Unbounded, these tools return tens of kilobytes on a real repo
# (a blast radius can exceed a megabyte), so every result is shaped and trimmed to a
# character budget, and says so when it was trimmed.

# ``mcp.maxResultChars`` from the repo's config, set by :func:`serve`.
_configured_max_chars: Optional[int] = None
# Claude Code estimates tokens from characters. In a calibration run with a
# 5,000-token cap, a 6,822-character result was accepted and a 10,798-character one
# rejected, so the boundary lies between 1.4 and 2.2 characters per token.
_CHARS_PER_TOKEN = 1.6
_MATCH_SCAN_CAP = 1000


def _positive_int(raw: Optional[str]) -> Optional[int]:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def set_result_budget(max_chars: Optional[int]) -> None:
    """Use ``max_chars`` (``mcp.maxResultChars``) as this server's budget; None restores the default."""
    global _configured_max_chars
    _configured_max_chars = max_chars if max_chars and max_chars > 0 else None


def result_budget() -> int:
    """Largest tool result, in characters, this server will return.

    ``SKYHOOK_MCP_MAX_CHARS`` sets it outright. Otherwise it is
    ``mcp.maxResultChars`` from the config (8,000 by default), lowered to the
    client's ``MAX_MCP_OUTPUT_TOKENS`` when the server inherits one: a result
    over the client's cap is not delivered at all.
    """
    explicit = _positive_int(os.environ.get("SKYHOOK_MCP_MAX_CHARS"))
    if explicit:
        return explicit
    budget = _configured_max_chars or DEFAULT_MCP_MAX_CHARS
    tokens = _positive_int(os.environ.get("MAX_MCP_OUTPUT_TOKENS"))
    if tokens:
        return min(budget, int(tokens * _CHARS_PER_TOKEN))
    return budget


def _dumps(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _fit(payload: Dict[str, Any], shrinkable: Sequence[Tuple[Dict[str, Any], str, int]]) -> str:
    """Serialize ``payload`` within the result budget.

    ``shrinkable`` names the lists that may lose trailing items, as
    ``(container, key, keep_at_least)``. While the result is over budget the list
    taking the most room is shortened, and the payload is marked ``truncated``.
    """
    budget = result_budget()
    text = _dumps(payload)
    while len(text) > budget:
        candidates = [
            (len(_dumps(container[key])), index)
            for index, (container, key, floor) in enumerate(shrinkable)
            if len(container.get(key) or []) > floor
        ]
        if not candidates:
            break
        container, key, floor = shrinkable[max(candidates)[1]]
        items = container[key]
        overshoot = len(text) - budget
        drop = freed = 0
        while len(items) - drop > floor and freed < overshoot:
            drop += 1
            freed += len(_dumps(items[-drop])) + 1
        container[key] = items[: len(items) - drop]
        payload["truncated"] = True
        text = _dumps(payload)
    if len(text) > budget:
        payload.clear()
        payload.update({"truncated": True, "error": "Result exceeds the client's tool-result limit. Narrow the request."})
        text = _dumps(payload)
    return text


def _symbol_brief(row: Mapping[str, Any], with_path: bool = True, detail: bool = False) -> Dict[str, Any]:
    out: Dict[str, Any] = {"name": row.get("name"), "kind": row.get("structuralKind") or row.get("kind") or ""}
    if with_path and row.get("path"):
        out["path"] = row["path"]
    out["line"] = row.get("startLine")
    if row.get("scope"):
        out["scope"] = row["scope"]
    if detail:
        out["endLine"] = row.get("endLine")
        out["signature"] = row.get("signature")
    return out


def _page(rows: Sequence[Any], limit: int, offset: int) -> Tuple[List[Any], int, int]:
    offset = max(0, int(offset or 0))
    limit = max(1, int(limit or 1))
    return list(rows[offset : offset + limit]), offset, limit


def _paged_result(head: Dict[str, Any], key: str, rows: Sequence[Any], total: int, offset: int) -> str:
    """``head`` + one page of ``rows`` under ``key``, with the count of everything that
    matched and, when rows were left out, the offset that continues the listing."""
    payload: Dict[str, Any] = dict(head)
    payload["total"] = total
    payload[key] = list(rows)
    payload["truncated"] = offset + len(rows) < total
    payload["nextOffset"] = total  # placeholder of the widest value, fixed up below
    fitted = _fit(payload, [(payload, key, 1)])
    if key not in payload:
        return fitted  # even one row is over budget: _fit replaced the payload with an error
    shown = len(payload[key])
    if offset + shown < total:
        payload["truncated"] = True
        payload["nextOffset"] = offset + shown
    else:
        payload.pop("nextOffset")
    return _dumps(payload)


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _edge_label(edge: Mapping[str, Any]) -> str:
    return f"{edge.get('name')} ({edge['path']})" if edge.get("path") else str(edge.get("name"))


#: Profiles whose route answers "where do I edit": they get the short pack.
EDIT_PROFILES = frozenset({"implementation", "bug_hunt", "code_review", "technical_breakdown"})

_EDIT_NOTE = (
    "Ranked by the task's words in this repo's code, comments and names. Open startHere[0] first. "
    "callers: code in other files that reaches it; check them if you change its behavior."
)


from .render import start_label  # noqa: E402  (shared with the prompt hook)


def compact_edit_route(pack: Mapping[str, Any]) -> Dict[str, Any]:
    """The short pack for an edit task: where to start (file, lines, symbols),
    a few more files, the tests that reach it, and its callers elsewhere. No
    docs lists, constraints or search terms: an agent with a starting point
    reads the code next, not the map."""
    start = list(pack.get("startHere") or [])
    shown = {entry["path"] for entry in start}
    at = pack.get("alsoLikelyAt") or {}
    also = [path for path in pack.get("likelyEditTargets") or [] if path not in shown][:4]
    out = {
        "task": _clip(pack.get("task", ""), 300),
        "profile": pack.get("profile"),
        "startHere": [start_label(entry) for entry in start],
        "alsoLikely": [f"{path}:{at[path][0]}-{at[path][1]}" if path in at else path for path in also],
        "tests": list(pack.get("relevantTests") or [])[:5],
        "callers": {key: list(value) for key, value in (pack.get("callers") or {}).items()},
        "note": _EDIT_NOTE,
    }
    if pack.get("quoted"):
        out["quoted"] = {str(q["text"]): list(q["at"]) for q in pack["quoted"]}
    return out


def compact_route(pack: Mapping[str, Any], wire: Sequence[str] = ()) -> str:
    """The route pack an MCP client receives. Edit profiles with a graph get
    :func:`compact_edit_route`; planning profiles keep the map's docs and areas.

    ``wire`` (lines, :func:`render.route_wire_lines`) is shortened with the
    rest to fit the budget; when the route and its first wire entry cannot
    both fit, the route is returned without it."""
    if wire:
        text = _compact_route(pack, list(wire))
        if "error" not in json.loads(text):
            return text
    return _compact_route(pack, [])


def _compact_route(pack: Mapping[str, Any], wire: List[str]) -> str:
    footprint = list((pack.get("footprint") or {}).get("files") or [])
    if pack.get("profile") in EDIT_PROFILES and pack.get("startHere"):
        out = compact_edit_route(pack)
        shrinkable: List[Tuple[Dict[str, Any], str, int]] = [(out, "alsoLikely", 0), (out, "tests", 2)]
        shrinkable += [(out["callers"], key, 1) for key in out["callers"]]
        if footprint:
            out["footprint"] = footprint
            shrinkable.insert(0, (out, "footprint", 20))
        if wire:
            out["wire"] = wire
            shrinkable.append((out, "wire", _first_entry_lines(wire)))
        return _fit(out, shrinkable)
    out: Dict[str, Any] = {
        "profile": pack.get("profile"),
        "confidence": pack.get("confidence"),
        "task": _clip(pack.get("task", ""), 400),
        "profileGuidance": list(pack.get("profileGuidance") or [])[:2],
        "likelyEditTargets": list(pack.get("likelyEditTargets") or []),
        "relevantTests": list(pack.get("relevantTests") or [])[:10],
        "readFirst": list(pack.get("readFirst") or [])[:8],
        "architecture": list(pack.get("architecture") or [])[:6],
        "constraints": [_clip(item, 200) for item in list(pack.get("constraints") or [])[:6]],
        "searchTerms": list(pack.get("searchTerms") or [])[:10],
    }
    shrinkable: List[Tuple[Dict[str, Any], str, int]] = [
        (out, "architecture", 2),
        (out, "readFirst", 3),
        (out, "constraints", 2),
        (out, "relevantTests", 4),
        (out, "searchTerms", 4),
    ]
    chains = []
    for chain in list(pack.get("callChains") or [])[:4]:
        entry = {
            "symbol": chain.get("symbol"),
            "callers": [_edge_label(edge) for edge in list(chain.get("callers") or [])[:6]],
            "callees": [_edge_label(edge) for edge in list(chain.get("callees") or [])[:6]],
            "approximate": bool(chain.get("approximate", True)),
        }
        chains.append(entry)
        shrinkable.append((entry, "callers", 2))
        shrinkable.append((entry, "callees", 2))
    if chains:
        out["callChains"] = chains
        shrinkable.append((out, "callChains", 1))
    blast = pack.get("blastRadius")
    if blast:
        out["blastRadius"] = {
            "target": blast.get("target"),
            "impactedFiles": list(blast.get("impactedFiles") or [])[:12],
            "approximate": bool(blast.get("approximate", True)),
        }
        shrinkable.append((out["blastRadius"], "impactedFiles", 4))
    coverage = pack.get("graphCoverage") or {}
    if coverage.get("precisionOfResolvedPct") is not None:
        out["graphPrecisionPct"] = coverage["precisionOfResolvedPct"]
    if footprint:
        out["footprint"] = footprint
        shrinkable.insert(0, (out, "footprint", 20))
    if wire:
        out["wire"] = wire
        shrinkable.append((out, "wire", _first_entry_lines(wire)))
    return _fit(out, shrinkable)


def _first_entry_lines(wire: Sequence[str]) -> int:
    """How many of ``wire``'s lines hold its title and first entry whole (the
    route or call, then its indented sites): never cut below that."""
    count = 2
    while count < len(wire) and wire[count].startswith("  "):
        count += 1
    return min(count, len(wire))


def _tool(server):
    """``server.tool()`` returning plain text only: the result is exactly the string
    we sized, not a second structured copy the client may count as well."""
    try:
        return server.tool(structured_output=False)
    except TypeError:  # older MCP SDK without structured output
        return server.tool()


#: The tools a client sees by default. Every tool's schema is in the agent's
#: prompt on every turn, so the default set is the four an edit task uses.
CORE_TOOLS = ("route", "callers_of", "impact", "affected")


def build_server(store, map_data=None, repo_root=None, tools: str = "core"):
    """Register the read-only graph tools on a FastMCP server. Returns the server.

    ``tools`` is ``"core"`` (:data:`CORE_TOOLS`) or ``"all"`` (adds find_symbol,
    search, symbols_in_file, callees_of, blast_radius, implementations, file_exists,
    graph_stats).

    ``map_data`` is the loaded ``.skyhook/map.json``; when present it enables the
    ``route`` tool (task -> orientation pack). When absent, ``route`` is still
    registered but returns a clear "run skyhook init" error, so the tool stays
    discoverable.

    Every tool returns compact JSON sized by :func:`result_budget`. A result that
    left rows out carries ``"truncated": true`` and the full ``total``.
    """
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise McpUnavailable(
            "the MCP server needs the 'mcp' extra: pip install 'skyhook[mcp]' "
            "(requires Python >= 3.10). Until then, use `skyhook graph query`."
        ) from exc

    server = FastMCP("skyhook")
    core = _tool(server)
    extra = _tool(server) if tools == "all" else (lambda fn: fn)

    @core
    def route(task: str, profile: str = "implementation", wide: bool = False) -> str:
        """Where a coding task lands: file:lines and symbols to open first, tests
        that reach them, and their callers in other files. Call it before
        grepping. `task` is the request or bug report as given. `wide`: also
        list the files a large change (a refactor, a restyle) is likely to touch."""
        data = map_data
        if data is None:
            # The repo commits no map.json: use the map generated with the graph.
            generated = getattr(store, "static_map", None)
            data = generated() if generated is not None else None
        if data is None:
            return _dumps({"error": "no Skyhook map found; run `skyhook init` first to "
                                    "generate .skyhook/map.json, then retry route."})
        from .route import build_route
        from .footprint import WIDE_FILES

        pack = build_route(data, task, profile=profile, graph=store, repo_root=repo_root,
                           wide=WIDE_FILES if wide else 0)
        return compact_route(pack, wire=_route_wire(pack))

    def _route_wire(pack: Mapping[str, Any]) -> List[str]:
        """With peers in the config, the route's other side of the wire as
        lines (`render.route_wire_lines`); none otherwise."""
        if repo_root is None or not pack.get("startHere"):
            return []
        from .config import load_config
        from .render import route_wire_lines
        from .wirelink import close_peers, for_route, open_peers

        root = Path(repo_root)
        specs = load_config(root, None).peers
        if not specs:
            return []
        peers = open_peers(specs, base=root)
        try:
            return route_wire_lines(for_route(store, peers, pack["startHere"]), entries=3, sites=2)
        finally:
            close_peers(peers)

    @extra
    def find_symbol(name: str, limit: int = 20, offset: int = 0, detail: bool = False) -> str:
        """Find symbol definitions by exact name, bare (`total`) or qualified the
        way the code writes it (`Shop.Billing.Invoice.total`, `Invoice.total`).
        The graph tools all accept both forms. Returns `results` rows of name,
        kind, path, line (and scope). `detail` adds endLine and signature. `total`
        is every match; when `truncated`, pass `nextOffset` as `offset` for more."""
        rows = store.find_symbol(name, limit=_MATCH_SCAN_CAP)
        page, offset, _limit = _page(rows, limit, offset)
        return _paged_result({"name": name}, "results", [_symbol_brief(r, detail=detail) for r in page], len(rows), offset)

    @extra
    def search(query: str, limit: int = 20, offset: int = 0, detail: bool = False) -> str:
        """Search symbol names, shortest names first. A name matches when it
        contains every word of the query, in any order and any case, so
        "retry policy" finds `retry_policy`. Returns `results` rows of name,
        kind, path, line (and scope). `detail` adds endLine and signature. `total`
        is every match; when `truncated`, narrow the query or pass `nextOffset`
        as `offset` for more."""
        rows = store.search(query, limit=_MATCH_SCAN_CAP)
        page, offset, _limit = _page(rows, limit, offset)
        return _paged_result({"query": query}, "results", [_symbol_brief(r, detail=detail) for r in page], len(rows), offset)

    @extra
    def symbols_in_file(path: str, limit: int = 200, offset: int = 0) -> str:
        """List the symbols defined in a file, in line order: name, kind, line
        (and scope). `total` is every symbol; when `truncated`, pass `nextOffset`
        as `offset` for more."""
        rows = store.symbols_in_file(path)
        page, offset, _limit = _page(rows, limit, offset)
        return _paged_result({"path": path}, "symbols", [_symbol_brief(r, with_path=False) for r in page], len(rows), offset)

    @core
    def callers_of(name: str, strict: bool = False, limit: int = 40, offset: int = 0) -> str:
        """Symbols that call or use `name`, precise edges first. Prefer this over
        grepping for the name. A row with `"kind": "ref"` names the type (as a
        parameter, property or supertype) without calling it, which is how an
        injected interface is used; "value" passes `name` on or reads it without
        a call; "field" or "reads" reads the field `name`; "event" publishes what
        the listener `name` takes; "message" sends what the GenServer clause
        `name` handles. A row with `via` calls the method
        `name` overrides or implements. Each row carries a `resolution` grade
        (scip, same_file, qualified, imported and same_package are precise; global and
        candidate are heuristic guesses); `byResolution` counts all of them.
        `strict` drops candidate edges. `total` is every caller; when `truncated`,
        pass `nextOffset` as `offset`. No callers means verify by hand, not that
        there are none."""
        edges = sorted(
            store.callers_of(name, strict=strict),
            key=lambda e: (bool(e.get("approximate", True)), str(e.get("path") or ""), e.get("line") or 0),
        )
        grades: Dict[str, int] = {}
        for edge in edges:
            grade = str(edge.get("resolution") or "unresolved")
            grades[grade] = grades.get(grade, 0) + 1
        page, offset, _limit = _page(edges, limit, offset)
        rows = []
        for e in page:
            row = {"name": e.get("name"), "path": e.get("path"), "line": e.get("line"), "resolution": e.get("resolution")}
            if e.get("kind") not in (None, "call"):
                row["kind"] = e["kind"]
            if e.get("via"):
                row["via"] = e["via"]
            rows.append(row)
        return _paged_result({"symbol": name, "byResolution": grades}, "callers", rows, len(edges), offset)

    @extra
    def callees_of(name: str, limit: int = 40, offset: int = 0) -> str:
        """Symbols/functions that `name` calls, precise edges first. Prefer this
        over reading the body to trace calls; edges carry the same `resolution`
        grades as callers_of, and a callee with no path did not resolve to a
        symbol in this repo."""
        edges = sorted(
            store.callees_of(name),
            key=lambda e: (bool(e.get("approximate", True)), str(e.get("path") or "~"), str(e.get("name"))),
        )
        page, offset, _limit = _page(edges, limit, offset)
        rows = []
        for e in page:
            row = {"name": e.get("name")}
            if e.get("path"):
                row["path"] = e["path"]
                row["resolution"] = e.get("resolution")
            rows.append(row)
        return _paged_result({"symbol": name}, "callees", rows, len(edges), offset)

    @extra
    def blast_radius(target: str, depth: int = 3, limit: int = 40) -> str:
        """Transitive reverse-call impact of a file or symbol. Ask this before a
        refactor instead of grepping for usages. Returns the impacted `files`,
        nearest first, each with its call `distance` from the target and how many
        of its symbols are impacted, plus totals (`impactedSymbols`,
        `impactedFiles`, `byDistance`). `approximate` is true only when heuristic
        (name-matched) edges contributed; see `resolutionSummary`. Coverage is not
        total, so verify wide edits."""
        result = store.blast_radius(target, depth=depth)
        per_file: Dict[str, List[int]] = {}
        by_distance: Dict[str, int] = {}
        for item in result.get("impacted") or []:
            distance = int(item.get("distance") or 0)
            by_distance[str(distance)] = by_distance.get(str(distance), 0) + 1
            entry = per_file.setdefault(str(item.get("path")), [distance, 0])
            entry[0] = min(entry[0], distance)
            entry[1] += 1
        files = sorted(
            ({"path": path, "distance": d, "symbols": n} for path, (d, n) in per_file.items()),
            key=lambda f: (f["distance"], -f["symbols"], f["path"]),
        )
        shown = files[: max(1, int(limit or 1))]
        payload: Dict[str, Any] = {
            "target": result.get("target", target),
            "approximate": bool(result.get("approximate", True)),
            "resolutionSummary": result.get("resolutionSummary"),
            "impactedSymbols": len(result.get("impacted") or []),
            "impactedFiles": len(files),
            "byDistance": dict(sorted(by_distance.items())),
            "files": shown,
            "truncated": len(shown) < len(files),
        }
        return _fit(payload, [(payload, "files", 1)])

    @extra
    def implementations(name: str, supertypes: bool = False, limit: int = 40, offset: int = 0) -> str:
        """The types that extend or implement the type `name`, or the methods that
        override or implement the method `name` (`Repository.save`), at any depth,
        nearest first. With `supertypes`, the other way: what `name` extends,
        implements or overrides. Rows carry the same `resolution` grades as
        callers_of."""
        rows = store.supertypes(name) if supertypes else store.implementations(name)
        page, offset, _limit = _page(rows, limit, offset)
        shown = [{k: r[k] for k in ("name", "scope", "path", "line", "depth", "resolution") if r.get(k) is not None}
                 for r in page]
        return _paged_result({"symbol": name}, "supertypes" if supertypes else "implementations", shown, len(rows), offset)

    @extra
    def file_exists(path: str) -> str:
        """Whether a file path exists in the indexed graph."""
        return _dumps({"path": path, "exists": store.file_exists(path)})

    @extra
    def graph_stats() -> str:
        """Coverage stats for the graph (files, symbols, calls, resolved %)."""
        return _dumps(store.stats())

    @core
    def impact() -> str:
        """What your uncommitted change reaches: the functions it touches, code in
        other files that calls them, the tests that exercise them, and the files
        that usually change with the ones you changed (alsoChange). With peers in
        the config, also the other side of each changed HTTP route or call (wire),
        first whether the change can break each repository there."""
        if repo_root is None:
            return _dumps({"error": "impact needs the repository root; start the server with --repo."})
        from .config import load_config
        from .footprint import next_files
        from .impact import diff_hunks, diff_impact, render_wire
        from .wirelink import close_peers, open_peers

        root = Path(repo_root)
        specs = load_config(root, None).peers
        peers = open_peers(specs, base=root) if specs else None
        try:
            hunks = diff_hunks(root)
            result = diff_impact(store, hunks, root, peers=peers, base="HEAD")
        finally:
            close_peers(peers or ())
        out = {
            "changed": [f"{c['path']}:{c['lines'][0]} {c['name']}" for c in result["changed"]],
            "callers": [f"{c['path']}:{c['line'] or '?'} {c['name']} -> {c['reaches']}" for c in result["callers"]],
            "tests": result["tests"],
            "alsoChange": next_files(store, root, list(hunks)),
        }
        wire_text = render_wire(result) if peers is not None else ""
        if wire_text:
            out["wire"] = wire_text.splitlines()
        shrink = [(out, "alsoChange", 5), (out, "callers", 3), (out, "changed", 3)]
        if "wire" in out:
            shrink.append((out, "wire", 6))
        return _fit(out, shrink)

    @core
    def affected(base: str = "") -> str:
        """What to build and which tests to run to verify your change: the working
        tree against the default branch, or against `base`. Call it when an edit is
        done, instead of running a whole suite; `run` does all of it. No build means
        running the tests compiles everything. `untested`: changed code no test was
        found for."""
        import shlex

        from . import affected as affected_

        if repo_root is None:
            return _dumps({"error": "affected needs the repository root; start the server with --repo."})
        root = Path(repo_root)
        try:
            commit, described = affected_.find_base(root, base or None)
            changes = affected_.change_set(root, commit)
        except affected_.NoBase as error:
            return _dumps({"error": str(error)})
        usable, warning = store, ""
        try:
            if changes and hasattr(store, "refresh"):
                store.refresh()
        except Exception as error:  # no map: whole suites
            usable, warning = None, str(error)
        result = affected_.affected(root, usable, commit, changes)
        out: Dict[str, Any] = {"changed": len(changes), "since": f"{commit[:9]}, {described}"}
        if any(p["build_commands"] or p["test_commands"] for p in result["projects"]):
            out["run"] = "skyhook affected --run" + (f" --base {shlex.quote(base)}" if base else "")
        if warning:
            out["warning"] = warning
        out["projects"] = []
        shrink = []
        for project in result["projects"]:
            row = {key: project[key] for key in ("tool", "root", "scope", "reason") if project[key]}
            for key in ("build", "test"):
                shown = [shlex.join(command) for command in project[f"{key}_commands"]]
                if shown:
                    row[key] = shown if len(shown[0]) <= 1500 else ["too long to show; use `run`"]
            if not project["known"]:
                row["note"] = "build and run these yourself: the scheme and the device are yours to choose"
            row["testFiles"] = f"{len(project['tests'])} of {project['total']}"
            if project["scope"] != "all":
                row["tests"] = [f"{t['path']} ({t['why']})" for t in project["tests"]]
                shrink.append((row, "tests", 3))
            out["projects"].append(row)
        if result["untested"]:
            out["untested"] = result["untested"]
            shrink.append((out, "untested", 5))
        return _fit(out, shrink)

    return server


def serve(
    graph: Union[Path, str, Callable[[], Path]],
    out_dir: Path | None = None,
    refresh_interval: Optional[float] = None,
    repo_root: Path | None = None,
    max_result_chars: Optional[int] = None,
    tools: str = "core",
) -> None:
    """Run a stdio MCP server over the graph. Blocks until closed.

    ``graph`` is the graph.db path, or a callable that returns it once the graph
    is ready (building or refreshing it as needed); the callable runs in the
    background so the server can answer the client's handshake immediately, and
    again every ``refresh_interval`` seconds of use when that is set.

    ``out_dir`` (the ``.skyhook`` directory) is used to load ``map.json`` for the
    ``route`` tool; without one, ``route`` uses the map generated with the graph.

    ``max_result_chars`` is the result budget (``mcp.maxResultChars``).
    """
    set_result_budget(max_result_chars)
    store = LazyGraphStore(
        graph if callable(graph) else (lambda: Path(graph)), refresh_interval=refresh_interval
    )
    map_data = None
    if out_dir is not None:
        try:
            from .artifacts import load_existing_map
            from .workspace import load_map

            # With the repo root known, the committed map loses its dead paths.
            map_data = load_map(repo_root, out_dir) if repo_root is not None else load_existing_map(out_dir)
        except Exception:
            map_data = None
    server = build_server(store, map_data=map_data, repo_root=repo_root, tools=tools)  # raises McpUnavailable before any build work
    store.start()
    server.run()
