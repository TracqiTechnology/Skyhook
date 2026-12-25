"""Agent hooks (Claude Code, Codex): the route arrives with the prompt, what the map knows
of a name with the search for it, the impact check at the stop. Both agents send the same
payload fields and read the same output.

A tool the agent must remember to call costs its schema on every turn and a
round trip when it is called, and the benchmark showed the agent then greps
anyway. A ``UserPromptSubmit`` hook instead puts a few lines of route into the
context the agent already reads, before its first turn, for nothing when the
prompt is not a coding request.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

#: Shorter prompts are follow-ups ("yes", "run the tests"), not tasks to route.
MIN_PROMPT_CHARS = 60
MIN_QUERY_TERMS = 4
#: The top start must match at least this many of the prompt's terms.
MIN_START_MATCHES = 2


def prompt_hook(payload: Mapping[str, Any], open_graph: Callable[[Path], Optional[Tuple[Any, Any]]]) -> Optional[Dict[str, Any]]:
    """``UserPromptSubmit`` output that adds the route as context, or None.

    ``open_graph(root)`` returns ``(store, map data)`` or None when the repo has
    no usable graph yet.
    """
    from . import terms
    from .impact import _git_root
    from .render import render_route_brief
    from .route import build_route

    prompt = str(payload.get("prompt") or "")
    if len(prompt) < MIN_PROMPT_CHARS or prompt.lstrip().startswith("/"):
        return None
    if len(terms.query_terms(prompt)) < MIN_QUERY_TERMS:
        return None
    root = _git_root(Path(payload.get("cwd") or "."))
    if root is None:
        return None
    opened = open_graph(root)
    if opened is None:
        return None
    store, data = opened
    try:
        route = build_route(data, prompt, profile="implementation", graph=store, repo_root=root)
    finally:
        store.close()
    start = route.get("startHere") or []
    if not start or len(start[0].get("matched") or []) < MIN_START_MATCHES:
        return None
    text = render_route_brief(route)
    if not text:
        return None
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}


#: The names one search is answered for.
MAX_NAMES = 3
#: A name defined in more places than this is no one thing to point at.
MAX_DEFINITIONS = 3
#: The files an answer names of those that use one.
MAX_USES = 3
#: Conversations whose told names are forgotten: their files are older than this.
KEEP_TOLD_SECONDS = 7 * 86400
_MAX_FILE_BYTES = 2_000_000


def search_hook(
    payload: Mapping[str, Any], open_store: Callable[[Path], Any], told: Optional[Path], ask: str
) -> Optional[Dict[str, Any]]:
    """``PostToolUse`` output that adds, to a search of the code for a name, where the
    map has it defined and used, or None.

    An agent told to ask the map first searches anyway: over four days 5 of 90
    implementing sessions asked, and they made 1,500 such searches. A quarter of the
    names those looked for were not in what they showed, though the map has them. So
    the answer comes with the search.
    It leaves out what the search showed, and says each name once in a conversation
    (``told``: the directory that remembers them, else one in the git directory, where
    it is never part of a change). ``open_store(root)`` returns the graph or None;
    ``ask`` is the command that lists the rest.
    """
    from .impact import _git_root
    from .searches import repository_searches

    event = payload.get("hook_event_name")
    if event not in ("PostToolUse", "PostToolUseFailure"):
        return None
    cwd = Path(str(payload.get("cwd") or "."))
    given = payload.get("tool_input")
    if not isinstance(given, Mapping) or not repository_searches(payload):
        return None  # most calls: no search, and no need to find the repository
    root = _git_root(cwd)
    if root is None:
        return None
    found = repository_searches(payload, root)
    memory = _Told(told or _git_dir(root), payload)
    names = [name for name in dict.fromkeys(name for search in found for name in search.names) if name not in memory]
    if not names:
        return None
    store = open_store(root)
    if store is None:
        return None
    shown = "\n".join(_strings([given, payload.get("tool_response"), payload.get("error")]))
    seen_from = [place.resolve() for place in (cwd, *(place for search in found for place in search.places))]
    try:
        answers = search_answers(store, names, shown, root, seen_from, ask)
    finally:
        store.close()
    if not answers:
        return None
    memory.add(name for name, _ in answers)
    text = "\n".join(["Skyhook's map on names this search looked for (it may lag behind this checkout):",
                      *(line for _, line in answers)])
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def search_answers(
    store: Any, names: Sequence[str], shown: str, root: Path, seen_from: Sequence[Path] = (), ask: str = ""
) -> List[Tuple[str, str]]:
    """``(name, line)`` for each name the map adds something to: where it is defined and
    the files sure to use it, checked against the files as they are, without the files
    ``shown`` names (as a path from ``root`` or from one of ``seen_from``)."""
    from .scanner import is_test_path

    out: List[Tuple[str, str]] = []
    for name in names:
        definitions = store.find_symbol(name, limit=MAX_DEFINITIONS + 1)
        if not definitions or len(definitions) > MAX_DEFINITIONS:
            continue
        word = re.compile(rf"(?<!\w){re.escape(re.split(r'[.:]', name)[-1])}(?!\w)")
        homes = {symbol["path"] for symbol in definitions}
        only_tests = all(is_test_path(path) for path in homes)
        defined: List[str] = []
        for symbol in sorted(definitions, key=lambda symbol: is_test_path(symbol["path"])):
            if not _shows(shown, symbol["path"], root, seen_from):
                place = _defined_now(store, root, symbol)
                if place and place not in defined:
                    defined.append(place)
        users: Dict[str, int] = {}
        left_out = not defined
        for edge in store.callers_of(name, strict=True):
            if edge["approximate"] or edge["path"] in homes or edge["path"] in users:
                continue
            if _shows(shown, edge["path"], root, seen_from):
                left_out = True
            else:
                users[edge["path"]] = edge["line"]
        listed = []
        for path in sorted(users, key=lambda path: (is_test_path(path), path)):
            line = _line_now(root, path, users[path], word) if len(listed) < MAX_USES else 0
            if line is None:
                del users[path]  # it no longer names it
            elif line:
                listed.append(f"{path}:{line}")
        if not defined and not listed:
            continue
        # The map may lack what the code means by the name (a Swift enum case, a library's
        # function) and have a test's helper called the same.
        parts = [f"defined {'in a test, at' if only_tests else 'at'} {', '.join(defined)}"] if defined else []
        if listed:
            rest = len(users) - len(listed)
            more = f" and {rest} more file{'s' if rest > 1 else ''} (`{ask} {name}`)" if rest else ""
            parts.append(f"{'also ' if left_out else ''}used in {', '.join(listed)}{more}")
        out.append((name, f"- {name}: {'; '.join(parts)}"))
        if len(out) == MAX_NAMES:
            break
    return out


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _shows(shown: str, path: str, root: Path, seen_from: Sequence[Path]) -> bool:
    if path in shown:
        return True
    full = root / path
    return any(place != full and place in full.parents and full.relative_to(place).as_posix() in shown for place in seen_from)


def _defined_now(store: Any, root: Path, symbol: Mapping[str, Any]) -> Optional[str]:
    """``path:line-end`` of a symbol in the checkout, or None when its file no longer defines
    it. A file that is not as the map read it is parsed again: a line that still has the name
    may be the import or the call a move left behind."""
    from .astextract import extract_file

    path, line, end = symbol["path"], symbol["startLine"] or 1, symbol["endLine"]
    try:
        full = root / path
        if full.stat().st_size > _MAX_FILE_BYTES:
            return None
        source = full.read_bytes()
    except OSError:
        return None
    language, read_at = store.file_source(path)
    if hashlib.sha1(source).hexdigest() != read_at:
        now = [found for found in extract_file(path, language, source).defs if found.name == symbol["name"]]
        if not now:
            return None
        nearest = min(now, key=lambda found: abs(found.start_line - line))
        line, end = nearest.start_line, nearest.end_line
    return f"{path}:{line}" + (f"-{end}" if end and end != line else "")


def _line_now(root: Path, path: str, line: Optional[int], word: "re.Pattern[str]") -> Optional[int]:
    """The line of ``path`` that has ``word`` now, nearest to ``line``; None when none does."""
    try:
        full = root / path
        if full.stat().st_size > _MAX_FILE_BYTES:
            return None
        lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    at = line or 1
    if at <= len(lines) and word.search(lines[at - 1]):
        return at
    return min((n for n, text in enumerate(lines, 1) if word.search(text)), key=lambda n: abs(n - at), default=None)


def _git_dir(root: Path) -> Optional[Path]:
    result = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=str(root), text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    return Path(result.stdout.strip()) / "skyhook-told" if result.returncode == 0 and result.stdout.strip() else None


class _Told:
    """The names a conversation has been told of: one file for each, of a session or a
    subagent in it. Without a directory, or one it can write, it remembers nothing."""

    def __init__(self, directory: Optional[Path], payload: Mapping[str, Any]) -> None:
        who = "-".join(str(payload.get(key) or "") for key in ("session_id", "agent_id")).strip("-")
        self.path = directory / (re.sub(r"[^\w-]", "_", who)[:150] + ".told") if directory and who else None
        self.names: Set[str] = set()
        if self.path:
            try:
                self.names = set(self.path.read_text(encoding="utf-8").split("\n"))
            except OSError:
                pass

    def __contains__(self, name: str) -> bool:
        return name in self.names

    def add(self, names: Iterator[str]) -> None:
        if not self.path:
            return
        try:
            if not self.path.exists():
                self.path.parent.mkdir(exist_ok=True)  # not those above it: a session that ended took them
                for old in self.path.parent.glob("*.told"):
                    if time.time() - old.stat().st_mtime > KEEP_TOLD_SECONDS:
                        old.unlink()
            with self.path.open("a", encoding="utf-8") as out:
                out.write("".join(name + "\n" for name in names))
        except OSError:
            pass
