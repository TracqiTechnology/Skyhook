"""What a working-tree change reaches: ``skyhook impact`` and the Stop hook.

An agent that edits a function rarely looks at who calls it. Asking it to (in
CLAUDE.md, in a tool description) did not work: across 39 benchmark runs no
agent called ``callers_of`` or ``blast_radius`` once.

:func:`diff_impact` maps ``git diff`` hunks to the innermost symbols they touch,
walks callers inside the same file (a private helper is reached through its
public callers), and reports the code in *other* files that reaches the change
and the tests that exercise it. :func:`stop_hook` blocks a Claude Code session
from finishing once when the change reaches tests and no test has run since
the last edit, or when the tests that ran left out a listed test that names
what changed.
"""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .graphstore import TOP_LEVEL

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_CALLER_LIMIT = 6
_TEST_LIMIT = 4


def diff_hunks(repo_root: Path, base: str = "HEAD") -> Dict[str, List[int]]:
    """``{path: [changed line numbers in the working tree]}`` for tracked files.

    A pure deletion marks the line after it, so the symbol it was cut from
    still counts as changed.
    """
    try:
        result = subprocess.run(
            ["git", "-c", "core.quotePath=off", "diff", "--unified=0", "--no-color", "--no-ext-diff", "--no-renames",
             "--src-prefix=a/", "--dst-prefix=b/", base, "--"],
            cwd=str(repo_root),
            encoding="utf-8",
            errors="replace",  # a source file may be in another encoding
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return {}
    if result.returncode != 0:
        return {}
    out: Dict[str, List[int]] = {}
    path: Optional[str] = None
    for line in result.stdout.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            path = target[2:] if target.startswith("b/") else None
            continue
        match = _HUNK.match(line)
        if match and path:
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            lines = list(range(start, start + count)) if count else [max(start, 1), start + 1]
            out.setdefault(path, []).extend(lines)
    return out


def diff_impact(store: Any, hunks: Mapping[str, Sequence[int]], root: Optional[Path] = None,
                peers: Optional[Sequence[Any]] = None, base: Optional[str] = None) -> Dict[str, Any]:
    """Changed symbols, the other files' code that reaches them, and the tests.

    With ``root``, a changed constant or module attribute (``BLOCKING = ...``,
    ``@blocking_kinds ~w(...)``) also changes the functions in its file that read
    it: that is how its change reaches callers and their tests.

    With ``peers`` (:func:`skyhook.wirelink.open_peers`), the result also has
    ``wire``: the other side of each changed HTTP route or call in the peers'
    maps (see :mod:`skyhook.wirelink`). With ``base`` too, the ref that ``hunks``
    are from, ``wireScope`` says for each repository whether the change breaks
    it, only adds to it or leaves the request and response as they were."""
    from .route import _CONTAINERS, _rrf, _subject

    changed: List[Dict[str, Any]] = []
    defined: List[str] = []
    for path, lines in hunks.items():
        if not store.file_exists(path):
            continue
        symbols = store.symbols_at(path, lines, callable_first=True)
        changed.extend(symbols)
        if root is not None:
            try:
                readers, names = _readers(store, Path(root), path, lines, symbols, _CONTAINERS)
            except (OSError, re.error, sqlite3.Error):
                readers, names = [], []
            changed.extend(readers)
            defined.extend(names)
    changed = [s for s in changed if not _is_test(store, s["path"])]
    # A changed field is a change to its type: what makes one, names it or is wired to it.
    owners = list({o["id"]: o for o in store.field_owners(
        [s["id"] for s in changed if s["structuralKind"] == "field"]).values()}.values())
    touched = list(changed) + owners  # types included: a changed DTO is a changed contract, whatever else changed beside it
    if not changed:
        empty: Dict[str, Any] = {"changed": [], "callers": [], "tests": [], "naming": []}
        if peers is not None:
            empty.update(_wire(store, peers, [], [], defined, hunks, root, base))
        return empty
    # A line between functions (a comment, a module attribute) lands on the
    # module or class. Every user of the module is not the change's reach: when
    # a function in the same file changed too, that function speaks for it; a
    # container changed on its own reaches only the tests that name it.
    leaf_paths = {s["path"] for s in changed if (s["structuralKind"] or "") not in _CONTAINERS}
    changed = [s for s in changed if (s["structuralKind"] or "") not in _CONTAINERS or s["path"] not in leaf_paths]
    containers = [s["id"] for s in changed if (s["structuralKind"] or "") in _CONTAINERS]
    containers += [o["id"] for o in owners if o["id"] not in containers]

    changed_ids = [s["id"] for s in changed if s["id"] not in containers]
    changed_paths = {s["path"] for s in changed}
    # Inside the changed files, follow callers: a private helper's change reaches
    # other files through the public functions that call it.
    surface = list(changed_ids)
    frontier = list(changed_ids)
    for _ in range(3):
        nxt = []
        for edge in store.callers_of_ids(frontier):
            caller = edge.get("callerId")
            if caller and edge["path"] in changed_paths and not edge["isTest"] and caller not in surface:
                surface.append(caller)
                nxt.append(caller)
        frontier = nxt
        if not frontier:
            break

    names = store.symbol_rows(surface)
    callers: Dict[Tuple[str, str], Dict[str, Any]] = {}
    test_hits: Dict[str, int] = {}
    outside_ids: List[int] = []
    for edge in store.callers_of_ids(surface):
        if edge["isTest"]:
            test_hits[edge["path"]] = test_hits.get(edge["path"], 0) + (3 if edge["target"] in changed_ids else 1)
            continue
        if edge["path"] in changed_paths:
            continue
        key = (edge["path"], edge.get("name") or "")
        reaches = names.get(edge["target"], {}).get("name")
        current = callers.get(key)
        if current is None or (current["approximate"] and not edge["approximate"]):
            callers[key] = {
                "path": edge["path"],
                "line": edge.get("line"),
                "name": edge.get("name") or TOP_LEVEL,
                "reaches": reaches,
                "approximate": edge["approximate"],
            }
        if edge.get("callerId"):
            outside_ids.append(edge["callerId"])
    # One hop further, for tests that drive the change through an outside caller.
    for edge in store.callers_of_ids(outside_ids[:200]):
        if edge["isTest"]:
            test_hits[edge["path"]] = test_hits.get(edge["path"], 0) + 1
    for edge in store.callers_of_ids(containers):
        if edge["isTest"]:
            test_hits[edge["path"]] = test_hits.get(edge["path"], 0) + 1

    by_edges = sorted(test_hits, key=lambda p: (-test_hits[p], p))
    subjects = {_subject(p) for p in changed_paths}
    paired = [p for p in store.test_files() if _subject(p) in subjects]
    # Of the tests that reach the change, the ones that name what changed pin it.
    naming = _naming(root, by_edges[:_NAMING_SCAN], [s["name"] for s in changed] + defined) if root is not None else []
    tests = _rrf(naming, by_edges, paired)[:_TEST_LIMIT]
    ranked_callers = sorted(callers.values(), key=lambda c: (c["approximate"], c["path"], c["line"] or 0))
    shown: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for s in changed:
        shown.setdefault((s["path"], s["name"]), {"path": s["path"], "name": s["name"], "lines": [s["startLine"], s["endLine"]]})
    result: Dict[str, Any] = {
        "changed": list(shown.values()),
        "callers": ranked_callers,
        "tests": tests,
        "naming": [test for test in naming if test in tests],  # listed tests that name what changed
    }
    if peers is not None:
        result.update(_wire(store, peers, touched, surface, defined, hunks, root, base))
    return result


def _wire(store: Any, peers: Sequence[Any], changed: Sequence[Mapping[str, Any]], surface: Sequence[int],
          defined: Sequence[str], hunks: Mapping[str, Sequence[int]], root: Optional[Path], base: Optional[str]) -> Dict[str, Any]:
    from .wirelink import wire

    try:
        return wire(store, peers, changed, surface, defined, hunks, root, base=base)
    except sqlite3.Error as exc:
        return {"wire": [], "wireNotes": [f"wire edges unavailable: {exc}"]}


# A line that defines a value outside any function: an Elixir/Ruby module
# attribute, or an assignment (``NAME = ``, ``export const name: T = ``).
_DEFINES = re.compile(
    r"^\s*(?:@([A-Za-z_]\w*)\b(?!\s*\()|(?:export\s+)?(?:(?:const|let|var|final|static|val|readonly|"
    r"public|private|protected)\s+)*([A-Za-z_]\w*)\s*(?::[^=\n]*)?=(?![=>]))"
)
# Module attributes that annotate rather than hold data.
_ANNOTATIONS = frozenset(
    "doc moduledoc typedoc spec type typep opaque callback macrocallback impl behaviour derive "
    "enforce_keys dialyzer compile deprecated since external_resource on_load before_compile after_compile".split()
)
_VALUES = ("constant", "field")  # what holds a value, read by name in its file
_LOOKBACK = 12  # lines above a changed line searched for the definition it continues
_NAMING_SCAN = 80  # reaching tests read for the names of what changed


def _readers(store: Any, root: Path, path: str, lines: Sequence[int], symbols: Sequence[Mapping[str, Any]],
             containers: frozenset) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The functions in ``path`` that read a value defined on a changed line
    outside every function, and the names of those values."""
    rows = store.conn.execute(
        "SELECT s.id AS id, s.name AS name, s.structural_kind AS structuralKind, s.start_line AS startLine, "
        "s.end_line AS endLine FROM symbols s JOIN files f ON s.file_id=f.id WHERE f.path=?",
        (path,),
    ).fetchall()
    leaves = [dict(r) for r in rows if (r["structuralKind"] or "") not in containers]
    # A constant is a value, not code that runs: a change inside one reaches the code
    # that reads it, as a module attribute's does. A field is a value too (its name is
    # read below), but its lines are its own: a local in a computed property is no value of the file.
    runs = [s for s in leaves if s.get("structuralKind") != "constant"]

    def in_leaf(number: int) -> bool:
        return any((s.get("startLine") or 0) <= number <= (s.get("endLine") or 0) for s in runs)

    names: Dict[str, bool] = {}  # name -> is a module attribute
    for s in symbols:
        if s.get("structuralKind") in _VALUES and len(s.get("name") or "") >= 3:
            names[s["name"]] = False
    outside = [number for number in lines if not in_leaf(number)]
    if not names and not outside:
        return [], []
    text = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
    for number in outside:
        if not 1 <= number <= len(text):
            continue
        for back in range(number, max(0, number - _LOOKBACK), -1):  # the definition this line continues
            line = text[back - 1]
            if back != number and (not line.strip() or in_leaf(back)):
                break
            match = _DEFINES.match(line)
            if match:
                attribute, name = match.group(1), match.group(2)
                if attribute and attribute not in _ANNOTATIONS:
                    names[attribute] = True
                elif name and len(name) >= 3:
                    names[name] = False
                break
    if not names:
        return [], []
    taken = {s["id"] for s in symbols}
    out: List[Dict[str, Any]] = []

    def take(s: Mapping[str, Any]) -> None:
        taken.add(s["id"])
        out.append({
            "id": s["id"], "name": s["name"], "path": path, "structuralKind": s.get("structuralKind"),
            "startLine": s.get("startLine"), "endLine": s.get("endLine"),
        })

    # What the graph says reads a changed field here, however it names it (`Retry.LIMIT`, `self.items`).
    fields = [s["id"] for s in symbols if s.get("structuralKind") == "field"]
    by_id = {s["id"]: s for s in leaves}
    for edge in store.callers_of_ids(fields) if fields else ():
        if edge["path"] == path and edge["callerId"] in by_id and edge["callerId"] not in taken:
            take(by_id[edge["callerId"]])
    pending = dict(names)
    for _ in range(3):  # a constant built from a changed one changes too: `z.array(rowSchema)`
        patterns = [re.compile((r"@" if attr else r"(?<![\w.])") + re.escape(name) + r"\b") for name, attr in pending.items()]
        pending = {}
        for s in leaves:
            if s["id"] in taken:
                continue
            body = "\n".join(text[(s.get("startLine") or 1) - 1 : s.get("endLine") or 0])
            if any(p.search(body) for p in patterns):
                take(s)
                if s.get("structuralKind") == "constant" and s["name"] not in names:
                    names[s["name"]] = False
                    pending[s["name"]] = False
        if not pending:
            break
    return out, list(names)


def _naming(root: Path, tests: Sequence[str], names: Sequence[str]) -> List[str]:
    """``tests`` that mention one of ``names`` (a changed function, a changed
    constant), most names first."""
    wanted = [name for name in dict.fromkeys(names) if name and len(name.rstrip("?!")) >= 4]
    if not wanted:
        return []
    patterns = [re.compile(r"(?<![\w.])" + re.escape(name) + (r"(?![\w?!])" if name[-1].isalnum() or name[-1] == "_" else "")) for name in wanted]
    hits: Dict[str, int] = {}
    for test in tests:
        try:
            text = (root / test).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        count = sum(1 for pattern in patterns if pattern.search(text))
        if count:
            hits[test] = count
    return sorted(hits, key=lambda test: (-hits[test], tests.index(test)))


def _is_test(store: Any, path: str) -> bool:
    try:
        row = store.conn.execute("SELECT is_test FROM files WHERE path=?", (path,)).fetchone()
    except Exception:
        return False
    return bool(row and row[0])


def render_impact(impact: Mapping[str, Any], callers: Optional[Sequence[Mapping[str, Any]]] = None,
                  tests: Optional[Sequence[str]] = None) -> str:
    """Plain text for a person or an agent. ``callers``/``tests`` narrow what is listed."""
    callers = list(impact["callers"] if callers is None else callers)
    tests = list(impact["tests"] if tests is None else tests)
    changed = impact["changed"]
    lines = ["You changed " + ", ".join(f"{c['name']} ({c['path']}:{c['lines'][0]})" for c in changed[:5])
             + (f" and {len(changed) - 5} more" if len(changed) > 5 else "") + "."]
    if callers:
        lines.append("Code in other files that reaches it:")
        for c in callers[:_CALLER_LIMIT]:
            via = f" -> {c['reaches']}" if c.get("reaches") else ""
            lines.append(f"  - {c['path']}:{c['line'] or '?'} {c['name']}{via}")
        if len(callers) > _CALLER_LIMIT:
            lines.append(f"  - and {len(callers) - _CALLER_LIMIT} more")
    if tests:
        lines.append("Tests that exercise it:")
        lines.extend(f"  - {t}" for t in tests)
    wire_text = render_wire(impact)
    if wire_text:
        lines.append(wire_text)
    return "\n".join(lines)


def render_unmatched(result: Mapping[str, Any]) -> str:
    """``graph query unmatched`` as plain text."""
    peers = ", ".join(result.get("peers") or ()) or "none"
    lines: List[str] = []
    for role, title in (("publishes", f"Published here, no peer subscribes ({peers}):"),
                        ("subscribes", f"Subscribed to here, no peer publishes ({peers}):")):
        rows = [row for row in result.get("unmatched") or () if row["role"] == role]
        if rows:
            lines.append(title)
            for row in rows:
                more = f" and {row['more']} more here" if row.get("more") else ""
                lines.append(f"  - {row['topic']}: {row['name']} {row['path']}:{row['line']}{more}")
    if not result.get("peers"):
        lines.append("No peer's map could be read, so no topic was checked.")
    elif not result.get("checked"):
        lines.append("No topic here to check.")
    elif not lines:
        lines.append(f"Every topic here meets another side among the peers ({peers}).")
    for note in result.get("wireNotes") or ():
        lines.append(f"(wire: {note})")
    return "\n".join(lines)


def render_wire(impact: Mapping[str, Any]) -> str:
    """The other side of the changed routes, calls and topics, as plain text."""
    from .render import wire_who

    lines: List[str] = []
    for entry in impact.get("wire") or ():
        local = entry["local"]
        if entry.get("removed"):
            lines.append(f"{wire_who(entry)} {entry['endpoint']}, which is gone from {local['path']}:")
            lines.extend(_site_lines(entry))
            continue
        via = f" (via {', '.join(local['via'][:3])})" if local.get("via") else ""
        more = f" and {entry['localMore']} more here" if entry.get("localMore") else ""
        lines.append(f"{wire_who(entry)} {entry['endpoint']}, {local['name']} {local['path']}:{local['line']}{more}{via}:")
        lines.extend(_site_lines(entry))
    wide = impact.get("wireWide")
    if wide:
        reach = ", ".join(f"{p['peer']} ({p['calls']} calls in {p['files']} files)" for p in wide["peers"]) or "no peer calls them"
        lines.append(f"{wide['at']} changes how all {wide['routes']} routes serialize their responses; their clients: {reach}.")
    if impact.get("wireMore"):
        lines.append(f"And {impact['wireMore']} more changed routes, calls or topics with another side (--json lists them).")
    for note in impact.get("wireNotes") or ():
        lines.append(f"(wire: {note})")
    if lines and (impact.get("wire") or wide):
        lines.insert(0, "Other side of the wire (confirm against the serializer's real output):")
    return "\n".join(scope_lines(impact) + lines)


#: What a verdict (:mod:`skyhook.contracts`) says of the repository on the other side.
VERDICTS = {"breaks": "can break it", "check": "check it", "adds": "only adds to it", "none": "what it sends and reads keeps its shape"}


def scope_lines(impact: Mapping[str, Any]) -> List[str]:
    """What the change does to each repository that calls what it reaches."""
    rows = impact.get("wireScope") or ()
    lines = ["Other repositories this change reaches:"] if rows else []
    for row in rows:
        why = "; ".join(row["why"]) + (f"; and {row['moreWhy']} more" if row.get("moreWhy") else "")
        lines.append(f"  - {row['peer']}: {VERDICTS[row['verdict']]}" + (f". {why}" if why else ""))
    return lines


def _site_lines(entry: Mapping[str, Any]) -> List[str]:
    lines = []
    for site in entry["sites"]:
        mark = " ~" if site.get("approximate") else ""
        types = site.get("types") or []
        shown = ", ".join(f"{t['name']} {t['path']}:{t['line']}" if t.get("path") else t["name"] for t in types[:3])
        lines.append(f"  - {site['peer']}:{site['path']}:{site['line']} {site['name']} {site['endpoint']}{mark}"
                     + (f" [{shown}]" if shown else ""))
        for test in site.get("tests") or ():
            lines.append(f"      test {site['peer']}:{test}")
    if entry.get("moreSites"):
        lines.append(f"  - and {entry['moreSites']} more")
    return lines


_NEXT_SHOWN = 20


def render_next(files: Sequence[str], shown: int = _NEXT_SHOWN) -> str:
    """The files that usually change with the diff, as plain text."""
    lines = ["Files that usually change with these:"]
    lines.extend(f"  - {path}" for path in files[:shown])
    if len(files) > shown:
        lines.append(f"  - and {len(files) - shown} more (--json lists them)")
    return "\n".join(lines)


# --- Stop hook ------------------------------------------------------------------

_RUNNERS = re.compile(
    r"\b(mix test|npx vitest(?: run)?|vitest(?: run)?|npx jest|jest|pytest|python3? -m (?:pytest|unittest)|"
    r"go test|cargo test|swift test|\./gradlew \S*test\S*|gradle \S*test\S*|(?:npm|pnpm|yarn)(?: run)? test)\b"
    # Python named by a variable or a venv path: `"$py" -W error -m unittest -v test_grade`.
    r"|(?<!\S)-m (?:pytest|unittest)\b"
)


_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
# A shell command that writes a file in place (not a redirect of test output).
_SHELL_EDIT = re.compile(r"\bsed\s+-i|\bperl\s+-\w*i|\.write\(|write_text\(|\bcat\s+>")


def _test_runs(transcript_path: Optional[str]) -> Tuple[List[Tuple[Optional[float], str, int]], float]:
    """Each test-runner command the agent ran as ``(when it came back, command,
    order)``, and the order of the last edit the transcript shows (-1 if none).
    ``when`` is epoch seconds from the tool result, None when the transcript
    does not say; ``order`` counts tool calls. Reads Claude Code transcripts and
    Codex rollouts."""
    if not transcript_path:
        return [], -1
    runners: Dict[str, List[Any]] = {}
    untimed: List[Tuple[str, int]] = []
    seen: Dict[str, int] = {}
    calls = 0
    last_edit: float = -1
    try:
        handle = open(transcript_path, encoding="utf-8", errors="replace")
    except OSError:
        return [], -1
    with handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            for call, command, edits in _tool_calls(entry):
                if call in seen:
                    continue  # transcripts echo a tool_use later
                order = calls
                calls += 1
                if call:
                    seen[call] = order
                runs = isinstance(command, str) and bool(_RUNNERS.search(command))
                if edits or (isinstance(command, str) and _SHELL_EDIT.search(command)):
                    last_edit = order - 0.5 if runs else order  # `write ...; mix test`: the edit comes first
                if runs:
                    if call:
                        runners[call] = [None, command, order]
                    else:
                        untimed.append((command, order))
            for result in _tool_results(entry):
                # The first copy stands: transcripts repeat a turn later as an
                # untimed `api-request-blob`.
                if result in runners and runners[result][0] is None:
                    runners[result][0] = _epoch(entry.get("timestamp"))
    runs = [(when, command, order) for when, command, order in runners.values()]
    return runs + [(None, command, order) for command, order in untimed], last_edit


def _tool_calls(entry: Mapping[str, Any]) -> List[Tuple[Optional[str], Optional[str], bool]]:
    """The tool calls one transcript line makes, as ``(call id, shell command,
    whether it edits a file)``."""
    payload = entry.get("payload")
    if entry.get("type") == "response_item" and isinstance(payload, dict):
        call = _codex_call(payload)
        return [call] if call else []
    content = (entry.get("message") or {}).get("content")
    if not isinstance(content, list):
        return []
    found = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            command = (block.get("input") or {}).get("command")
            found.append((block.get("id"), command if isinstance(command, str) else None,
                          block.get("name") in _EDIT_TOOLS))
    return found


def _tool_results(entry: Mapping[str, Any]) -> List[str]:
    """The call ids a transcript line answers."""
    payload = entry.get("payload")
    if entry.get("type") == "response_item" and isinstance(payload, dict):
        call = payload.get("call_id")
        if str(payload.get("type") or "").endswith("_call_output") and isinstance(call, str):
            return [call]
        return []
    content = (entry.get("message") or {}).get("content")
    if not isinstance(content, list):
        return []
    return [block["tool_use_id"] for block in content
            if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str)]


_PATCH = "*** Begin Patch"


def _codex_call(payload: Mapping[str, Any]) -> Optional[Tuple[Optional[str], Optional[str], bool]]:
    """A Codex rollout ``response_item`` as a tool call, or None.

    Codex runs a shell command through ``exec_command`` (arguments ``{"cmd": ...}``),
    the older ``shell`` (``{"command": [...]}``) or a local shell call, and edits
    with ``apply_patch``. In code mode one ``exec`` call holds JavaScript that
    calls those tools: ``tools.exec_command({cmd: "..."})``, ``tools.apply_patch(`...`)``.
    """
    kind = payload.get("type")
    name = payload.get("name")
    call = payload.get("call_id")
    if kind == "function_call":
        raw = payload.get("arguments")
        try:
            args = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except ValueError:
            args = {}
        command = args.get("cmd", args.get("command")) if isinstance(args, dict) else None
        edits = name == "apply_patch" or (isinstance(raw, str) and _PATCH in raw)
        return call, _shell_text(command), edits
    if kind == "custom_tool_call":
        text = payload.get("input")
        text = text if isinstance(text, str) else ""
        if name == "apply_patch":
            return call, None, True
        commands = _js_commands(text)
        return call, "; ".join(commands) if commands else None, "tools.apply_patch(" in text or _PATCH in text
    if kind == "local_shell_call":
        action = payload.get("action") or {}
        return call, _shell_text(action.get("command") if isinstance(action, dict) else None), False
    return None


def _shell_text(command: Any) -> Optional[str]:
    if isinstance(command, str):
        return command
    if isinstance(command, list) and all(isinstance(part, str) for part in command):
        # ["bash", "-lc", "mix test"]: the script is the last word.
        if len(command) >= 3 and command[1] in ("-c", "-lc"):
            return command[-1]
        return " ".join(command)
    return None


_JS_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": "\0"}
# Code-mode tools whose arguments are not shell commands: a patch, a plan, a message.
_JS_SHELL_TOOLS = frozenset({"exec_command"})
_JS_TOOL_CALL = re.compile(r"\btools\s*\.\s*(\w+)\s*$")
_JS_KEY = re.compile(r"(\w+)\s*:\s*$")
# `cmd` given by a variable or an expression, not a literal: `{cmd: c}`, `{cmd}`.
_JS_OPAQUE_CMD = re.compile(r"\bcmd\s*:\s*(?![\"'`\s])|[{,]\s*cmd\s*[,}]")
# After one of these a `/` starts a regular expression, not a division.
_JS_BEFORE_REGEX = frozenset("(,=:[!&|?{};+-*%<>~^")
_JS_REGEX_KEYWORD = re.compile(r"\b(?:return|typeof|case|do|else|in|of|void|yield|await)\s*$")


def _js_commands(source: str) -> List[str]:
    """The shell commands in code-mode JavaScript: the string literals passed as
    ``cmd``, unescaped (a template literal keeps its ``${...}`` as written). When a
    command is not all literal (``{cmd: c}``, ``cmd: `${cmd} > log```), or the code
    runs the shell through a helper it wrote (``run(`mix test`)``), every other
    literal that runs a test or writes a file is one too. A literal passed to
    another tool (a patch, a plan step, a message to an agent) never is."""
    literals, code = _js_scan(source)
    commands = [text for text, key, other in literals if key == "cmd" and not other]
    if commands and not _JS_OPAQUE_CMD.search(code) and not any("${" in text for text in commands):
        return commands
    return commands + [text for text, key, other in literals
                       if key != "cmd" and not other and (_RUNNERS.search(text) or _SHELL_EDIT.search(text))]


def _js_scan(source: str) -> Tuple[List[Tuple[str, Optional[str], bool]], str]:
    """Every string literal in ``source`` as ``(text, the property it is the value
    of, whether it is inside a call to a tool that is not a shell)``, and the code
    with comments dropped and each literal written ``""``."""
    literals: List[Tuple[str, Optional[str], bool]] = []
    code: List[str] = []
    calls: List[bool] = []  # one per open paren: whether it opens a non-shell tool call
    previous = ""  # the last character of code, spaces aside
    i = 0
    while i < len(source):
        char = source[i]
        if source.startswith("//", i):
            newline = source.find("\n", i)
            i = len(source) if newline < 0 else newline + 1
            continue
        if source.startswith("/*", i):
            close = source.find("*/", i + 2)
            i = len(source) if close < 0 else close + 2
            continue
        if char in "\"'`":
            literal = _js_literal(source, i + 1, char)
            if literal is None:
                break
            key = _JS_KEY.search("".join(code[-40:]))
            literals.append((literal[0], key.group(1) if key else None, any(calls)))
            code.append('""')
            previous, i = '"', literal[1]
            continue
        if char == "/" and (not previous or previous in _JS_BEFORE_REGEX or _JS_REGEX_KEYWORD.search("".join(code[-12:]))):
            end = _js_regex_end(source, i)
            if end is not None:
                code.append("/./")
                previous, i = "/", end
                continue
        if char == "(":
            tool = _JS_TOOL_CALL.search("".join(code[-40:]))
            calls.append(bool(tool) and tool.group(1) not in _JS_SHELL_TOOLS)
        elif char == ")" and calls:
            calls.pop()
        code.append(char)
        if not char.isspace():
            previous = char
        i += 1
    return literals, "".join(code)


def _js_literal(source: str, start: int, quote: str) -> Optional[Tuple[str, int]]:
    """The string literal that opens with ``quote`` just before ``start``:
    ``(its text, the index after its closing quote)``, or None if it never closes."""
    out: List[str] = []
    i = start
    while i < len(source):
        char = source[i]
        if char == "\\" and i + 1 < len(source):
            nxt = source[i + 1]
            out.append(_JS_ESCAPES.get(nxt, nxt))
            i += 2
            continue
        if char == quote:
            return "".join(out), i + 1
        out.append(char)
        i += 1
    return None


def _js_regex_end(source: str, start: int) -> Optional[int]:
    """The index after the regular expression literal at ``start`` and its flags,
    or None if there is none (it would run past the line)."""
    in_class = False
    i = start + 1
    while i < len(source):
        char = source[i]
        if char == "\\":
            i += 2
            continue
        if char == "\n":
            return None
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
        elif char == "/":
            i += 1
            while i < len(source) and (source[i].isalnum() or source[i] == "_"):
                i += 1
            return i
        i += 1
    return None


# Runner flags whose next word is a value, not a test path.
_VALUE_FLAGS = frozenset(
    "-k -m -t -p -c -n --only --exclude --include --seed --max-failures --maxfail --tb --testNamePattern "
    "--reporter --project --config --dir --root --cov --junitxml".split()
)
_JS_RUNNER = re.compile(r"vitest|jest|npm|pnpm|yarn")
# A file name a test runner picks up by default; a helper module beside the
# tests (``__tests__/_matrix-helpers.ts``, ``tests/gate_cases.py``) is not one.
_RUNNABLE = re.compile(
    r"^test_.*\.py$|_test\.\w+$|_spec\.\w+$|\.(?:test|spec)\.[cm]?[jt]sx?$|(?:Test|Tests|Spec)\.\w+$"
)
_PATH_RUNNER = re.compile(r"mix test|pytest|unittest|vitest|jest|npm|pnpm|yarn")


def _runs_test(command: str, test: str, root: Path) -> bool:
    """Whether ``command`` runs ``test`` (a repo-relative path): the whole suite,
    the file, or a folder holding it. A vitest/jest word filters by path
    substring. Runners that select by name (go, cargo, gradle) get the benefit of
    the doubt."""
    prefix = str(root).rstrip("/") + "/"
    for part in re.split(r"&&|\|\||;|\|", command):
        match = _RUNNERS.search(part)
        if not match:
            continue
        runner = match.group(0)
        if not _PATH_RUNNER.search(runner):
            return True
        words = re.split(r"\s\d?>|\s<", " " + part[match.end():])[0].split()
        paths: List[str] = []
        skip = False
        for word in words:
            word = word.strip("'\"")
            if skip:
                skip = False
            elif word in _VALUE_FLAGS:
                skip = True
            elif word and not word.startswith(("-", "$")) and "=" not in word:
                paths.append(word)
        if not paths:
            return True
        for path in paths:
            path = re.sub(r"(::.*|:\d+(?::\d+)?)$", "", path)
            if path.startswith(prefix):
                path = path[len(prefix):]
            while path.startswith("./"):
                path = path[2:]
            path = path.rstrip("/")
            if path in ("", ".") or "..." in path:
                return True
            if ("/" + test).endswith("/" + path) or ("/" + path + "/") in ("/" + test):
                return True
            if _JS_RUNNER.search(runner) and path in test:
                return True
            if "unittest" in runner and "/" not in path and not path.endswith(".py"):
                module = test.rsplit(".", 1)[0].split("/")
                dotted = path.split(".")  # tests.test_gate.GateTests.test_x: a module, then names in it
                if any(module[-k:] == dotted[:k] for k in range(min(len(dotted), len(module)), 0, -1)):
                    return True
    return False


def _epoch(stamp: Any) -> Optional[float]:
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _last_edit(root: Path, hunks: Mapping[str, Sequence[int]]) -> Optional[float]:
    """When the newest changed file was last written."""
    times = []
    for path in hunks:
        try:
            times.append((root / path).stat().st_mtime)
        except OSError:
            continue
    return max(times) if times else None


def stop_hook(payload: Mapping[str, Any], open_store) -> Optional[Dict[str, str]]:
    """The Stop hook decision for one stop: ``{"decision": "block", "reason": ...}``
    when the diff reaches tests and no test has run since the last edit, or when
    tests ran but none of them is a listed test that names what changed. Else
    None. Blocks at most once per stop (``stop_hook_active``).

    Otherwise any test run after the last edit counts: across 104 benchmark runs,
    asking the agent to also run the tests Skyhook listed, or to read callers it
    had not opened, cost a turn in most runs and changed a fix once. A listed test
    that mentions the changed function or constant is different: it pins that
    code, and runs that skipped it failed the fix's own tests (sc-blocking).
    """
    if payload.get("stop_hook_active"):
        return None
    cwd = Path(payload.get("cwd") or ".")
    root = _git_root(cwd)
    if root is None:
        return None
    hunks = diff_hunks(root)
    if not hunks:
        return None
    runs, last_edit = _test_runs(payload.get("transcript_path"))
    edited = _last_edit(root, hunks)
    timed = [when for when, _, _ in runs if when is not None]
    tested = bool(runs) and (not timed or edited is None or max(timed) >= edited - 1.0)
    store = open_store(root)
    if store is None:
        return None
    try:
        impact = diff_impact(store, hunks, root)
    finally:
        store.close()
    if not impact["changed"] or not impact["tests"]:
        return None
    if tested:
        # After the last edit by the file's clock, or by the transcript's order:
        # `git stash` / `git stash pop` around a comparison run rewrites the file
        # without editing it.
        since = [command for when, command, order in runs
                 if when is None or edited is None or when >= edited - 1.0 or order > last_edit]
        named = [test for test in impact.get("naming") or [] if _RUNNABLE.search(test.rsplit("/", 1)[-1])]
        if not named or any(_runs_test(command, test, root) for command in since for test in named):
            return None
        reason = (
            f"Skyhook impact check (runs once): you ran tests after your last edit, but not {named[0]}, "
            "which names what you changed.\n"
            + render_impact(impact)
            + f"\nRun {named[0]} before finishing. If it cannot run here, say why in one line and finish."
        )
        return {"decision": "block", "reason": reason}
    opening = "you changed this code after your last test run." if runs else "no test has run since you changed this code."
    reason = (
        f"Skyhook impact check (runs once): {opening}\n"
        + render_impact(impact)
        + "\nRun the tests that exercise it before finishing. If they cannot run here, say why in one line and finish."
    )
    return {"decision": "block", "reason": reason}


def _git_root(path: Path) -> Optional[Path]:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=str(path), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
        )
    except OSError:
        return None
    top = result.stdout.strip()
    return Path(top).resolve() if result.returncode == 0 and top else None
