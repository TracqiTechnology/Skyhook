"""Wire edges: the other side of an HTTP contract, in another repository's map.

Each map keeps the routes its repository serves and the paths it calls
(:mod:`skyhook.endpoints`). Given the maps of sibling repositories ("peers"),
this joins them at query time: a changed response DTO or handler names the
clients that call its route, and a changed client call names the handler and
DTO that answer it. Nothing is merged or written; a peer's ``graph.db`` is
opened read-only.

Paths are matched segment by segment from the end, so a client's own prefix
(``/api/billfold`` behind a proxy, ``api/operator`` added by its HTTP helper)
does not stop a match. A match through a ``{param}`` or across a prefix is
marked ``approximate``. A route parameter accepts a literal segment, but a
client's interpolated segment never matches a literal route segment, and a
literal route beats a parameter one (``/bills/prioritized`` over
``/bills/{id}``).
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .endpoints import PARAM

_ENDPOINT_LIMIT = 8  # changed endpoints listed
_SITE_LIMIT = 6  # other-side sites per endpoint
_TEST_LIMIT = 3  # other-side tests per site
_TYPE_DEPTH = 3  # response type -> the types it holds
# Lines that change how every response is serialized, not one type's shape.
# The JSON library itself, not a library that uses it (`jjwt-jackson`).
_SERIALIZER_DEPENDENCY = re.compile(
    r"com\.fasterxml\.jackson|jackson-(?:databind|core|annotations|module|datatype|bom)|^\s*jackson[\w-]*\s*=|"
    r"com\.google\.code\.gson|kotlinx[-.:]serialization|com\.squareup\.moshi|jakarta\.json|serde_json",
    re.IGNORECASE)
# Configuring the mapper, not naming it: `private val mapper: ObjectMapper`
# and its import change nothing.
_SERIALIZER_CODE = re.compile(
    r"\bGsonBuilder\s*\(|\bJackson2ObjectMapperBuilder\s*[.(]|"
    r"\b(JsonMapper\.builder|setSerializationInclusion|"
    r"serializationInclusion|setDefaultPropertyInclusion|defaultPropertyInclusion|serializeNulls|"
    r"setPropertyNamingStrategy|propertyNamingStrategy|setFieldNamingPolicy|setFieldNamingStrategy|"
    r"registerModule|registerKotlinModule|findAndRegisterModules|featuresToDisable|featuresToEnable|"
    r"SerializationFeature|MapperFeature|registerTypeAdapter|registerTypeAdapterFactory|"
    r"registerTypeHierarchyAdapter|setVersion|setDateFormat|excludeFieldsWithoutExposeAnnotation|"
    r"setExclusionStrategies|addSerializationExclusionStrategy|disableHtmlEscaping|"
    r"default-property-inclusion|preferred-json-mapper|property-naming-strategy)\b")
# A mapper in code serializes the routes' responses only where the app's own
# mapper is built: a configuration class, a converter, content negotiation.
# A client's private mapper for a feed it reads does not.
_APP_SERIALIZER = re.compile(
    r"@Configuration|@Bean\b|@JsonComponent|WebMvcConfigurer|HttpMessageConverter|MessageConverters|"
    r"ContentNegotiation|ObjectMapperBuilderCustomizer|JsonMapperBuilderCustomizer|:json_library")
# The function a line sits in, and what that function returns.
_KOTLIN_FUNCTION = re.compile(r"\bfun\s+(?:<[^>]*>\s*)?(?:[\w.]+\.)?\w+\s*\(")
_KOTLIN_RETURN = re.compile(r"\)\s*:\s*(?:[\w]+\.)*([A-Z]\w*)(?:<[^>]*>)?\??\s*(?:\{|=|$)", re.MULTILINE)
_JAVA_METHOD = re.compile(
    r"^\s*(?:@\w+(?:\([^)]*\))?\s+)*(?:(?:public|protected|private|static|final|synchronized)\s+)*"
    r"(?:<[^>]*>\s+)?(?:[\w]+\.)*([A-Z]\w*)(?:<[^>]*>)?\s+[a-z]\w*\s*\(")
_TYPE_START = re.compile(r"^\s*(?:[\w@]+\s+)*(?:class|object|interface|enum|record)\s+\w")
_CLIENT_TYPES = re.compile(r"^(?:\w*Client|RestTemplate|Retrofit|\w*ClientBuilder|Feign)$")


def _returns_a_client(text: Sequence[str], index: int) -> bool:
    """Whether line ``index`` sits in a function that returns an HTTP client:
    a mapper built there decodes what the app reads, not what its routes send."""
    for start in range(index, max(-1, index - 80), -1):
        line = text[start]
        if _TYPE_START.search(line):
            return False
        java = _JAVA_METHOD.search(line)
        if java:
            return bool(_CLIENT_TYPES.match(java.group(1)))
        if _KOTLIN_FUNCTION.search(line):
            signature = "\n".join(text[start:index + 1])
            returned = _KOTLIN_RETURN.search(signature)
            return bool(returned and _CLIENT_TYPES.match(returned.group(1)))
    return False


_OTHER_FORMATS = re.compile(r"\b(XmlMapper|CsvMapper|YAMLMapper|YamlMapper|CBORMapper|TomlMapper)\b")
_COMMENT = ("//", "#", "*", "/*", "<!--", "--")
# A dependency of the tests, the load tests or the benchmarks, not of the app.
_NOT_APP_CONFIGURATION = re.compile(
    r"^\s*(?:test|androidTest|gatling|integrationTest|testFixtures|jmh|kaptTest|kspTest)\w*\s*[(\s'\"]")
_BUILD_FILES = re.compile(r"(^|/)(build\.gradle(\.kts)?|pom\.xml|libs\.versions\.toml|Package\.swift)$")
_CONFIG_FILES = re.compile(r"(^|/)application[^/]*\.(properties|ya?ml)$")
# Code that can configure the serializer for the routes; a doc or a test that
# mentions ObjectMapper configures nothing.
_SOURCE_FILES = re.compile(r"\.(kt|kts|java|scala|groovy|ex|exs|ts|js|mjs|cjs|py|rb|go|cs|swift)$")


@dataclass
class Peer:
    name: str
    store: Any = None  # a read-only GraphStore, or None when it could not be opened
    note: Optional[str] = None


def peer_db(path: Path) -> Optional[Path]:
    """The ``graph.db`` a peer path names: a map directory, a Skeleton Crew map
    (``<map>/map``), or a repository with ``.skyhook/``."""
    for candidate in (path / "graph.db", path / "map" / "graph.db", path / ".skyhook" / "graph.db"):
        if candidate.is_file():
            return candidate
    return None


def open_peers(specs: Mapping[str, str], base: Optional[Path] = None) -> List[Peer]:
    """Open each ``name -> path`` peer read-only. A missing or old map becomes a
    note, never an error."""
    from .graphstore import SCHEMA_VERSION, GraphStore, graph_db_version

    peers: List[Peer] = []
    for name, raw in specs.items():
        path = Path(raw).expanduser()
        if not path.is_absolute() and base is not None:
            path = (base / path).resolve()
        db = peer_db(path)
        if db is None:
            peers.append(Peer(name, note=f"{name}: no Skyhook map there; run `skyhook init` in it"))
            continue
        try:
            version = graph_db_version(db)
        except sqlite3.Error as exc:  # not a database, or locked
            peers.append(Peer(name, note=f"{name}: could not open its map ({exc.__class__.__name__})"))
            continue
        if version != str(SCHEMA_VERSION):
            peers.append(Peer(name, note=f"{name}: its map is from another Skyhook (graph schema {version}, "
                                         f"this one reads {SCHEMA_VERSION}); rebuild it"))
            continue
        try:
            peers.append(Peer(name, store=GraphStore(str(db), read_only=True)))
        except Exception as exc:  # a locked or corrupt file
            peers.append(Peer(name, note=f"{name}: could not open its map ({exc.__class__.__name__})"))
    return peers


def close_peers(peers: Iterable[Peer]) -> None:
    for peer in peers:
        if peer.store is not None:
            try:
                peer.store.close()
            except Exception:
                pass


def parse_peer_args(values: Optional[Sequence[str]]) -> Dict[str, str]:
    """``["web=../web/.skyhook"]`` -> ``{"web": "../web/.skyhook"}``."""
    out: Dict[str, str] = {}
    for value in values or ():
        name, sep, path = value.partition("=")
        if not sep or not name.strip() or not path.strip():
            raise ValueError(f"--peer takes NAME=PATH, got {value!r}")
        out[name.strip()] = path.strip()
    return out


# --- matching ---------------------------------------------------------------------


def _segments(path: str) -> List[str]:
    return [part for part in path.split("/") if part]


def match(called: str, served: str) -> Optional[Tuple[Tuple[int, int, int, int], bool]]:
    """How well a called path reaches a served route: ``(score, approximate)``,
    or None when it cannot.

    The route may be longer than the call (the client's HTTP helper adds
    ``/api``). The call may be longer only by a base it could not resolve
    (``{}``) or by a proxy's ``/api/<service>`` prefix: ``/dashboard/vehicles/{}``
    is a page, not a call to ``/vehicles/{}``."""
    c, s = _segments(called), _segments(served)
    if not c or not s:
        return None
    result = _match_segments(c, s)
    if result is None and len(c) >= 3 and c[0].lower() == "api" and c[1] != PARAM and s[0].lower() == "api":
        result = _match_segments(["api"] + c[2:], s)  # /api/billfold/bills -> /api/bills, behind a proxy
        if result is not None:
            result = (result[0], True)
    return result


def _match_segments(c: List[str], s: List[str]) -> Optional[Tuple[Tuple[int, int, int, int], bool]]:
    held = 0  # route parameters in the part of the route the call does not spell
    if len(c) <= len(s):
        pairs, extra = list(zip(c, s[len(s) - len(c):])), len(s) - len(c)
        held = sum(1 for part in s[: len(s) - len(c)] if part == PARAM)
    else:
        prefix = c[: len(c) - len(s)]
        if not (all(part == PARAM for part in prefix) or prefix[0].lower() == "api"):
            return None
        pairs, extra = list(zip(c[len(c) - len(s):], s)), len(c) - len(s)
    literals = 0
    through_param = False
    for mine, theirs in pairs:
        if theirs == PARAM:
            through_param = through_param or mine != PARAM
            continue
        if mine == PARAM or mine.lower() != theirs.lower():
            return None
        literals += 1
    shorter = min(len(c), len(s))
    if literals == 0 or (extra and shorter < 2):
        return None
    return (literals, shorter, -extra, -held), bool(extra) or through_param


def _methods_agree(a: Optional[str], b: Optional[str]) -> bool:
    return a is None or b is None or a == b


def best_matches(endpoint: Mapping[str, Any], others: Sequence[Mapping[str, Any]], endpoint_called: bool) -> List[Tuple[Mapping[str, Any], bool]]:
    """The other side's endpoints ``endpoint`` reaches, best first. For a call,
    only the routes it most likely means: a literal route wins over a
    ``{param}`` one, and a route whose extra prefix holds no parameter wins
    over one that does."""
    scored = []
    for other in others:
        if not _methods_agree(endpoint.get("method"), other.get("method")):
            continue
        called, served = (endpoint["path"], other["path"]) if endpoint_called else (other["path"], endpoint["path"])
        result = match(called, served)
        if result is not None:
            scored.append((result[0], result[1], other))
    if not scored:
        return []
    if endpoint_called:
        # The most literal segments in common, then the fewest route
        # parameters the call never fills: `/bills/prioritized` is
        # `/api/bills/prioritized`, not `/api/clients/{id}/bills/prioritized`.
        # A literal prefix the client's helper may add (`/api/operator`) is no
        # reason to prefer one route over another.
        top = max((score[0], score[3]) for score, _, _ in scored)
        scored = [entry for entry in scored if (entry[0][0], entry[0][3]) == top]
        # A route the call spells in full beats one with a prefix the call
        # lacks: `/diagnostic/snapshots`, not `/batch/diagnostic/snapshots`.
        exact = [entry for entry in scored if entry[0][2] == 0]
        scored = exact or scored
    scored.sort(key=lambda entry: (entry[1], -entry[0][0], -entry[0][1], entry[2].get("file") or "", entry[2].get("line") or 0))
    return [(other, approximate) for _, approximate, other in scored]


def _wins_for(called: Mapping[str, Any], served_all: Sequence[Mapping[str, Any]], served: Mapping[str, Any]) -> bool:
    """Whether ``served`` is among the best routes for ``called`` among all of
    its repository's routes (a client of ``/bills/prioritized`` is not a client
    of ``/bills/{id}``)."""
    return any(other is served for other, _ in best_matches(called, served_all, True))


# --- the local side ---------------------------------------------------------------


def _resolve_handlers(store: Any, served: List[Dict[str, Any]]) -> None:
    """Bind a Phoenix route's ``Controller.action`` to the action's symbol."""
    for endpoint in served:
        if endpoint.get("symbolId") or not endpoint.get("handler") or "." not in endpoint["handler"]:
            continue
        module, action = endpoint["handler"].rsplit(".", 1)
        tail = module.rsplit(".", 1)[-1]
        row = store.conn.execute(
            "SELECT s.id, s.name, s.structural_kind, f.path, s.start_line FROM symbols s JOIN files f ON s.file_id=f.id "
            "WHERE s.name=? AND (s.scope=? OR s.scope LIKE ?) ORDER BY s.scope=? DESC, s.start_line LIMIT 1",
            (action, module, f"%{tail}", module),
        ).fetchone()
        if row is not None:
            endpoint["symbolId"], endpoint["name"] = row[0], row[1]
            endpoint["handlerFile"], endpoint["handlerLine"] = row[3], row[4]


def _type_ids(store: Any, names: Iterable[str]) -> Dict[str, List[int]]:
    from .graphstore import TYPE_KINDS

    out: Dict[str, List[int]] = {}
    wanted = [n for n in dict.fromkeys(names) if n]
    if not wanted:
        return out
    kinds = ",".join("?" * len(TYPE_KINDS))
    marks = ",".join("?" * len(wanted))
    for row in store.conn.execute(
        f"SELECT id, name FROM symbols WHERE structural_kind IN ({kinds}) AND name IN ({marks})",
        (*TYPE_KINDS, *wanted),
    ):
        out.setdefault(row[1], []).append(row[0])
    return out


def _holders(store: Any, changed: Iterable[int], depth: int = _TYPE_DEPTH) -> Dict[int, Set[int]]:
    """Each changed symbol, and each type that holds one a few levels up
    (``val rows: List<RowDto>`` holds ``RowDto``), with the changed symbols it
    reaches. One walk up from the change, however many routes there are."""
    from .graphstore import TYPE_KINDS

    reached: Dict[int, Set[int]] = {i: {i} for i in changed}
    frontier = list(reached)
    kinds = ",".join("?" * len(TYPE_KINDS))
    for _ in range(depth):
        if not frontier:
            break
        nxt: List[int] = []
        for start in range(0, len(frontier), 500):
            chunk = frontier[start:start + 500]
            marks = ",".join("?" * len(chunk))
            for holder, target in store.conn.execute(
                f"SELECT DISTINCT c.src_symbol_id, c.resolved_symbol_id FROM calls c JOIN symbols s ON c.src_symbol_id=s.id "
                f"WHERE c.kind='ref' AND c.resolved_symbol_id IN ({marks}) AND s.structural_kind IN ({kinds})",
                (*chunk, *TYPE_KINDS),
            ):
                if holder not in reached:
                    reached[holder] = set()
                    nxt.append(holder)
                reached[holder] |= reached[target]
        frontier = nxt
    return reached


def _annotated_defs(store: Any, root: Optional[Path], hunks: Mapping[str, Sequence[int]]) -> List[int]:
    """Types whose annotations changed but sit outside their symbol's lines:
    the Kotlin grammar reads ``@JsonInclude(...)`` above a class with no other
    modifier as a separate expression."""
    if root is None:
        return []
    out: List[int] = []
    for path, lines in hunks.items():
        try:
            text = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for number in lines:
            if not 1 <= number <= len(text) or not text[number - 1].lstrip().startswith("@"):
                continue
            row = store.conn.execute(
                "SELECT s.id FROM symbols s JOIN files f ON s.file_id=f.id WHERE f.path=? AND s.start_line > ? "
                "AND s.start_line <= ? ORDER BY s.start_line LIMIT 1",
                (path, number, number + 4),
            ).fetchone()
            if row is not None:
                out.append(row[0])
    return out


def _serializer_change(root: Optional[Path], hunks: Mapping[str, Sequence[int]]) -> Optional[str]:
    """``build.gradle.kts:41`` when a changed line changes how every response
    is serialized: a JSON library dependency, the mapper's configuration."""
    if root is None:
        return None
    from .scanner import is_test_path

    for path in sorted(hunks):
        build, config = bool(_BUILD_FILES.search(path)), bool(_CONFIG_FILES.search(path))
        if is_test_path(path) or "/testFixtures/" in f"/{path}" or not (build or config or _SOURCE_FILES.search(path)):
            continue
        try:
            whole = (root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not (build or config or _APP_SERIALIZER.search(whole)):
            continue
        text = whole.splitlines()
        for number in sorted(set(hunks[path])):
            if not 1 <= number <= len(text):
                continue
            line = text[number - 1]
            code = line.lstrip()
            if code.startswith(_COMMENT) or code.startswith(("@", "import ")) or _OTHER_FORMATS.search(line):
                continue
            if build and _SERIALIZER_DEPENDENCY.search(line) and not _NOT_APP_CONFIGURATION.search(line):
                return f"{path}:{number}"
            if not build and _SERIALIZER_CODE.search(line) and not _returns_a_client(text, number - 1):
                return f"{path}:{number}"
    return None


# --- the other side ---------------------------------------------------------------


def _peer_tests(peer: Peer, symbol: Optional[int], route: Mapping[str, Any],
                called_tests: Sequence[Mapping[str, Any]]) -> List[str]:
    """Tests in the peer that reach ``symbol`` (the call site's function or
    the route's handler), or that send a request to ``route`` themselves."""
    hits: Dict[str, int] = {}
    if symbol:
        frontier = [symbol]
        for weight in (3, 1):
            edges = peer.store.callers_of_ids(frontier)
            frontier = []
            for edge in edges:
                if edge["isTest"]:
                    hits[edge["path"]] = hits.get(edge["path"], 0) + weight
                elif edge.get("callerId"):
                    frontier.append(edge["callerId"])
            frontier = frontier[:100]
            if not frontier:
                break
    for test in called_tests:
        if best_matches(test, [route], True):
            hits[test["file"]] = hits.get(test["file"], 0) + 2
    return sorted(hits, key=lambda path: (-hits[path], path))[:_TEST_LIMIT]


def _named_sites(store: Any, names: Sequence[str]) -> List[Dict[str, Any]]:
    """Where the schemas and types a call names are declared in its repo;
    ``path`` None for a name declared elsewhere (a library type)."""
    out: List[Dict[str, Any]] = []
    for name in dict.fromkeys(n for n in names if n):
        row = store.conn.execute(
            "SELECT f.path, s.start_line FROM symbols s JOIN files f ON s.file_id=f.id "
            "WHERE s.name=? AND f.is_test=0 ORDER BY s.start_line LIMIT 1",
            (name,),
        ).fetchone()
        out.append({"name": name, "path": row[0] if row else None, "line": row[1] if row else None})
    return out


def _words(name: str) -> Set[str]:
    return {w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", name)} - {"dto", "json", "schema", "response"}


def _type_sites(store: Any, names: Sequence[str], like: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """Where the response types are declared, and the repo types they hold
    one level down (a page DTO's row DTO); held types whose names share the
    most words with ``like`` (the changed names) first."""
    from .graphstore import TYPE_KINDS

    wanted = [n for n in dict.fromkeys(names) if n]
    if not wanted:
        return []
    kinds = ",".join("?" * len(TYPE_KINDS))
    marks = ",".join("?" * len(wanted))
    rows = store.conn.execute(
        f"SELECT s.id, s.name, f.path, s.start_line FROM symbols s JOIN files f ON s.file_id=f.id "
        f"WHERE s.structural_kind IN ({kinds}) AND s.name IN ({marks}) AND f.is_test=0 ORDER BY f.path, s.start_line",
        (*TYPE_KINDS, *wanted),
    ).fetchall()
    out = [{"name": r[1], "path": r[2], "line": r[3]} for r in rows]
    ids = [r[0] for r in rows]
    if ids:
        marks = ",".join("?" * len(ids))
        for r in store.conn.execute(
            f"SELECT DISTINCT t.name, f.path, t.start_line FROM calls c JOIN symbols t ON c.resolved_symbol_id=t.id "
            f"JOIN files f ON t.file_id=f.id WHERE c.kind='ref' AND c.src_symbol_id IN ({marks}) "
            f"AND t.structural_kind IN ({kinds}) AND f.is_test=0 ORDER BY f.path, t.start_line",
            (*ids, *TYPE_KINDS),
        ):
            site = {"name": r[0], "path": r[1], "line": r[2]}
            if site not in out:
                out.append(site)
    wanted_words = [_words(n) for n in like]
    held = out[len(rows):]
    held.sort(key=lambda site: -max((len(_words(site["name"]) & w) for w in wanted_words), default=0))
    return out[: len(rows)] + held


def _site(endpoint: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "path": endpoint.get("handlerFile") or endpoint["file"],
        "line": endpoint.get("handlerLine") or endpoint["line"],
        "name": endpoint.get("name") or endpoint.get("handler") or "(top level)",
    }


def _label(endpoint: Mapping[str, Any]) -> str:
    return f"{endpoint.get('method') or 'ANY'} {endpoint['path']}"


def wire(store: Any, peers: Sequence[Peer], changed: Sequence[Mapping[str, Any]], reach_ids: Iterable[int],
         names: Iterable[str], hunks: Mapping[str, Sequence[int]], root: Optional[Path],
         rank: Optional[Callable[[Mapping[str, Any]], int]] = None) -> Dict[str, Any]:
    """The ``wire`` part of an impact: for each changed route or call, the other
    side in the peers' maps.

    ``changed`` are the changed symbols (with ``id``), ``reach_ids`` the symbols
    inside the changed files that reach them, ``names`` the changed constants'
    and values' names (a zod schema passed as ``schema:``). ``rank`` orders the
    entries (lowest first) before they are cut, ahead of side, path and line."""
    notes = [peer.note for peer in peers if peer.note]
    live = [peer for peer in peers if peer.store is not None]
    out: Dict[str, Any] = {"wire": [], "wireNotes": notes}
    if not live:
        return out
    ids: Set[int] = {s["id"] for s in changed if s.get("id")} | set(reach_ids) | set(_annotated_defs(store, root, hunks))
    changed_names = set(names) | {s["name"] for s in changed if s.get("name")}
    changed_lines = {(path, line) for path, lines in hunks.items() for line in lines}

    served = [e for e in store.endpoints("served") if not e["isTest"]]
    called = [e for e in store.endpoints("called") if not e["isTest"]]
    _resolve_handlers(store, served)

    # A route changes when its handler or a type its response holds changed.
    touched: List[Tuple[Dict[str, Any], List[str]]] = []
    by_name = _type_ids(store, {name for e in served for name in e["types"]})
    holders = _holders(store, ids)
    for endpoint in served:
        via: List[str] = []
        if endpoint.get("symbolId") in ids:
            via.append(endpoint.get("name") or endpoint.get("handler") or "")
        hit: Set[int] = set()
        for name in endpoint["types"]:
            for type_id in by_name.get(name, ()):
                hit |= holders.get(type_id, set())
        if hit:
            via.extend(sorted(_symbol_names(store, hit)))
        if via:
            touched.append((endpoint, list(dict.fromkeys(v for v in via if v))))
    # A call changes when the function around it, or the schema it parses with, changed.
    for endpoint in called:
        via = []
        if endpoint.get("symbolId") in ids:
            via.append(endpoint.get("name") or "")
        via.extend(sorted(set(endpoint["types"]) & changed_names))
        if (endpoint["file"], endpoint["line"]) in changed_lines:
            via.append(endpoint.get("name") or "(new call)")
        if via:
            touched.append((endpoint, list(dict.fromkeys(v for v in via if v))))

    peer_sides = {}
    for peer in live:
        peer_served = [e for e in peer.store.endpoints("served") if not e["isTest"]]
        _resolve_handlers(peer.store, peer_served)
        peer_called_all = peer.store.endpoints("called")
        peer_sides[peer.name] = (
            peer_served,
            [e for e in peer_called_all if not e["isTest"]],
            [e for e in peer_called_all if e["isTest"]],
        )

    entries = []
    for endpoint, via in touched:
        is_route = endpoint["role"] == "served"
        sites = []
        for peer in live:
            peer_served, peer_called, peer_called_tests = peer_sides[peer.name]
            if is_route:
                for other, approximate in best_matches(endpoint, peer_called, False):
                    if not _wins_for(other, served, endpoint):
                        continue
                    site = _site(other)
                    site.update(peer=peer.name, endpoint=_label(other), approximate=approximate,
                                types=_named_sites(peer.store, other["types"]),
                                tests=_peer_tests(peer, other.get("symbolId"), endpoint, peer_called_tests))
                    sites.append(site)
            else:
                for other, approximate in best_matches(endpoint, peer_served, True):
                    site = _site(other)
                    site.update(peer=peer.name, endpoint=_label(other), approximate=approximate,
                                types=_type_sites(peer.store, other["types"], changed_names)[:4],
                                tests=_peer_tests(peer, other.get("symbolId"), other, peer_called_tests))
                    sites.append(site)
        if not sites:
            continue
        local = _site(endpoint)
        local["via"] = via
        entries.append({
            "endpoint": _label(endpoint),
            "side": "consumers" if is_route else "producers",
            "local": local,
            "sites": sites[:_SITE_LIMIT],
            "moreSites": max(0, len(sites) - _SITE_LIMIT),
        })
    entries.sort(key=lambda e: (rank(e["local"]) if rank else 0, e["side"], e["local"]["path"],
                                e["local"]["line"] or 0))
    out["wire"] = entries[:_ENDPOINT_LIMIT]
    if len(entries) > _ENDPOINT_LIMIT:
        out["wireMore"] = len(entries) - _ENDPOINT_LIMIT

    reason = _serializer_change(root, hunks)
    if reason and served:
        reach = []
        for peer in live:
            _, peer_called, _ = peer_sides[peer.name]
            calls = [c for c in peer_called if best_matches(c, served, True)]
            if calls:
                reach.append({"peer": peer.name, "calls": len(calls),
                              "files": len({c["file"] for c in calls})})
        out["wireWide"] = {"at": reason, "routes": len(served), "peers": reach}
    return out


def _symbol_names(store: Any, ids: Iterable[int]) -> List[str]:
    ids = list(ids)
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return [row[0] for row in store.conn.execute(f"SELECT name FROM symbols WHERE id IN ({marks})", ids)]


def for_route(store: Any, peers: Sequence[Peer], starts: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The ``wire`` part of a route: the other side of the routes and calls in
    the regions a task likely lands on (its ``startHere``), read as if those
    regions changed. No serializer-wide summary: a route predicts where edits
    go, it has no diff of a build file or a mapper."""
    changed: List[Dict[str, Any]] = []
    hunks: Dict[str, List[int]] = {}
    regions: List[Tuple[str, int, int]] = []
    named: Dict[str, int] = {}
    for start in starts:
        lines = start.get("lines")
        if not lines or not store.file_exists(start["path"]):
            continue
        first, last = int(lines[0]), int(lines[1])
        span = list(range(first, last + 1))
        hunks.setdefault(start["path"], []).extend(span)
        symbols = store.symbols_at(start["path"], span, callable_first=True)
        for symbol in symbols:
            named.setdefault(symbol.get("name"), len(regions))
        regions.append((start["path"], first, last))
        changed.extend(symbols)

    def rank(local: Mapping[str, Any]) -> int:
        """The best start that leads to the entry: the first whose region holds
        it, or whose symbols it was reached through (``via``: a DTO it returns)."""
        line = local.get("line") or 0
        ranks = [index for index, (path, first, last) in enumerate(regions)
                 if local.get("path") == path and first <= line <= last]
        ranks += [named[name] for name in local.get("via") or () if name in named]
        return min(ranks, default=len(regions))

    try:
        return wire(store, peers, changed, [], [], hunks, None, rank=rank)
    except sqlite3.Error as exc:
        return {"wire": [], "wireNotes": [f"wire edges unavailable: {exc}"]}


def lookup(store: Any, peers: Sequence[Peer], target: str, side: str) -> Dict[str, Any]:
    """``graph query consumers|producers TARGET``: the other side of the routes
    or calls ``TARGET`` names (a symbol, a type a response holds, or a path)."""
    rows = store.conn.execute(
        "SELECT s.id FROM symbols s WHERE s.name=?", (target,)
    ).fetchall()
    ids = {r[0] for r in rows}
    if target.startswith("/"):
        from .endpoints import normalize_path

        wanted = normalize_path(target) or target
        endpoints = [e for e in store.endpoints("served" if side == "consumers" else "called") if e["path"] == wanted]
        hunks: Dict[str, List[int]] = {}
        for e in endpoints:
            hunks.setdefault(e["file"], []).append(e["line"])
        changed = [{"id": e["symbolId"], "name": e.get("name")} for e in endpoints if e.get("symbolId")]
        result = wire(store, peers, changed, [], [], hunks, None)
    else:
        result = wire(store, peers, [{"id": i, "name": target} for i in ids], [], [target], {}, None)
    wanted_side = "consumers" if side == "consumers" else "producers"
    result["wire"] = [e for e in result["wire"] if e["side"] == wanted_side]
    result.pop("wireWide", None)
    return result
