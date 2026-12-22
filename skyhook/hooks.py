"""Agent hooks (Claude Code, Codex): the route arrives with the prompt, the impact check
runs at the stop. Both agents send the same payload fields and read the same output.

A tool the agent must remember to call costs its schema on every turn and a
round trip when it is called, and the benchmark showed the agent then greps
anyway. A ``UserPromptSubmit`` hook instead puts a few lines of route into the
context the agent already reads, before its first turn, for nothing when the
prompt is not a coding request.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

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
