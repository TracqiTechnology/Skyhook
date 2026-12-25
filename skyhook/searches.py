"""The names a code search looks for, read from the tool call that made it.

An agent that wants to know where something is defined or used greps for its
name, whatever else it was given to ask. This reads the search it ran, from a
shell command (``grep -r``, ``rg``, ``git grep``) or a search tool's own input,
and returns the names in it that look like code. The search hook
(:func:`skyhook.hooks.search_hook`) then says what the map knows of them.

It is a reading of intent, not a shell: what it cannot read it leaves out. A
search of one named file is left out too. That agent knows where the name is.
"""
from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Tuple

#: A longer command is a script being written, not a search.
MAX_COMMAND_CHARS = 20_000

_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1([^\n]*)\n.*?(?:\n[ \t]*\2[ \t]*(?=\n|$)|\Z)", re.S)
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
_PUNCTUATION = ";&|()<>\n"

_GREPS = {"grep", "egrep", "fgrep", "ggrep", "zgrep"}
_RIPGREPS = {"rg", "ag"}
#: Commands that run the command after them.
_RUNNERS = {"command", "time", "nice", "nohup", "exec", "then", "do", "else", "if", "while", "until", "!", "{"}
#: Options whose value is the next word (or the rest of a short option's own).
_GREP_VALUES = {"e", "f", "m", "A", "B", "C", "d", "D"}
_RIPGREP_VALUES = {"e", "f", "m", "A", "B", "C", "g", "t", "T", "j", "M", "r", "E"}
_LONG_VALUES = {
    "regexp", "file", "max-count", "after-context", "before-context", "context", "include", "exclude",
    "exclude-dir", "glob", "iglob", "type", "type-not", "threads", "max-columns", "replace", "max-depth",
    "encoding", "sort", "sortr", "color", "colors", "engine",
}

_DECLARES = (
    r"(?:(?:public|private|internal|protected|open|override|abstract|final|sealed|data|static|async|export|default|"
    r"suspend|inline|pub|mutating|indirect|actual|expect|lateinit|companion)\s+)*"
    r"(?:class|struct|enum|interface|protocol|object|extension|actor|trait|impl|type|typealias|record|module|"
    r"func|fun|def|defp|defmodule|defmacro|function|fn|val|var|let|const|case|import|new|struct|namespace)\s+"
)
_DECLARATION = re.compile(_DECLARES)
_NAME = r"[A-Za-z_][A-Za-z0-9_]*[?!]?"
_QUALIFIED = re.compile(rf"{_NAME}(?:(?:\.|::){_NAME})*")
#: What a pattern puts around a name: anchors, word bounds, optional space.
_SPACE = r"(?:\\[sbBW<>][*+?]?|\[\[:space:\]\][*+]?|\[ ?\\t\][*+]?| [*+?]|\.\*|[\^$ ])"
_LEAD = re.compile(rf"\A(?:{_SPACE})+")
_TAIL = re.compile(rf"(?:{_SPACE})+\Z")
#: What follows or precedes a name in code: a call, a member, a type, an argument.
_USED_AFTER = re.compile(r"(?:\\?\(\\?\)?|\\?\{|\\?\[|\[[^\]]*\]|<|:|=|,|\\?\.)+\Z")
_USED_BEFORE = re.compile(r"\A(?:\\?\.|@|&|::|\*)+")
_GROUPED = re.compile(r"\((?:\?:)?[^()]*\|[^()]*\)")


class Search(NamedTuple):
    """One search: the names it looks for, and where. A place hidden behind a
    variable is left out."""

    names: Tuple[str, ...]
    places: Tuple[Path, ...]


def repository_searches(payload: Mapping[str, Any], root: Optional[Path] = None) -> List[Search]:
    """The searches a tool call made for a name in the repository at ``root`` (anywhere, without one)."""
    given = payload.get("tool_input")
    if not isinstance(given, Mapping):
        return []
    cwd = Path(str(payload.get("cwd") or root or "."))
    if payload.get("tool_name") == "Bash":
        found = searches(str(given.get("command") or ""), cwd)
    elif payload.get("tool_name") == "Grep":
        found = _tool_search(given, cwd)
    else:
        return []
    return [search for search in found if any(root is None or _within(place, root) for place in search.places)]


def _tool_search(given: Mapping[str, Any], cwd: Path) -> Iterator[Search]:
    place = cwd / str(given.get("path") or ".")
    names = names_in(str(given.get("pattern") or ""))
    if names and not _one_file(place):
        yield Search(tuple(names), (place,))


def searches(command: str, cwd: Path) -> Iterator[Search]:
    """The searches of more than one file in a shell command line."""
    base: Optional[Path] = cwd
    values: Dict[str, str] = {}
    for words in _commands(command):
        words = [_filled(word, values) for word in words]
        while words and (_ASSIGNMENT.fullmatch(words[0]) or words[0] in _RUNNERS):
            assigned = _ASSIGNMENT.fullmatch(words.pop(0))
            if assigned:
                values[assigned.group(1)] = assigned.group(2)
        if not words:
            continue
        program = words[0].rsplit("/", 1)[-1]
        if program == "cd":
            base = _joined(base, words[1]) if len(words) > 1 else None
            continue
        piped = program == "xargs"
        if piped:
            at = next((i for i, w in enumerate(words) if w.rsplit("/", 1)[-1] in _GREPS | _RIPGREPS), None)
            if at is None:
                continue
            words = words[at:]
            program = words[0].rsplit("/", 1)[-1]
        where = base
        if program == "git":
            words = words[1:]
            while words[:1] == ["-C"] and len(words) > 1:
                where, words = _joined(where, words[1]), words[2:]
            if words[:1] != ["grep"]:
                continue
            program = "git grep"
        elif program not in _GREPS | _RIPGREPS:
            continue
        found = _search(program, words[1:], where, piped)
        if found:
            yield found


def _search(program: str, words: List[str], base: Optional[Path], piped: bool) -> Optional[Search]:
    short_values = _RIPGREP_VALUES if program in _RIPGREPS else _GREP_VALUES
    patterns: List[str] = []
    operands: List[str] = []
    flags = set()
    rest = iter(words)
    for word in rest:
        if word == "--":
            operands.extend(rest)
        elif word.startswith("--"):
            name, given, value = word[2:].partition("=")
            flags.add(name)
            if name in _LONG_VALUES and not given:
                value = next(rest, "")
            if name == "regexp":
                patterns.append(value)
        elif word.startswith("-") and len(word) > 1:
            for at, letter in enumerate(word[1:], 2):
                if letter in short_values:
                    value = word[at:] or next(rest, "")
                    if letter == "e":
                        patterns.append(value)
                    break
                flags.add(letter)
        else:
            operands.append(word)
    if flags & {"v", "invert-match", "files", "f"}:
        return None
    if not patterns:
        if not operands:
            return None
        patterns = [operands.pop(0)]
    recursive = program in _RIPGREPS or program == "git grep" or bool(flags & {"r", "R", "recursive"})
    if not operands and not recursive and not piped:
        return None  # it filters another command's output
    places = [_joined(base, operand) for operand in operands] or [base]
    known = [place for place in places if place is not None]
    if operands and len(operands) == 1 and not piped and not _several(operands[0]) and known and _one_file(known[0]):
        return None
    names = [name for pattern in patterns for name in names_in(pattern)]
    return Search(tuple(dict.fromkeys(names)), tuple(known)) if names else None


def names_in(pattern: str) -> List[str]:
    """The code names a search pattern looks for: ``func render\\b`` and
    ``\\.renderAll(`` look for ``render`` and ``renderAll``, ``OrderRow|InvoiceRow``
    for both. A plain word (``report``, ``test(``) may be anything, so it counts
    only where its whole declaration is asked for (``func report(``)."""
    if _GROUPED.search(pattern.replace("\\", "")):
        return []
    names: Dict[str, None] = {}
    for piece in re.split(r"\\?\|", pattern):
        piece = _LEAD.sub("", piece, count=1)
        declared = _DECLARATION.match(piece)
        if declared:
            piece = piece[declared.end():]
        ended = _USED_AFTER.sub("", _TAIL.sub("", piece))
        name = _TAIL.sub("", _USED_BEFORE.sub("", ended))
        if _QUALIFIED.fullmatch(name) and len(name) > 2 and (_coded(name) or (declared and ended != piece)):
            names[name] = None
    return list(names)


def _coded(name: str) -> bool:
    """Whether a bare word is written as code is: ``fooBar``, ``FooBar``,
    ``foo_bar``, ``Foo.bar``. ``report`` and ``Report`` may be prose."""
    return bool(re.search(r"[a-z0-9][A-Z]|[A-Z]{2}[a-z]|[A-Za-z0-9]_[A-Za-z0-9]|\w(?:\.|::)\w", name))


def _commands(source: str) -> Iterator[List[str]]:
    if len(source) > MAX_COMMAND_CHARS:
        return
    source = _HEREDOC.sub(lambda m: m.group(3) + "\n", source.replace("\\\n", " "))
    lexer = shlex.shlex(source, posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    words: List[str] = []
    redirected = False
    try:
        for token in lexer:
            if token and not token.strip(_PUNCTUATION):
                if "<" in token or ">" in token:
                    if words and words[-1].isdigit():
                        words.pop()  # the descriptor of `2>`
                    redirected = "(" not in token
                    if redirected:
                        continue
                if words:
                    yield words
                words, redirected = [], False
            elif redirected:
                redirected = False
            else:
                words.append(token)
    except ValueError:
        return  # an unclosed quote: not read to its end
    if words:
        yield words


def _filled(word: str, values: Mapping[str, str]) -> str:
    return _VARIABLE.sub(lambda m: values.get(m.group(1) or m.group(2), m.group()), word)


def _joined(base: Optional[Path], path: str) -> Optional[Path]:
    """``path`` from ``base``, or None when a variable or substitution hides it."""
    if "$" in path or "`" in path:
        return None
    try:
        given = Path(path).expanduser()
    except RuntimeError:
        return None
    if given.is_absolute():
        return given
    return base / given if base is not None else None


def _several(path: str) -> bool:
    return any(mark in path for mark in "*?[{")


def _one_file(path: Path) -> bool:
    try:
        return path.is_file() or (not path.exists() and bool(path.suffix))
    except OSError:
        return False


def _within(place: Path, root: Path) -> bool:
    """Whether ``place`` lies in the repository, by name and then by where links lead."""
    for inner, outer in ((place, root), (place.resolve(), root.resolve())):
        if ".." not in inner.parts and (inner == outer or outer in inner.parents):
            return True
    return False
