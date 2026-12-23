"""Valid Kotlin that the tree-sitter grammar rejects, put so that it parses.

One such line makes the grammar give up on the class around it, and then none of
its functions are in the map. Every change here keeps the length, so each line
and offset stays where it was.
"""

from __future__ import annotations

import re

_WORDS = "abstract crossinline external final infix inline internal lateinit noinline open override private protected public sealed tailrec vararg get set".split()
_NAMED = {word[0] + "_" + word[2:]: word for word in _WORDS}
_QUIET = re.compile(rb'//[^\n]*|/\*.*?\*/|""".*?"""|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])+\'|`[^`\n]*`', re.S)
_MODIFIER = "|".join(_WORDS[:-2]).encode()
# A modifier before what no declaration goes on with is a name: `open.close()`. So is a `set(` or
# `get(` that isn't an accessor, which the grammar takes for one of the property above it.
_TYPE = rb"[^()\n]*(?:\([^()\n]*\)[^()\n]*)*"
_NAME = re.compile(
    rb"(?<![\w.@$])(?:(?:" + _MODIFIER + rb")(?=\s*(?:[.,)=:}\]?!(\[+*/%<>|&-]))"
    rb"|[gs]et(?=[ \t]*\()(?![ \t]*\(\s*(?:\w+\s*(?::" + _TYPE + rb")?)?\)\s*(?:[={]|:[^=\n{]+[={])))")
_BODY = re.compile(rb"\b(?:class|interface|object)\b([^{}\n]{0,500})\{")


def repaired(source: bytes) -> bytes:
    """``source`` with those names spelled ``o_en`` for ``open``, and a ``;`` before the brace that
    ends a class body on its last member's line."""
    code = _QUIET.sub(lambda m: re.sub(rb"[^\n]", b" ", m.group()), source)
    out = bytearray(source)
    for name in _NAME.finditer(code):
        out[name.start() + 1] = ord("_")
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
