"""HTTP endpoints a file serves or calls, and message topics it publishes or
subscribes to: the anchors of wire edges.

A change to a response DTO breaks a client in another repository, and nothing
in one repository's call graph says so. The endpoint path is the one thing both
sides spell out, so each file's served routes and called paths are kept beside
its symbols and joined across repositories at query time (:mod:`skyhook.wirelink`).

Served routes come from Spring mapping annotations (Kotlin, Java) and Phoenix
router macros (Elixir); called paths from string literals passed to a call,
from path segment lists (``listOf("api", "bills", id)``) and from string
constants that hold a path, in TypeScript, JavaScript, Kotlin, Swift and Java.
Every path is normalised the same way: parameters and interpolations become
``{}``, the query string and any scheme and host are dropped, and an
interpolated same-file string constant is substituted (``"$CALENDAR/meetings"``).

Message topics (MQTT and the like: ``{uid}/vehicle/upsert``, ``sync/catalog/#``)
are strings passed to a call, or held in a symbol, whose name says publish or
subscribe (:class:`TopicNames`, configured as ``wire.topics``). Interpolations
become ``{}``, a leading one included. A string with a leading ``/`` is an HTTP
path, never a topic, and a topic a publish or subscribe call takes is not also an
HTTP call.

Extraction is best effort and never raises: a file it cannot read has no
endpoints.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

PARAM = "{}"

_SPRING_MAPPINGS = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "PatchMapping": "PATCH",
    "DeleteMapping": "DELETE",
    "RequestMapping": None,
}
_PHOENIX_VERBS = {"get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH", "delete": "DELETE",
                  "head": "HEAD", "options": "OPTIONS"}
_HTTP_VERBS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
# Phoenix `resources`: each action's verbs and path below the resource.
_RESOURCE_ACTIONS = {
    "index": [("GET", "")], "new": [("GET", "new")], "edit": [("GET", ":id/edit")], "show": [("GET", ":id")],
    "create": [("POST", "")], "update": [("PATCH", ":id"), ("PUT", ":id")], "delete": [("DELETE", ":id")],
}
# `resources "/profile", ProfileController, singleton: true`: no index, no id.
_SINGLETON_ACTIONS = {
    "new": [("GET", "new")], "edit": [("GET", "edit")], "show": [("GET", "")], "create": [("POST", "")],
    "update": [("PATCH", ""), ("PUT", "")], "delete": [("DELETE", "")],
}


def _action_list(options: str, key: str) -> Optional[set]:
    """The actions in `only: [:index, :show]` or `only: ~w(index show)a`, or None."""
    match = re.search(key + r":\s*(\[[^\]]*\]|~w[(\[{<|/\"'][^)\]}>|/\"']*[)\]}>|/\"']a?)", options)
    if match is None:
        return None
    text = match.group(1)
    if text.startswith("["):
        return set(re.findall(r":(\w+)", text))
    body = text[3:-2] if text.endswith("a") else text[3:-1]  # inside the delimiters, without the `a` modifier
    return set(re.findall(r"\w+", body))
# The first segment of a MIME type, or of a Unix system directory no API
# names its routes after. `users`, `system` and `private` are API roots too.
_NOT_API = {"application", "text", "image", "audio", "video", "multipart", "font", "usr", "tmp", "etc", "bin", "proc"}
_SEGMENT = re.compile(r"^[A-Za-z0-9_\-.~{}]+$")
_LITERAL_NODES = {
    "TypeScript": ("string", "template_string"),
    "JavaScript": ("string", "template_string"),
    "Kotlin": ("string_literal",),
    "Swift": ("line_string_literal",),
    "Java": ("string_literal",),
}
# The nodes extraction looks at, found by tree-sitter rather than a walk in
# Python: string literals (lit), arrays and list calls that may be path
# segments (seg), identifiers passed as arguments (arg), declarations (decl).
_CAPTURES = {
    "TypeScript": "(string) @lit (template_string) @lit (array) @seg (arguments (identifier) @arg) "
                  "(arguments (member_expression) @arg) (variable_declarator) @decl",
    "Kotlin": "(string_literal) @lit (call_expression . (identifier) @fn) @seg (value_argument (identifier) @arg) "
              "(value_argument (navigation_expression) @arg) (property_declaration) @decl",
    "Swift": "(line_string_literal) @lit (array_literal) @seg (value_argument (simple_identifier) @arg) "
             "(value_argument (navigation_expression) @arg) (property_declaration) @decl",
    "Java": "(string_literal) @lit (argument_list (identifier) @arg) (variable_declarator) @decl",
}
_CAPTURES["JavaScript"] = _CAPTURES["TypeScript"]
_CALL_NODES = {"call_expression", "method_invocation", "object_creation_expression", "new_expression"}
_ANNOTATION_NODES = {"annotation", "marker_annotation", "annotated_expression", "modifiers"}
_IMPORT_NODES = {"import_statement", "import_header", "import_declaration", "export_statement_from"}
_ENDPOINTS_CAP = 2000
_PATH_LABELS = {"path", "url", "endpoint", "route"}
_SCHEMA_KEYS = {"schema", "responseSchema", "item", "itemSchema"}
# Calls that take a path but never send a request: navigation, string tests,
# the file system.
_NOT_REQUESTS = {
    "push", "replace", "redirect", "permanentRedirect", "navigate", "prefetch", "revalidatePath",
    "revalidateTag", "goto", "startsWith", "endsWith", "includes", "match", "matches", "test", "join",
    "resolve", "relative", "readFile", "readFileSync", "writeFile", "writeFileSync", "existsSync",
    "require", "describe", "it", "split", "indexOf", "lastIndexOf", "replaceAll", "contains",
    "hasPrefix", "hasSuffix", "removePrefix", "removeSuffix", "substringAfter", "substringBefore",
    "File", "Path", "URL", "openURL", "log", "debug", "info", "warn", "error", "print", "println",
    # Server-side path rules: security matchers, interceptors, CORS, static resources.
    "requestMatchers", "antMatchers", "mvcMatchers", "regexMatchers", "securityMatcher", "securityMatchers",
    "addPathPatterns", "excludePathPatterns", "addMapping", "addResourceHandler", "addResourceLocations",
    "pathMatchers", "ignoring",
}


@dataclass(frozen=True)
class TopicNames:
    """Names, as case-sensitive globs, that mark a string as a topic published or
    subscribed to: the call it is passed to (``client.publish(...)``), or a symbol
    it sits in (``MqttTopicRegistry``, ``userTopics``)."""

    publish: Tuple[str, ...] = ("publish", "publish*")
    subscribe: Tuple[str, ...] = ("subscribe", "*Topic*", "*Mqtt*")

    def role(self, names: Sequence[str]) -> Optional[str]:
        """``publishes`` or ``subscribes`` for the first of ``names`` (the callee,
        then the enclosing symbols from the innermost out) that matches, publish
        before subscribe; None if none does."""
        for name in names:
            role, _exact = self.match(name)
            if role is not None:
                return role
        return None

    def match(self, name: str) -> Tuple[Optional[str], bool]:
        """The role ``name`` gives, publish before subscribe, and whether a name
        without a wildcard gave it (``publish``, not ``*Mqtt*``): only such a
        call says for sure that it takes a topic."""
        if not name:
            return None, False
        for role, patterns in (("publishes", self.publish), ("subscribes", self.subscribe)):
            hits = [pattern for pattern in patterns if fnmatch.fnmatchcase(name, pattern)]
            if hits:
                return role, any(not any(c in pattern for c in "*?[") for pattern in hits)
        return None, False


DEFAULT_TOPICS = TopicNames()
TOPIC_ROLES = ("publishes", "subscribes")


@dataclass
class Endpoint:
    role: str  # "served" or "called"; for a topic, "publishes" or "subscribes"
    method: Optional[str]
    path: str  # normalised: "/api/bills/{}"
    line: int
    enclosing: Optional[str] = None  # the def around it: a handler, a calling function, a client type
    handler: Optional[str] = None  # a Phoenix route's "Controller.action"
    types: List[str] = field(default_factory=list)  # response types, schemas named at the call


def _text(node, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _named(node) -> List:
    return [child for child in node.children if child.is_named]


# --- normalisation ------------------------------------------------------------

_INTERP_TS = re.compile(r"\$\{([^{}]*)\}")
_INTERP_KT = re.compile(r"\$\{([^{}]*)\}|\$([A-Za-z_]\w*)")
_INTERP_SWIFT = re.compile(r"\\\(([^()]*(?:\([^()]*\)[^()]*)*)\)")
_IDENT_TAIL = re.compile(r"(?:^|\.)([A-Za-z_]\w*)\s*$")
_NAME_REF = re.compile(r"^(?:[A-Za-z_]\w*\.)?[A-Za-z_]\w*$")  # `PATH`, `Paths.PLANS`, `Self.path`


def _substitute(raw: str, pattern: re.Pattern, lookup: Callable[[str], Optional[str]]) -> Tuple[str, bool]:
    """Replace interpolations with the same-file constant they name, else ``{}``.
    Also says whether the text starts with an unresolved interpolation (a base URL)."""
    leading_unresolved = False

    def repl(match: re.Match) -> str:
        nonlocal leading_unresolved
        expr = (next((g for g in match.groups() if g is not None), "") or "").strip()
        value = lookup(expr) if _NAME_REF.match(expr) else None
        if value is not None:
            return value
        if match.start() == 0:
            leading_unresolved = True
        return "\x00"

    out = pattern.sub(repl, raw)
    return out, leading_unresolved


def normalize_path(text: str, *, leading_base: bool = False) -> Optional[str]:
    """``/api/bills/{}`` for a route or a called path, or None when it is not one.

    ``\\x00`` marks an interpolation; ``leading_base`` says the text starts with
    one that is a base URL to drop (``"$baseUrl/catalog"``)."""
    text = text.strip()
    if not text:
        return None
    if re.match(r"^[a-z][a-z0-9+.-]*://", text):
        text = re.sub(r"^[a-z][a-z0-9+.-]*://[^/]*", "", text)
    if leading_base and text.startswith("\x00"):
        text = text[1:]
    text = re.split(r"[?#]", text, maxsplit=1)[0]
    segments = []
    for part in text.split("/"):
        if not part:
            continue
        part = re.sub(r"\{[^}]*\}", "\x00", part)  # Spring {billId}, {id:\d+}
        if part.startswith(":") or part.startswith("*"):  # Phoenix :id, *path
            part = "\x00"
        segments.append(part)
    cleaned: List[str] = []
    for index, part in enumerate(segments):
        if "\x00" in part:
            literal = part.replace("\x00", "")
            last = index == len(segments) - 1
            if part.endswith("\x00") and literal and last:
                part = literal  # "/activities${query}": the query string is appended
            else:
                part = PARAM
        if not _SEGMENT.match(part):
            return None
        cleaned.append(part)
    if not cleaned or all(part == PARAM for part in cleaned):
        return None
    if cleaned[0].lower() in _NOT_API:
        return None
    return "/" + "/".join(cleaned)


_TOPIC_SEGMENT = re.compile(r"^[A-Za-z0-9_.~:@-]+$")
_TOPIC_WILDCARDS = {PARAM, "+", "#"}


def normalize_topic(text: str) -> Optional[str]:
    """``{}/vehicle/upsert`` for a message topic or subscription filter, or None
    when ``text`` is not one.

    ``\\x00`` marks an interpolation, which becomes ``{}`` wherever it is. ``+``
    and a last ``#`` are MQTT wildcards, and a shared subscription's
    ``$share/<group>/`` is dropped. A topic has two segments or more, one of them
    literal, and no leading ``/``, scheme or space."""
    if not text or text.startswith("/") or "://" in text or any(char.isspace() for char in text):
        return None
    parts = text.split("/")
    if parts[0] == "$share" and len(parts) > 3:
        parts = parts[2:]  # a shared subscription: `$share/<group>/<filter>`
    if len(parts) < 2:
        return None
    out: List[str] = []
    for index, part in enumerate(parts):
        if not part:
            return None
        if "\x00" in part:
            out.append(PARAM)
        elif part == "+" or (part == "#" and index == len(parts) - 1):
            out.append(part)
        elif _TOPIC_SEGMENT.match(part):
            out.append(part)
        else:
            return None
    if all(part in _TOPIC_WILDCARDS for part in out) or out[0].lower() in _NOT_API:
        return None
    return "/".join(out)


def _join(prefix: str, path: str) -> str:
    return "/" + "/".join(part for part in (prefix.strip("/"), path.strip("/")) if part)


# --- string literals ----------------------------------------------------------


def _literal_raw(node, source: bytes, language: str) -> Optional[str]:
    raw = _text(node, source)
    if language in ("TypeScript", "JavaScript"):
        if len(raw) >= 2 and raw[0] in "'\"`" and raw[-1] == raw[0]:
            return raw[1:-1]
        return None
    if raw.startswith('"""') or raw.startswith("#"):
        return None  # raw and multi-line strings are text, not paths
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        return raw[1:-1]
    return None


def _interp_pattern(language: str) -> Optional[re.Pattern]:
    if language in ("TypeScript", "JavaScript"):
        return _INTERP_TS
    if language == "Kotlin":
        return _INTERP_KT
    if language == "Swift":
        return _INTERP_SWIFT
    return None


def _string_value(node, source: bytes, language: str, constants: "_Constants") -> Optional[Tuple[str, bool]]:
    """The literal's text with interpolations marked, and whether it starts with one."""
    raw = _literal_raw(node, source, language)
    if raw is None:
        return None
    pattern = _interp_pattern(language)
    if pattern is None:
        return raw, False
    if language in ("TypeScript", "JavaScript") and _text(node, source)[:1] != "`":
        return raw, False
    return _substitute(raw, pattern, lambda name: constants.lookup(name, node))


def _walk(node) -> Iterable:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _ancestors(node, limit: int = 8) -> List:
    out = []
    current = node.parent
    while current is not None and len(out) < limit:
        out.append(current)
        current = current.parent
    return out


def _captures(root, language: str, ext: str) -> Dict[str, List]:
    """``{capture: [nodes]}`` in source order, parents before their children."""
    from . import grammars

    out: Dict[str, List] = {"lit": [], "seg": [], "arg": [], "decl": []}
    query = grammars.compile_query(language, _CAPTURES[language], ext)
    seen: set = set()
    for _pattern, caps in grammars.run_matches(query, root):
        for name, nodes in caps.items():
            if name not in out:
                continue
            for node in nodes:
                key = (name, node.start_byte, node.end_byte, node.type)
                if key not in seen:
                    seen.add(key)
                    out[name].append(node)
    for nodes in out.values():
        nodes.sort(key=lambda n: (n.start_byte, -n.end_byte))
    return out


_FUNCTION_NODES = {"function_declaration", "method_definition", "arrow_function", "function_expression", "function",
                   "lambda_literal", "method_declaration", "constructor_declaration", "lambda_expression",
                   "closure_expression", "generator_function_declaration", "anonymous_function"}
_TYPE_NODES = {"class_declaration", "object_declaration", "interface_declaration", "enum_declaration",
               "record_declaration", "protocol_declaration", "class", "abstract_class_declaration"}
_SELF = {"Self", "self", "this", "Companion"}


class _Constants:
    """Same-file string constants, each visible where its language would see
    it: a function's own inside that function, a class's (or its companion
    object's) inside that class, a file's everywhere. Elsewhere a class's
    constant is reached only by its qualified name (`Paths.PLANS`), and a
    parameter of the same name hides a constant (`fun call(path: String)`)."""

    def __init__(self, source: bytes) -> None:
        self._source = source
        self._by_name: Dict[str, List[Tuple[int, int, Optional[str], str]]] = {}

    def add(self, name: str, scope: Tuple[int, int, Optional[str]], value: str) -> None:
        self._by_name.setdefault(name, []).append((scope[0], scope[1], scope[2], value))

    def lookup(self, reference: str, node) -> Optional[str]:
        owner, _, name = reference.rpartition(".")
        entries = self._by_name.get(name, ())
        if owner and owner not in _SELF:
            for _start, _end, entry_owner, value in entries:
                if entry_owner == owner:
                    return value
            return None
        at = node.start_byte
        best: Optional[Tuple[int, int, Optional[str], str]] = None
        for entry in entries:
            if entry[0] <= at < entry[1] and (best is None or entry[1] - entry[0] < best[1] - best[0]):
                best = entry
        if best is None or (not owner and self._shadowed(name, node, best[0])):
            return None
        return best[3]

    def _shadowed(self, name: str, node, scope_start: int) -> bool:
        current = node.parent
        while current is not None and current.start_byte > scope_start:
            if current.type in _FUNCTION_NODES and name in _parameter_names(current, self._source):
                return True
            current = current.parent
        return False


def _parameter_names(function, source: bytes) -> set:
    names: set = set()
    single = function.child_by_field_name("parameter")  # `x => fetch(x)`
    if single is not None:
        names.add(_text(single, source))
    for child in function.children:
        if "parameter" in child.type:
            for node in _walk(child):
                if node.type in ("identifier", "simple_identifier"):
                    names.add(_text(node, source))
    return names


def _type_name(node, source: bytes) -> Optional[str]:
    name = node.child_by_field_name("name")
    if name is None:
        name = next((c for c in node.children if c.type in ("identifier", "type_identifier", "simple_identifier")), None)
    return _text(name, source) if name is not None else None


def _scope(node, source: bytes) -> Tuple[int, int, Optional[str]]:
    """Where a declaration is visible, and the type that owns it (None in a
    function or at the top of the file)."""
    current = node.parent
    while current is not None:
        if current.type in _FUNCTION_NODES:
            return current.start_byte, current.end_byte, None
        if current.type in _TYPE_NODES:
            return current.start_byte, current.end_byte, _type_name(current, source)
        current = current.parent
    return 0, 1 << 62, None


def _constants(decls: Sequence, source: bytes, language: str) -> _Constants:
    """Same-file string constants: ``const val CALENDAR = "/api/calendar"``,
    ``static let path = "/api/clients"``, ``const PREFIX = "/x"``."""
    out = _Constants(source)
    literal_types = _LITERAL_NODES.get(language, ())
    for node in decls:
        name = value = None
        if language in ("TypeScript", "JavaScript") and node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            value = node.child_by_field_name("value")
            name = _text(name_node, source) if name_node is not None and name_node.type == "identifier" else None
        elif language in ("Kotlin", "Swift") and node.type == "property_declaration":
            named = _named(node)
            for child in named:
                if child.type in ("variable_declaration", "pattern") and name is None:
                    ident = next((c for c in _walk(child) if c.type in ("identifier", "simple_identifier")), None)
                    name = _text(ident, source) if ident is not None else None
                if child.type in literal_types:
                    value = child
        elif language == "Java" and node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            value = node.child_by_field_name("value")
            name = _text(name_node, source) if name_node is not None else None
        if not name or value is None or value.type not in literal_types:
            continue
        raw = _literal_raw(value, source, language)
        if raw is None or any(mark in raw for mark in ("${", "\\(")) or ("$" in raw and language == "Kotlin"):
            continue
        out.add(name, _scope(node, source), raw)
    return out


# --- called paths ---------------------------------------------------------------


def _call_of(node) -> Optional[object]:
    """The call a literal is an argument of, within a few levels."""
    for ancestor in _ancestors(node, 5):
        if ancestor.type in _CALL_NODES:
            return ancestor
        if ancestor.type in ("statement_block", "block", "function_body", "class_body", "statements",
                             "lambda_literal", "arrow_function", "lexical_declaration", "property_declaration"):
            return None
    return None


_CALLEE_TAIL = re.compile(r"([A-Za-z_]\w*)\s*(?:<[^()]*>)?\s*$")
_BODIES = {"lambda_literal", "arrow_function", "function_expression", "statement_block", "function_body",
           "lambda_expression", "closure_expression", "block"}


def _callee_name(call, source: bytes) -> str:
    target = call.child_by_field_name("function") or call.child_by_field_name("name") or (call.children[0] if call.children else None)
    if target is None:
        return ""
    # Only the tail names the callee; a chained receiver can be the whole file.
    text = source[max(target.start_byte, target.end_byte - 160) : target.end_byte].decode("utf-8", "replace")
    match = _CALLEE_TAIL.search(text)
    return match.group(1) if match else ""


def _arguments(call, depth: int = 3) -> Iterable:
    """The call's argument nodes, a few levels down (an options object's
    pairs), never into a lambda's body: bounded work per call."""
    stack = [(child, 0) for child in call.children if child.type in ("arguments", "value_arguments", "call_suffix",
                                                                     "argument_list", "type_arguments")]
    while stack:
        node, level = stack.pop()
        yield node
        if level < depth:
            stack.extend((child, level + 1) for child in node.children if child.type not in _BODIES)


def _argument_label(node, source: bytes) -> Optional[str]:
    """``path`` in ``send(path: "...")``, ``request(path = "...")`` or ``{ path: "..." }``."""
    parent = node.parent
    if parent is None:
        return None
    if parent.type == "value_argument":
        label = next((c for c in parent.children if c.type in ("value_argument_label", "simple_identifier", "identifier")
                      and c.end_byte <= node.start_byte), None)
        return _text(label, source).strip() if label is not None else None
    if parent.type == "pair":
        key = parent.child_by_field_name("key")
        return _text(key, source) if key is not None else None
    return None


def _method_from_call(call, source: bytes, language: str) -> Optional[str]:
    name = _callee_name(call, source)
    for verb in ("get", "post", "put", "patch", "delete"):
        if name.lower() == verb or (name.startswith(verb) and len(name) > len(verb)
                                    and (name[len(verb)].isupper() or name[len(verb)] == "_")):
            return verb.upper()
    for child in _arguments(call):
        if child.type in _LITERAL_NODES.get(language, ()):
            raw = _literal_raw(child, source, language)
            if raw and raw.upper() in _HTTP_VERBS and raw.isupper():
                return raw.upper()
        if child.type in ("navigation_expression", "member_expression", "simple_identifier", "identifier",
                          "property_identifier", "navigation_suffix"):
            text = _text(child, source)
            match = re.search(r"(?:^|\.)(get|post|put|patch|delete)$", text, re.IGNORECASE)  # HttpMethod.Post
            if match and child.parent is not None and child.parent.type in ("value_argument", "pair", "arguments", "value_arguments"):
                return match.group(1).upper()
    return None


def _call_types(call, source: bytes) -> List[str]:
    """Type arguments of the call and the schema passed as ``schema:`` (or
    ``item:``, a paged call's row schema)."""
    out: List[str] = []
    for child in call.children:
        if child.type == "type_arguments":
            out.extend(re.findall(r"\b([A-Z]\w*)", _text(child, source)))
    for child in _arguments(call):
        if child.type == "pair":
            key = child.child_by_field_name("key")
            value = child.child_by_field_name("value")
            if key is not None and value is not None and _text(key, source) in _SCHEMA_KEYS:
                match = re.search(r"([A-Za-z_]\w*)\s*$", _text(value, source))
                if match:
                    out.append(match.group(1))
    return list(dict.fromkeys(out))


def _declared_type(call, source: bytes) -> List[str]:
    """``[ClientBackendDto]`` in ``let dtos: [ClientBackendDto] = try await send(...)``."""
    for ancestor in _ancestors(call, 4):
        if ancestor.type == "property_declaration":
            for child in ancestor.children:
                if child.type in ("type_annotation", "user_type", "nullable_type"):
                    return re.findall(r"\b([A-Z]\w*)", _text(child, source))
            return []
    return []


def _segment_list(node, source: bytes, language: str, constants: _Constants) -> Optional[str]:
    """``listOf("admiral", "plans", planId)`` or ``["api", "reports", id]`` as a path."""
    if node.type == "call_expression" and _callee_name(node, source) in ("listOf", "arrayOf", "mutableListOf"):
        args = next((c for c in _walk(node) if c.type == "value_arguments"), None)
        items = [c for c in (_named(args) if args is not None else []) if c.type == "value_argument"]
        elements = [(_named(item) or [None])[-1] for item in items]
    elif node.type in ("array_literal", "array"):
        elements = _named(node)
    else:
        return None
    if node.type in ("array_literal", "array") and not re.search(r"path|segment|route", _argument_label(node, source) or "", re.I):
        return None  # an array is a path only where its label says so: `pathSegments: ["api", id]`
    literal_types = _LITERAL_NODES.get(language, ())
    parts: List[str] = []
    literals = 0
    for element in elements:
        if element is None:
            return None
        if element.type in literal_types:
            raw = _literal_raw(element, source, language)
            if raw is None or "/" in raw or not raw or not _SEGMENT.match(raw) or (raw.isupper() and len(raw) > 1):
                return None  # ["PENDING", "INCLUDED"] is an enum, not a path
            parts.append(raw)
            literals += 1
        else:
            name = _text(element, source).strip()
            parts.append((constants.lookup(name, element) if _NAME_REF.match(name) else None) or "\x00")
    if literals < 2 or elements[0] is None or elements[0].type not in literal_types:
        return None
    return normalize_path("/".join(parts))


_LAMBDA_NODES = {"lambda_literal", "arrow_function", "closure_expression", "lambda_expression"}
_BODY_STOPS = {"statement_block", "block", "function_body", "class_body", "statements",
               "lexical_declaration", "property_declaration"}


_ARGUMENT_LISTS = {"arguments", "value_arguments", "argument_list"}
# Words in a call's name that make it an HTTP request, not a broker's.
_HTTP_WORDS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "fetch", "http", "https",
               "axios", "api", "url", "uri", "rest", "graphql"}
# Calls that build a list of topics for the call around them: `subscribe(listOf("a/b", "c/d"))`.
_COLLECTION_CALLS = {"listOf", "arrayOf", "setOf", "mutableListOf", "mutableSetOf", "arrayListOf", "of", "asList"}
# Calls a string under a topic-named symbol is passed to that take no topic.
_NOT_TOPIC_CALLS = {"import", "d", "i", "w", "e", "v", "wtf", "trace", "tz", "timeZone", "TimeZone"}
_TOPIC_LABELS = {"to", "on", "filter"}
# A leading interpolation naming a base URL is a path: `${API_URL}/topics`,
# `$BASE/x`, `${apiUrl.trimEnd('/')}/y`; `$baseTopic/x` and `$ghostId/x` are not.
_URL_WORDS = {"url", "uri", "host", "origin", "endpoint", "domain", "server"}
_BASE_WORDS = {"base", "api", "prefix", "root"}
_LABEL_WORDS = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")


def _words(name: str) -> set:
    return {w.lower() for w in _LABEL_WORDS.findall(name or "")}


@dataclass
class _TopicPlace:
    """Where a string sits relative to the call it is passed to."""

    call: Optional[object] = None
    lambda_held: bool = False  # returned by a lambda passed to the call
    index: int = 0  # its argument's position in the call
    label: Optional[str] = None  # ``topic`` in ``publish(topic: ...)``

    def takes_topic(self) -> bool:
        """The string is where a call takes a topic: its first argument, one
        labelled for a topic (``topic:``, ``to:``), or a lambda's value
        (``publish(file, "Movies/x")`` passes a path, not a topic)."""
        if self.call is None or self.lambda_held or self.index == 0:
            return True
        return self.topic_label()

    def topic_label(self) -> bool:
        label = (self.label or "").lower()
        return "topic" in label or label in _TOPIC_LABELS


def _topic_callee(call, source: bytes) -> str:
    """The name of the call a topic is passed to; for a trailing lambda,
    ``Service`` in ``Service(a) { ... }``."""
    name = _callee_name(call, source)
    if not name and call.children and call.children[0].type in _CALL_NODES:
        name = _callee_name(call.children[0], source)
    return name


def _declared_name(node, source: bytes) -> Optional[str]:
    """``topic`` when ``node`` is the value of ``val topic = "..."`` (or
    ``let``, ``const``), else None."""
    for ancestor in _ancestors(node, 3):
        if ancestor.type == "variable_declarator":
            name = ancestor.child_by_field_name("name")
            return _text(name, source) if name is not None and name.type == "identifier" else None
        if ancestor.type == "property_declaration":
            for child in ancestor.children:
                if child.type in ("variable_declaration", "pattern"):
                    ident = next((c for c in _walk(child) if c.type in ("identifier", "simple_identifier")), None)
                    return _text(ident, source) if ident is not None else None
            return None
    return None


def _topic_place(node, source: bytes) -> _TopicPlace:
    """The call a topic string is passed to, through a lambda that only returns it
    (``MqttEventService(controller) { uid -> "$uid/vehicle/upsert" }``), and where
    in that call it sits."""
    place = _TopicPlace()
    below = node
    for ancestor in _ancestors(node, 8):
        if ancestor.type in _CALL_NODES:
            place.call = ancestor
            return place
        if ancestor.type in _ARGUMENT_LISTS and not place.lambda_held:
            named = [child for child in ancestor.children if child.is_named]
            place.index = next((i for i, child in enumerate(named) if child.start_byte == below.start_byte), 0)
            if below.type == "value_argument":
                value = next((c for c in reversed(below.children) if c.is_named), None)
                place.label = _argument_label(value, source) if value is not None else None
        elif ancestor.type in _LAMBDA_NODES:
            place.lambda_held = True
        elif ancestor.type == "statements" and ancestor.parent is not None and ancestor.parent.type in _LAMBDA_NODES:
            pass
        elif ancestor.type in _BODY_STOPS:
            return _TopicPlace()
        below = ancestor
    return _TopicPlace()


def _topics(caps: Dict[str, List], constants: _Constants, source: bytes, language: str, defs: Sequence,
            names: TopicNames) -> Tuple[List[Endpoint], set]:
    """The topics a file publishes and subscribes to, and the nodes a publish or
    subscribe call takes (no HTTP call is read from those)."""
    out: List[Endpoint] = []
    taken: set = set()
    seen: set = set()

    def around(byte_pos: int) -> List:
        inside = [d for d in defs if d.start_byte <= byte_pos < d.end_byte]
        return sorted(inside, key=lambda d: d.end_byte - d.start_byte)

    uses: Dict[str, List] = {}  # names passed as arguments: `client.publish(topic, payload)`
    for node in caps["arg"]:
        uses.setdefault(_text(node, source), []).append(node)

    def sent_by(node, enclosing: List) -> Tuple[Optional[str], bool]:
        """The role of the call a local ``val topic = "..."`` is passed to later in
        the same symbol, and whether a name without a wildcard gave it."""
        name = _declared_name(node, source)
        if not name or not enclosing:
            return None, False
        for use in uses.get(name, ()):
            if not node.end_byte <= use.start_byte < enclosing[0].end_byte:
                continue
            place = _topic_place(use, source)
            if place.call is not None and place.takes_topic():
                role, exact = names.match(_topic_callee(place.call, source))
                if role is not None:
                    return role, exact
        return None, False

    def call_role(place: _TopicPlace) -> Tuple[Optional[str], bool, _TopicPlace]:
        """The role the calls a string is passed to give it, from the innermost
        out through a few: a call named exactly for it wins
        (``publish(MqttMessage(topic = "a/b"))`` publishes, though
        ``MqttMessage`` matches ``*Mqtt*``), else the first a glob names. Looks
        through a list builder (``subscribe(listOf("a/b"))``) or an object built
        with a topic (``subscribe(to: [Info(topicFilter: "a/b")])``). Also says
        whether the role is sure, and the place of the call that gave it."""
        guess: Optional[Tuple[str, _TopicPlace]] = None
        current = place
        for _ in range(3):
            role, exact = names.match(_topic_callee(current.call, source))
            if role is not None and exact:
                return role, True, current
            if role is not None and guess is None:
                guess = (role, current)
            outer = _topic_place(current.call, source)
            if outer.call is None:
                break
            current = outer
        if guess is not None:
            return guess[0], False, guess[1]
        return None, False, place

    def unlisted(place: _TopicPlace) -> _TopicPlace:
        """The place of a string in a list builder is the list's place in the call
        around it (``listOf("a/b", "c/d")``: each is as good as the first), or
        none."""
        while place.call is not None and _topic_callee(place.call, source) in _COLLECTION_CALLS:
            place = _topic_place(place.call, source)
        return place

    def guessed(node, place: _TopicPlace, text: str, topic: str) -> bool:
        """Whether a string only a symbol's name calls a topic still looks like one:
        not passed to an HTTP request, a log or an import, not held by a variable
        named for a URL, not under a base URL, and not two literal segments
        (``Europe/Paris``, ``cache/mqtt``)."""
        callee = _topic_callee(place.call, source) if place.call is not None else ""
        if callee in _NOT_REQUESTS or callee in _NOT_TOPIC_CALLS or _words(callee) & _HTTP_WORDS:
            return False
        if (place.label or "") in _PATH_LABELS or _words(_declared_name(node, source) or "") & {"url", "uri", "path", "endpoint", "route"}:
            return False
        parts = topic.split("/")
        if len(parts) == 2 and PARAM not in parts and "+" not in parts and "#" not in parts:
            return False
        if parts[0].lower() == "api" or re.match(r"^v\d+$", parts[0]):
            return False
        pattern = _interp_pattern(language)
        first = pattern.match(text) if pattern is not None else None
        words = _words(next((g for g in first.groups() if g), "")) if first else set()
        return not (words & _URL_WORDS or (words and words <= _BASE_WORDS))

    def add(node, place: _TopicPlace, text: str, topic: str) -> bool:
        """Record ``topic`` if a name says it is one: the call it is passed to (or,
        for a local variable, the call that variable is passed to), else a symbol
        around it. True when a call named exactly for it said so: then it is not an
        HTTP call too. A topic a glob gives (``createTopic(...)``, a symbol named
        ``*Topic*``) must also look like one (:func:`guessed`), and stays an HTTP
        call as well, should it be one."""
        enclosing = around(node.start_byte)
        place = unlisted(place)
        if place.call is not None:
            role, by_call, place = call_role(place)
        else:
            role, by_call = sent_by(node, enclosing)
        if role == "publishes" and not place.takes_topic():
            return False  # `publish(file, "Movies/x")`: the payload's path, not its topic
        if not by_call:
            if not place.takes_topic() or not guessed(node, place, text, topic):
                return False
            role = role or names.role([d.name for d in enclosing])
        if role is None:
            return False
        inner = enclosing[0].name if enclosing else None
        key = (role, topic, enclosing[0].start_byte if enclosing else None)
        if key not in seen:
            seen.add(key)
            call = place.call
            types = (_call_types(call, source) + _declared_type(call, source)) if call is not None else []
            out.append(Endpoint(role, None, topic, node.start_point[0] + 1, inner, types=types))
        return by_call

    for node in caps["arg"]:
        # A topic constant passed by name: `client.publish(TOPIC, payload)`.
        name = _text(node, source)
        raw = constants.lookup(name, node) if _NAME_REF.match(name) else None
        topic = normalize_topic(raw) if raw else None
        place = _topic_place(node, source) if topic else None
        if place is not None and place.call is not None and add(node, place, raw, topic):
            taken.add(node.start_byte)
    for node in caps["lit"]:
        if len(out) >= _ENDPOINTS_CAP:
            break
        text = _literal_raw(node, source, language)
        if text is None or "/" not in text:
            continue
        if any(a.type in _ANNOTATION_NODES or a.type in _IMPORT_NODES for a in _ancestors(node, 6)):
            continue
        value = _string_value(node, source, language, constants)
        topic = normalize_topic(value[0]) if value is not None else None
        if topic is not None and add(node, _topic_place(node, source), text, topic):
            taken.add(node.start_byte)
    out.sort(key=lambda e: e.line)
    return out, taken


def _called(caps: Dict[str, List], constants: _Constants, source: bytes, language: str, enclosing,
            taken: Iterable[int] = ()) -> List[Endpoint]:
    out: List[Endpoint] = []
    declared: List[Tuple[Endpoint, Tuple[int, int]]] = []  # `const url = "/api/x"` and the lines that see it
    consumed: set = set(taken)  # nodes already read: a segment list's parts, a topic
    per_call: Dict[Tuple[int, int], Tuple[Optional[str], List[str]]] = {}  # one look at a call, however many literals

    def add(node, call, path: str) -> None:
        key = (call.start_byte, call.end_byte)
        if key not in per_call:
            per_call[key] = (_method_from_call(call, source, language),
                             _call_types(call, source) + _declared_type(call, source))
        method, types = per_call[key]
        out.append(Endpoint("called", method, path, node.start_point[0] + 1, enclosing(node.start_byte), types=list(types)))

    for node in caps["seg"]:
        if node.start_byte in consumed:
            continue
        if node.type == "call_expression" and _callee_name(node, source) not in ("listOf", "arrayOf", "mutableListOf"):
            continue
        path = _segment_list(node, source, language, constants)
        call = _call_of(node) if path else None
        if call is not None:
            consumed.update(inner.start_byte for inner in _walk(node))
            add(node, call, path)
    for node in caps["arg"]:
        # A path constant passed by name: `postJson(PREFERENCES_PATH, ...)`,
        # `send(path: Self.briefings)`, `client.get(Paths.PLANS)`.
        if node.start_byte in consumed:
            continue
        name = _text(node, source)
        raw = constants.lookup(name, node) if _NAME_REF.match(name) else None
        if not raw or not raw.startswith("/"):
            continue
        sibling = node.next_sibling
        if sibling is not None and sibling.type == "=":
            continue  # Kotlin's `path = ...` names the argument
        call = _call_of(node)
        path = normalize_path(raw) if call is not None else None
        if path and _callee_name(call, source) not in _NOT_REQUESTS:
            add(node, call, path)
    for node in caps["lit"]:
        if len(out) >= _ENDPOINTS_CAP:
            break
        if node.start_byte in consumed:
            continue
        text = _literal_raw(node, source, language)
        if text is None or ("/" not in text and "$" not in text and "\\(" not in text
                            and _argument_label(node, source) not in _PATH_LABELS):
            continue  # cheap exit: most strings are not paths, nor built from constants
        if any(a.type in _ANNOTATION_NODES or a.type in _IMPORT_NODES for a in _ancestors(node, 6)):
            continue
        value = _string_value(node, source, language, constants)
        if value is None:
            continue
        raw, leading = value
        call = _call_of(node)
        single = "/" not in raw.strip("/")
        if call is None:
            # A constant holding a whole path: `static let path = "/api/clients"`.
            parent = node.parent
            if parent is None or parent.type not in ("property_declaration", "variable_declarator") or single:
                continue
            if not raw.startswith("/"):
                continue
            path = normalize_path(raw, leading_base=leading)
            if path:
                low, high, _owner = _scope(node, source)
                lines = (source.count(b"\n", 0, low) + 1, source.count(b"\n", 0, min(high, len(source))) + 1)
                declared.append((Endpoint("called", None, path, node.start_point[0] + 1, enclosing(node.start_byte)), lines))
            continue
        if single and not raw.startswith("/") and not leading and _argument_label(node, source) not in _PATH_LABELS:
            continue  # one bare word is a path only where the call says so
        if _callee_name(call, source) in _NOT_REQUESTS:
            continue
        path = normalize_path(raw, leading_base=leading)
        if path:
            add(node, call, path)
    # A declared path is a call site of its own only when no call where the
    # declaration is visible already sends it.
    sent: Dict[str, List[int]] = {}
    for e in out:
        sent.setdefault(e.path, []).append(e.line)
    out.extend(e for e, (low, high) in declared if not any(low <= line <= high for line in sent.get(e.path, ())))
    out.sort(key=lambda e: e.line)
    return out[:_ENDPOINTS_CAP]


# --- served routes --------------------------------------------------------------


def _annotation_parts(node, source: bytes) -> Optional[Tuple[str, List]]:
    """``(name, argument nodes)`` of a Kotlin or Java annotation node."""
    if node.type == "marker_annotation":
        name = node.child_by_field_name("name")
        return (_text(name, source), []) if name is not None else None
    if node.type != "annotation":
        return None
    name = node.child_by_field_name("name")
    if name is not None:  # Java
        args = node.child_by_field_name("arguments")
        return _text(name, source).rsplit(".", 1)[-1], (_named(args) if args is not None else [])
    for child in node.children:  # Kotlin
        if child.type == "user_type":
            return _text(child, source).rsplit(".", 1)[-1], []
        if child.type == "constructor_invocation":
            user = next((c for c in child.children if c.type == "user_type"), None)
            args = next((c for c in child.children if c.type == "value_arguments"), None)
            arguments = [c for c in (_named(args) if args is not None else []) if c.type == "value_argument"]
            return (_text(user, source).rsplit(".", 1)[-1] if user is not None else ""), arguments
    return None


def _mapping_args(arguments: Sequence, source: bytes, language: str,
                  constants: Optional[_Constants] = None) -> Tuple[List[str], List[str], bool]:
    """The paths and methods of a mapping annotation's arguments, and whether
    a path named a constant this file does not hold."""
    paths: List[str] = []
    methods: List[str] = []
    unresolved = False
    literal_types = _LITERAL_NODES.get(language, ())
    for argument in arguments:
        name = None
        values = argument
        if argument.type == "element_value_pair":  # Java value = "..."
            key = argument.child_by_field_name("key")
            name = _text(key, source) if key is not None else None
            values = argument.child_by_field_name("value") or argument
        elif argument.type == "value_argument":  # Kotlin path = [...]
            named = _named(argument)
            if len(named) >= 2 and named[0].type in ("identifier", "simple_identifier"):
                name = _text(named[0], source)
                values = named[-1]
            elif named:
                values = named[-1]
        if name in (None, "value", "path"):
            items = _named(values) if values.type in ("collection_literal", "element_value_array_initializer",
                                                      "array_initializer") else [values]
            for item in items:
                if item.type in literal_types:
                    raw = _literal_raw(item, source, language)
                    if raw is not None:
                        paths.append(raw)
                    continue
                reference = _text(item, source).strip()
                value = constants.lookup(reference, item) if constants is not None and _NAME_REF.match(reference) else None
                if value is not None:
                    paths.append(value)
                else:
                    unresolved = True
        elif name == "method":
            methods.extend(re.findall(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b", _text(values, source)))
    return paths, list(dict.fromkeys(methods)), unresolved


def _class_prefixes(class_node, source: bytes, language: str, constants: Optional[_Constants] = None) -> List[str]:
    """The class-level ``@RequestMapping`` paths, or ``[""]``."""
    modifiers = next((c for c in class_node.children if c.type == "modifiers"), None)
    annotations = [c for c in (modifiers.children if modifiers is not None else ()) if c.type in ("annotation", "marker_annotation")]
    found: List[str] = []
    for annotation in annotations:
        parts = _annotation_parts(annotation, source)
        if parts and parts[0] == "RequestMapping":
            found.extend(_mapping_args(parts[1], source, language, constants)[0])
    if modifiers is None and language == "Kotlin":
        # Stacked annotations can make the Kotlin grammar read a class's
        # annotations as an expression just before it, leaving the class with
        # none of its own: `@RestController @RequestMapping("/api") @Marker class X`.
        sibling, row = class_node.prev_named_sibling, class_node.start_point[0]
        while sibling is not None and sibling.type in ("annotated_expression", "annotation") and sibling.end_point[0] >= row - 1:
            text = _text(sibling, source)
            text = text[text.rfind("}") + 1 :]  # never another class's annotations
            match = re.search(r'@RequestMapping\s*\(\s*(?:value\s*=\s*|path\s*=\s*)?\[?\s*"([^"]*)"', text)
            if match:
                found.append(match.group(1))
            sibling, row = sibling.prev_named_sibling, sibling.start_point[0]
    return found or [""]


def _return_types(function_node, source: bytes, language: str) -> List[str]:
    if language == "Kotlin":
        seen_params = False
        for child in function_node.children:
            if child.type == "function_value_parameters":
                seen_params = True
            elif seen_params and child.type in ("user_type", "nullable_type"):
                return re.findall(r"\b([A-Z]\w*)", _text(child, source))
            elif child.type == "function_body":
                break
        return []
    type_node = function_node.child_by_field_name("type")
    return re.findall(r"\b([A-Z]\w*)", _text(type_node, source)) if type_node is not None else []


def _spring(root, source: bytes, language: str, enclosing, constants: _Constants) -> List[Endpoint]:
    out: List[Endpoint] = []
    function_types = ("function_declaration",) if language == "Kotlin" else ("method_declaration",)
    for node in _walk(root):
        if node.type not in function_types:
            continue
        modifiers = next((c for c in node.children if c.type == "modifiers"), None)
        if modifiers is None:
            continue
        for annotation in modifiers.children:
            parts = _annotation_parts(annotation, source)
            if not parts or parts[0] not in _SPRING_MAPPINGS:
                continue
            paths, methods, unresolved = _mapping_args(parts[1], source, language, constants)
            if unresolved and not paths:
                continue  # `@GetMapping(Paths.X)` from another file: no route, rather than the bare prefix
            methods = [_SPRING_MAPPINGS[parts[0]]] if _SPRING_MAPPINGS[parts[0]] else (methods or [None])
            owner = next((a for a in _ancestors(node, 4) if a.type in ("class_declaration", "object_declaration")), None)
            prefixes = _class_prefixes(owner, source, language, constants) if owner is not None else [""]
            name_node = node.child_by_field_name("name") or next(
                (c for c in node.children if c.type in ("identifier", "simple_identifier")), None)
            handler = _text(name_node, source) if name_node is not None else None
            types = _return_types(node, source, language)
            for prefix in prefixes:
                for path in paths or [""]:
                    normal = normalize_path(_join(prefix, path))
                    for method in methods if normal else ():
                        out.append(Endpoint("served", method, normal, node.start_point[0] + 1,
                                            handler or enclosing(node.start_byte), types=types))
    return out


def _phoenix(root, source: bytes, verbs: Mapping[str, str] = _PHOENIX_VERBS) -> List[Endpoint]:
    if b"Phoenix.Router" not in source and b"pipe_through" not in source:
        return []
    out: List[Endpoint] = []

    def first_string(arguments) -> Optional[str]:
        for child in _named(arguments):
            if child.type == "string":
                content = next((c for c in child.children if c.type == "quoted_content"), None)
                return _text(content, source) if content is not None else ""
            if child.type == "keywords":
                match = re.search(r'path:\s*"([^"]*)"', _text(child, source))
                if match:
                    return match.group(1)
        return None

    def visit(node, prefix: str, alias: str) -> None:
        for child in _named(node):
            if child.type != "call":
                if child.type in ("do_block", "block"):
                    visit(child, prefix, alias)
                continue
            target = next((c for c in child.children if c.type == "identifier"), None)
            name = _text(target, source) if target is not None else ""
            arguments = next((c for c in child.children if c.type == "arguments"), None)
            body = next((c for c in child.children if c.type == "do_block"), None)
            if name == "scope" and arguments is not None:
                path = first_string(arguments) or ""
                aliases = [c for c in _named(arguments) if c.type == "alias"]
                inner_alias = (alias + "." if alias else "") + _text(aliases[0], source) if aliases else alias
                if body is not None:
                    visit(body, _join(prefix, path), inner_alias)
                continue
            if name in verbs and arguments is not None:
                named = _named(arguments)
                path = first_string(arguments)
                controller = next((c for c in named if c.type == "alias"), None)
                action = next((c for c in named if c.type == "atom"), None)
                if path is None or controller is None:
                    continue
                normal = normalize_path(_join(prefix, path)) or ("/" if verbs is not _PHOENIX_VERBS and not _join(prefix, path).strip("/") else None)
                if normal:
                    module = (alias + "." if alias else "") + _text(controller, source)
                    handler = f"{module}.{_text(action, source).lstrip(':')}" if action is not None else module
                    out.append(Endpoint("served", verbs[name], normal, child.start_point[0] + 1, None, handler=handler))
                continue
            if name == "resources" and arguments is not None:
                named = _named(arguments)
                path = first_string(arguments)
                controller = next((c for c in named if c.type == "alias"), None)
                if path is None or controller is None:
                    continue
                options = " ".join(_text(c, source) for c in named if c.type == "keywords")
                singleton = re.search(r"singleton:\s*true", options) is not None
                table = _SINGLETON_ACTIONS if singleton else _RESOURCE_ACTIONS
                actions = list(table)
                only, skip = _action_list(options, "only"), _action_list(options, "except")
                if only is not None:
                    actions = [a for a in actions if a in only]
                if skip is not None:
                    actions = [a for a in actions if a not in skip]
                module = (alias + "." if alias else "") + _text(controller, source)
                base = _join(prefix, path)
                for action in actions:
                    for verb, suffix in table[action]:
                        normal = normalize_path(_join(base, suffix))
                        if normal:
                            out.append(Endpoint("served", verb, normal, child.start_point[0] + 1, None,
                                                handler=f"{module}.{action}"))
                if body is not None:
                    visit(body, base if singleton else _join(base, ":id"), alias)
                continue
            if body is not None:
                visit(body, prefix, alias)

    visit(root, "", "")
    return out


def pages(root, source: bytes) -> List[Endpoint]:
    """The LiveViews a Phoenix router serves, which no other repository calls: ``handler`` is the module, and its action."""
    return _phoenix(root, source, {"live": "LIVE"})


def extract(language: str, root, source: bytes, defs: Sequence, ext: str = "",
            topics: TopicNames = DEFAULT_TOPICS) -> List[Endpoint]:
    """Served routes, called paths and topics in one parsed file. Never raises."""

    def enclosing(byte_pos: int) -> Optional[str]:
        best = None
        for d in defs:
            if d.start_byte <= byte_pos < d.end_byte:
                if best is None or (d.end_byte - d.start_byte) < (best.end_byte - best.start_byte):
                    best = d
        return best.name if best is not None else None

    try:
        out: List[Endpoint] = []
        caps = _captures(root, language, ext) if language in _CAPTURES else None
        constants = _constants(caps["decl"], source, language) if caps is not None else _Constants(source)
        if language in ("Kotlin", "Java") and b"Mapping" in source:
            out.extend(_spring(root, source, language, enclosing, constants))
        if language == "Elixir":
            out.extend(_phoenix(root, source))
        if caps is not None:
            served_lines = {e.line for e in out}
            found, taken = _topics(caps, constants, source, language, defs, topics)
            out.extend(e for e in _called(caps, constants, source, language, enclosing, taken)
                       if e.line not in served_lines)
            out.extend(found)
        return out[:_ENDPOINTS_CAP]
    except Exception:
        return []
