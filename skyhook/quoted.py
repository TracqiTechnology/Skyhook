"""Text a request quotes, found where it is written.

A bug report often quotes the code's own text: an error atom, a log line, a
file pattern (`{:no_test_files_touched, [...]}`, `.test.mjs`). The first thing an
agent does with one is grep for it. Route does that grep up front, over every
tracked text file, so a shell script, a YAML file or a string inside a heredoc
is found as readily as a function the graph parsed.

A quoted span that never appears verbatim (`.test.mjs` is quoted *because* the
code lacks it) is retried at its longest prefix that ends on punctuation and
keeps most of it (`.test.`). Backslashes are ignored, so `.test.` finds the
regex `\\.test\\.`. Matches in tests and docs are skipped, and a span found in
more than a handful of places is too common to point anywhere.
"""
from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path
from typing import Dict, List

MAX_PLACES = 8
MAX_SPANS = 3
MAX_GREPS = 16
MAX_TRIES = 2  # a span, then its longest prefix
TIME_BUDGET = 3.0  # seconds for every search together: this runs inside a prompt hook
_SPAN = re.compile(r"`([^`\n]{3,200})`|\"([^\"\n]{4,200})\"|“([^”\n]{4,200})”")
_CODEY = re.compile(r"[A-Za-z0-9]([_./:]|::)[A-Za-z0-9]|^[:.@#][A-Za-z_]|[a-z][A-Z]|[{}\[\]()=<>|]")
_PIECES = re.compile(r"[\s,{}\[\]()\"'`;]+")
_BARE = re.compile(r"[\w./:@-]*\w")
_BARE_CODEY = re.compile(r"[A-Za-z]/[A-Za-z]|[a-z]\.[a-z]{2,}|^:[a-z]")
_SKIP = re.compile(
    r"\.(md|mdx|txt|rst|adoc|lock|svg|csv|snap)$|(^|/)(CHANGELOG|LICENSE)[^/]*$|package-lock\.json$"
    r"|(^|/)(test|tests|spec|__tests__)/|(_test|_spec|\.test|\.spec)\.[A-Za-z]+$"
)


def fragments(task: str) -> List[str]:
    """Searchable spans of ``task``: quoted sentences whole, quoted code and its
    code-like pieces, and bare paths, dotted names and atoms."""
    out: List[str] = []
    for match in _SPAN.finditer(task):
        span = next(group for group in match.groups() if group).strip().rstrip(".,;:")
        words = span.split()
        if len(words) >= 3 and not _CODEY.search(span):
            out.append(span)  # a quoted message
            continue
        if len(span) >= 4 and _CODEY.search(span) and len(words) <= 3:
            out.append(span)
        for piece in _PIECES.split(span):
            piece = piece.rstrip(".,;:")
            if len(piece) >= 4 and piece != span and _CODEY.search(piece):
                out.append(piece)
    for token in _BARE.findall(_SPAN.sub(" ", task)):
        if len(token) >= 5 and _BARE_CODEY.search(token) and not token[0].isdigit():
            out.append(token)
    return list(dict.fromkeys(out))


def _pattern(text: str) -> str:
    """An extended regex for ``text`` that ignores backslashes before punctuation
    and treats any run of spaces as whitespace."""
    out = []
    for char in text:
        if char.isspace():
            out.append(r"[[:space:]]+")
        elif char.isalnum():
            out.append(re.escape(char))
        else:
            out.append(r"\\*" + ("\\" + char if char in ".^$*+?()[]{}|\\" else char))
    return "".join(out)


def _prefixes(text: str) -> List[str]:
    """Shorter forms of one token ending on punctuation, longest first, keeping
    60% of it. A span with spaces has its pieces tried on their own instead."""
    if any(char.isspace() for char in text):
        return []
    cuts = [i for i in range(len(text) - 1, 3, -1) if not text[i - 1].isalnum() and not text[i - 1].isspace()]
    return [text[:i] for i in cuts if i >= 0.6 * len(text)]


def _grep(root: Path, text: str, timeout: float) -> List[str]:
    try:
        result = subprocess.run(
            ["git", "grep", "--untracked", "-n", "-I", "-i", "-E", "-e", _pattern(text)],
            cwd=str(root), text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
            timeout=max(timeout, 0.1),
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    places = []
    for line in result.stdout.splitlines():
        path, _sep, rest = line.partition(":")
        number = rest.partition(":")[0]
        if number.isdigit() and not _SKIP.search(path):
            places.append(f"{path}:{number}")
            if len(places) > MAX_PLACES:
                break
    return sorted(places, key=lambda p: (p.rsplit(":", 1)[0], int(p.rsplit(":", 1)[1])))


def find_quoted(repo_root: Path, task: str) -> List[Dict[str, object]]:
    """``[{"text": span as found, "at": ["path:line", ...]}]`` for at most three
    spans of ``task`` found in a few places each."""
    found: List[Dict[str, object]] = []
    searched: Dict[str, List[str]] = {}
    deadline = time.monotonic() + TIME_BUDGET
    for text in fragments(task):
        places: List[str] = []
        for candidate in ([text] + _prefixes(text))[:MAX_TRIES]:
            if candidate not in searched:
                if len(searched) >= MAX_GREPS or time.monotonic() >= deadline:
                    return found
                searched[candidate] = _grep(repo_root, candidate, deadline - time.monotonic())
            places = searched[candidate]
            if places:
                break
        if not places or len(places) > MAX_PLACES:
            continue
        if any(set(places) <= set(entry["at"]) for entry in found):  # type: ignore[arg-type]
            continue
        found = [entry for entry in found if not set(entry["at"]) <= set(places)]  # type: ignore[arg-type]
        found.append({"text": candidate, "at": places})
        if len(found) >= MAX_SPANS:
            break
    return found
