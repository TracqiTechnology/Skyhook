"""AST extraction via tree-sitter.

Parses a source file once and runs its queries (``tags``, ``calls``, ``refs``,
``imports``) to produce a :class:`FileAST`: symbol definitions (with kind,
line range, enclosing scope, signature), call sites (callee name + line +
enclosing symbol), type references, and imports. This replaces Skyhook's
former regex symbol extraction.

Queries live in ``skyhook/queries/<lang_dir>/{tags,calls,refs,imports}.scm`` and
are loaded from package data. ``<name><ext>.scm`` beside one (``calls.tsx.scm``)
adds patterns for that extension only, for node types one grammar variant
lacks. A language with no query directory or no installed grammar yields an
empty :class:`FileAST` (graceful skip).

Capture conventions: ``@name`` is the symbol; ``@qualifier`` its receiver;
``@prefix`` a module path to join onto an import's ``@name``; ``@skip`` marks a
node that must not count as a call even if another pattern captured it.

Four more queries say how code is tied together other than by a call:
``supers`` (``@super``, a type that the type ``@name`` extends or implements, or
that a Swift extension of ``@extended`` conforms it to), ``fields`` (properties,
``@definition.field``), ``fieldreads`` (``@qualifier.@name`` on a variable or
``this``) and ``frameworks``/``messages`` (what Dagger binds, Spring delivers and a
GenServer is sent; see :mod:`skyhook.links`).
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from importlib import resources
from typing import Dict, List, Optional, Set, Tuple

from . import endpoints as _endpoints
from . import grammars, kotlin, terms
from .graphstore import TYPE_KINDS

# Skyhook language string -> query subdirectory name.
_LANG_DIR: Dict[str, str] = {
    "Python": "python",
    "Swift": "swift",
    "Kotlin": "kotlin",
    "Java": "java",
    "JavaScript": "javascript",
    "TypeScript": "typescript",
    "Go": "go",
    "Elixir": "elixir",
}

# structural kind (from the @definition.<x> capture) -> fallback kind handed to
# scanner._symbol_kind, preserving today's human vocabulary ("model"/"other"/...).
_KIND_FALLBACK: Dict[str, str] = {
    "class": "model",
    "struct": "model",
    "protocol": "model",
    "interface": "model",
    "enum": "model",
    "object": "model",
    "record": "model",
    "module": "module",
    "function": "other",
    "method": "other",
    "constant": "other",
    "type": "model",
}

# Backstops against pathological input, not budgets: hitting the defs cap
# silently truncates a file and breaks byte-range scope assignment for later
# symbols, so they sit well above any hand-written file (a 10,000-line module
# has a few hundred definitions).
_DEFS_CAP = 5000
_IMPORTS_CAP = 80
_CALLS_CAP = 50000
_REFS_CAP = 20000

def _normalize_qualifier(text: Optional[str]) -> Optional[str]:
    """Keep qualifiers usable for name matching: dotted identifier chains and
    the self-reference keywords. Lambda receivers, call chains, literals etc.
    normalize to None."""
    if not text:
        return None
    text = re.sub(r"^super(?:\(\)|<\w+>)$", "super", text.strip())  # Python's and Kotlin's
    if not text or len(text) > 80:
        return None
    if text in ("this", "self", "super"):
        return text
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", text):
        return text
    return None


@dataclass
class SymbolDef:
    name: str
    structural_kind: str  # function | class | method | ...
    kind_fallback: str  # fed to scanner._symbol_kind
    start_line: int  # 1-indexed
    end_line: int
    scope: Optional[str] = None  # enclosing symbol name, or None at top level
    signature: str = ""
    start_byte: int = 0
    end_byte: int = 0
    # The type an extension function extends ("Vehicle" in `fun Vehicle.toJson()`);
    # one declared inside a class (``scope`` set) is callable only within it.
    receiver: Optional[str] = None
    # It is in its ``scope`` by a Go receiver or a Swift extension, and not by its place.
    added: bool = False
    # Only its own file can use it.
    private: bool = False
    # Of an Elixir handle_call/handle_cast/handle_info clause: the tag of the message
    # it takes (``list`` for ``{:list, x}``), or ``*`` for any.
    pattern: Optional[str] = None
    # An interface or protocol, or a member with no body of its own that is in one or marked
    # abstract: a call of such a member always runs an override.
    abstract: bool = False
    # How many arguments an Elixir function takes, which is part of what names it
    # (`create/1` is not `create/2`), and the fewest when defaults let it take fewer
    # (`def open(c, opts \\ [])` is open/1 and open/2); None where it is not counted.
    arity: Optional[int] = None
    arity_min: Optional[int] = None


@dataclass
class CallSite:
    callee_name: str
    line: int
    enclosing: Optional[str] = None  # name of the symbol containing the call
    # Its index in FileAST.defs: a file may define several symbols of one name
    # (`fun Vehicle.toJson()`, `fun Trip.toJson()`), and each keeps its own calls.
    enclosing_index: Optional[int] = None
    qualifier: Optional[str] = None  # receiver/qualifier text ("foo" in foo.bar())
    # The qualifier's type, when it is a variable whose declaration says it
    # ("Vehicle" for `entity.toJson()` after `val entity = x as Vehicle`).
    qualifier_type: Optional[str] = None
    # "call", or "ref" for a type named in a signature, property or supertype.
    # A type that is only ever injected or annotated has no call site; without
    # its references, "who uses this?" comes back empty. "value" for a name that
    # is a function's if there is one, passed on without a call: `xs.map(parse)`.
    # "field" for a property read or written on a variable of a known type or on
    # `this`, and "message" for one a GenServer is sent (``callee_name`` is the
    # handler, ``qualifier`` the module, None when it is not known).
    kind: str = "call"
    # What a reference is for, when it ties two symbols together: "super" (a
    # supertype of ``enclosing``, or of ``qualifier`` for a Swift extension),
    # "impl"/"bound" (Dagger), "listens"/"publishes" (Spring events), and
    # "message:<tag>" for a message.
    role: Optional[str] = None
    # How many arguments an Elixir call passes (`adapter.open(config)` is of open/1).
    arity: Optional[int] = None


@dataclass
class ImportRef:
    target: str
    line: int
    opens: bool = False  # Elixir's `import` and `use`: what is in it is then called by its bare name


@dataclass
class FileAST:
    language: str = ""
    defs: List[SymbolDef] = field(default_factory=list)
    calls: List[CallSite] = field(default_factory=list)
    imports: List[ImportRef] = field(default_factory=list)
    package: Optional[str] = None  # declared package/namespace (kotlin/java/go)
    # Ranking units: (index into ``defs`` or None for top-level lines, term counts,
    # token count). See :mod:`skyhook.terms`.
    units: List[tuple] = field(default_factory=list)
    # HTTP routes the file serves and paths it calls (see skyhook.endpoints).
    endpoints: List["_endpoints.Endpoint"] = field(default_factory=list)
    had_error: bool = False
    parsed: bool = False  # True when tree-sitter actually ran

    def empty(self) -> bool:
        return not (self.defs or self.calls or self.imports)


_QUERY_CACHE: Dict[str, Optional[str]] = {}


def _load_query(lang_dir: str, name: str) -> Optional[str]:
    key = f"{lang_dir}/{name}"
    if key in _QUERY_CACHE:
        return _QUERY_CACHE[key]
    try:
        text = (
            resources.files("skyhook").joinpath("queries", lang_dir, f"{name}.scm").read_text()
        )
    except (FileNotFoundError, ModuleNotFoundError, OSError):
        text = None
    _QUERY_CACHE[key] = text
    return text


def _query_source(lang_dir: str, name: str, ext: str) -> Optional[str]:
    """The ``name`` query for a language, plus its extension-only patterns if any."""
    base = _load_query(lang_dir, name)
    extra = _load_query(lang_dir, f"{name}{ext}") if ext else None
    if base and extra:
        return base + "\n" + extra
    return base or extra


def _structural_kind(capture_name: str) -> str:
    # "definition.function" -> "function"; "definition.class" -> "class".
    return capture_name.split(".", 1)[1] if "." in capture_name else capture_name


def _is_private(language: str, node) -> bool:
    """Whether only its own file can use what ``node`` declares. TypeScript's ``private`` is not
    counted: a test gets round it."""
    if language in ("Kotlin", "Java", "Swift"):
        return any(word.text in (b"private", b"fileprivate")
                   for child in node.children if child.type == "modifiers" for word in child.children)
    if language != "Elixir" or not node.children or node.children[0].text not in (b"defp", b"defmacrop"):
        return False
    while node := node.parent:  # what a macro quotes belongs to the module that uses it
        if node.type == "call" and node.children[0].text == b"quote":
            return False
    return True


def _added_to(language: str, node) -> Optional[str]:
    """The type that a definition outside of it is a member of: a Go method's receiver, or the type
    that the Swift ``extension`` around it adds to."""
    if language == "Go":
        receiver = node.child_by_field_name("receiver") if node.type == "method_declaration" else None
        found = re.search(rb"(\w+)\s*(?:\[[^\]]*\])?\s*,?\s*\)$", receiver.text) if receiver else None
        return found.group(1).decode("utf-8", "replace") if found else None
    while language == "Swift" and (node := node.parent):
        if node.type == "class_declaration":
            type_node = next((c for c in node.children if c.type == "user_type"), None)
            return _type_name(type_node) if any(c.type == "extension" for c in node.children) else None
    return None


# Nodes that are a written name, and those whose first child is the type they write.
_NAME_NODES = frozenset({"identifier", "type_identifier", "simple_identifier", "property_identifier", "field_identifier"})
_HEAD_FIRST = frozenset({"generic_type", "subscript", "constructor_invocation", "explicit_delegation", "nullable_type"})
_NOT_NAMES = frozenset({"type_arguments", "value_arguments", "arguments", "argument_list", "type_parameters", "comment"})


def _super_name(node) -> Optional[str]:
    """The name of a written supertype: ``Base`` for ``shop.Base<T>``, ``base.Base``,
    ``Base(x)`` and ``Generic[T]``; an Elixir alias in full."""
    while node is not None:
        if node.type in _NAME_NODES or node.type == "alias":
            return node.text.decode("utf-8", "replace") or None
        kids = [c for c in node.named_children if c.type not in _NOT_NAMES]
        if not kids:
            return None
        node = kids[0] if node.type in _HEAD_FIRST else kids[-1]
    return None


def _receiver_name(node) -> Optional[str]:
    """The name a Go method calls its receiver (``c`` of ``func (c *Cart) Count()``), from inside it."""
    while node is not None and node.type not in ("method_declaration", "function_declaration", "func_literal"):
        node = node.parent
    receiver = node.child_by_field_name("receiver") if node is not None and node.type == "method_declaration" else None
    param = next((c for c in receiver.named_children if c.type == "parameter_declaration"), None) if receiver else None
    name = param.child_by_field_name("name") if param is not None else None
    return name.text.decode("utf-8", "replace") if name is not None else None


def _operator(node) -> bytes:
    """A binary operator's operator: ``|>`` of ``a |> f()``."""
    found = node.child_by_field_name("operator")
    return found.text if found is not None else b""


_HANDLER_NAMES = frozenset({b"handle_call", b"handle_cast", b"handle_info"})
_HANDLERS = {"call": "handle_call", "cast": "handle_cast", "send": "handle_info", "send_after": "handle_info"}


def _message_tag(node, catch_all: bool = False) -> Optional[str]:
    """The tag of an Elixir message: ``list`` for ``:list``, ``list/2`` for ``{:list, x}``
    (a tuple of another size is another message). In a clause's pattern, ``*`` for a
    variable, which takes any; ``{:list, _} = request`` is the tuple's."""
    if node.type == "atom":
        return node.text.decode("utf-8", "replace").lstrip(":") or None
    if node.type == "tuple" and node.named_children and node.named_children[0].type == "atom":
        tag = _message_tag(node.named_children[0])
        size = sum(1 for c in node.named_children if c.type != "comment")
        return f"{tag}/{size}" if tag else None
    if node.type == "binary_operator" and _operator(node) == b"=":
        sides = [node.child_by_field_name("left"), node.child_by_field_name("right")]
        tags = [_message_tag(side) for side in sides if side is not None]
        return next((t for t in tags if t), "*" if catch_all else None)
    if catch_all and node.type == "identifier":
        return "*"
    return None


def _clause_pattern(name_node) -> Optional[str]:
    """What message the clause whose name is ``name_node`` takes (see :func:`_message_tag`)."""
    args = next((c for c in name_node.parent.named_children if c.type == "arguments"), None) if name_node.parent else None
    return _message_tag(args.named_children[0], catch_all=True) if args is not None and args.named_children else None


# Members that are only a signature: a Swift protocol's requirements, a TypeScript interface's or abstract class's.
_SIGNATURE_ONLY = frozenset({"protocol_function_declaration", "protocol_property_declaration", "method_signature",
                             "abstract_method_signature", "property_signature"})
_MAY_HAVE_BODY = frozenset({"function_declaration", "method_declaration", "property_declaration"})
_BODIES = frozenset({"function_body", "block", "statement_block", "getter", "setter", "property_delegate",
                     "computed_property", "="})  # `=`: a Kotlin initializer or expression body
_TYPE_NODES = frozenset({"class_declaration", "interface_declaration", "protocol_declaration", "object_declaration",
                         "abstract_class_declaration", "enum_declaration", "struct_declaration"})


def _declares_interface(node) -> bool:
    """``interface``/``protocol`` declarations; Kotlin writes one as a class with an ``interface`` keyword."""
    return node.type in ("interface_declaration", "protocol_declaration") or (
        node.type == "class_declaration" and any(c.type == "interface" for c in node.children))


def _abstract(node) -> bool:
    """Whether ``node`` declares an interface, or a member with no body of its own that is in an
    interface or marked ``abstract``: read from the tree, so an annotation on its own line hides nothing."""
    if node is None:
        return False
    if _declares_interface(node) or node.type in _SIGNATURE_ONLY:
        return True
    if node.type == "unary_operator" and node.text.startswith((b"@callback", b"@macrocallback")):
        return True  # an Elixir behaviour's callback
    if node.type == "decorated_definition":  # Python's `@abstractmethod` (or `@abc.abstractmethod`)
        node = node.child_by_field_name("definition") or node
    if node.type == "function_definition" and node.parent is not None and node.parent.type == "decorated_definition":
        return any(c.type == "decorator" and c.text.rstrip().endswith(b"abstractmethod") for c in node.parent.children)
    if node.type not in _MAY_HAVE_BODY or any(c.type in _BODIES for c in node.children):
        return False
    if any(c.type == "modifiers" and b"abstract" in c.text.split() for c in node.children):
        return True
    owner = node.parent
    while owner is not None and owner.type not in _TYPE_NODES:
        owner = owner.parent
    return owner is not None and _declares_interface(owner)


def _passes(name_node) -> Optional[int]:
    """The arguments an Elixir call passes: 2 for ``adapter.open(config, opts)``, and one more
    when a pipe passes the first (``config |> adapter.open(opts)``)."""
    call = name_node.parent
    while call is not None and call.type != "call":
        call = call.parent  # the name of `adapter.open(...)` is in its target's `dot`
    if call is None:
        return None
    args = next((c for c in call.named_children if c.type == "arguments"), None)
    count = len([c for c in args.named_children if c.type != "comment"]) if args is not None else 0
    if any(c.type == "do_block" for c in call.named_children):
        count += 1  # `adapter.run x do ... end` passes the block as a last `do:` argument
    up = call.parent
    if up is not None and up.type == "binary_operator" and _operator(up) == b"|>" \
            and up.child_by_field_name("right") is not None and up.child_by_field_name("right").start_byte == call.start_byte:
        count += 1
    return count


def _arity(name_node) -> Tuple[int, int]:
    """The fewest and most arguments an Elixir function, clause or callback takes, from the name it
    is defined by: ``(2, 2)`` for ``def create(adapter, config)``, ``(0, 0)`` for ``def tick, do:``,
    ``(1, 2)`` for ``def open(config, opts \\ [])``."""
    call = name_node.parent
    if call is None or call.type != "call":
        return 0, 0  # `def tick, do: ...`
    args = next((c for c in call.named_children if c.type == "arguments"), None)
    params = [c for c in args.named_children if c.type != "comment"] if args is not None else []
    defaults = sum(1 for p in params if p.type == "binary_operator" and _operator(p) == b"\\\\")
    return len(params) - defaults, len(params)


def _signature(node, source: bytes) -> str:
    text = source[node.start_byte : node.end_byte].decode("utf-8", "replace")
    first = text.splitlines()[0].strip() if text else ""
    return first[:160]


class _Decorators:
    """Where Python's decorators are: what is in one counts for the function it is put on."""

    def __init__(self, language: str, root):
        found = grammars.run_matches(grammars.compile_query(language, "(decorated_definition) @name", ""), root) if language == "Python" else ()
        self.all = sorted((each.start_byte, each.end_byte, node.children[-1].start_byte)
                          for _pat, caps in found for node in caps["name"] for each in node.children[:-1])
        self.starts = [start for start, _end, _of in self.all]

    def place(self, node) -> int:
        """The place in the file that ``node`` counts for."""
        i = bisect.bisect_right(self.starts, node.start_byte) - 1
        return self.all[i][2] if i >= 0 and node.start_byte < self.all[i][1] else node.start_byte


class _Around:
    """The definitions around a place in the file, looked up without going through all of them."""

    def __init__(self, defs: List[SymbolDef]):
        self.defs = sorted(defs, key=lambda d: (d.start_byte, -d.end_byte))
        self.starts = [d.start_byte for d in self.defs]
        self.outer: List[int] = []  # for each, the one it is in, or -1
        for i, d in enumerate(self.defs):
            outer = i - 1
            while outer >= 0 and self.defs[outer].end_byte <= d.start_byte:
                outer = self.outer[outer]
            self.outer.append(outer)

    def all(self, byte_pos: int) -> List[SymbolDef]:
        """Innermost first."""
        found, i = [], bisect.bisect_right(self.starts, byte_pos) - 1
        while i >= 0:
            if self.defs[i].end_byte > byte_pos:
                found.append(self.defs[i])
            i = self.outer[i]
        return found

    def innermost(self, byte_pos: int) -> Optional[SymbolDef]:
        return next(iter(self.all(byte_pos)), None)


# Per language: the nodes a declared name is visible inside, and of those, the
# ones whose names are visible throughout (a class's properties, a function's
# parameters) rather than from the declaration on (a local in a block).
_JS_SCOPES = frozenset({
    "program", "class_body", "function_declaration", "generator_function_declaration", "function_expression",
    "function", "method_definition", "arrow_function", "statement_block", "for_statement", "for_in_statement",
    "catch_clause",
})
_JS_WHOLE = frozenset({"program", "class_body", "function_declaration", "generator_function_declaration",
                       "function_expression", "function", "method_definition", "arrow_function", "catch_clause"})
_SCOPE_NODES = {
    "Kotlin": frozenset({
        "source_file", "class_declaration", "object_declaration", "class_body", "function_declaration",
        "secondary_constructor", "anonymous_function", "lambda_literal", "block", "statements",
        "for_statement", "catch_block", "control_structure_body", "when_entry", "getter", "setter",
        "anonymous_initializer",
    }),
    "Swift": frozenset({
        "source_file", "class_body", "protocol_body", "enum_class_body", "function_declaration", "init_declaration",
        "subscript_declaration", "lambda_literal", "statements", "computed_property", "computed_getter",
        "computed_setter", "for_statement", "catch_block", "if_statement", "switch_entry",
    }),
    "Java": frozenset({
        "program", "class_body", "interface_body", "enum_body", "record_declaration", "method_declaration",
        "constructor_declaration", "compact_constructor_declaration", "lambda_expression", "block", "for_statement",
        "enhanced_for_statement", "catch_clause", "if_statement",
    }),
    "TypeScript": _JS_SCOPES,
    "JavaScript": _JS_SCOPES,
    # A Python name is the function's, wherever in it it is bound.
    "Python": frozenset({"module", "class_definition", "function_definition", "lambda", "list_comprehension",
                         "set_comprehension", "dictionary_comprehension", "generator_expression"}),
    "Go": frozenset({"source_file", "function_declaration", "method_declaration", "func_literal", "block",
                     "for_statement", "if_statement", "expression_switch_statement", "type_switch_statement",
                     "expression_case", "type_case", "communication_case", "default_case"}),
}
_WHOLE_SCOPES = {
    "Kotlin": frozenset({"source_file", "class_declaration", "object_declaration", "class_body",
                         "function_declaration", "secondary_constructor", "anonymous_function"}),
    "Swift": frozenset({"source_file", "class_body", "protocol_body", "enum_class_body", "function_declaration",
                        "init_declaration", "subscript_declaration", "lambda_literal"}),
    "Java": frozenset({"program", "class_body", "interface_body", "enum_body", "record_declaration",
                       "method_declaration", "constructor_declaration", "compact_constructor_declaration",
                       "lambda_expression", "catch_clause"}),
    "TypeScript": _JS_WHOLE,
    "JavaScript": _JS_WHOLE,
    # In a Python function a read is of what the name was last bound to before it (`x = A(); x = B()`);
    # a comprehension's names are bound before its body is, wherever they are written.
    "Python": frozenset({"module", "class_definition", "list_comprehension", "set_comprehension",
                         "dictionary_comprehension", "generator_expression"}),
    "Go": frozenset({"source_file", "function_declaration", "method_declaration", "func_literal"}),
}
# Where an `if` binds a name for its first branch only (`if let car = other { } else { }`).
_THEN_ONLY = frozenset({"Swift"})
# A loop's name is bound once its collection is read: `for car in car.parts` reads the car further out.
_ITERABLE_FIELDS = {"for_statement": ("right", "collection"), "for_in_statement": ("right",),
                    "enhanced_for_statement": ("value",), "range_clause": ("right",)}
# Per language: the assignment whose names an earlier declaration in the scope already holds (`car = load()`
# keeps the type car had; Go's `car, err := f()` declares only err). In JavaScript one declares nothing.
_ASSIGNMENTS = {"Python": "assignment", "Go": "short_var_declaration",
                "TypeScript": "assignment_expression", "JavaScript": "assignment_expression"}
_ASSIGNMENT_DECLARES_NOTHING = frozenset({"TypeScript", "JavaScript"})
# Where a function's body reads its outer function's names when it runs, after they are all bound.
_DEFERRED = {"Python": frozenset({"function_definition", "lambda"})}
# Per language: the statements whose names are visible only once they end (`let x = x.y` reads an outer x).
_DECLARATIONS = {
    "Swift": frozenset({"property_declaration", "guard_statement"}),
    "Java": frozenset({"local_variable_declaration"}),
    "TypeScript": frozenset({"lexical_declaration", "variable_declaration"}),
    "JavaScript": frozenset({"lexical_declaration", "variable_declaration"}),
    "Go": frozenset({"var_declaration", "short_var_declaration"}),
    "Python": frozenset({"expression_statement"}),
}
_CLASS_SCOPES = frozenset({"class_declaration", "object_declaration", "class_body", "protocol_body",
                           "enum_class_body", "interface_body", "enum_body", "record_declaration", "class_definition"})
# Where a class's own members are named only through `this.` or `self.`, never bare.
_MEMBERS_THROUGH_SELF = frozenset({"TypeScript", "JavaScript", "Python"})
# Where a variable's type also binds the calls made on it (elsewhere it is read for fields only).
_CALLS_TYPED = frozenset({"Kotlin"})
_WRAPPED_TYPES = frozenset({"nullable_type", "optional_type", "pointer_type", "type_annotation"})
# What an annotation can hold that is no one type: `Vehicle | Other`, `Vehicle[]`.
_NOT_ONE_TYPE = frozenset({"union_type", "intersection_type", "array_type", "tuple_type", "function_type",
                           "object_type", "conditional_type", "parenthesized_type", "readonly_type", "lookup_type",
                           "literal_type", "constructor_type", "type_query", "index_type_query"})
# The structural kinds that declare a type, whose members and supertypes are tied to it.
_TYPE_KINDS = frozenset(TYPE_KINDS)
_NAMES = frozenset({"identifier", "simple_identifier"})  # a bare name, not `a.b` or a call


def _type_name(node) -> Optional[str]:
    """The simple name of a written type: ``Vehicle`` for ``Vehicle``,
    ``com.x.Vehicle``, ``Vehicle?`` and ``Vehicle<T>``."""
    annotated = False
    while node is not None and node.type in _WRAPPED_TYPES:  # `Vehicle?`, `*Vehicle`, `: Vehicle`
        annotated = annotated or node.type == "type_annotation"
        node = next((c for c in node.named_children if c.type != "comment"), None)
    if node is None or (annotated and node.type in _NOT_ONE_TYPE):
        return None
    if node.type in ("identifier", "type_identifier", "simple_identifier"):
        names = [node]
    else:
        names = [c for c in node.named_children if c.type in ("identifier", "type_identifier", "simple_identifier")]
    if not names:
        return None
    name = names[-1].text.decode("utf-8", "replace")
    return name if name and name != "var" else None  # Java's `var x = ...` names no type


_VAR_NAMES = frozenset({"identifier", "simple_identifier", "property_identifier"})


def _member_of_self(node):
    """The member name of ``this.car`` (``self.car``), or None for anything else."""
    kids = node.named_children
    if node.type == "navigation_expression" and len(kids) == 2:
        if kids[0].type == "this_expression":  # Kotlin
            return kids[1]
        if kids[0].type == "self_expression" and kids[1].type == "navigation_suffix":  # Swift
            return kids[1].child_by_field_name("suffix")
    elif node.type == "field_access":  # Java
        of = node.child_by_field_name("object")
        return node.child_by_field_name("field") if of is not None and of.type == "this" else None
    elif node.type == "member_expression":  # TypeScript, JavaScript
        of = node.child_by_field_name("object")
        return node.child_by_field_name("property") if of is not None and of.type == "this" else None
    elif node.type == "attribute":  # Python
        of = node.child_by_field_name("object")
        return node.child_by_field_name("attribute") if of is not None and of.text == b"self" else None
    return None


class _VarTypes:
    """The declared names of one file and their types, to say what type the
    variable a call is made on, or a field is read on, has."""

    def __init__(self, language: str, root, source: bytes, query_src: Optional[str], ext: str):
        self.scopes = _SCOPE_NODES.get(language, frozenset())
        self.whole = _WHOLE_SCOPES.get(language, frozenset())
        self.through_self = language in _MEMBERS_THROUGH_SELF
        self.deferred = _DEFERRED.get(language, frozenset())
        declarations = _DECLARATIONS.get(language, frozenset())
        assignment = _ASSIGNMENTS.get(language)
        # name -> [[visible_from, scope_start, scope_end, scope_type, type]], in source order
        self.decls: Dict[str, List[list]] = {}
        self.fields: Dict[str, Dict[str, Optional[str]]] = {}  # a Go struct's fields and their types
        if not query_src or not self.scopes:
            return
        query = grammars.compile_query(language, query_src, ext)
        found: Dict[int, list] = {}  # var node start -> [node, type, the name whose type it takes]
        members: Dict[int, list] = {}  # `this.car = new Vehicle()`: [member, type, whether it is declared]
        for _pat, caps in grammars.run_matches(query, root):
            if caps.get("struct") and caps.get("member") and caps.get("type"):
                self.fields.setdefault(caps["struct"][0].text.decode("utf-8", "replace"), {})[
                    caps["member"][0].text.decode("utf-8", "replace")] = _type_name(caps["type"][0])
                continue
            if caps.get("member"):
                typed = _type_name(caps["type"][0]) if caps.get("type") else (
                    caps["ctor"][0].text.decode("utf-8", "replace") if caps.get("ctor") else None)
                if typed and typed[:1].isupper():  # `self.car = make()` names no type
                    members.setdefault(caps["member"][0].start_byte, [caps["member"][0], typed, bool(caps.get("type"))])
                continue
            var_nodes = caps.get("var") or []
            if not var_nodes:
                continue
            var = var_nodes[0]
            if language == "Kotlin":
                parent = var.parent
                first = next((c for c in parent.named_children if c.type == var.type), None) if parent else None
                if first is None or first.start_byte != var.start_byte:
                    continue  # an identifier in a default value or an initializer, not the name declared
            entry = found.setdefault(var.start_byte, [var, None, None])
            type_nodes = caps.get("type") or []
            ctor_nodes = caps.get("ctor") or []
            if type_nodes and entry[1] is None:
                entry[1] = _type_name(type_nodes[0])
            elif ctor_nodes and entry[1] is None:
                ctor = ctor_nodes[0].text.decode("utf-8", "replace")
                if ctor[:1].isupper():
                    entry[1] = ctor
            if caps.get("alias"):
                entry[2] = caps["alias"][0]
        aliased = []
        bound: Set[Tuple[str, int, int]] = set()  # a name, and the scope it is declared in
        for var, type_name, alias in sorted(found.values(), key=lambda entry: entry[0].start_byte):
            scope = var.parent
            while scope is not None and scope.type not in self.scopes:
                scope = scope.parent
            # A companion object's members are visible throughout the class around
            # it, behind the class's own members of the same name (a body property
            # is in a narrower scope; a constructor parameter comes first).
            while scope is not None and scope.parent is not None and scope.parent.type == "companion_object":
                scope = scope.parent.parent
                while scope is not None and scope.type not in ("class_declaration", "object_declaration"):
                    scope = scope.parent
            if scope is None:
                continue
            name = var.text.decode("utf-8", "replace")
            if assignment and _assigned(var, scope, assignment) and (
                    language in _ASSIGNMENT_DECLARES_NOTHING
                    or (type_name is None and (name, scope.start_byte, scope.end_byte) in bound)):
                continue
            bound.add((name, scope.start_byte, scope.end_byte))
            # A local is visible after its whole declaration (`val x = x.y()` uses the
            # outer x); a lambda, loop, catch or setter parameter right after its name.
            holder = var.parent
            statement = holder
            while statement is not None and statement is not scope and statement.type not in declarations:
                statement = statement.parent
            if scope.type in self.whole:
                visible_from = scope.start_byte
            elif holder is not None and holder.type == "variable_declaration" and holder.parent is not None \
                    and holder.parent.type == "property_declaration":
                visible_from = holder.parent.end_byte
            elif statement is not None and statement is not scope:
                visible_from = statement.end_byte
            else:
                visible_from = var.end_byte
            node = var.parent
            while node is not None:
                iterable = next((n for n in map(node.child_by_field_name, _ITERABLE_FIELDS.get(node.type, ()))
                                 if n is not None), None)
                if iterable is not None and var.end_byte <= iterable.start_byte:
                    visible_from = max(visible_from, iterable.end_byte)
                if node is scope:
                    break
                node = node.parent
            end = scope.end_byte
            if scope.type == "if_statement" and language in _THEN_ONLY:
                otherwise = next((c for c in scope.children if c.type == "else"), None)
                end = otherwise.start_byte if otherwise is not None else end
            decl = [visible_from, scope.start_byte, end, scope.type, type_name]
            self.decls.setdefault(name, []).append(decl)
            if alias is not None and type_name is None:
                aliased.append((decl, alias))
        in_class: Dict[Tuple[int, str], list] = {}  # (class, member) -> [class scope, declared types, assigned types]
        for member, type_name, declared in members.values():
            scope = member.parent
            while scope is not None and not (scope.type in self.scopes and scope.type in _CLASS_SCOPES):
                scope = scope.parent
            if scope is not None:
                slot = in_class.setdefault((scope.start_byte, member.text.decode("utf-8", "replace")),
                                           [scope, set(), set()])
                slot[1 if declared else 2].add(type_name)
        for (_start, name), (scope, declared, assigned) in in_class.items():
            here = {id(d) for d in self.decls.get(name, ())
                    if d[3] in _CLASS_SCOPES and d[1] == scope.start_byte and d[2] == scope.end_byte}
            if any(d[4] is not None for d in self.decls.get(name, ()) if id(d) in here):
                continue  # the class says what it is: `car: Vehicle`
            # Visible throughout its class, through `this.`; of no one type when what is put in it differs.
            types = declared or assigned
            self.decls[name] = [d for d in self.decls.get(name, []) if id(d) not in here] + [
                [scope.start_byte, scope.start_byte, scope.end_byte, scope.type,
                 next(iter(types)) if len(types) == 1 else None]]
        for decl, alias in aliased:  # `if let car = car`: the type of the car it unwraps
            decl[4] = self.of(alias, skip=decl)

    def of(self, qualifier, skip=None) -> Optional[str]:
        """The type of the variable ``qualifier`` (a call's receiver node) names
        where it is used: ``entity``, ``entity!!``, ``car!`` or ``this.client``."""
        if qualifier is None or not self.decls:
            return None
        members_only = False
        node = qualifier
        if node.type == "unary_expression" and node.named_child_count == 1 and \
                node.text.decode("utf-8", "replace").endswith("!!"):
            node = node.named_children[0]
        elif node.type == "postfix_expression" and node.text.endswith(b"!") and node.named_children:
            node = node.named_children[0]  # Swift's `car!`
        elif node.type == "selector_expression" and self.fields:  # Go's `g.car`: a field of g's struct
            operand, field = node.child_by_field_name("operand"), node.child_by_field_name("field")
            owner = self.of(operand) if operand is not None and operand.type == "identifier" else None
            return self.fields.get(owner, {}).get(field.text.decode("utf-8", "replace")) if owner and field else None
        else:
            member = _member_of_self(node)
            if member is not None:
                node, members_only = member, True
        if node.type not in _VAR_NAMES:
            return None
        at = qualifier.start_byte
        runs = qualifier.parent if self.deferred else None  # the function the read is in, run once called
        while runs is not None and runs.type not in self.deferred:
            runs = runs.parent
        best = None
        for decl in self.decls.get(node.text.decode("utf-8", "replace"), ()):
            visible_from, start, end, scope_type, type_name = decl
            if decl is skip or not start <= at < end:
                continue
            later = runs is not None and start <= runs.start_byte and runs.end_byte <= end \
                and runs.end_byte - runs.start_byte < end - start  # in a function inside the scope
            if visible_from > at and not later:
                continue
            in_class = scope_type in _CLASS_SCOPES
            if (members_only and not in_class) or (in_class and self.through_self and not members_only):
                continue  # `this.car` is a member; in TypeScript or Python a bare `car` is not
            # The innermost scope declaring it wins; in a tie, the one bound last before the read,
            # then the first declared.
            if best is None or (end - start, -visible_from) < best[0]:
                best = ((end - start, -visible_from), type_name)
        return best[1] if best else None


def _assigned(var, scope, kind: str) -> bool:
    """Whether ``var`` is assigned to, on the left of a ``kind`` inside ``scope``."""
    node = var
    while node.parent is not None and node.parent is not scope:
        node = node.parent
        if node.type == kind:
            left = node.child_by_field_name("left")
            return left is not None and left.start_byte <= var.start_byte and var.end_byte <= left.end_byte
    return False


def _joined(found: FileAST, first: FileAST) -> FileAST:
    """``found`` with all that only ``first`` has, another parse of the same file."""
    index = {}  # a def's place in ``first`` -> its place in the result
    for i, d in enumerate(first.defs):
        index[i] = next((j for j, o in enumerate(found.defs)
                         if o.name == d.name and o.start_line <= d.end_line and d.start_line <= o.end_line), None)
        if index[i] is None:
            index[i] = len(found.defs)
            found.defs.append(d)
    have = {(c.callee_name, c.kind, c.line if c.kind == "call" else c.enclosing) for c in found.calls}
    for c in first.calls:
        if (c.callee_name, c.kind, c.line if c.kind == "call" else c.enclosing) not in have:
            c.enclosing_index = index.get(c.enclosing_index)
            found.calls.append(c)
    imports = {i.target for i in found.imports}
    found.imports += [i for i in first.imports if i.target not in imports]
    routes = {(e.role, e.method, e.path, e.line) for e in found.endpoints}
    found.endpoints += [e for e in first.endpoints if (e.role, e.method, e.path, e.line) not in routes]
    found.package = found.package or first.package
    return found


def extract_file(path: str, language: str, source: bytes,
                 topics: Optional["_endpoints.TopicNames"] = None, parsed_as: Optional[bytes] = None,
                 fields: bool = True) -> FileAST:
    """Parse ``source`` and return a :class:`FileAST`. Never raises. ``topics``
    says which calls and symbols publish or subscribe to message topics.
    ``parsed_as`` is the same source spelled so that the grammar takes it.
    ``fields`` (``graph.fields``) adds properties and what reads them."""
    result = FileAST(language=language)
    lang_dir = _LANG_DIR.get(language)
    if lang_dir is None:
        return result

    ext = "." + path.rsplit(".", 1)[-1] if "." in path else ""
    parser = grammars.get_parser(language, ext)
    if parser is None:
        return result

    try:
        tree = parser.parse(parsed_as or source)
    except Exception:
        return result
    result.parsed = True
    root = tree.root_node
    result.had_error = bool(getattr(root, "has_error", False))

    # Where each definition's own name sits, so a later pass never takes the
    # name in `def run(x)` or `class Foo` for a call to, or a use of, itself.
    def_name_starts: set = set()
    def_by_name_start: Dict[int, SymbolDef] = {}

    # --- definitions (tags) ---
    tags_src = _query_source(lang_dir, "tags", ext)
    if tags_src:
        query = grammars.compile_query(language, tags_src, ext)
        for _pat, caps in grammars.run_matches(query, root):
            name_nodes = caps.get("name") or []
            if not name_nodes:
                continue
            def_node = None
            structural = "function"
            for cap_name, nodes in caps.items():
                if cap_name.startswith("definition") and nodes:
                    def_node = nodes[0]
                    structural = _structural_kind(cap_name)
                    break
            name_node = name_nodes[0]
            def_name_starts.add(name_node.start_byte)
            anchor = def_node or name_node
            result.defs.append(
                SymbolDef(
                    name=name_node.text.decode("utf-8", "replace"),
                    structural_kind=structural,
                    kind_fallback=_KIND_FALLBACK.get(structural, "other"),
                    start_line=anchor.start_point[0] + 1,
                    end_line=anchor.end_point[0] + 1,
                    signature=_signature(anchor, source),
                    start_byte=anchor.start_byte,
                    end_byte=anchor.end_byte,
                    private=_is_private(language, anchor),
                    scope=(added_to := _added_to(language, anchor)),
                    added=bool(added_to),
                    pattern=_clause_pattern(name_node) if language == "Elixir" and name_node.text in _HANDLER_NAMES else None,
                    abstract=_abstract(anchor),
                    arity=_arity(name_node)[1] if language == "Elixir" and structural == "function" else None,
                    arity_min=_arity(name_node)[0] if language == "Elixir" and structural == "function" else None,
                )
            )
            def_by_name_start[name_node.start_byte] = result.defs[-1]
            if len(result.defs) >= _DEFS_CAP:
                break

    # A top-level `const x = make(() => ...)` is a function; the constant
    # pattern matching the same declaration is dropped.
    functions = {(d.name, d.start_byte) for d in result.defs if d.structural_kind != "constant"}
    if functions:
        result.defs = [d for d in result.defs if d.structural_kind != "constant" or (d.name, d.start_byte) not in functions]

    # Second pass: scope + method-vs-function (needs the full def set).
    around = _Around(result.defs)
    for d in result.defs:
        parent = next((o for o in around.all(d.start_byte) if o is not d), None)
        if parent is None and d.scope and d.structural_kind == "function":
            d.structural_kind = "method"
        if parent is not None:
            d.scope = parent.name
            if d.structural_kind == "function" and parent.structural_kind in (
                "class",
                "struct",
                "protocol",
                "interface",
                "enum",
                "object",
            ):
                d.structural_kind = "method"

    # --- extension receivers (optional per-language query) ---
    receivers_src = _load_query(lang_dir, "receivers")
    if receivers_src:
        query = grammars.compile_query(language, receivers_src, ext)
        for _pat, caps in grammars.run_matches(query, root):
            names = caps.get("name") or []
            receivers = caps.get("receiver") or []
            d = def_by_name_start.get(names[0].start_byte) if names else None
            if d is not None and receivers:
                d.receiver = _type_name(receivers[0])

    # --- package/namespace declaration (optional per-language query) ---
    package_src = _load_query(lang_dir, "package")
    if package_src:
        query = grammars.compile_query(language, package_src, ext)
        for _pat, caps in grammars.run_matches(query, root):
            nodes = caps.get("name") or []
            if nodes:
                result.package = nodes[0].text.decode("utf-8", "replace").strip() or None
                break

    # --- supertypes: one `ref` with the role "super" for each (see skyhook.links) ---
    def_index = {id(d): i for i, d in enumerate(result.defs)}
    tied: Dict[Tuple[int, str], CallSite] = {}  # (id of the def, type name) -> the reference with a role
    supers_src = _load_query(lang_dir, "supers")
    for _pat, caps in grammars.run_matches(grammars.compile_query(language, supers_src, ext), root) if supers_src else ():
        name = _super_name((caps.get("super") or [None])[0])
        if not name:
            continue
        if caps.get("extended"):  # `extension Service: Keychain`: of the type named, wherever it is
            extended = _type_name(caps["extended"][0])
            if extended and extended != name:
                result.calls.append(CallSite(callee_name=name, line=caps["super"][0].start_point[0] + 1,
                                             qualifier=extended, kind="ref", role="super"))
            continue
        owner = def_by_name_start.get(caps["name"][0].start_byte) if caps.get("name") else next(
            (d for d in around.all(caps["super"][0].start_byte) if d.structural_kind in _TYPE_KINDS), None)
        if owner is None or owner.name == name or (id(owner), name) in tied:
            continue
        tied[(id(owner), name)] = CallSite(callee_name=name, line=caps["super"][0].start_point[0] + 1, enclosing=owner.name,
                                           enclosing_index=def_index.get(id(owner)), kind="ref", role="super")

    # --- fields: symbols that hold no other code (appended after every other def) ---
    fields_src = _load_query(lang_dir, "fields") if fields else None
    held: set = set()  # (scope, name) of each field found
    field_names: set = set()  # where each field's own name is
    for _pat, caps in grammars.run_matches(grammars.compile_query(language, fields_src, ext), root) if fields_src else ():
        name_node, anchor = (caps.get("name") or [None])[0], (caps.get("definition.field") or [None])[0]
        if name_node is None or anchor is None:
            continue
        owner = around.innermost(anchor.start_byte)
        if owner is not None and owner.structural_kind in _TYPE_KINDS:
            scope = owner.name
        elif owner is not None and caps.get("_self") and owner.structural_kind == "method" and owner.scope:
            scope = owner.scope  # `self.items = []` in a method
        elif owner is None and language == "Swift":
            scope = _added_to(language, anchor)  # a property an extension adds
        else:
            scope = None
        name = name_node.text.decode("utf-8", "replace")
        if language == "Elixir":  # `defstruct [:items, total: 0]`
            name = name.strip().strip(":").strip()
        if not scope or (scope, name) in held:
            continue
        held.add((scope, name))
        field_names.add(name_node.start_byte)
        result.defs.append(SymbolDef(
            name=name, structural_kind="field", kind_fallback="other", start_line=anchor.start_point[0] + 1,
            end_line=anchor.end_point[0] + 1, scope=scope, signature=_signature(anchor, source),
            start_byte=anchor.start_byte, end_byte=anchor.end_byte, private=_is_private(language, anchor),
            added=owner is None, abstract=_abstract(anchor)))
    def_index = {id(d): i for i, d in enumerate(result.defs)}

    typed_calls = language in _CALLS_TYPED
    var_types = _VarTypes(language, root, source,
                          _load_query(lang_dir, "vartypes") if fields or typed_calls else None, ext)
    call_type = var_types.of if typed_calls else (lambda _node: None)

    # --- what a framework ties together: Dagger bindings, Spring events ---
    frameworks_src = _load_query(lang_dir, "frameworks")
    for _pat, caps in grammars.run_matches(grammars.compile_query(language, frameworks_src, ext), root) if frameworks_src else ():
        for role in ("impl", "bound", "listens", "publishes", "published"):
            node = (caps.get(role) or [None])[0]
            if role == "published":  # `publishEvent(event)`, `publishEvent(Placed(id))`: the event's type
                name = (call_type(node) if node is not None and node.type == "identifier" else
                        _super_name(node.named_children[0]) if node is not None and node.named_children else None)
                role = "publishes"
            else:
                name = _super_name(node) if node is not None else None
            enc = around.innermost(node.start_byte) if node is not None else None
            if name and enc is not None and (id(enc), name) not in tied:
                tied[(id(enc), name)] = CallSite(callee_name=name, line=node.start_point[0] + 1, enclosing=enc.name,
                                                 enclosing_index=def_index.get(id(enc)), kind="ref", role=role)
    result.calls.extend(tied.values())

    # --- messages a GenServer is sent ---
    messages_src = _load_query(lang_dir, "messages")
    for _pat, caps in grammars.run_matches(grammars.compile_query(language, messages_src, ext), root) if messages_src else ():
        how, target, message = caps["how"][0], caps["target"][0], caps["message"][0]
        enc = around.innermost(how.start_byte)
        call = how.parent if how.parent.type == "call" else how.parent.parent  # `send(..)` or `GenServer.call(..)`
        pipe = call.parent if call is not None else None
        piped = pipe is not None and pipe.type == "binary_operator" and _operator(pipe) == b"|>" \
            and pipe.child_by_field_name("right") == call
        if enc is None or (piped and target.start_byte >= call.start_byte):
            continue  # `server |> GenServer.call(msg)` is sent to the server: its pipe's pattern says so
        written = target.text.decode("utf-8", "replace")
        module = "__MODULE__" if written in ("__MODULE__", "self()") else written if target.type == "alias" else None
        result.calls.append(CallSite(
            callee_name=_HANDLERS[how.text.decode("utf-8", "replace")], line=how.start_point[0] + 1, enclosing=enc.name,
            enclosing_index=def_index.get(id(enc)), qualifier=module, kind="message",
            role="message:" + (_message_tag(message) or "")))

    # --- imports ---
    imports_src = _load_query(lang_dir, "imports")
    if imports_src:
        query = grammars.compile_query(language, imports_src, ext)
        seen: Dict[str, ImportRef] = {}
        for _pat, caps in grammars.run_matches(query, root):
            opens = language == "Elixir" and any(node.text != b"alias" for node in caps.get("_kw") or [])
            prefix_nodes = caps.get("prefix") or []
            prefix = prefix_nodes[0].text.decode("utf-8", "replace").strip() if prefix_nodes else ""
            for node in caps.get("name") or []:
                target = node.text.decode("utf-8", "replace").strip()
                if target and prefix:
                    # elixir `alias A.{B, C}` -> A.B, A.C; python `from .a import b` -> .a.b
                    target = f"{prefix}{'' if prefix.endswith('.') else '.'}{target}"
                if target in seen:
                    seen[target].opens |= opens
                elif target:
                    seen[target] = ImportRef(target=target, line=node.start_point[0] + 1, opens=opens)
                    result.imports.append(seen[target])
                    if len(result.imports) >= _IMPORTS_CAP:
                        break
            if len(result.imports) >= _IMPORTS_CAP:
                break

    # --- calls ---
    decorators = _Decorators(language, root)
    called: set = set()  # where each call's name is

    calls_src = _query_source(lang_dir, "calls", ext)
    if calls_src:
        query = grammars.compile_query(language, calls_src, ext)
        matches = list(grammars.run_matches(query, root))
        skipped = {node.start_byte for _pat, caps in matches for node in caps.get("skip") or []}
        for _pat, caps in matches:
            name_nodes = caps.get("name") or []
            if not name_nodes:
                continue
            node = name_nodes[0]
            if node.start_byte in skipped or node.start_byte in def_name_starts:
                continue
            called.add(node.start_byte)
            enc = around.innermost(decorators.place(node))
            qual_nodes = caps.get("qualifier") or []
            # "" for a receiver that is no plain name: `made().save()` is no call to a `save` of its own.
            qualifier = (_normalize_qualifier(qual_nodes[0].text.decode("utf-8", "replace")) or "") if qual_nodes else None
            result.calls.append(
                CallSite(
                    callee_name=node.text.decode("utf-8", "replace"),
                    line=node.start_point[0] + 1,
                    enclosing=enc.name if enc else None,
                    enclosing_index=def_index.get(id(enc)) if enc else None,
                    qualifier=qualifier,
                    qualifier_type=call_type(qual_nodes[0]) if qual_nodes else None,
                    arity=_passes(node) if language == "Elixir" else None,
                )
            )
            if len(result.calls) >= _CALLS_CAP:
                break

    # --- functions passed on without a call ---
    values_src = _query_source(lang_dir, "values", ext)
    if values_src:
        matches = list(grammars.run_matches(grammars.compile_query(language, values_src, ext), root))
        bound = {(id(around.innermost(node.start_byte)), node.text)
                 for _pat, caps in matches for node in caps.get("bound") or [] if node.start_byte not in def_name_starts}
        for _pat, caps in matches:
            for node in caps.get("name") or []:
                within = around.all(decorators.place(node))
                of = caps["qualifier"][0] if caps.get("qualifier") else None
                qualifier = _normalize_qualifier(of.text.decode("utf-8", "replace")) if of else None
                if len(result.calls) >= _CALLS_CAP or (of and not qualifier) or not of and any((id(d), node.text) in bound for d in [*within, None]):
                    continue
                enc = within[0] if within else None
                result.calls.append(
                    CallSite(callee_name=node.text.decode("utf-8", "replace"), line=node.start_point[0] + 1,
                             enclosing=enc.name if enc else None, enclosing_index=def_index.get(id(enc)) if enc else None,
                             qualifier=qualifier, qualifier_type=call_type(of) if of else None, kind="value")
                )

    # --- type references ---
    refs_src = _query_source(lang_dir, "refs", ext)
    if refs_src:
        query = grammars.compile_query(language, refs_src, ext)
        seen_refs: set = set()
        count = 0
        for _pat, caps in grammars.run_matches(query, root):
            for node in caps.get("name") or []:
                if node.start_byte in def_name_starts:
                    continue
                enc = around.innermost(node.start_byte)
                name = node.text.decode("utf-8", "replace")
                # One edge per (symbol, type): a reference outside any symbol has
                # no source to hang an edge on, and a type naming itself is noise.
                if enc is None or enc.name == name or (id(enc), name) in seen_refs or (id(enc), name) in tied:
                    continue
                seen_refs.add((id(enc), name))
                result.calls.append(
                    CallSite(callee_name=name, line=node.start_point[0] + 1, enclosing=enc.name,
                             enclosing_index=def_index.get(id(enc)), kind="ref")
                )
                count += 1
            if count >= _REFS_CAP:
                break

    # --- properties read or written: on a variable of a known type, or on `this` ---
    reads_src = _load_query(lang_dir, "fieldreads") if fields else None
    seen_reads: set = set()
    for _pat, caps in grammars.run_matches(grammars.compile_query(language, reads_src, ext), root) if reads_src else ():
        node, of = caps["name"][0], caps["qualifier"][0]
        if node.start_byte in called or node.start_byte in def_name_starts or node.start_byte in field_names:
            continue  # `this.run()` is a call; `self.items = []` in `__init__` declares the field
        enc = around.innermost(node.start_byte)
        if enc is None:
            continue
        written = of.text.decode("utf-8", "replace")
        if written in ("this", "self") or (language == "Go" and written == _receiver_name(node)):
            owner = enc.name if enc.structural_kind in _TYPE_KINDS else enc.scope
        else:
            # `Retry.LIMIT`: a name written as a type's is that type, if the repo has one of that name
            owner = var_types.of(of) or (written if written[:1].isupper() and of.type in _NAMES else None)
        name = node.text.decode("utf-8", "replace")
        if not owner or (id(enc), owner, name) in seen_reads:
            continue
        seen_reads.add((id(enc), owner, name))
        result.calls.append(CallSite(callee_name=name, line=node.start_point[0] + 1, enclosing=enc.name,
                                     enclosing_index=def_index.get(id(enc)), qualifier=written, qualifier_type=owner,
                                     kind="field"))

    # --- what the file calls by another name: `alias Shop.Orders, as: Bought` ---
    renames_src = _load_query(lang_dir, "renames")
    renamed: Dict[str, str] = {}
    for _pat, caps in grammars.run_matches(grammars.compile_query(language, renames_src, ext), root) if renames_src else ():
        _, slash, name = caps["name"][0].text.decode("utf-8", "replace").rpartition("/")
        if name := name.partition(".")[0] if slash else name:  # `cart` for "./shop/cart.js"
            renamed[caps["as"][0].text.decode("utf-8", "replace")] = name

    def named(text: Optional[str]) -> Optional[str]:
        head, dot, rest = (text or "").partition(".")
        return renamed[head] + dot + rest if head in renamed else text

    for c in result.calls if renamed else ():
        c.qualifier = named(c.qualifier)
        if c.kind == "ref":
            c.callee_name = named(c.callee_name)
    for each in result.imports if renamed and language == "Elixir" else ():
        each.target = named(each.target)

    if parsed_as is not None:
        for d in result.defs:
            d.name, d.scope = kotlin.named(d.name), d.scope and kotlin.named(d.scope)
        for c in result.calls:
            c.callee_name, c.enclosing, c.qualifier = kotlin.named(c.callee_name), c.enclosing and kotlin.named(c.enclosing), c.qualifier and kotlin.named(c.qualifier)

    # --- endpoints served and called, for wire edges (see skyhook.endpoints) ---
    # Fields hold no code: no route, no ranking unit is theirs.
    code = [d for d in result.defs if d.structural_kind != "field"]
    result.endpoints = _endpoints.extract(language, root, source, code, ext,
                                          topics or _endpoints.DEFAULT_TOPICS)

    if parsed_as is None and result.had_error and language == "Kotlin":
        repaired = kotlin.repaired(source)
        if repaired != source:
            result = _joined(extract_file(path, language, source, topics, repaired, fields), result)

    # --- words, for ranking where a task lands (see skyhook.terms) ---
    try:
        kept = [i for i, d in enumerate(result.defs) if d.structural_kind != "field"]
        result.units = [(None if index is None else kept[index], *rest) for index, *rest in
                        terms.unit_terms(source.decode("utf-8", "replace"), [result.defs[i] for i in kept])]
    except Exception:
        result.units = []

    return result
