"""``skyhook wire``: register Skyhook with a coding agent and deliver the query-first
protocol into that agent's always-on context.

Connecting the MCP tools is not enough on its own; the agent also has to be told to reach
for them, in context it actually reads. ``wire`` writes both, per detected agent, with the
user's permission. All writes are direct file edits (no dependency on the agents' own CLIs),
idempotent (marked blocks / JSON merge), and never touch content outside their markers.
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

MARK_START = "skyhook:start"
MARK_END = "skyhook:end"

# Agent-facing protocol for clients that reach Skyhook through MCP (Cursor, and
# Claude Code or Codex with --mcp). Short: it is in the agent's context on every turn.
PROTOCOL = (
    "Skyhook indexes this repository's code. For a coding task, call the `route` tool before "
    "grepping: it names the file:lines and functions where the task's words appear in the code, "
    "the tests that reach them, and their callers in other files. Before finishing a change, call "
    "`impact` to see the callers and tests it reaches; `callers_of` lists who calls a symbol."
)

# Claude Code and Codex with hooks: the route arrives with the prompt and impact runs at
# the stop, so the protocol only says what those are and how to ask again.
HOOK_PROTOCOL = (
    "Skyhook indexes this repository's code. A coding request may arrive with a \"Skyhook route\" "
    "block: the file:lines and functions where the request's words appear in the code, the tests "
    "that reach them, and their callers in other files. Open those before searching. If you stop "
    "with uncommitted changes and no test has run since your last edit, Skyhook lists the tests "
    "and callers your change reaches (`skyhook impact` shows it any time; `skyhook graph query "
    "callers <name>` lists a symbol's callers)."
)

PROMPT_HOOK_COMMAND = "skyhook hook prompt"

AGENTS = ("claude", "codex", "cursor")


def _slug(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", name).strip("-").lower() or "repo"


def _server_obj(repo_root: Path, always_load: bool = True) -> dict:
    obj = {"command": "skyhook", "args": ["mcp", "--repo", str(repo_root)]}
    if always_load:
        obj["alwaysLoad"] = True
    return obj


def portable_server(always_load: bool = True) -> dict:
    """Registration for a file committed to the repo (``.mcp.json``).

    Every clone and worktree reads the same file, so it names no checkout path:
    ``skyhook mcp`` resolves the repository it was started for.
    """
    obj: dict = {"command": "skyhook", "args": ["mcp"]}
    if always_load:
        obj["alwaysLoad"] = True
    return obj


# --- idempotent write helpers -------------------------------------------------------------

def _markers(style: str, tag: str = ""):
    suffix = f":{tag}" if tag else ""
    if style == "toml":
        return f"# {MARK_START}{suffix}", f"# {MARK_END}{suffix}"
    return f"<!-- {MARK_START}{suffix} -->", f"<!-- {MARK_END}{suffix} -->"


def upsert_marked_block(path: Path, body: str, style: str = "md", tag: str = "") -> str:
    """Insert or replace the skyhook-marked block in ``path``, leaving all other content
    untouched. Returns ``created`` | ``updated`` | ``unchanged``."""
    start, end = _markers(style, tag)
    # Markdown gets blank lines inside the markers: Prettier adds them, and repos
    # that run `prettier --check` in CI would otherwise fail on this block.
    pad = "\n" if style == "md" else ""
    block = f"{start}\n{pad}{body.strip()}\n{pad}{end}\n"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    pat = re.compile(re.escape(start) + r".*?" + re.escape(end) + r"\n?", re.S)
    if pat.search(existing):
        new = pat.sub(block, existing, count=1)
    else:
        prefix = existing
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        if prefix and not prefix.endswith("\n\n"):
            prefix += "\n"
        new = prefix + block
    if new == existing:
        return "unchanged"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new, encoding="utf-8")
    return "created" if not existing else "updated"


def merge_json_mcp(path: Path, server_obj: dict, key: str = "skyhook") -> str:
    """Add/replace ``mcpServers.<key>`` in a JSON config, preserving any other servers.
    Returns ``created`` | ``updated`` | ``unchanged``."""
    existing_text = path.read_text(encoding="utf-8") if path.exists() else ""
    data: dict = {}
    if existing_text.strip():
        try:
            data = json.loads(existing_text)
        except Exception:
            data = {}
    servers = data.setdefault("mcpServers", {})
    if servers.get(key) == server_obj:
        return "unchanged"
    servers[key] = server_obj
    new = _format_json(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new, encoding="utf-8")
    return "created" if not existing_text else "updated"


STOP_HOOK_COMMAND = "skyhook hook stop"


def merge_claude_hook(path: Path, event: str = "Stop", command: str = STOP_HOOK_COMMAND) -> str:
    """Add ``command`` as a ``hooks.<event>`` command hook in a Claude Code
    settings file or a Codex ``hooks.json`` (both keep hooks in the same shape),
    keeping every other setting and hook. Idempotent.
    Returns ``created`` | ``updated`` | ``unchanged``."""
    existing_text = path.read_text(encoding="utf-8") if path.exists() else ""
    data: dict = {}
    if existing_text.strip():
        try:
            data = json.loads(existing_text)
        except Exception:
            return "unchanged"  # never rewrite a settings file we cannot parse
    entries = data.setdefault("hooks", {}).setdefault(event, [])
    for entry in entries:
        for hook in entry.get("hooks") or []:
            if hook.get("command") == command:
                return "unchanged"
    entries.append({"hooks": [{"type": "command", "command": command}]})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_format_json(data), encoding="utf-8")
    return "created" if not existing_text else "updated"


_SCALAR_ARRAY = re.compile(r'^( *)("[^"\n]*": )?\[\n((?: *(?:"(?:[^"\\\n]|\\.)*"|-?[0-9.eE+-]+|true|false|null),?\n)+) *\]', re.M)


def _format_json(data: dict) -> str:
    """``json.dumps(indent=2)`` with short scalar arrays on one line, as Prettier writes them."""
    text = json.dumps(data, indent=2)

    def inline(match: "re.Match[str]") -> str:
        items = [line.strip().rstrip(",") for line in match.group(3).splitlines()]
        one_line = f"{match.group(1)}{match.group(2) or ''}[{', '.join(items)}]"
        return one_line if len(one_line) + 1 <= 80 else match.group(0)

    return _SCALAR_ARRAY.sub(inline, text) + "\n"


def _write_own_file(path: Path, content: str) -> str:
    """Write a file Skyhook fully owns (Cursor rule). Idempotent."""
    existed = path.exists()
    if existed and path.read_text(encoding="utf-8") == content:
        return "unchanged"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return "updated" if existed else "created"


def _cursor_rule_body() -> str:
    return (
        "---\n"
        "description: Skyhook — query the code graph before grepping\n"
        "alwaysApply: true\n"
        "---\n\n" + PROTOCOL + "\n"
    )


def _codex_block(repo_root: Path, slug: str) -> str:
    args = json.dumps(["mcp", "--repo", str(repo_root)])
    return f'[mcp_servers.skyhook-{slug}]\ncommand = "skyhook"\nargs = {args}\n'


# --- detection & plan ---------------------------------------------------------------------

@dataclass
class Action:
    agent: str
    desc: str
    target: str
    run: Callable[[], str]
    global_: bool = False


def detect(repo_root: Path, home: Path) -> List[str]:
    present: List[str] = []
    if shutil.which("claude") or (repo_root / ".claude").exists() or (home / ".claude.json").exists():
        present.append("claude")
    if (home / ".codex").exists():
        present.append("codex")
    if (repo_root / ".cursor").exists() or (home / ".cursor").exists():
        present.append("cursor")
    return present


def build_plan(
    repo_root: Path,
    agents: List[str],
    home: Optional[Path] = None,
    codex_config: Optional[Path] = None,
    mcp: bool = False,
) -> List[Action]:
    """The writes ``skyhook wire`` makes. Claude Code and Codex get hooks (route
    with the prompt, impact at the stop) and, with ``mcp``, the MCP server too.
    Only Codex's MCP registration is global (``~/.codex/config.toml``)."""
    home = home or Path.home()
    codex_config = codex_config or (home / ".codex" / "config.toml")
    repo_root = Path(repo_root).resolve()
    slug = _slug(repo_root.name)
    srv = portable_server(always_load=True)
    srv_plain = _server_obj(repo_root, always_load=False)
    actions: List[Action] = []

    if "claude" in agents:
        if mcp:
            mcp_json = repo_root / ".mcp.json"
            actions.append(Action("claude", "register MCP server (alwaysLoad)", str(mcp_json),
                                  lambda p=mcp_json: merge_json_mcp(p, srv)))
        cmd = repo_root / "CLAUDE.md"
        protocol = PROTOCOL if mcp else HOOK_PROTOCOL
        actions.append(Action("claude", "Skyhook protocol", str(cmd),
                              lambda p=cmd, text=protocol: upsert_marked_block(p, text, "md")))
        settings = repo_root / ".claude" / "settings.json"
        actions.append(Action("claude", "route added to coding prompts (UserPromptSubmit hook)", str(settings),
                              lambda p=settings: merge_claude_hook(p, "UserPromptSubmit", PROMPT_HOOK_COMMAND)))
        actions.append(Action("claude", "impact check when the agent stops (Stop hook)", str(settings),
                              lambda p=settings: merge_claude_hook(p)))

    if "cursor" in agents:
        mcp = repo_root / ".cursor" / "mcp.json"
        actions.append(Action("cursor", "register MCP server", str(mcp),
                              lambda p=mcp: merge_json_mcp(p, srv_plain)))
        rule = repo_root / ".cursor" / "rules" / "skyhook.mdc"
        actions.append(Action("cursor", "query-first rule", str(rule),
                              lambda p=rule: _write_own_file(p, _cursor_rule_body())))

    if "codex" in agents:
        if mcp:
            actions.append(Action("codex", f"register mcp_servers.skyhook-{slug}", str(codex_config),
                                  lambda: upsert_marked_block(codex_config, _codex_block(repo_root, slug), "toml", tag=slug),
                                  global_=True))
        agents_md = repo_root / "AGENTS.md"
        protocol = PROTOCOL if mcp else HOOK_PROTOCOL
        actions.append(Action("codex", "Skyhook protocol", str(agents_md),
                              lambda p=agents_md, text=protocol: upsert_marked_block(p, text, "md")))
        hooks = repo_root / ".codex" / "hooks.json"
        actions.append(Action("codex", "route added to coding prompts (UserPromptSubmit hook)", str(hooks),
                              lambda p=hooks: merge_claude_hook(p, "UserPromptSubmit", PROMPT_HOOK_COMMAND)))
        actions.append(Action("codex", "impact check when the agent stops (Stop hook)", str(hooks),
                              lambda p=hooks: merge_claude_hook(p)))

    return actions
