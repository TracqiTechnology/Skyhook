"""`skyhook impact` and the Stop hook: what an uncommitted change reaches."""
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from skyhook import grammars
from skyhook.cli import _hook_store, main
from skyhook.impact import diff_hunks, diff_impact, stop_hook


def _has_python():
    return grammars.get_language("Python", "") is not None


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _repo(root: Path) -> None:
    _git(root, "init")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    gate = root / "src" / "gate"
    gate.mkdir(parents=True)
    (gate / "__init__.py").write_text("", encoding="utf-8")
    (gate / "rules.py").write_text(
        "def _threshold(item):\n"
        "    return 3\n"
        "\n"
        "\n"
        "def decide(item):\n"
        "    def over(limit):\n"
        "        return item.count > limit\n"
        "    return over(_threshold(item))\n"
        "\n"
        "\n"
        "def unrelated():\n"
        "    return 1\n",
        encoding="utf-8",
    )
    flow = root / "src" / "flow"
    flow.mkdir(parents=True)
    (flow / "__init__.py").write_text("", encoding="utf-8")
    (flow / "runner.py").write_text(
        "from src.gate.rules import decide\n\n\ndef advance(item):\n    return decide(item)\n", encoding="utf-8"
    )
    tests = root / "tests"
    tests.mkdir()
    (tests / "test_pipeline_flow.py").write_text(
        "from src.flow.runner import advance\n\n\ndef test_advance():\n    assert advance(None) is not None\n",
        encoding="utf-8",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        assert main(["graph", "build", "--repo", str(root)]) == 0


def _edit_private_helper(root: Path) -> None:
    path = root / "src" / "gate" / "rules.py"
    path.write_text(path.read_text(encoding="utf-8").replace("    return 3\n", "    return 5\n"), encoding="utf-8")


def _transcript(root: Path, commands=(), results=()) -> str:
    lines = []
    for command in commands:
        lines.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}]}})
    for text in results:
        lines.append({"type": "user", "message": {"content": [{"type": "tool_result", "content": text}]}})
    path = root / "transcript.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return str(path)


def _timed_transcript(root: Path, command: str, finished_at: float) -> str:
    """A transcript whose one Bash call returned at ``finished_at`` (epoch seconds)."""
    return _timed_calls(root, [("Bash", {"command": command}, finished_at)])


def _timed_calls(root: Path, calls) -> str:
    """A transcript of ``(tool name, input, finished_at)`` calls, in order."""
    lines = []
    for n, (name, tool_input, finished_at) in enumerate(calls, 1):
        stamp = datetime.fromtimestamp(finished_at, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        lines.append({"type": "assistant", "timestamp": stamp, "message": {"content": [
            {"type": "tool_use", "id": f"toolu_{n}", "name": name, "input": tool_input}]}})
        lines.append({"type": "user", "timestamp": stamp, "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{n}", "content": "ok"}]}})
    path = root / "timed.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return str(path)


def _codex_rollout(root: Path, calls) -> str:
    """A Codex rollout of ``(response item, finished_at)`` tool calls, each answered
    by its output at ``finished_at`` (epoch seconds)."""
    lines = [{"timestamp": "2026-12-16T20:42:07.000Z", "type": "session_meta", "payload": {"cwd": str(root)}}]
    for n, (item, finished_at) in enumerate(calls, 1):
        stamp = datetime.fromtimestamp(finished_at, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        lines.append({"timestamp": stamp, "type": "response_item", "payload": {**item, "call_id": f"call_{n}"}})
        lines.append({"timestamp": stamp, "type": "response_item", "payload": {
            "type": item["type"] + "_output", "call_id": f"call_{n}", "output": [{"type": "input_text", "text": "ok"}]}})
    path = root / "rollout.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return str(path)


def _codex_exec(js: str) -> dict:
    """A code-mode ``exec`` call: JavaScript that calls Codex's tools."""
    return {"type": "custom_tool_call", "name": "exec", "input": js}


@unittest.skipUnless(_has_python(), "python grammar not installed")
class ImpactTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        _repo(self.root)
        _edit_private_helper(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def _impact(self):
        store = _hook_store(self.root)
        try:
            return diff_impact(store, diff_hunks(self.root))
        finally:
            store.close()

    def test_a_private_helpers_change_reaches_the_public_callers_other_files_use(self):
        impact = self._impact()
        self.assertEqual([c["name"] for c in impact["changed"]], ["_threshold"])
        callers = [(c["path"], c["name"], c["reaches"]) for c in impact["callers"]]
        self.assertEqual(callers, [("src/flow/runner.py", "advance", "decide")])

    def test_a_change_inside_a_closure_is_the_enclosing_functions_change(self):
        _git(self.root, "checkout", "--", ".")
        path = self.root / "src" / "gate" / "rules.py"
        path.write_text(path.read_text(encoding="utf-8").replace("item.count > limit", "item.count >= limit"), encoding="utf-8")
        impact = self._impact()
        self.assertEqual([c["name"] for c in impact["changed"]], ["decide"])
        self.assertEqual([c["path"] for c in impact["callers"]], ["src/flow/runner.py"])

    def test_the_tests_that_drive_it_through_a_caller_are_listed(self):
        self.assertEqual(self._impact()["tests"], ["tests/test_pipeline_flow.py"])

    def test_stop_blocks_once_when_no_test_ran_after_the_change(self):
        payload = {"cwd": str(self.root), "transcript_path": _transcript(self.root, commands=["git diff"])}
        decision = stop_hook(payload, _hook_store)
        self.assertEqual(decision["decision"], "block")
        self.assertIn("src/flow/runner.py", decision["reason"])
        self.assertIn("tests/test_pipeline_flow.py", decision["reason"])
        self.assertIsNone(stop_hook({**payload, "stop_hook_active": True}, _hook_store))

    def test_stop_passes_when_the_agent_ran_a_test(self):
        transcript = _transcript(
            self.root,
            commands=["python3 -m pytest tests/test_pipeline_flow.py"],
            results=["src/flow/runner.py:5:    return decide(item)"],
        )
        self.assertIsNone(stop_hook({"cwd": str(self.root), "transcript_path": transcript}, _hook_store))

    def test_reading_a_test_file_is_not_running_it(self):
        transcript = _transcript(
            self.root,
            commands=["grep -n advance tests/test_pipeline_flow.py", "sed -n 1,20p tests/test_pipeline_flow.py"],
            results=["src/flow/runner.py:5:    return decide(item)"],
        )
        decision = stop_hook({"cwd": str(self.root), "transcript_path": transcript}, _hook_store)
        self.assertIsNotNone(decision)
        self.assertIn("tests/test_pipeline_flow.py", decision["reason"])

    def _timed_transcript(self, command: str, finished_at: float) -> str:
        return _timed_transcript(self.root, command, finished_at)

    def _edited_at(self, when: float) -> None:
        os.utime(self.root / "src" / "gate" / "rules.py", (when, when))

    def test_any_test_run_after_the_last_edit_is_enough(self):
        # The agent ran the test it judged relevant after its last edit and never
        # opened the caller: the change is verified, finishing costs nothing more.
        self._edited_at(1_700_000_000)
        transcript = self._timed_transcript("python3 -m pytest tests/test_rules_only.py", 1_700_000_060)
        self.assertIsNone(stop_hook({"cwd": str(self.root), "transcript_path": transcript}, _hook_store))

    def test_an_edit_after_the_last_test_run_blocks(self):
        self._edited_at(1_700_000_060)
        transcript = self._timed_transcript("python3 -m pytest tests/test_pipeline_flow.py", 1_700_000_000)
        decision = stop_hook({"cwd": str(self.root), "transcript_path": transcript}, _hook_store)
        self.assertEqual(decision["decision"], "block")
        self.assertIn("tests/test_pipeline_flow.py", decision["reason"])
        self.assertIn("after your last test run", decision["reason"])

    def test_a_repeated_tool_use_keeps_its_results_time(self):
        # Claude Code transcripts echo each tool_use again in a later
        # "api-request-blob" entry; the test run still came back before the edit.
        self._edited_at(1_700_000_060)
        path = Path(self._timed_transcript("python3 -m pytest tests/test_pipeline_flow.py", 1_700_000_000))
        echo = {"type": "api-request-blob", "message": {"content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "python3 -m pytest tests/test_pipeline_flow.py"}}]}}
        path.write_text(path.read_text(encoding="utf-8") + json.dumps(echo) + "\n", encoding="utf-8")
        decision = stop_hook({"cwd": str(self.root), "transcript_path": str(path)}, _hook_store)
        self.assertIsNotNone(decision)
        self.assertIn("after your last test run", decision["reason"])

    def test_stop_passes_with_no_change(self):
        _git(self.root, "checkout", "--", ".")
        self.assertIsNone(stop_hook({"cwd": str(self.root), "transcript_path": None}, _hook_store))

    def test_hook_command_prints_the_decision(self):
        payload = json.dumps({"cwd": str(self.root), "transcript_path": _transcript(self.root)})
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(payload)), redirect_stdout(out):
            self.assertEqual(main(["hook", "stop"]), 0)
        self.assertEqual(json.loads(out.getvalue())["decision"], "block")

    def test_codex_a_test_run_after_the_edit_passes(self):
        self._edited_at(1_700_000_000)
        rollout = _codex_rollout(self.root, [
            (_codex_exec('text(await tools.exec_command({cmd:"python3 -m pytest tests/test_pipeline_flow.py", '
                         'yield_time_ms: 30000}))'), 1_700_000_060),
        ])
        self.assertIsNone(stop_hook({"cwd": str(self.root), "transcript_path": rollout, "stop_hook_active": False},
                                    _hook_store))

    def test_codex_no_test_run_blocks(self):
        rollout = _codex_rollout(self.root, [(_codex_exec('text(await tools.exec_command({cmd:"git diff"}))'), 1_700_000_060)])
        decision = stop_hook({"cwd": str(self.root), "transcript_path": rollout, "stop_hook_active": False}, _hook_store)
        self.assertEqual(decision["decision"], "block")
        self.assertIn("tests/test_pipeline_flow.py", decision["reason"])

    def test_codex_a_patch_after_the_test_run_blocks(self):
        self._edited_at(1_700_000_090)
        rollout = _codex_rollout(self.root, [
            (_codex_exec('text(await tools.exec_command({cmd:"python3 -m pytest tests/test_pipeline_flow.py"}))'), 1_700_000_000),
            (_codex_exec("text(await tools.apply_patch(`*** Begin Patch\n*** Update File: src/gate/rules.py\n@@\n"
                         "-    return 3\n+    return 5\n*** End Patch`))"), 1_700_000_090),
        ])
        decision = stop_hook({"cwd": str(self.root), "transcript_path": rollout}, _hook_store)
        self.assertEqual(decision["decision"], "block")
        self.assertIn("after your last test run", decision["reason"])

    def test_codex_exec_command_function_call_counts(self):
        # Codex outside code mode calls exec_command directly, with JSON arguments.
        self._edited_at(1_700_000_000)
        rollout = _codex_rollout(self.root, [({
            "type": "function_call", "name": "exec_command",
            "arguments": json.dumps({"cmd": "python3 -m pytest tests/test_pipeline_flow.py", "yield_time_ms": 10000}),
        }, 1_700_000_060)])
        self.assertIsNone(stop_hook({"cwd": str(self.root), "transcript_path": rollout}, _hook_store))

    def test_codex_commands_are_unescaped_and_patches_are_edits(self):
        from skyhook.impact import _runs_test, _test_runs

        rollout = _codex_rollout(self.root, [
            (_codex_exec('const r = await tools.exec_command({cmd:"set -eu\\npython3 -m pytest tests/test_pipeline_flow.py"});\ntext(r)'),
             1_700_000_000),
            (_codex_exec("text(await tools.exec_command({workdir: \"/repo\", cmd:`cd ${dir}\nmix test test/gate_test.exs`}))"),
             1_700_000_010),
            ({"type": "custom_tool_call", "name": "apply_patch", "input": "*** Begin Patch\n*** End Patch"}, 1_700_000_020),
        ])
        runs, last_edit = _test_runs(rollout)
        commands = [command for _when, command, _order in sorted(runs, key=lambda run: run[2])]
        self.assertEqual(commands, ["set -eu\npython3 -m pytest tests/test_pipeline_flow.py",
                                    "cd ${dir}\nmix test test/gate_test.exs"])
        self.assertEqual([when for when, _command, _order in sorted(runs, key=lambda run: run[2])],
                         [1_700_000_000, 1_700_000_010])
        self.assertTrue(_runs_test(commands[0], "tests/test_pipeline_flow.py", self.root))
        self.assertEqual(last_edit, 2)

    def test_codex_shell_run_through_a_helper_the_agent_wrote(self):
        # Code mode can wrap exec_command in its own helper, so the shell text is a
        # literal passed to it rather than a `cmd`.
        from skyhook.impact import _test_runs

        rollout = _codex_rollout(self.root, [
            (_codex_exec("// don't print the env\nawait eval(load('run'))(`cd \"$A\"; cat > tests/test_gate.py <<'PY'\n"
                         "def test_gate():\n    assert True\nPY`)"), 1_700_000_000),
            (_codex_exec("await eval(load('run'))(`cd \"$A\"; \"$py\" -W error -m pytest tests/test_gate.py`)"),
             1_700_000_010),
        ])
        runs, last_edit = _test_runs(rollout)
        self.assertEqual([command for _when, command, _order in runs], ['cd "$A"; "$py" -W error -m pytest tests/test_gate.py'])
        self.assertEqual(last_edit, 0)

    def test_codex_a_patch_that_mentions_a_runner_is_not_a_test_run(self):
        self._edited_at(1_700_000_000)
        rollout = _codex_rollout(self.root, [
            (_codex_exec("text(await tools.apply_patch(`*** Begin Patch\n*** Update File: README.md\n"
                         "+Run pytest before pushing.\n*** End Patch`))"), 1_700_000_000),
        ])
        decision = stop_hook({"cwd": str(self.root), "transcript_path": rollout}, _hook_store)
        self.assertEqual(decision["decision"], "block")

    def test_claude_results_answered_on_one_line_are_all_timed(self):
        from skyhook.impact import _test_runs

        path = self.root / "batched.jsonl"
        path.write_text("\n".join(json.dumps(line) for line in [
            {"type": "assistant", "timestamp": "2026-12-16T20:00:00Z", "message": {"content": [
                {"type": "tool_use", "id": "toolu_a", "name": "Bash", "input": {"command": "ls"}},
                {"type": "tool_use", "id": "toolu_b", "name": "Bash", "input": {"command": "python3 -m pytest tests"}}]}},
            {"type": "user", "timestamp": "2026-12-16T20:01:00Z", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "toolu_a", "content": "ok"},
                {"type": "tool_result", "tool_use_id": "toolu_b", "content": "ok"}]}},
        ]) + "\n", encoding="utf-8")
        runs, _last_edit = _test_runs(str(path))
        self.assertEqual([(when, command) for when, command, _order in runs],
                         [(datetime(2026, 12, 16, 20, 1, tzinfo=timezone.utc).timestamp(), "python3 -m pytest tests")])

    def test_python_named_by_a_variable_still_runs_tests(self):
        from skyhook.impact import _runs_test, _test_runs

        for command in ('"$py" -W error -m unittest -v tests.test_pipeline_flow',
                        '.venv/bin/python3.12 -m pytest tests/test_pipeline_flow.py'):
            runs, _last_edit = _test_runs(_transcript(self.root, commands=[command]))
            self.assertEqual([found for _when, found, _order in runs], [command])
            self.assertTrue(_runs_test(command, "tests/test_pipeline_flow.py", self.root), command)
        self.assertFalse(_runs_test('"$py" -m unittest -v tests.test_other', "tests/test_pipeline_flow.py", self.root))

    def test_hook_never_fails_the_session(self):
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("not json")), redirect_stdout(out):
            self.assertEqual(main(["hook", "stop"]), 0)
        self.assertEqual(out.getvalue(), "")


class CodexJavaScriptTests(unittest.TestCase):
    """The shell commands Skyhook reads out of a code-mode ``exec`` call."""

    def test_a_runner_named_in_a_patch_a_plan_or_a_message_is_not_a_command(self):
        from skyhook.impact import _js_commands

        for js in (
            "text(await tools.apply_patch(`*** Begin Patch\n*** Update File: README.md\n+Run pytest first.\n*** End Patch`))",
            'await tools.update_plan({plan: [{step: "Run pytest", status: "pending"}]})',
            'await tools.spawn_agent({message: "then run mix test"})',
        ):
            self.assertEqual(_js_commands(js), [], js)

    def test_a_command_held_in_a_variable_is_still_found(self):
        from skyhook.impact import _js_commands

        cases = {
            'const jobs = [["final-unit", "npm test"]];\n'
            'await Promise.all(jobs.map(([name, cmd]) => tools.exec_command({cmd: `${cmd} > ../../${name}.log 2>&1`})))':
                "npm test",
            'const c = "pytest -q"; await tools.exec_command({cmd: c}); await tools.exec_command({cmd: "git status"})':
                "pytest -q",
        }
        for js, command in cases.items():
            self.assertIn(command, _js_commands(js), js)

    def test_cmd_in_a_comment_or_a_string_is_not_a_command(self):
        from skyhook.impact import _js_commands

        self.assertEqual(_js_commands('// cmd: "pytest"\nawait tools.exec_command({cmd: "ls"})'), ["ls"])
        self.assertEqual(_js_commands('/* run it as\n{cmd: "pytest"} */ await tools.exec_command({cmd: "ls"})'), ["ls"])
        self.assertEqual(_js_commands(
            'await tools.apply_patch(`*** Begin Patch\n+run({cmd: "pytest"})\n*** End Patch`);\n'
            'await tools.exec_command({cmd: "ls"})'), ["ls"])

    def test_a_quote_in_a_regex_literal_does_not_end_the_scan(self):
        from skyhook.impact import _js_commands

        self.assertEqual(_js_commands('const s = x.replace(/\'/g, ""); await run("mix test")'), ["mix test"])
        self.assertEqual(_js_commands('const s = x.replace(/[/\']/g, ""); await run("mix test")'), ["mix test"])
        self.assertEqual(_js_commands('const half = total / 2; await run("mix test"); const third = total / 3'), ["mix test"])


@unittest.skipUnless(_has_python(), "python grammar not installed")
class ConstantImpactTests(unittest.TestCase):
    """A changed constant or module attribute reaches the code that reads it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        _repo(self.root)
        gate = self.root / "src" / "gate"
        (gate / "kinds.py").write_text(
            "# Kinds a timeout must never approve.\n"
            "BLOCKING = (\n"
            "    'build_ok',\n"
            "    'diff_substance',\n"
            ")\n"
            "\n"
            "\n"
            "def blocking(kind):\n"
            "    return kind in BLOCKING\n"
            "\n"
            "\n"
            "def label(kind):\n"
            "    return kind.upper()\n",
            encoding="utf-8",
        )
        (self.root / "src" / "flow" / "gate.py").write_text(
            "from src.gate.kinds import blocking\n\n\ndef evaluate(kind):\n    return 'hold' if blocking(kind) else 'pass'\n",
            encoding="utf-8",
        )
        (self.root / "tests" / "test_gate_preflight.py").write_text(
            "from src.flow.gate import evaluate\n\n\ndef test_commits_hold():\n    assert evaluate('commits') == 'hold'\n",
            encoding="utf-8",
        )
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-m", "kinds")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            assert main(["graph", "build", "--repo", str(self.root)]) == 0
        path = gate / "kinds.py"
        path.write_text(path.read_text(encoding="utf-8").replace("    'diff_substance',\n", "    'diff_substance',\n    'commits',\n"), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_changed_constant_reaches_the_tests_of_the_code_that_reads_it(self):
        store = _hook_store(self.root)
        try:
            impact = diff_impact(store, diff_hunks(self.root), self.root)
        finally:
            store.close()
        self.assertEqual([c["name"] for c in impact["changed"]], ["blocking"])
        self.assertEqual([(c["path"], c["name"]) for c in impact["callers"]], [("src/flow/gate.py", "evaluate")])
        self.assertIn("tests/test_gate_preflight.py", impact["tests"])

    def _busier_suites(self) -> None:
        """Five suites drive evaluate() harder; one pins the blocking list by name."""
        for n in range(5):
            (self.root / "tests" / f"test_flow_{n}.py").write_text(
                "from src.flow.gate import evaluate\n\n\ndef test_a():\n    assert evaluate('a')\n\n\n"
                "def test_b():\n    assert evaluate('b')\n",
                encoding="utf-8",
            )
        (self.root / "tests" / "test_gate_preflight.py").write_text(
            "from src.flow.gate import evaluate\n\n\n# The BLOCKING kinds hold the gate.\n"
            "def test_commits_hold():\n    assert evaluate('commits') == 'hold'\n",
            encoding="utf-8",
        )
        _git(self.root, "add", "tests")
        _git(self.root, "commit", "-m", "more tests")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            assert main(["graph", "build", "--repo", str(self.root)]) == 0

    def test_a_test_that_names_what_changed_is_listed_ahead_of_busier_ones(self):
        self._busier_suites()
        store = _hook_store(self.root)
        try:
            impact = diff_impact(store, diff_hunks(self.root), self.root)
        finally:
            store.close()
        self.assertEqual(impact["tests"][0], "tests/test_gate_preflight.py")
        self.assertEqual(impact["naming"], ["tests/test_gate_preflight.py"])

    def _stop_after(self, command: str) -> object:
        """The Stop decision when ``command`` came back a minute after the last edit."""
        os.utime(self.root / "src" / "gate" / "kinds.py", (1_700_000_000, 1_700_000_000))
        transcript = _timed_transcript(self.root, command, 1_700_000_060)
        return stop_hook({"cwd": str(self.root), "transcript_path": transcript}, _hook_store)

    def test_stop_blocks_once_when_the_test_that_names_the_change_did_not_run(self):
        # sc-blocking: the agent added a kind to the blocking list, ran the
        # suites it judged relevant, and never ran the one that pins the list.
        self._busier_suites()
        decision = self._stop_after("python3 -m pytest tests/test_flow_0.py tests/test_flow_1.py")
        self.assertEqual(decision["decision"], "block")
        self.assertIn("tests/test_gate_preflight.py", decision["reason"])
        self.assertIn("names what you changed", decision["reason"])
        payload = {"cwd": str(self.root), "transcript_path": str(self.root / "timed.jsonl"), "stop_hook_active": True}
        self.assertIsNone(stop_hook(payload, _hook_store))

    def test_a_folder_or_module_by_a_similar_name_is_not_the_test(self):
        self._busier_suites()
        (self.root / "tests" / "test_gate").mkdir()
        for command in (
            f"cd {self.root} && python3 -m pytest tests/test_gate 2>&1 | tail -5",
            "python3 -m unittest tests.test_flow_0",
        ):
            with self.subTest(command=command):
                self.assertEqual(self._stop_after(command)["decision"], "block")

    def test_running_the_test_that_names_the_change_is_enough(self):
        self._busier_suites()
        for command in (
            "python3 -m pytest tests/test_gate_preflight.py::test_commits_hold -q",
            f"cd {self.root} && python3 -m pytest {self.root}/tests/test_gate_preflight.py 2>&1 | tail -5",
            "cd tests && python3 -m pytest test_gate_preflight.py",
            "python3 -m pytest tests",
            "python3 -m pytest -q",
            "npx vitest run gate_preflight",
            "python3 -m pytest -k commits",
            "python3 -m unittest tests.test_gate_preflight",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self._stop_after(command))

    def test_a_stash_round_trip_after_the_named_test_is_not_an_edit(self):
        # sc-blocking-p5-3: edit, run the named test, then `git stash; mix test
        # ...; git stash pop` to compare with the old code. The pop rewrites the
        # file, so by modification time the named run looks older than the edit.
        self._busier_suites()
        kinds = self.root / "src" / "gate" / "kinds.py"
        calls = [
            ("Edit", {"file_path": str(kinds), "old_string": "a", "new_string": "b"}, 1_700_000_000),
            ("Bash", {"command": "python3 -m pytest tests/test_gate_preflight.py tests/test_flow_0.py"}, 1_700_000_060),
            ("Bash", {"command": "git stash -q && python3 -m pytest tests/test_flow_1.py; git stash pop -q"}, 1_700_000_120),
        ]
        os.utime(kinds, (1_700_000_119, 1_700_000_119))
        transcript = _timed_calls(self.root, calls)
        self.assertIsNone(stop_hook({"cwd": str(self.root), "transcript_path": transcript}, _hook_store))

    def test_an_untimed_copy_of_a_test_result_does_not_erase_when_it_came_back(self):
        # sc-blocking-p6-0: the transcript repeats the last turn as an
        # `api-request-blob` with no timestamp. Read as the result, it made the
        # test run after the edit look untimed, so the hook said no test ran since.
        self._busier_suites()
        kinds = self.root / "src" / "gate" / "kinds.py"
        calls = [
            ("Bash", {"command": "python3 -m pytest tests/test_flow_0.py"}, 1_700_000_000),
            ("Edit", {"file_path": str(kinds), "old_string": "a", "new_string": "b"}, 1_700_000_060),
            ("Bash", {"command": "python3 -m pytest tests/test_gate_preflight.py"}, 1_700_000_120),
        ]
        os.utime(kinds, (1_700_000_060, 1_700_000_060))
        transcript = Path(_timed_calls(self.root, calls))
        echo = [
            {"type": "api-request-blob", "hash": "h1", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_2", "name": "Edit", "input": calls[1][1]},
                {"type": "tool_use", "id": "toolu_3", "name": "Bash", "input": calls[2][1]}]}},
            {"type": "api-request-blob", "hash": "h2", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_2", "content": "ok"},
                {"type": "tool_result", "tool_use_id": "toolu_3", "content": "ok"}]}},
        ]
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write("".join(json.dumps(line) + "\n" for line in echo))
        self.assertIsNone(stop_hook({"cwd": str(self.root), "transcript_path": str(transcript)}, _hook_store))

    def test_an_edit_after_the_named_test_still_needs_it_again(self):
        self._busier_suites()
        kinds = self.root / "src" / "gate" / "kinds.py"
        calls = [
            ("Bash", {"command": "python3 -m pytest tests/test_gate_preflight.py"}, 1_700_000_000),
            ("Bash", {"command": "sed -i '' s/build_ok/build_passed/ src/gate/kinds.py"}, 1_700_000_060),
            ("Bash", {"command": "python3 -m pytest tests/test_flow_1.py"}, 1_700_000_120),
        ]
        os.utime(kinds, (1_700_000_060, 1_700_000_060))
        transcript = _timed_calls(self.root, calls)
        decision = stop_hook({"cwd": str(self.root), "transcript_path": transcript}, _hook_store)
        self.assertEqual(decision["decision"], "block")

    def test_an_edit_and_a_test_in_one_command_is_an_edit_before_that_test(self):
        # sc-blocking-p5-2: the edit is a Python heredoc followed by mix test in
        # the same shell command.
        self._busier_suites()
        kinds = self.root / "src" / "gate" / "kinds.py"
        edit_then_test = (
            "python3 - <<'E'\np='src/gate/kinds.py'\ns=open(p).read()\nopen(p,'w').write(s)\nE\n"
            "python3 -m pytest tests/test_flow_0.py 2>&1 | tail -30"
        )
        calls = [
            ("Bash", {"command": "python3 -m pytest tests/test_gate_preflight.py"}, 1_700_000_000),
            ("Bash", {"command": edit_then_test}, 1_700_000_060),
        ]
        os.utime(kinds, (1_700_000_050, 1_700_000_050))
        decision = stop_hook({"cwd": str(self.root), "transcript_path": _timed_calls(self.root, calls)}, _hook_store)
        self.assertEqual(decision["decision"], "block")
        calls.append(("Bash", {"command": "python3 -m pytest tests/test_gate_preflight.py"}, 1_700_000_120))
        self.assertIsNone(stop_hook({"cwd": str(self.root), "transcript_path": _timed_calls(self.root, calls)}, _hook_store))

    def test_a_test_helper_that_names_the_change_is_not_a_test_to_run(self):
        # tw-logkeys: the file that names the changed list is a helper module in
        # __tests__, run only through the suites that import it.
        (self.root / "tests" / "gate_cases.py").write_text(
            "from src.flow.gate import evaluate\n\n\n# Every BLOCKING kind holds.\n"
            "def held(kind):\n    return evaluate(kind) == 'hold'\n",
            encoding="utf-8",
        )
        _git(self.root, "add", "tests")
        _git(self.root, "commit", "-m", "helper")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            assert main(["graph", "build", "--repo", str(self.root)]) == 0
        self.assertIsNone(self._stop_after("python3 -m pytest tests/test_gate_preflight.py"))

    def test_any_test_run_is_enough_when_no_listed_test_names_the_change(self):
        decision = self._stop_after("python3 -m pytest tests/test_pipeline_flow.py")
        self.assertIsNone(decision)


if __name__ == "__main__":
    unittest.main()
