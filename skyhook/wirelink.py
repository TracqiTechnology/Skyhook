"""Wire edges: the other side of an HTTP contract or a message topic, in another
repository's map.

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
``/bills/{id}``). Where a call could be a route it spells in full or one behind a
prefix (``/bills`` of a backend that serves ``/bills`` and ``/api/bills``), the
client's other calls say which (:class:`_Calls`).

Topics a repository publishes meet the topics another subscribes to
(:func:`topic_match`): segment by segment, case-sensitive, ``+`` one segment and
``#`` the rest. A match through an interpolated segment (``{}``, the user id in
``{uid}/vehicle/upsert``) is ``approximate``. A topic changes when the symbol
that publishes or subscribes to it changed, or a symbol or type it builds its
message from (:func:`_topic_reach`).
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .contracts import EFFECTS, Contracts, Finding, verdict
from .endpoints import PARAM, TOPIC_ROLES

_ENDPOINT_LIMIT = 8  # changed endpoints listed
_SITE_LIMIT = 6  # other-side sites per endpoint
_TEST_LIMIT = 3  # other-side tests per site
_WHY_LIMIT = 6  # reasons per verdict
_TYPE_DEPTH = 3  # response type -> the types it holds
_RARE_PREFIX = 10  # a client's prefix is one that at least a tenth as many calls need as its commonest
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
    """Open each ``name -> path`` peer read-only, one of an older schema this Skyhook
    reads as built (left as it is). A missing or other map becomes a note, never an error."""
    from .graphstore import READS_FROM, SCHEMA_VERSION, GraphStore, graph_db_version, reads_schema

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
        if version != str(SCHEMA_VERSION) and not reads_schema(version):
            reads = str(SCHEMA_VERSION) if READS_FROM == SCHEMA_VERSION else f"{READS_FROM} to {SCHEMA_VERSION}"
            peers.append(Peer(name, note=f"{name}: its map is from another Skyhook (graph schema {version}, "
                                         f"this one reads {reads}); rebuild it"))
            continue
        try:
            peers.append(Peer(name, store=GraphStore(str(db), read_only=True) if version == str(SCHEMA_VERSION)
                              else GraphStore.read_as_built(str(db))))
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


def named_peer(peers: Sequence[Peer], name: str) -> Peer:
    """The open peer called ``name``, or the only one whose name holds it (``web`` for
    ``billing-web``), in any case. ``ValueError`` when there is none, or several."""
    wanted = name.strip().lower()
    found = [p for p in peers if p.name.lower() == wanted] or [p for p in peers if wanted and wanted in p.name.lower()]
    if len(found) != 1:
        known = ", ".join(p.name for p in peers) or "none: pass --peer NAME=PATH or set peers in the config"
        raise ValueError(f"{name!r} is {'more than one' if found else 'not one'} of the sibling repositories ({known})")
    if found[0].store is None:
        raise ValueError(found[0].note or f"{found[0].name}: no map")
    return found[0]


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


def topic_match(published: str, subscribed: str) -> Optional[Tuple[int, bool]]:
    """How a published topic meets a subscription: ``(literal segments in
    common, approximate)``, or None when it cannot. ``+`` in the subscription
    takes any one segment and a last ``#`` the rest; an interpolated ``{}`` on
    either side takes any one segment, approximately. They must share a literal
    segment: ``{}/#`` is no subscriber of every user topic."""
    p, s = published.split("/"), subscribed.split("/")
    literals = 0
    approximate = False
    for index, theirs in enumerate(s):
        if theirs == "#" and index == len(s) - 1:
            break
        if index >= len(p):
            return None
        mine = p[index]
        if theirs == "+":
            approximate = approximate or mine in (PARAM, "+", "#")
        elif mine in (PARAM, "+", "#") or theirs == PARAM:
            approximate = True
        elif mine == theirs:
            literals += 1
        else:
            return None
    else:
        if len(p) != len(s):
            return None
    if literals == 0:
        return None
    return literals, approximate


def _topic_sites(endpoint: Mapping[str, Any], others: Sequence[Mapping[str, Any]]) -> List[Tuple[Mapping[str, Any], bool]]:
    """The other side's topics that meet ``endpoint``'s, exact ones first, then
    the most literal segments in common. Every subscriber receives a message, so
    all of them count."""
    published = endpoint["role"] == "publishes"
    scored = []
    for other in others:
        result = topic_match(endpoint["path"], other["path"]) if published else topic_match(other["path"], endpoint["path"])
        if result is not None:
            scored.append((result, other))
    scored.sort(key=lambda entry: (entry[0][1], -entry[0][0], entry[1].get("file") or "", entry[1].get("line") or 0))
    return [(other, result[1]) for result, other in scored]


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


class _Calls:
    """Which of one repository's ``served`` routes each of another's ``called``
    paths reaches.

    A client's HTTP helper may add a prefix that no call spells (``/api``). A call
    that is served as it is spelled and behind a prefix too, or that is too short to
    say (one segment), is read as the other calls of its file are, or of its
    repository when they do not say: behind the prefix when they are only served
    there, as it is spelled when they are only served so, and as both,
    approximately, when some are each."""

    def __init__(self, called: Sequence[Mapping[str, Any]], served: Sequence[Mapping[str, Any]]) -> None:
        self.called = called
        # A match lines the paths up from the end, so a call only reaches routes
        # that end in its own last segment or in a parameter.
        self._ending: Dict[str, List[Mapping[str, Any]]] = {}
        for route in served:
            self._ending.setdefault(self._end(route["path"]), []).append(route)
        self._said: Optional[Dict[Optional[str], Tuple[Counter, List[str]]]] = None
        self._routes: Dict[int, List[Tuple[Mapping[str, Any], bool]]] = {}

    @staticmethod
    def _end(path: str) -> str:
        return path.rstrip("/").rsplit("/", 1)[-1].lower()

    def _near(self, path: str) -> List[Mapping[str, Any]]:
        end = self._end(path)
        return self._ending.get(end, []) + (self._ending.get(PARAM, []) if end != PARAM else [])

    def _spelled(self, call: Mapping[str, Any]) -> Tuple[List[Tuple[Mapping[str, Any], bool]], bool]:
        """The routes ``call`` reaches by its own path, and whether it spells them in full."""
        found = best_matches(call, self._near(call["path"]), True)
        return found, bool(found) and len(_segments(found[0][0]["path"])) == len(_segments(call["path"]))

    def _behind(self, call: Mapping[str, Any]) -> Dict[str, List[Mapping[str, Any]]]:
        """The routes that ``call`` spells in full but for a literal prefix, by that
        prefix: those with the most of its own words, and no fewer than a route
        it spells in full has."""
        size = len(_segments(call["path"]))
        scored = []
        for route in self._near(call["path"]):
            segments = _segments(route["path"])
            if len(segments) < size or PARAM in segments[:-size] or not _methods_agree(call.get("method"), route.get("method")):
                continue
            result = match(call["path"], "/" + "/".join(segments[-size:]))
            if result is not None:
                scored.append((result[0][0], "/" + "/".join(segments[:-size]), route))
        most = max((words for words, _, _ in scored), default=0)
        out: Dict[str, List[Mapping[str, Any]]] = {}
        for words, prefix, route in scored:
            if words == most and prefix != "/":
                out.setdefault(prefix, []).append(route)
        return out

    def _evidence(self) -> Dict[Optional[str], Tuple[Counter, List[str]]]:
        """For each file of calls, and None for them all: how many calls are served
        only behind each prefix, and the calls served only as they are spelled."""
        said: Dict[Optional[str], Tuple[Counter, List[str]]] = {None: (Counter(), [])}
        for call in self.called:
            found, in_full = self._spelled(call)
            behind = self._behind(call) if found else {}
            if len(behind) + in_full != 1:
                continue  # served in neither way, or in more than one: it says nothing
            for place in (call.get("file"), None):
                prefixes, spelled = said.setdefault(place, (Counter(), []))
                prefixes.update(list(behind))
                spelled += [call["path"]] * in_full
        return said

    def routes(self, call: Mapping[str, Any]) -> List[Tuple[Mapping[str, Any], bool]]:
        """The routes ``call`` most likely means, best first, and whether each is approximate."""
        if id(call) not in self._routes:
            self._routes[id(call)] = self._read(call)
        return self._routes[id(call)]

    def _read(self, call: Mapping[str, Any]) -> List[Tuple[Mapping[str, Any], bool]]:
        found, in_full = self._spelled(call)
        if found and not in_full:
            return found
        behind = self._behind(call)
        if not behind:
            return found
        if self._said is None:
            self._said = self._evidence()
        prefixes, spelled = self._said.get(call.get("file"), (Counter(), []))
        its_own = bool(prefixes)
        if not its_own:
            prefixes = self._said[None][0]
        # A prefix that hardly any call needs is a chance match, and no helper's.
        added = [prefix for prefix, calls in prefixes.items() if calls * _RARE_PREFIX >= max(prefixes.values())]

        def bare(paths: Sequence[str]) -> bool:
            """Whether one of these is sent without the prefix (`/api/bills` spells it out)."""
            return any(not path.startswith(tuple(prefix + "/" for prefix in added)) for path in paths)

        answers = [(route, True) for prefix in sorted(added) for route in behind.get(prefix, ())]
        if not answers or (not its_own and bare(spelled)):
            return found
        if bare(spelled if its_own else self._said[None][1]):
            return answers + [(route, True) for route, _ in found]
        return answers

    def clients(self, route: Mapping[str, Any]) -> List[Tuple[Mapping[str, Any], bool]]:
        """The calls that reach ``route``, best first."""
        found = [(call, approximate) for call in self.called for other, approximate in self.routes(call) if other is route]
        scored = []
        for call, approximate in found:
            score = (match(call["path"], route["path"]) or ((0, 0, 0, 0), True))[0]
            scored.append((approximate, -score[0], -score[1], call.get("file") or "", call.get("line") or 0, call))
        scored.sort(key=lambda entry: entry[:5])
        return [(entry[5], entry[0]) for entry in scored]


def _cut(sites: List[Dict[str, Any]], limit: int = _SITE_LIMIT) -> Tuple[List[Dict[str, Any]], int]:
    """The sites to list, and how many are left out: the best of every repository
    first, so that one with many calls hides no other, then the next best of each."""
    turns: Dict[str, int] = {}
    order = []
    for index, site in enumerate(sites):
        turn = turns.get(site["peer"], 0)
        turns[site["peer"]] = turn + 1
        order.append((turn, index, site))
    order.sort(key=lambda entry: entry[:2])
    shown = [site for _, _, site in order[:max(limit, len(turns))]]
    return shown, len(sites) - len(shown)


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
    reaches. One walk up from the change, however many routes there are.

    A type also stands for those it extends: what holds the sealed ``EventDto`` may
    hold a changed ``VoteDto``. The other types that extend it did not change."""
    from .graphstore import TYPE_KINDS

    reached: Dict[int, Set[int]] = {i: {i} for i in changed}
    above: Set[int] = set()  # reached only as what a changed type extends
    frontier = list(reached)
    kinds = ",".join("?" * len(TYPE_KINDS))
    for _ in range(depth):
        if not frontier:
            break
        wave = frontier
        while wave:
            extended: List[int] = []
            for start in range(0, len(wave), 500):
                chunk = wave[start:start + 500]
                for kind, parent in store.conn.execute(
                    "SELECT DISTINCT src_symbol_id, resolved_symbol_id FROM calls WHERE kind='ref' AND role='super' "
                    f"AND resolved_symbol_id IS NOT NULL AND src_symbol_id IN ({','.join('?' * len(chunk))})", chunk):
                    if parent not in reached:
                        reached[parent] = set()
                        above.add(parent)
                        extended.append(parent)
                    reached[parent] |= reached[kind]
            frontier = frontier + extended
            wave = extended
        nxt: List[int] = []
        for start in range(0, len(frontier), 500):
            chunk = frontier[start:start + 500]
            marks = ",".join("?" * len(chunk))
            # A name that two types of one file share is tied to neither. (CROSS JOIN: SQLite keeps the order.)
            for holder, target, role in store.conn.execute(
                f"SELECT DISTINCT c.src_symbol_id, c.resolved_symbol_id, c.role FROM calls c JOIN symbols s ON c.src_symbol_id=s.id "
                f"WHERE c.kind='ref' AND c.resolved_symbol_id IN ({marks}) AND s.structural_kind IN ({kinds}) "
                f"UNION SELECT c.src_symbol_id, t.id, c.role FROM symbols t CROSS JOIN calls c ON c.callee_name=t.name AND c.src_file_id=t.file_id "
                f"CROSS JOIN symbols s ON c.src_symbol_id=s.id WHERE t.id IN ({marks}) AND t.structural_kind IN ({kinds}) "
                f"AND c.kind='ref' AND c.resolved_symbol_id IS NULL AND s.structural_kind IN ({kinds})",
                (*chunk, *TYPE_KINDS, *chunk, *TYPE_KINDS, *TYPE_KINDS),
            ):
                if role == "super" and target in above:
                    continue
                if holder not in reached:
                    reached[holder] = set()
                    nxt.append(holder)
                elif holder in above:
                    above.discard(holder)
                    nxt.append(holder)
                reached[holder] |= reached[target]
        frontier = nxt
    return reached


def _reshaped(store: Any, contracts: Contracts) -> Set[int]:
    """The symbols of the types whose shape changed."""
    changed = contracts.reshaped()
    by_name = _type_ids(store, sorted({name for name, _ in changed}))
    rows = store.symbol_rows({id for ids in by_name.values() for id in ids})
    return {id for id, row in rows.items() if (row["name"], row["path"]) in changed or (row["name"], "") in changed}


def _named_by(store: Any, handlers: Set[int], types: Mapping[int, Any]) -> Dict[int, List[Tuple[str, int]]]:
    """The ``types`` that each of ``handlers`` names, as a parameter's type say: ``{handler: [(name, id)]}``."""
    out: Dict[int, List[Tuple[str, int]]] = {}
    wanted = list(types)
    for start in range(0, len(wanted), 500):
        chunk = wanted[start:start + 500]
        for handler, type_id, name in store.conn.execute(
            "SELECT DISTINCT c.src_symbol_id, c.resolved_symbol_id, s.name FROM calls c JOIN symbols s ON c.resolved_symbol_id=s.id "
            f"WHERE c.kind='ref' AND c.resolved_symbol_id IN ({','.join('?' * len(chunk))}) ORDER BY s.name, s.id", chunk):
            if handler in handlers:
                out.setdefault(handler, []).append((name, type_id))
    return out


def _annotated_defs(store: Any, root: Optional[Path], hunks: Mapping[str, Sequence[int]]) -> List[int]:
    """Types whose annotations changed but sit outside their symbol's lines:
    the Kotlin grammar reads ``@JsonInclude(...)`` above a class with no other
    modifier as a separate expression."""
    from .graphstore import CONTAINER_KINDS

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
            if any((s["structuralKind"] or "") not in CONTAINER_KINDS for s in store.symbols_at(path, [number], callable_first=True)):
                continue  # already part of the function it is on: the next one is another
            row = store.conn.execute(
                "SELECT s.id FROM symbols s JOIN files f ON s.file_id=f.id WHERE f.path=? AND s.start_line > ? "
                "AND s.start_line <= ? AND s.structural_kind IS NOT 'field' ORDER BY s.start_line LIMIT 1",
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
            "WHERE s.name=? AND f.is_test=0 AND s.structural_kind IS NOT 'field' ORDER BY s.start_line LIMIT 1",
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


def _topic_reach(store: Any, anchors: Iterable[int], holders: Mapping[int, Set[int]]) -> Dict[int, Set[int]]:
    """For each symbol that publishes or subscribes to a topic, the changed
    symbols its message is built from: one it calls or names (``toJson()``, the
    ``VehicleJson`` it constructs), or a type a function it calls names
    (``onPostInsert`` -> ``toJson`` -> ``VehicleJson``). ``holders`` are the
    changed symbols and the types that hold them (:func:`_holders`)."""
    from .graphstore import TYPE_KINDS

    anchors = [a for a in dict.fromkeys(anchors) if a]
    if not anchors or not holders:
        return {}
    kinds = ",".join("?" * len(TYPE_KINDS))
    targets = list(holders)
    types: Set[int] = set()
    for start in range(0, len(targets), 500):
        chunk = targets[start:start + 500]
        marks = ",".join("?" * len(chunk))
        types |= {r[0] for r in store.conn.execute(
            f"SELECT id FROM symbols WHERE id IN ({marks}) AND structural_kind IN ({kinds})", (*chunk, *TYPE_KINDS))}

    def callees(sources: Sequence[int], calls_only: bool) -> List[Tuple[int, int]]:
        out: List[Tuple[int, int]] = []
        for start in range(0, len(sources), 500):
            chunk = sources[start:start + 500]
            marks = ",".join("?" * len(chunk))
            out.extend(store.conn.execute(
                f"SELECT DISTINCT src_symbol_id, resolved_symbol_id FROM calls WHERE src_symbol_id IN ({marks}) "
                f"AND resolved_symbol_id IS NOT NULL" + (" AND kind='call'" if calls_only else ""), chunk).fetchall())
        return out

    reach: Dict[int, Set[int]] = {}
    second: Dict[int, Set[int]] = {}  # a function an anchor calls -> the anchors that call it
    for source, target in callees(anchors, False):
        if target in holders:
            reach.setdefault(source, set()).update(holders[target])
        second.setdefault(target, set()).add(source)
    for source, target in callees(list(second), False):
        if target in types:
            for anchor in second.get(source, ()):
                reach.setdefault(anchor, set()).update(holders[target])
    return reach


def _site(endpoint: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "path": endpoint.get("handlerFile") or endpoint["file"],
        "line": endpoint.get("handlerLine") or endpoint["line"],
        "name": endpoint.get("name") or endpoint.get("handler") or "(top level)",
    }


def _label(endpoint: Mapping[str, Any]) -> str:
    if endpoint["role"] in TOPIC_ROLES:
        return f"topic {endpoint['path']}"
    return f"{endpoint.get('method') or 'ANY'} {endpoint['path']}"


def wire(store: Any, peers: Sequence[Peer], changed: Sequence[Mapping[str, Any]], reach_ids: Iterable[int],
         names: Iterable[str], hunks: Mapping[str, Sequence[int]], root: Optional[Path],
         rank: Optional[Callable[[Mapping[str, Any]], int]] = None, base: Optional[str] = None) -> Dict[str, Any]:
    """The ``wire`` part of an impact: for each changed route or call, the other
    side in the peers' maps.

    ``changed`` are the changed symbols (with ``id``), ``reach_ids`` the symbols
    inside the changed files that reach them, ``names`` the changed constants'
    and values' names (a zod schema passed as ``schema:``). ``rank`` orders the
    entries (lowest first) before they are cut, ahead of side, path and line.

    With ``base``, the ref the change is from, the routes that are gone since are
    there too (``removed``), and each route's entry says what the change does to its
    clients (``verdict`` and ``why``, see :mod:`skyhook.contracts`). ``wireScope`` is the
    same for each repository that calls one, the worst of its routes'."""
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

    contracts = Contracts.open(store, root, base) if base is not None and root is not None else None
    # A route changes when its handler changed, or a type that its response or its request holds.
    touched: List[Tuple[Dict[str, Any], List[str]]] = []
    by_name = _type_ids(store, {name for e in served for name in e["types"]})
    holders = _holders(store, ids | _reshaped(store, contracts) if contracts is not None else ids)
    takes = _named_by(store, {e["symbolId"] for e in served if e.get("symbolId")}, holders) if contracts is not None else {}
    for endpoint in served:
        via: List[str] = []
        if endpoint.get("symbolId") in ids:
            via.append(endpoint.get("name") or endpoint.get("handler") or "")
        hit: Set[int] = set()
        for name in endpoint["types"]:
            for type_id in by_name.get(name, ()):
                hit |= holders.get(type_id, set())
        for name, type_id in takes.get(endpoint.get("symbolId"), ()):
            if contracts is not None and contracts.takes(endpoint, name):
                hit |= holders[type_id]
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

    # A topic changes when the symbol that publishes or subscribes to it changed,
    # or what it builds the message from.
    topics = [e for role in TOPIC_ROLES for e in store.endpoints(role) if not e["isTest"]]
    reach = _topic_reach(store, (e.get("symbolId") for e in topics), holders) if topics else {}
    touched_topics: List[Tuple[Dict[str, Any], List[str]]] = []
    for endpoint in topics:
        via = []
        if endpoint.get("symbolId") in ids:
            via.append(endpoint.get("name") or "")
        via.extend(sorted(_symbol_names(store, reach.get(endpoint.get("symbolId"), ()))))
        if (endpoint["file"], endpoint["line"]) in changed_lines:
            via.append(endpoint.get("name") or "(new topic)")
        if via:
            touched_topics.append((endpoint, list(dict.fromkeys(v for v in via if v))))

    removed = contracts.removed(served) if contracts is not None else []
    before = [e for e in served if not contracts.is_new(e)] + removed if contracts is not None and removed else []
    touched.extend((endpoint, [endpoint["name"]] if endpoint["name"] else []) for endpoint in removed)
    scope: Dict[str, List[Finding]] = {}

    peer_sides = {}
    peer_topics: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for peer in live:
        if touched_topics:
            peer_topics[peer.name] = {role: [e for e in peer.store.endpoints(role) if not e["isTest"]]
                                      for role in TOPIC_ROLES}
        peer_served = [e for e in peer.store.endpoints("served") if not e["isTest"]]
        _resolve_handlers(peer.store, peer_served)
        peer_called_all = peer.store.endpoints("called")
        peer_sides[peer.name] = (
            peer_served,
            [e for e in peer_called_all if not e["isTest"]],
            [e for e in peer_called_all if e["isTest"]],
        )

    clients = {peer.name: _Calls(peer_sides[peer.name][1], served) for peer in live}
    clients_before = {peer.name: _Calls(peer_sides[peer.name][1], before) for peer in live} if removed else {}
    answers = {peer.name: _Calls(called, peer_sides[peer.name][0]) for peer in live}
    entries = []
    for endpoint, via in touched:
        is_route = endpoint["role"] == "served"
        gone = any(endpoint is route for route in removed)
        sites = []
        for peer in live:
            peer_called_tests = peer_sides[peer.name][2]
            if is_route:
                for other, approximate in (clients_before if gone else clients)[peer.name].clients(endpoint):
                    site = _site(other)
                    site.update(peer=peer.name, endpoint=_label(other), approximate=approximate,
                                types=_named_sites(peer.store, other["types"]),
                                tests=_peer_tests(peer, other.get("symbolId"), endpoint, peer_called_tests))
                    sites.append(site)
            else:
                for other, approximate in answers[peer.name].routes(endpoint):
                    site = _site(other)
                    site.update(peer=peer.name, endpoint=_label(other), approximate=approximate,
                                types=_type_sites(peer.store, other["types"], changed_names)[:4],
                                tests=_peer_tests(peer, other.get("symbolId"), other, peer_called_tests))
                    sites.append(site)
        if not sites:
            continue
        local = _site(endpoint)
        local["via"] = via
        shown, more = _cut(sites)
        entries.append({
            "kind": "http",
            "endpoint": _label(endpoint),
            "side": "consumers" if is_route else "producers",
            "local": local,
            "sites": shown,
            "moreSites": more,
        })
        if gone:
            entries[-1]["removed"] = True
        if contracts is not None and is_route:
            _judge(entries[-1], sites, [("breaks", f"{_label(endpoint)} is gone")] if gone
                   else contracts.route(endpoint, endpoint.get("symbolId") in ids), scope)
    for endpoint, via in touched_topics:
        published = endpoint["role"] == "publishes"
        sites = []
        for peer in live:
            others = peer_topics[peer.name]["subscribes" if published else "publishes"]
            for other, approximate in _topic_sites(endpoint, others):
                site = _site(other)
                site.update(peer=peer.name, endpoint=_label(other), approximate=approximate,
                            types=_named_sites(peer.store, other["types"]),
                            tests=_peer_tests(peer, other.get("symbolId"), other, ()))
                sites.append(site)
        if not sites:
            continue
        local = _site(endpoint)
        local["via"] = via
        shown, more = _cut(sites)
        entries.append({
            "kind": "topic",
            "endpoint": _label(endpoint),
            "side": "consumers" if published else "producers",
            "local": local,
            "sites": shown,
            "moreSites": more,
        })
        if contracts is not None and published:
            _judge(entries[-1], sites, _message(store, contracts, endpoint, ids, reach.get(endpoint.get("symbolId"), ())), scope)
    entries.sort(key=lambda e: (rank(e["local"]) if rank else 0, EFFECTS.index(e.get("verdict", "none")), e["side"],
                                e["local"]["path"], e["local"]["line"] or 0))
    entries = _merge_topics(entries)
    out["wire"] = entries[:_ENDPOINT_LIMIT]
    if len(entries) > _ENDPOINT_LIMIT:
        out["wireMore"] = len(entries) - _ENDPOINT_LIMIT

    reason = _serializer_change(root, hunks)
    if reason and served:
        reach = []
        for peer in live:
            calls = [c for c in peer_sides[peer.name][1] if clients[peer.name].routes(c)]
            if calls:
                reach.append({"peer": peer.name, "calls": len(calls),
                              "files": len({c["file"] for c in calls})})
        out["wireWide"] = {"at": reason, "routes": len(served), "peers": reach}
        for peer_reach in reach if contracts is not None else ():
            scope.setdefault(peer_reach["peer"], []).append(("check", f"{reason} changes how every response is serialized"))
    if scope:
        order = [peer.name for peer in live]
        rows = [(name, *verdict(scope[name])) for name in sorted(scope, key=order.index)]
        out["wireScope"] = [{"peer": name, "verdict": effect, "why": why[:_WHY_LIMIT], **({"moreWhy": len(why) - _WHY_LIMIT} if len(why) > _WHY_LIMIT else {})}
                            for name, effect, why in sorted(rows, key=lambda row: EFFECTS.index(row[1]))]
    return out


def _judge(entry: Dict[str, Any], sites: Sequence[Mapping[str, Any]], findings: Sequence[Finding], scope: Dict[str, List[Finding]]) -> None:
    """Say in ``entry`` what the change does to the other side, and in ``scope`` for each repository there."""
    entry["verdict"], why = verdict(findings)
    entry["why"] = why[:_WHY_LIMIT]
    for name in dict.fromkeys(site["peer"] for site in sites):
        scope.setdefault(name, []).extend(findings)


def _message(store: Any, contracts: Contracts, topic: Mapping[str, Any], ids: Set[int], built_from: Iterable[int]) -> List[Finding]:
    """What the change does to the message ``topic`` sends: what changed of the types it is built
    from, and a function that builds it is to be checked."""
    from .graphstore import TYPE_KINDS

    out: List[Finding] = []
    rows = store.symbol_rows({*built_from, *({topic["symbolId"]} if topic.get("symbolId") in ids else ())})
    for row in rows.values():
        if row["structuralKind"] in TYPE_KINDS:
            out += contracts.sent(row["name"], row["path"])
        else:
            out.append(("check", f"{row['name']} changed, which builds the message"))
    return out


def _merge_topics(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One entry per topic and side: the first (best ranked) keeps its local
    site, and ``localMore`` counts the other places here that publish or
    subscribe to the same topic (``onPostInsert`` and ``onPostUpdate`` both
    publish ``{}/vehicle/upsert``)."""
    out: List[Dict[str, Any]] = []
    first: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for entry in entries:
        if entry.get("kind") != "topic":
            out.append(entry)
            continue
        key = (entry["side"], entry["endpoint"])
        kept = first.get(key)
        if kept is None:
            first[key] = entry
            out.append(entry)
            continue
        kept["localMore"] = kept.get("localMore", 0) + 1
        kept["local"]["via"] = list(dict.fromkeys(kept["local"]["via"] + entry["local"]["via"]))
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


def unmatched(store: Any, peers: Sequence[Peer], text: str = "") -> Dict[str, Any]:
    """``graph query unmatched``: the topics published here that no peer
    subscribes to, and the ones subscribed to here that no peer publishes, one
    row per topic (its first place here, and how many more), those containing
    ``text`` when given. A topic counts as met through any match, approximate
    included: what is left has no other side among these peers."""
    notes = [peer.note for peer in peers if peer.note]
    live = [peer for peer in peers if peer.store is not None]
    out: Dict[str, Any] = {"peers": [peer.name for peer in live], "unmatched": [], "checked": 0, "wireNotes": notes}
    if not live:
        return out
    theirs = {role: [e for peer in live for e in peer.store.endpoints(role) if not e["isTest"]] for role in TOPIC_ROLES}
    rows: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for role in TOPIC_ROLES:
        other = theirs["subscribes" if role == "publishes" else "publishes"]
        for endpoint in store.endpoints(role):
            if endpoint["isTest"] or (text and text not in endpoint["path"]):
                continue
            key = (role, endpoint["path"])
            if key in rows:
                rows[key]["more"] += 1
                continue
            if _topic_sites(endpoint, other):
                rows[key] = {"more": 0, "met": True}
                continue
            site = _site(endpoint)
            rows[key] = {"role": role, "topic": endpoint["path"], **site, "more": 0, "met": False}
    out["unmatched"] = [{k: v for k, v in row.items() if k != "met"} for row in rows.values() if not row["met"]]
    out["checked"] = len(rows)
    return out


def lookup(store: Any, peers: Sequence[Peer], target: str, side: str) -> Dict[str, Any]:
    """``graph query consumers|producers TARGET``: the other side of the routes
    or calls ``TARGET`` names (a symbol, a type a response holds, a path, or
    ``topic:{uid}/vehicle/upsert``: the subscribers of a topic published here, or
    the publishers of one subscribed to here)."""
    rows = store.conn.execute(
        "SELECT s.id FROM symbols s WHERE s.name=?", (target,)
    ).fetchall()
    ids = {r[0] for r in rows}
    if target.startswith("topic:"):
        from .endpoints import normalize_topic

        text = re.sub(r"\{[^}/]*\}", "\x00", target[len("topic:"):].strip())
        wanted = normalize_topic(text) or text
        role = "publishes" if side == "consumers" else "subscribes"
        endpoints = [e for e in store.endpoints(role) if e["path"] == wanted and not e["isTest"]]
        topic_lines: Dict[str, List[int]] = {}
        for e in endpoints:
            topic_lines.setdefault(e["file"], []).append(e["line"])
        result = wire(store, peers, [], [], [], topic_lines, None)
        # Only this topic: another one published on the same line is not asked for.
        result["wire"] = [e for e in result["wire"] if e.get("kind") == "topic" and e["endpoint"] == f"topic {wanted}"]
    elif target.startswith("/"):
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
