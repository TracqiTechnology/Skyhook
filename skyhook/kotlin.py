"""Valid Kotlin that the tree-sitter grammar rejects, put so that it parses.

One such line makes the grammar give up on the class or the file around it, and
then none of its functions and calls are in the map. Every change here keeps the
length, so each line and offset stays where it was.
"""

from __future__ import annotations

import re

_MODIFIERS = "abstract crossinline external final infix inline internal lateinit noinline open override private protected public sealed tailrec vararg".split()
_NAMED = {word[0] + "_" + word[2:]: word for word in _MODIFIERS + ["suspend", "where", "get", "set"]}
_QUIET = re.compile(rb'//[^\n]*|/\*.*?\*/|""".*?"""|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])+\'|`[^`\n]*`', re.S)
_MODIFIER = "|".join(_MODIFIERS).encode()
# A modifier before what no declaration goes on with is a name: `open.close()`, `else -> open`. So
# are the `suspend` of `suspend { }`, a `where` with no `T : Bound` after it, and a `set(` or `get(`
# that isn't an accessor, which the grammar takes for one of the property above it.
_TYPE = rb"[^()\n]*(?:\([^()\n]*\)[^()\n]*)*"
_ACCESSOR = rb"[ \t]*\(\s*(?:\w+\s*(?::" + _TYPE + rb")?)?\)\s*(?:[={]|:[^=\n{]+[={])"
_NAME = re.compile(
    rb"(?<![\w.@$])(?:(?:" + _MODIFIER + rb")(?=\s*(?:[.,)=:}\]?!(\[+*/%<>|&-]))"
    rb"|(?:(?<=> )|(?<== )|(?<=return ))(?:" + _MODIFIER + rb")(?=[ \t]*\n)"
    rb"|suspend(?=\s*\{)|where(?!\s+(?:@\w+\s+)*\w+\s*:)"
    rb"|[gs]et(?=[ \t]*\()(?!" + _ACCESSOR + rb"))")
_LATER = re.compile(rb"\}\s+(catch|finally)\b")
_SAME_LINE_ACCESSOR = re.compile(rb";(?=[ \t]*(?:(?:private|protected|internal)[ \t]+[gs]et\b|[gs]et" + _ACCESSOR + rb"))")
_GUARD = re.compile(rb"^[ \t]*(?:(else[ \t]+if)|!?[\w.<>?*, \t()]{1,200}?[ \t](if))[ \t(][^\n{}]{0,500}->", re.M)
_LOOP = re.compile(rb"\b(for|while)(?=[ \t]*\()(?:(\s*\()((?:\s*\([^()]*\)|[^()]*?)\s\bin\b))?")
_BODY = re.compile(rb"\b(?:class|interface|object)\b((?:[^{}()\n]{0,200}\((?:[^{}()]|\([^{}()]*\))*\))?[^{}\n]{0,500})\{")


def _follows_a_condition(code: bytes, at: int) -> bool:
    """Whether what is at ``at`` is the body of an ``if (...)`` or an ``else``."""
    before = code[max(0, at - 2000):at].rstrip()
    if not before.endswith(b")"):
        return re.search(rb"\belse$", before) is not None
    depth = 0
    for bracket in reversed(list(re.finditer(rb"[()]", before))):
        depth += 1 if bracket.group() == b")" else -1
        if depth == 0:
            return re.search(rb"\bif\s*$", before[:bracket.start()]) is not None
    return False


def repaired(source: bytes) -> bytes:
    """``source`` spelled so that the grammar takes it: ``open`` as ``o_en`` where it is a name, and

    - ``var a = 1; private set`` without the ``;``,
    - a ``catch`` or ``finally`` below a block with the block's brace on its own line,
    - ``is Failed if retried ->`` as ``is Failed , retried ->``,
    - ``if (a) for (x in xs) x()`` as ``if (a) if (xs) x()``,
    - ``class A { fun b() }`` as ``class A { fun b();}``."""
    code = _QUIET.sub(lambda m: re.sub(rb"[^\n]", b" ", m.group()), source)
    out = bytearray(source)
    for name in _NAME.finditer(code):
        out[name.start() + 1] = ord("_")
    for unread in _SAME_LINE_ACCESSOR.finditer(code):
        out[unread.start()] = ord(" ")
    for later in _LATER.finditer(code):
        if b"\n" not in later.group():
            continue
        start, end = later.span(1)
        if source[start - 1] in b" \t":
            out[start - 1] = ord("}")
        elif source[end:end + 1] == b" ":  # at the start of its line
            out[start:end + 1] = b"}" + later.group(1)
        else:
            continue
        out[later.start()] = ord(" ")
    for guard in _GUARD.finditer(code):
        start, end = guard.span(1 if guard.group(1) else 2)
        out[start:end] = b" " * (end - start) if guard.group(1) else b", "
    for loop in _LOOP.finditer(code):
        if _follows_a_condition(code, loop.start()):
            out[loop.start():loop.end(1)] = b"if".ljust(len(loop.group(1)))
            if loop.group(3):
                start, end = loop.span(3)
                out[start:end] = re.sub(rb"[^\n]", b" ", loop.group(3))
    # Not one whose constructor takes a lambda: that brace is the lambda's.
    bodies = {b.end() - 1 for b in _BODY.finditer(code) if b.group(1).count(b"(") == b.group(1).count(b")")}
    opened = []
    for brace in re.finditer(rb"[{}]", code):
        at = brace.start()
        if brace.group() == b"{":
            opened.append(at)
        elif opened and (start := opened.pop()) in bodies and source[at - 1] in b" \t":
            member = code[max(start + 1, at - 300):at].rsplit(b"\n", 1)[-1].strip()
            if member and not member.endswith(b";"):
                out[at - 1] = ord(";")
    return bytes(out)


def named(name: str) -> str:
    """The name as the source has it."""
    first, dot, rest = name.partition(".")
    return _NAMED.get(first, first) + dot + rest
