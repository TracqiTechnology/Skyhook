"""What a change does to the HTTP contracts a repository serves.

:mod:`skyhook.wirelink` names the clients of each route a change reaches. Most such
changes ask nothing of them: a handler's body changed, or a type's own function.
:class:`Contracts` reads each changed file as it was at the base and as it is now, and
compares what every reached route takes and returns, down through the types it names
(:meth:`Contracts.route`). Each difference has an effect:

``breaks``  something a client may use is gone, has another type or can now be null, or
            something it does not send is now needed
``check``   the declarations do not say: the response names no type, an annotation that
            changes validation or serialization changed
``adds``    something new, which a client may ignore
``none``    the request and the response keep their shape

Kotlin and Java declare what a Spring route takes and returns. Of a Phoenix route only
whether it is still there can be read; a change to its action is a ``check``.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from . import grammars
from .endpoints import _SPRING_MAPPINGS, _annotation_parts, _text, extract
from .scanner import SOURCE_EXTENSIONS, is_test_path

EFFECTS = ("breaks", "check", "adds", "none")  # worst first
Finding = Tuple[str, str]  # (effect, why)
_Place = Tuple[str, str, str]  # a type's path, the type it is in, its name

_DECLARES = ("Kotlin", "Java")
_ALIKE = {  # names that are the same on the wire
    **dict.fromkeys(("Int", "Long", "Short", "Byte", "UInt", "ULong", "Integer", "BigInteger", "int", "long", "short", "byte"), "whole number"),
    **dict.fromkeys(("Double", "Float", "BigDecimal", "double", "float"), "decimal number"),
    **dict.fromkeys(("String", "CharSequence", "UUID", "Char", "Character", "char"), "text"),
    **dict.fromkeys(("Boolean", "boolean"), "flag"),
    **dict.fromkeys(("List", "Set", "Collection", "Iterable", "Sequence", "Array", "MutableList", "MutableSet", "ArrayList",
                     "HashSet", "LinkedHashSet", "SortedSet", "Flux", "Flow"), "list"),
    **dict.fromkeys(("Map", "MutableMap", "HashMap", "LinkedHashMap", "SortedMap"), "map"),
    **dict.fromkeys(("Unit", "Void", "void"), "nothing"),
}
_WRAPPERS = ("ResponseEntity", "HttpEntity", "Mono", "Deferred", "CompletableFuture", "CompletionStage", "Callable", "DeferredResult",
             "WebAsyncTask", "Optional")
_UNTYPED = ("Any", "Object", "*", "JsonNode", "ObjectNode", "ArrayNode", "JsonObject", "JsonElement", "SseEmitter", "ServerSentEvent")
# Annotations that name a member on the wire, those that leave it out, and
# those that change how it is written or what is accepted for it.
_NAMES = ("JsonProperty", "SerializedName", "SerialName", "Json", "JsonAlias")
_LEFT_OUT = ("JsonIgnore", "Transient")
_RULES = re.compile(r"^(?:Json\w*|Serializ\w*|Expose|Contextual|NotNull|NotBlank|NotEmpty|Null|Size|Length|Min|Max|Range|Pattern|Email|URL|"
                    r"Positive\w*|Negative\w*|Past\w*|Future\w*|Digits|Decimal(?:Min|Max)|Assert(?:True|False)|DateTimeFormat|NumberFormat)$")
_PARAMETERS = {"RequestParam": "parameter", "RequestHeader": "header", "CookieValue": "cookie", "RequestPart": "part"}
_BESIDE = re.compile(r"^(?:Valid|Validated|Suppress\w*|Parameter|ParameterObject)$")  # these leave a parameter what it is without them
_ANY_TEXT = ("String", "CharSequence")
_ACCESSORS = ("Data", "Value", "Getter", "Setter", "JsonAutoDetect")  # Java annotations that make private fields visible
_TYPE_TOKEN = re.compile(r"[\w.]+|[<>,?*]|\[\s*\]")


@dataclass(frozen=True)
class TypeRef:
    """A type as a declaration writes it: ``List<BillDto>?``."""
    name: str
    args: Tuple["TypeRef", ...] = ()
    nullable: bool = False
    within: str = field(default="", compare=False)  # what qualifies it: the `Notes` of `Notes.Row`

    def __str__(self) -> str:
        return self.name + (f"<{', '.join(map(str, self.args))}>" if self.args else "") + ("?" if self.nullable else "")


@dataclass
class Member:
    """A field of a type or a parameter of a handler."""
    name: str  # on the wire
    type: Optional[TypeRef]
    optional: bool = False  # may be left out of a request
    rules: frozenset = frozenset()  # annotations that change what is written or accepted
    default: str = ""  # a request parameter's


@dataclass
class Shape:
    """A type's members, or an enum's values, as they are on the wire."""
    name: str
    path: str
    members: Dict[str, Member] = field(default_factory=dict)
    values: Optional[Dict[str, str]] = None  # an enum's: name -> how it is declared
    parents: Tuple[TypeRef, ...] = ()
    parameters: Tuple[str, ...] = ()  # the `T` of `Page<T>`
    rules: frozenset = frozenset()
    package: str = ""
    within: str = ""  # the type it is declared in
    closed: bool = False  # what is sent as this type is one of those that extend it (`sealed`, `@JsonTypeInfo`)


@dataclass
class Signature:
    """What one handler takes and returns."""
    name: str
    returns: Optional[TypeRef]  # None when it is not declared
    takes: Dict[Tuple[str, str], Member] = field(default_factory=dict)
    variables: List[Member] = field(default_factory=list)  # the path's
    objects: Dict[str, Tuple[TypeRef, bool]] = field(default_factory=dict)  # that hold parameters -> whether it says so


@dataclass
class _File:
    path: str
    package: str = ""
    imports: Dict[str, str] = field(default_factory=dict)  # name -> the package it is from
    types: Dict[str, List[Shape]] = field(default_factory=dict)
    aliases: Dict[str, TypeRef] = field(default_factory=dict)
    signatures: Dict[int, Signature] = field(default_factory=dict)  # by the handler's first line
    routes: List[Any] = field(default_factory=list)


# --- reading a file -----------------------------------------------------------------


def parse_type(text: str) -> Optional[TypeRef]:
    """``kotlin.collections.List<out Outer.Row?>`` as a :class:`TypeRef`; a type of another form
    (a function) is a name that only equals itself."""
    text = re.sub(r"@[\w.:]+(?:\([^)]*\))?", " ", text).strip()
    if not text:
        return None
    if re.search(r"[^\w\s.<>,?*\[\]]", text):
        return TypeRef(" ".join(text.split()))
    tokens = [t for t in _TYPE_TOKEN.findall(text.replace("...", "[]")) if t not in ("out", "in", "final")]
    at = 0

    def one() -> TypeRef:
        nonlocal at
        if tokens[at] == "?":  # Java's `?`, `? extends Bill`
            at += 1
            if at < len(tokens) and tokens[at] in ("extends", "super"):
                at += 1
                return one()
            return TypeRef("*")
        within, _, name = tokens[at].rpartition(".")
        args: List[TypeRef] = []
        at += 1
        if at < len(tokens) and tokens[at] == "<":
            at += 1
            while tokens[at] != ">":
                if tokens[at] == ",":
                    at += 1
                    continue
                args.append(one())
            at += 1
        found = TypeRef(name, tuple(args), within=within.rpartition(".")[2])
        while at < len(tokens) and (tokens[at] == "?" or tokens[at].startswith("[")):
            found = replace(found, nullable=True) if tokens[at] == "?" else TypeRef("Array", (found,))
            at += 1
        return found

    try:
        return one()
    except IndexError:  # a type cut short by a syntax error
        return TypeRef(" ".join(text.split()))


def _annotations(nodes: Iterable[Any], source: bytes) -> List[Tuple[str, List[Any], str]]:
    """``(name, arguments, text)`` of the annotations among the modifiers ``nodes``."""
    out = []
    for modifiers in nodes:
        for node in modifiers.children:
            parts = _annotation_parts(node, source) if node.type in ("annotation", "marker_annotation") else None
            if parts:
                out.append((parts[0], parts[1], " ".join(re.sub(r"^@(?:\w+:)?", "", _text(node, source)).split())))
    return out


def _argument(arguments: Sequence[Any], source: bytes, *names: str) -> str:
    """An annotation's argument by name, or its only unnamed one when ``names`` has ``value``."""
    for argument in arguments:
        name, sep, value = _text(argument, source).partition("=")
        if sep and re.fullmatch(r"\s*\w+\s*", name):
            if name.strip() in names:
                return value.strip().strip('"')
        elif "value" in names:
            return _text(argument, source).strip().strip('"')
    return ""


def _member(name: str, type_: Optional[TypeRef], annotations: Sequence[Tuple[str, List[Any], str]], source: bytes,
            optional: bool) -> Optional[Member]:
    """A type's field; None for one that is left out of what is written."""
    rules = set()
    for annotation, arguments, text in annotations:
        if annotation in _LEFT_OUT:
            return None
        if annotation in _NAMES:
            name = _argument(arguments, source, "value", "name") or name
            if annotation != "JsonAlias" and len(arguments) > 1:
                rules.add(text)  # `access = WRITE_ONLY`
        elif _RULES.match(annotation):
            rules.add(text)
    return Member(name, type_, optional, frozenset(rules))


def _children(node: Any, *types: str) -> List[Any]:
    return [child for child in node.children if child.type in types]


def _type_after(node: Any, after: Any, source: bytes) -> Optional[TypeRef]:
    """The type a Kotlin declaration gives after its ``after`` node (``name: Type = ...``)."""
    past = False
    for child in node.children:
        if child == after:
            past = True
        elif past and child.type in ("=", "function_body", "getter", "{"):
            return None
        elif past and child.is_named:
            return parse_type(_text(child, source)) if child.type.endswith("type") else None
    return None


class _Reader:
    """The types and the handlers one source file declares."""

    def __init__(self, path: str, language: str, source: bytes, root: Any) -> None:
        self.kotlin, self.source, self.file = language == "Kotlin", source, _File(path)
        text = source.decode("utf-8", "replace")
        package = re.search(r"^\s*package\s+([\w.]+)", text, re.MULTILINE)
        self.file.package = package.group(1) if package else ""
        for name in re.findall(r"^\s*import\s+(?:static\s+)?([\w.]+)", text, re.MULTILINE):
            self.file.imports[name.rsplit(".", 1)[-1]] = name.rpartition(".")[0]
        self._visit(root, "")

    def _visit(self, node: Any, within: str) -> None:
        for child in node.children:
            inside = within
            if child.type in ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration", "object_declaration"):
                inside = self._type(child, within) or within
            if child.type in ("function_declaration", "method_declaration"):
                self._handler(child)
            elif child.type == "type_alias":
                name, stands_for = next(iter(_children(child, "identifier", "type_identifier")), None), child.named_children[-1]
                ref = parse_type(_text(stands_for, self.source))
                if name is not None and ref is not None and not _children(child, "type_parameters"):
                    self.file.aliases[_text(name, self.source)] = ref
            elif child.is_named and child.child_count and child.type not in ("block", "property_declaration", "field_declaration"):
                self._visit(child, inside)

    def _type(self, node: Any, within: str) -> str:
        source = self.source
        name = next((_text(c, source) for c in node.children if c.type == "identifier"), "")
        annotations = _annotations(_children(node, "modifiers"), source)
        shape = Shape(name, self.file.path, package=self.file.package, within=within,
                      rules=frozenset(text for a, _, text in annotations if _RULES.match(a) or a.startswith("Json") or a in _NAMES))
        shape.closed = (any(a in ("JsonTypeInfo", "JsonSubTypes") for a, _, _ in annotations)
                        or any("sealed" in re.sub(r"@\S+", "", _text(m, source)).split() for m in _children(node, "modifiers")))
        shape.parameters = tuple(_text(next(iter(_children(p, "identifier", "type_identifier"))), source)
                                 for ps in _children(node, "type_parameters") for p in _children(ps, "type_parameter") if _children(p, "identifier", "type_identifier"))
        shape.parents = tuple(self._parents(_children(node, "delegation_specifiers", "superclass", "super_interfaces", "extends_interfaces")))
        body = [c for c in node.children if c.type.endswith("body")]
        entries = [e for b in body for e in _children(b, "enum_entry", "enum_constant")]
        is_enum = node.type == "enum_declaration" or any(re.search(r"\benum\b", _text(m, source)) for m in _children(node, "modifiers"))
        if is_enum:
            shape.values, spelled = {}, "@JsonValue" in _text(node, source)  # by a property that each value sets
            for entry in entries:
                word = next((_text(c, source) for c in entry.children if c.type in ("identifier", "simple_identifier")), "")
                written = next((_argument(args, source, "value", "name") for a, args, _ in _annotations(_children(entry, "modifiers"), source) if a in _NAMES), "")
                shape.values[written or word] = " ".join(_text(entry, source).split()) if spelled else ""
        else:
            for member in self._kotlin_members(node, body) if self.kotlin else self._java_members(node, body):
                shape.members.setdefault(member.name, member)
        if name:
            self.file.types.setdefault(name, []).append(shape)
        return name

    def _parents(self, nodes: Sequence[Any]) -> Iterable[TypeRef]:
        for node in nodes:
            if node.type in ("user_type", "generic_type", "type_identifier", "scoped_type_identifier"):
                ref = parse_type(_text(node, self.source))
                if ref is not None:
                    yield ref
            elif node.type != "value_arguments":
                yield from self._parents(node.children)

    def _kotlin_members(self, node: Any, body: Sequence[Any]) -> Iterable[Member]:
        source = self.source
        parameters = [p for c in _children(node, "primary_constructor") for ps in _children(c, "class_parameters") for p in _children(ps, "class_parameter")]
        for declared in parameters + [p for b in body for p in _children(b, "property_declaration")]:
            modifiers = _children(declared, "modifiers")
            if not _children(declared, "val", "var") or any(re.search(r"\b(?:private|protected)\b", re.sub(r"@\S+", "", _text(m, source))) for m in modifiers):
                continue
            holder = declared if declared.type == "class_parameter" else next(iter(_children(declared, "variable_declaration")), None)
            name = next(iter(_children(holder, "identifier", "simple_identifier")), None) if holder is not None else None
            if name is None:
                continue
            type_ = _type_after(holder, name, source)
            optional = declared.type != "class_parameter" or bool(_children(declared, "=")) or bool(type_ and type_.nullable)
            found = _member(_text(name, source), type_, _annotations(modifiers, source), source, optional)
            if found is not None:
                yield found

    def _java_members(self, node: Any, body: Sequence[Any]) -> Iterable[Member]:
        source = self.source
        for parameter in [p for ps in _children(node, "formal_parameters") for p in _children(ps, "formal_parameter")]:
            found = self._java_member(_text(parameter.child_by_field_name("name"), source), [parameter])
            if found is not None:
                yield found
        # A property is a field, its getter or both, and an annotation on either is the property's.
        fields: Dict[str, List[Any]] = {}
        hidden: Set[str] = set()
        getters: Dict[str, Any] = {}
        accessed: Set[str] = set()
        open_to_all = any(a in _ACCESSORS for a, _, _ in _annotations(_children(node, "modifiers"), source))
        for declared in [f for b in body for f in _children(b, "field_declaration")]:
            words = self._words(declared)
            if "static" in words or "transient" in words:
                continue
            annotated = any(a in _ACCESSORS + _NAMES for a, _, _ in _annotations(_children(declared, "modifiers"), source))
            for declarator in _children(declared, "variable_declarator"):
                name = _text(declarator.child_by_field_name("name"), source)
                fields[name] = [declared]
                if "private" in words and not annotated and not open_to_all:
                    hidden.add(name)
        for method in [m for b in body for m in _children(b, "method_declaration")]:
            words = self._words(method)
            named = re.fullmatch(r"(get|is|set)([A-Z]\w*)", _text(method.child_by_field_name("name"), source))
            if named is None or "static" in words or not ("public" in words or node.type == "interface_declaration"):
                continue
            name = re.sub(r"^[A-Z]+", lambda run: run.group().lower(), named.group(2))
            takes, gives = _children(method.child_by_field_name("parameters"), "formal_parameter"), method.child_by_field_name("type")
            accessed.add(name)
            if named.group(1) != "set" and not takes and gives is not None and gives.type != "void_type":
                getters[name] = method
        for name in dict.fromkeys([*fields, *getters]):
            if name in hidden and accessed and name not in accessed:
                continue  # private in a class that has accessors, and it has none
            found = self._java_member(name, fields.get(name, []) + ([getters[name]] if name in getters else []))
            if found is not None:
                yield found

    def _words(self, node: Any) -> List[str]:
        return " ".join(re.sub(r"@\S+", "", _text(m, self.source)) for m in _children(node, "modifiers")).split()

    def _java_member(self, name: str, nodes: Sequence[Any]) -> Optional[Member]:
        type_ = nodes[0].child_by_field_name("type")
        return _member(name, parse_type(_text(type_, self.source)) if type_ is not None else None,
                       _annotations([m for node in nodes for m in _children(node, "modifiers")], self.source), self.source, True)

    def _handler(self, node: Any) -> None:
        source = self.source
        if not any(a in _SPRING_MAPPINGS for a, _, _ in _annotations(_children(node, "modifiers"), source)):
            return
        named = node.child_by_field_name("name") or next(iter(_children(node, "identifier", "simple_identifier")), None)
        name = _text(named, source) if named is not None else ""
        if self.kotlin:
            parameters = next(iter(_children(node, "function_value_parameters")), None)
            returns = _type_after(node, parameters, source) if parameters is not None else None
            body = next(iter(_children(node, "function_body")), None)
            if returns is None and (body is None or _text(body, source).lstrip().startswith("{")):
                returns = TypeRef("Unit")
        else:
            parameters, declared = node.child_by_field_name("parameters"), node.child_by_field_name("type")
            returns = parse_type(_text(declared, source)) if declared is not None else None
        signature = Signature(name, returns)
        self.file.signatures[node.start_point[0] + 1] = signature
        modifiers: List[Any] = []
        for child in parameters.children if parameters is not None else ():
            if child.type == "parameter_modifiers":
                modifiers = [child]
            elif child.type in ("parameter", "formal_parameter"):
                default = child.next_sibling is not None and child.next_sibling.type == "="
                self._parameter(signature, child, modifiers or _children(child, "modifiers"), default)
                modifiers = []

    def _parameter(self, signature: Signature, node: Any, modifiers: Sequence[Any], default: bool) -> None:
        source = self.source
        annotations = _annotations(modifiers, source)
        named = node.child_by_field_name("name") or next(iter(_children(node, "identifier", "simple_identifier")), None)
        if named is None:
            return
        type_node = node.child_by_field_name("type") if not self.kotlin else None
        type_ = _type_after(node, named, source) if self.kotlin else parse_type(_text(type_node, source)) if type_node is not None else None
        kind, arguments = next(((a, args) for a, args, _ in annotations if a in _PARAMETERS or a in ("RequestBody", "PathVariable", "ModelAttribute")), ("", []))
        name = _text(named, source)
        if not kind:
            if type_ is None or not all(_BESIDE.match(a) or _RULES.match(a) for a, _, _ in annotations):
                return  # the framework's own: the caller's identity, an attribute of the request
            if _alike(type_.name) not in ("whole number", "decimal number", "text", "flag"):
                signature.objects[name] = (type_, False)  # its fields are parameters, unless the framework makes it (`Pageable`)
                return
            kind, default = "RequestParam", True
        if kind == "ModelAttribute":
            if type_ is not None:
                signature.objects[name] = (type_, True)
            return
        preset = _argument(arguments, source, "defaultValue")
        optional = (default or bool(preset) or _argument(arguments, source, "required") == "false"
                    or bool(type_ and (type_.nullable or type_.name == "Optional")))
        rules = frozenset(text for a, _, text in annotations if _RULES.match(a))
        if kind == "PathVariable":
            signature.variables.append(Member(name, type_, optional, rules))
            return
        if kind == "RequestBody":
            signature.takes[("body", "")] = Member("", type_, optional, rules)
            return
        name = _argument(arguments, source, "value", "name") or name
        signature.takes[(_PARAMETERS[kind], name)] = Member(name, type_, optional, rules, preset)


def read(path: str, source: bytes) -> _File:
    """The types, handlers and routes the source file ``path`` declares."""
    suffix = PurePosixPath(path).suffix.lower()
    language = SOURCE_EXTENSIONS.get(suffix, "")
    if language == "Elixir" and b"pipe_through" not in source and b"Phoenix.Router" not in source:
        return _File(path)  # no router
    parser = grammars.get_parser(language, suffix) if language in _DECLARES + ("Elixir",) else None
    if parser is None:
        return _File(path)
    root = parser.parse(source).root_node
    found = _Reader(path, language, source, root).file if language in _DECLARES else _File(path)
    if language == "Elixir" or b"Mapping" in source:
        found.routes = [e for e in extract(language, root, source, (), suffix) if e.role == "served"]
    return found


# --- comparing ----------------------------------------------------------------------


def _alike(name: str) -> str:
    return _ALIKE.get(name, name)


def _unwrapped(ref: Optional[TypeRef]) -> Optional[TypeRef]:
    """What a handler's declared type puts on the wire: ``ResponseEntity<BillDto>`` is a ``BillDto``."""
    while ref is not None and ref.name in _WRAPPERS:
        ref = (replace(ref.args[0], nullable=True) if ref.name == "Optional" else ref.args[0]) if ref.args else None
    return ref


def _given(ref: Optional[TypeRef], given: Mapping[str, TypeRef]) -> Optional[TypeRef]:
    """``ref`` with a base's type parameters as the type that extends it gives them: the ``List<T>`` of a ``Page<Int>``."""
    if ref is None or not given:
        return ref
    if ref.name in given and not ref.args:
        found = given[ref.name]
        return replace(found, nullable=True) if ref.nullable else found
    return replace(ref, args=tuple(_given(arg, given) or arg for arg in ref.args))


def untyped(ref: Optional[TypeRef]) -> bool:
    """Whether a declared type says nothing of the fields it holds."""
    ref = _unwrapped(ref)
    while ref is not None and _alike(ref.name) == "list" and ref.args:
        ref = _unwrapped(ref.args[0])
    return ref is None or ref.name in _UNTYPED or _alike(ref.name) == "map"


class Contracts:
    """The contracts of the repository at ``root``, at ``base`` and in the working tree."""

    def __init__(self, store: Any, root: Path, sources: Mapping[str, Optional[bytes]]) -> None:
        self._store, self._root = store, root
        self._before = {path: read(path, source) if source is not None else _File(path) for path, source in sources.items()}
        self._now: Dict[str, _File] = {}
        self._paths: Dict[Tuple[str, str], List[str]] = {}  # (what, type name) -> the files of the map that declare it, or a kind of it
        self._routes = {(e.method, e.path): (file, e) for _, file in sorted(self._before.items()) for e in file.routes}

    @classmethod
    def open(cls, store: Any, root: Path, base: str) -> Optional["Contracts"]:
        """The contracts at ``base``, or None when git cannot show it."""
        try:
            names = subprocess.run(["git", "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", base, "--"], cwd=str(root),
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout.decode("utf-8", "replace").split("\0")
            paths = [name for name in names if "\n" not in name and not is_test_path(name) and SOURCE_EXTENSIONS.get(PurePosixPath(name).suffix.lower()) in _DECLARES + ("Elixir",)]
            tree = subprocess.run(["git", "rev-parse", "--verify", "--quiet", base + "^{tree}"], cwd=str(root),
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout.decode().strip()
            shown = subprocess.run(["git", "cat-file", "--batch"], cwd=str(root), input="".join(f"{tree}:{p}\n" for p in paths).encode("utf-8", "replace"),
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout
        except (OSError, subprocess.CalledProcessError):  # no git, or a range (`main...`), which is no version of a file
            return None
        sources: Dict[str, Optional[bytes]] = {}
        at = 0
        for path in paths:
            end = shown.index(b"\n", at)
            header = shown[at:end].rsplit(b" ", 2)
            at = end + 1
            if len(header) == 3 and header[1] == b"blob":
                size = int(header[2])
                sources[path] = shown[at:at + size]
                at += size + 1
            else:
                sources[path] = None  # a new file
        return cls(store, root, sources)

    # --- the routes ---

    def removed(self, served: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        """The routes that were served at the base and are not among ``served``, as endpoints."""
        now: Dict[str, Set[Optional[str]]] = {}
        for endpoint in served:
            now.setdefault(endpoint["path"], set()).add(endpoint["method"])
        out = []
        for (method, path), (file, e) in self._routes.items():
            methods = now.get(path, set())
            if method in methods or None in methods or (method is None and methods):
                continue
            name = e.handler or e.enclosing or ""
            out.append({"role": "served", "method": method, "path": path, "line": e.line, "handler": e.handler, "types": list(e.types),
                        "symbolId": None, "name": name, "file": file.path, "isTest": False})
        return out

    def is_new(self, endpoint: Mapping[str, Any]) -> bool:
        """Whether the base served no such route."""
        return endpoint["file"] in self._before and not any(
            path == endpoint["path"] and (method is None or endpoint["method"] in (None, method)) for method, path in self._routes)

    def takes(self, endpoint: Mapping[str, Any], name: str) -> bool:
        """Whether a request to ``endpoint`` holds the type ``name``, and not only its handler (the caller's identity)."""
        def names(ref: Optional[TypeRef]) -> Iterable[str]:
            return [ref.name, *(inner for arg in ref.args for inner in names(arg))] if ref is not None else []

        signature = self._file(endpoint["file"]).signatures.get(endpoint["line"])
        return signature is not None and any(name in names(ref) for ref in (
            *(member.type for member in (*signature.takes.values(), *signature.variables)), *(ref for ref, _ in signature.objects.values())))

    def reshaped(self) -> Set[Tuple[str, str]]:
        """``(name, path)`` of each type whose shape is another than it was, and with an empty path
        each that a type now gone extended. A change that only takes something away has no line of its own."""
        out: Set[Tuple[str, str]] = set()
        for path, before in self._before.items():
            now = self._file(path).types
            for name in {*before.types, *now}:
                if before.types.get(name) != now.get(name):
                    out |= {(name, path)} if name in now else {(parent.name, "") for shape in before.types[name] for parent in shape.parents}
        return out

    def route(self, endpoint: Mapping[str, Any], handler_changed: bool) -> List[Finding]:
        """What the change does to one served route: nothing when it keeps its shape."""
        label = f"{endpoint.get('method') or 'ANY'} {endpoint['path']}"
        name = endpoint.get("name") or endpoint.get("handler") or label
        if self.is_new(endpoint):
            return [("adds", f"{label} is new")]
        now = self._file(endpoint["file"])
        new = now.signatures.get(endpoint["line"])
        before, old = now, new
        if endpoint["file"] in self._before:
            before, e = next((file, e) for (method, path), (file, e) in self._routes.items()
                             if path == endpoint["path"] and (method is None or endpoint["method"] in (None, method)))
            old = before.signatures.get(e.line)
        if new is None or old is None:
            return [("check", f"{name} changed, and its route declares no types")] if handler_changed else []
        found = _Comparison(self, True)
        found.types(_unwrapped(old.returns), _unwrapped(new.returns), before, now, new.name)
        out = found.findings + self._taken(old, new, before, now)
        shown = _unwrapped(new.returns)
        if handler_changed and (untyped(shown) or (shown is not None and _alike(shown.name) == "text")):
            out.append(("check", f"{new.name} changed, and its response names no type" + (f": {shown}" if shown else "")))
        return out

    def _taken(self, old: Signature, new: Signature, before: _File, now: _File) -> List[Finding]:
        found = _Comparison(self, False)
        # A path variable's name is the handler's own.
        pairs = [(was, next((v for v in new.variables if v.name == was.name), None)) for was in old.variables]
        rest = iter([v for v in new.variables if v.name not in {was.name for was in old.variables}])
        for was, member in pairs:
            member = member or (next(rest) if len(old.variables) == len(new.variables) else None)
            if member is None:
                continue  # it reads more or fewer of them: which one this is now is not said
            if was.rules != member.rules:
                found.add("check", f"{new.name}: the annotations of the path variable {member.name} changed")
            found.text(was.type, member.type, before, now, f"{new.name}'s path variable {member.name}")
        for name, (type_, says) in old.objects.items():
            if name in new.objects:
                (found if says or new.objects[name][1] else found.unsure()).types(type_, new.objects[name][0], before, now, f"{new.name}'s {name}")
        for among, others, near, is_old in ((old.objects, new.objects, before, True), (new.objects, old.objects, now, False)):
            for name, (type_, _) in among.items():
                if name not in others and self.declared(type_, near, is_old):
                    found.add("check", f"{new.name} {'no longer reads' if is_old else 'reads'} its parameters from {type_}")
        for (kind, name), was in old.takes.items():
            what = f"{kind} {name}".strip()
            member = new.takes.get((kind, name))
            if member is None:
                found.add("breaks", f"{new.name} no longer takes the {what}")
                continue
            if was.optional and not member.optional:
                found.add("breaks", f"{new.name} now needs the {what}")
            if was.default != member.default and was.default:
                found.add("check", f"{new.name}: the default of the {what} changed")
            if was.rules != member.rules:
                found.add("check", f"{new.name}: the annotations of the {what} changed")
            (found.types if kind in ("body", "part") else found.text)(_unwrapped(was.type), _unwrapped(member.type), before, now, f"{new.name}'s {what}")
        for (kind, name), member in new.takes.items():
            if (kind, name) not in old.takes:
                what = f"{kind} {name}".strip()
                found.add(*(("adds", f"{new.name} takes the {what}") if member.optional else ("breaks", f"{new.name} now needs the {what}")))
        return found.findings

    def sent(self, name: str, path: str) -> List[Finding]:
        """What the change does to the type ``name`` of ``path``, sent in a message."""
        found, now = _Comparison(self, True), self._file(path)
        ref = TypeRef(name)
        found.types(ref, ref, self._before.get(path, now), now, name)
        return found.findings

    # --- the files ---

    def _file(self, path: str) -> _File:
        if path not in self._now:
            try:
                self._now[path] = read(path, (self._root / path).read_bytes())
            except OSError:
                self._now[path] = _File(path)
        return self._now[path]

    def _mapped(self, what: str, name: str) -> List[str]:
        """The files of the map that declare the type ``name``, a type that extends it, or are named after it."""
        if (what, name) not in self._paths:
            from .graphstore import TYPE_KINDS

            query, given = {
                "type": ("SELECT DISTINCT f.path FROM symbols s JOIN files f ON s.file_id=f.id WHERE s.name=? AND f.is_test=0 "
                         f"AND s.structural_kind IN ({','.join('?' * len(TYPE_KINDS))}) ORDER BY f.path", (name, *TYPE_KINDS)),
                "kind": ("SELECT DISTINCT f.path FROM calls c JOIN files f ON c.src_file_id=f.id WHERE c.callee_name=? AND c.kind='ref' "
                         "AND c.role='super' AND f.is_test=0 ORDER BY f.path", (name,)),
                "file": ("SELECT path FROM files WHERE is_test=0 AND path LIKE ? ORDER BY path", (f"%/{name}.kt",)),
            }[what]
            self._paths[(what, name)] = [row[0] for row in self._store.conn.execute(query, given)]
        return self._paths[(what, name)]

    def _files(self, what: str, name: str, before: bool) -> List[_File]:
        """Those files and the changed ones, as they were at the base or as they are now."""
        paths = dict.fromkeys([*self._mapped(what, name), *self._before])
        return [self._before[p] if before and p in self._before else self._file(p) for p in paths]

    def meant(self, ref: TypeRef, near: _File, before: bool) -> TypeRef:
        """The type ``ref`` stands for, when it is a ``typealias``."""
        for _ in range(4):
            if ref.name in _ALIKE or ref.name in _UNTYPED or ref.args:
                break
            files = [near] if ref.name in near.aliases else self._files("file", ref.name, before)
            stands_for = [f.aliases[ref.name] for f in files if ref.name in f.aliases]
            if len(stands_for) != 1:
                break
            ref = replace(stands_for[0], nullable=ref.nullable or stands_for[0].nullable)
        return ref

    def declared(self, ref: TypeRef, near: _File, before: bool) -> List[Shape]:
        """The types ``ref`` may mean in the code of ``near``, at the base or now: none for one that
        this repository does not declare, several when it cannot tell which."""
        found = [shape for file in self._files("type", ref.name, before) for shape in file.types.get(ref.name, ())]
        if ref.within:
            found = [s for s in found if ref.within in (s.within, s.package.rpartition(".")[2])] or found
        imported = near.imports.get(ref.name)
        for among in ([s for s in found if s.path == near.path], [s for s in found if imported in (s.package, f"{s.package}.{s.within}")],
                      [s for s in found if s.package == near.package]):
            if among:
                return among
        return found

    def kinds(self, shape: Shape, before: bool) -> Dict[str, Shape]:
        """The types that extend ``shape``."""
        return {kind.name: kind for file in self._files("kind", shape.name, before) for kinds in file.types.values() for kind in kinds
                for parent in kind.parents if parent.name == shape.name and shape in self.declared(parent, file, before)}

    def near(self, shape: Shape, before: bool) -> _File:
        return self._before[shape.path] if before and shape.path in self._before else self._file(shape.path)

    def members(self, shape: Shape, before: bool, depth: int = 4) -> Dict[str, Member]:
        """A type's members and those it inherits."""
        out = dict(shape.members)
        for parent in shape.parents if depth else ():
            above = self.declared(parent, self.near(shape, before), before)
            if len(above) == 1 and above[0] is not shape:
                given = dict(zip(above[0].parameters, parent.args))
                for name, member in self.members(above[0], before, depth - 1).items():
                    type_ = _given(member.type, given)
                    out.setdefault(name, replace(member, type=type_, optional=member.optional or bool(type_ and type_.nullable)))
        return out


class _Comparison:
    """The differences between two declared types, as one side of the wire sees them:
    a response's (``gives``), which a client reads, or a request's, which it sends."""

    def __init__(self, contracts: Contracts, gives: bool, sure: bool = True) -> None:
        self._contracts, self._gives, self._sure = contracts, gives, sure
        self.findings: List[Finding] = []
        self._seen: Set[Tuple[bool, _Place, _Place]] = set()

    def unsure(self) -> "_Comparison":
        """The same for a type that may not be the one on the wire: what would break a client is to be checked."""
        other = _Comparison(self._contracts, self._gives, False)
        other.findings, other._seen = self.findings, self._seen
        return other

    def add(self, effect: str, why: str) -> None:
        effect = "check" if effect == "breaks" and not self._sure else effect
        if (effect, why) not in self.findings and ("breaks", why) not in self.findings:
            self.findings.append((effect, why))

    def types(self, old: Optional[TypeRef], new: Optional[TypeRef], before: _File, now: _File, where: str) -> None:
        if old is None or new is None:
            return  # one of them is not declared: nothing to compare
        said = f"{where}: {old} is now {new}"
        old, new = self._contracts.meant(old, before, True), self._contracts.meant(new, now, False)
        was, is_ = self._contracts.declared(old, before, True), self._contracts.declared(new, now, False)
        if _alike(old.name) != _alike(new.name) and (not was or not is_ or (was[0].values is None) != (is_[0].values is None)):
            self.add("check" if untyped(old) or untyped(new) else "breaks", said)
            return
        if not self._gives and old.name in _ANY_TEXT and new.name not in _ANY_TEXT:
            self.add("check", said)
        if self._gives and new.nullable and not old.nullable:
            self.add("breaks", f"{where} can now be null")
        if len(old.args) != len(new.args):
            self.add("breaks", said)
            return
        for mine, theirs in zip(old.args, new.args):
            if not self._gives and mine.nullable and not theirs.nullable:
                self.add("breaks", said)
            self.types(mine, theirs, before, now, where)
        if len(was) == 1 == len(is_):
            self._shapes(was[0], is_[0])
            return
        # The code does not say which of several it means.
        now_at = {(shape.path, shape.within): shape for shape in is_}
        for shape in was if is_ else ():
            other = now_at.get((shape.path, shape.within))
            if other is not None:
                self.unsure()._shapes(shape, other)
            else:
                self.add("check", f"one of the types named {shape.name} is gone")

    def text(self, old: Optional[TypeRef], new: Optional[TypeRef], before: _File, now: _File, where: str) -> None:
        """The same for a value in the URL or a header, which is text: one that takes any text still takes it."""
        if old is None or new is None:
            return
        if _alike(new.name) == "list" and new.args:
            old, new = (old.args[0] if _alike(old.name) == "list" and old.args else old), new.args[0]
        if new.name in _ANY_TEXT or (_alike(old.name), _alike(new.name)) == ("whole number", "decimal number"):
            return
        if old.name in _ANY_TEXT:
            self.add("check", f"{where}: {old} is now {new}")
            return
        self.types(old, new, before, now, where)

    def _shapes(self, was: Shape, is_: Shape, own: bool = False) -> None:
        """Compare two types; with ``own`` not what they inherit."""
        key = (self._sure, (was.path, was.within, was.name), (is_.path, is_.within, is_.name))
        if key in self._seen:
            return
        self._seen.add(key)
        if was.rules != is_.rules:
            self.add("check", f"{is_.name}'s annotations changed")
        if was.values is not None and is_.values is not None:
            self._values(was, is_)
            return
        old, new = (was.members, is_.members) if own else (self._contracts.members(was, True), self._contracts.members(is_, False))
        before, now = self._contracts.near(was, True), self._contracts.near(is_, False)
        for name, member in old.items():
            other = new.get(name)
            if other is None:
                self.add("breaks", f"{was.name}.{name} is gone" if self._gives else f"{was.name} no longer takes {name}")
                continue
            if not self._gives and member.optional and not other.optional:
                self.add("breaks", f"{is_.name} now needs {name}")
            elif not self._gives and member.type and other.type and member.type.nullable and not other.type.nullable:
                self.add("breaks", f"{is_.name}.{name} can no longer be null")
            if member.rules != other.rules:
                self.add("check", f"{is_.name}.{name}'s annotations changed")
            self.types(member.type, other.type, before, now, f"{is_.name}.{name}")
        for name, member in new.items():
            if name not in old:
                if self._gives:
                    self.add("adds", f"{is_.name} gains {name}")
                else:
                    self.add(*(("adds", f"{is_.name} takes {name}") if member.optional else ("breaks", f"{is_.name} now needs {name}")))
        self._kinds(was, is_)

    def _kinds(self, was: Shape, is_: Shape) -> None:
        """Compare the types that extend them: what is sent as a sealed type is one of its kinds."""
        old, new = self._contracts.kinds(was, True), self._contracts.kinds(is_, False)
        against = self if was.closed or is_.closed else self.unsure()
        for name, shape in old.items():
            if name in new:
                against._shapes(shape, new[name], own=True)
            else:
                against.add("check" if self._gives else "breaks", f"{is_.name} loses the kind {name}")
        for name in new:
            if name not in old:
                against.add("breaks" if self._gives else "adds", f"{is_.name} gains the kind {name}")

    def _values(self, was: Shape, is_: Shape) -> None:
        old, new = was.values or {}, is_.values or {}
        for value in new:
            if value not in old:  # a client that knows the old ones may refuse to read it
                self.add("breaks" if self._gives else "adds", f"{is_.name} gains the value {value}")
            elif old[value] != new[value]:
                self.add("check", f"{is_.name}'s value {value} changed")
        for value in old:
            if value not in new:
                self.add("check" if self._gives else "breaks", f"{is_.name} loses the value {value}")


def verdict(findings: Iterable[Finding]) -> Tuple[str, List[str]]:
    """The worst effect among ``findings``, and why, worst first."""
    ordered = sorted(dict.fromkeys(findings), key=lambda finding: EFFECTS.index(finding[0]))
    return (ordered[0][0] if ordered else "none"), [why for _, why in ordered]
