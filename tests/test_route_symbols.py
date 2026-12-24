"""Route answers "where in the code", not just "which file"."""
import io
import json
import subprocess
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from skyhook import grammars, terms
from skyhook.cli import main


def _has_python():
    return grammars.get_language("Python", "") is not None


def _repo(root: Path) -> None:
    """A gate whose bug report words live in its strings and comments, not its names."""
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    gate = root / "src" / "gate"
    gate.mkdir(parents=True)
    (gate / "__init__.py").write_text("", encoding="utf-8")
    filler = "".join(f"def helper_{n}(value):\n    return value + {n}\n\n" for n in range(40))
    (gate / "rules.py").write_text(
        filler
        + "def decide(item):\n"
        "    # A duration timeout force-approves the node, unless the evidence blocks it.\n"
        "    if item.timed_out and not item.blocking:\n"
        "        return 'force_approve'\n"
        "    # zero commits from this cycle must hold the gate\n"
        "    return 'hold'\n\n"
        + filler.replace("helper_", "other_"),
        encoding="utf-8",
    )
    flow = root / "src" / "flow"
    flow.mkdir(parents=True)
    (flow / "__init__.py").write_text("", encoding="utf-8")
    (flow / "runner.py").write_text(
        "from src.gate.rules import decide\n\n\ndef advance(item):\n    return decide(item)\n", encoding="utf-8"
    )
    misc = root / "src" / "misc"
    misc.mkdir(parents=True)
    (misc / "timeouts.py").write_text("def timeout_seconds():\n    return 30\n", encoding="utf-8")
    tests = root / "tests"
    tests.mkdir()
    (tests / "test_pipeline_flow.py").write_text(
        "from src.flow.runner import advance\n\n\ndef test_advance_holds():\n    assert advance(None)\n", encoding="utf-8"
    )


def _route(root: Path, task: str) -> dict:
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        rc = main(["route", "--repo", str(root), "--profile", "bug_hunt", "--task", task, "--format", "json"])
    assert rc == 0, rc
    return json.loads(out.getvalue())


TASK = (
    "Bug report: a work item was force-approved on a duration timeout while it had zero commits "
    "from that cycle. Commit checks must hold the gate."
)


class NormalizeTests(unittest.TestCase):
    def test_normalize_keeps_each_letter_and_digit_lowercased(self):
        from skyhook.route import _normalize

        cases = {
            "Fix the InvoiceService_total (v2)!": "fixtheinvoiceservicetotalv2",
            "src/features/billing/ui/SubscribeView.tsx": "srcfeaturesbillinguisubscribeviewtsx",
            "snake_case__name-9": "snakecasename9",
            "": "",
            "___": "",
            "ÄÖÜ façade naïve": "äöüfaçadenaïve",
            "ΣΑΣ": "σασ",  # each letter lowercased on its own: no final-sigma form
            "数据 Ⅻ ²": "数据ⅻ²",
        }
        self.assertEqual({text: _normalize(text) for text in cases}, cases)


@unittest.skipUnless(_has_python(), "python grammar not installed")
class SymbolRouteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _repo(self.root)
        self.route = _route(self.root, TASK)

    def tearDown(self):
        self._tmp.cleanup()

    def test_start_is_the_function_whose_code_holds_the_reports_words(self):
        first = self.route["startHere"][0]
        self.assertEqual(first["path"], "src/gate/rules.py")
        self.assertIn("decide", first["symbols"])
        start, end = first["lines"]
        # decide sits after 40 two-line helpers: lines 121-126.
        self.assertLessEqual(start, 121)
        self.assertGreaterEqual(end, 126)
        self.assertLess(end - start, 40)

    def test_tests_that_reach_the_start_through_a_caller_come_first(self):
        # test_pipeline_flow.py shares no name with rules.py; it calls advance(), which calls decide().
        self.assertEqual(self.route["relevantTests"][0], "tests/test_pipeline_flow.py")

    def test_files_past_the_starts_carry_their_best_lines(self):
        # A fourth file is still where the fix may be: name the lines to open.
        gates = [f"src/gate/{name}.py" for name in ("hold", "escalate", "park", "block", "stall")]
        for path in gates:
            (self.root / path).write_text(
                "".join(f"def pad_{n}():\n    return {n}\n\n\n" for n in range(12))
                + "def check(item):\n    # zero commits from the cycle must hold the gate on a duration timeout\n    return item\n",
                encoding="utf-8",
            )
        route = _route(self.root, TASK)
        shown = {entry["path"] for entry in route["startHere"]}
        also = route.get("alsoLikelyAt") or {}
        self.assertTrue(set(also) & set(gates), (route.get("likelyEditTargets"), also))
        for path, (first, last) in also.items():
            self.assertNotIn(path, shown)
            if path in gates:
                source = (self.root / path).read_text(encoding="utf-8").splitlines()
                self.assertTrue(any("cycle must hold the gate" in line for line in source[first - 1:last]), (path, first, last))
        from skyhook.render import render_route_brief

        path, (first, last) = next(iter(also.items()))
        self.assertIn(f"{path}:{first}-{last}", render_route_brief(route))

    def test_callers_in_other_files_are_named(self):
        callers = next(iter(self.route["callers"].values()))
        self.assertTrue(any(c.startswith("src/flow/runner.py:") and c.endswith("advance") for c in callers), callers)


@unittest.skipUnless(_has_python(), "python grammar not installed")
class PromptHookTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        _repo(self.root)
        _route(self.root, "warm the graph")

    def tearDown(self):
        self._tmp.cleanup()

    def _hook(self, prompt: str) -> str:
        from unittest.mock import patch

        out = io.StringIO()
        payload = json.dumps({"cwd": str(self.root), "prompt": prompt, "hook_event_name": "UserPromptSubmit"})
        with patch("sys.stdin", io.StringIO(payload)), redirect_stdout(out):
            self.assertEqual(main(["hook", "prompt"]), 0)
        return out.getvalue()

    def test_a_coding_request_gets_the_route_as_context(self):
        decision = json.loads(self._hook(TASK))
        context = decision["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(decision["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("1. src/gate/rules.py:", context)
        self.assertIn("tests/test_pipeline_flow.py", context)
        self.assertLess(len(context), 1200)

    def test_codex_payload_gets_output_codex_accepts(self):
        # Codex sends these fields to a UserPromptSubmit hook and rejects output
        # with keys outside its schema (additionalProperties: false).
        from unittest.mock import patch

        payload = {"cwd": str(self.root), "prompt": TASK, "hook_event_name": "UserPromptSubmit",
                   "model": "gpt-5.5-codex", "permission_mode": "default", "session_id": "019b-session",
                   "transcript_path": None, "turn_id": "019b-turn"}
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out):
            self.assertEqual(main(["hook", "prompt"]), 0)
        decision = json.loads(out.getvalue())
        self.assertLessEqual(set(decision), {"continue", "decision", "hookSpecificOutput", "reason", "stopReason",
                                             "suppressOutput", "systemMessage"})
        self.assertLessEqual(set(decision["hookSpecificOutput"]), {"hookEventName", "additionalContext"})
        self.assertIn("1. src/gate/rules.py:", decision["hookSpecificOutput"]["additionalContext"])

    def test_a_follow_up_or_a_command_gets_nothing(self):
        self.assertEqual(self._hook("yes, go ahead"), "")
        self.assertEqual(self._hook("/review " + TASK), "")

    def test_a_request_with_no_match_in_the_code_gets_nothing(self):
        self.assertEqual(self._hook("Please write a haiku about autumn leaves falling gently over quiet mountain lakes"), "")


TWO_PART = (
    "Bug report: two problems. (1) A work item was force-approved on a duration timeout while it had "
    "zero commits from that cycle; commit checks must hold the gate. (2) The ledger rounding drops "
    "the last cent of every refund: refund cents must survive the ledger rounding."
)


@unittest.skipUnless(_has_python(), "python grammar not installed")
class MultiPartRouteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _repo(self.root)
        ledger = self.root / "src" / "ledger"
        ledger.mkdir(parents=True)
        (ledger / "__init__.py").write_text("", encoding="utf-8")
        (ledger / "rounding.py").write_text(
            "def round_refund(cents):\n    # ledger rounding for a refund, in cents\n    return cents // 100 * 100\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_numbered_parts_split_without_the_preamble(self):
        from skyhook.route import task_parts

        parts = task_parts(TWO_PART)
        self.assertEqual(len(parts), 2)
        self.assertTrue(parts[0].startswith("A work item was force-approved"), parts[0])
        self.assertNotIn("ledger", parts[0])
        self.assertIn("ledger rounding", parts[1])
        self.assertNotIn("force-approved", parts[1])
        self.assertEqual(task_parts(TASK), [])
        self.assertEqual(task_parts("Only one (1) thing to say here."), [])

    def test_each_part_gets_its_own_start(self):
        start = _route(self.root, TWO_PART)["startHere"]
        by_part = {}
        for entry in start:
            by_part.setdefault(entry.get("part"), []).append(entry["path"])
        self.assertEqual(by_part[1][0], "src/gate/rules.py")
        self.assertEqual(by_part[2][0], "src/ledger/rounding.py")


def _commit_all(root: Path) -> None:
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init"]):
        subprocess.run(["git", *args], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@unittest.skipUnless(_has_python(), "python grammar not installed")
class QuotedTextTests(unittest.TestCase):
    """Text a request quotes is found where it is written, parsed language or not."""

    TASK = (
        "Bug report: files ending in `.test.mjs` are not recognised as test files and the gate fails with "
        "`{:no_test_files, [...]}`. Make every place that decides whether a changed file is a test file "
        "recognise them."
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        _repo(self.root)
        (self.root / "src" / "gate" / "names.py").write_text(
            "import re\n\nTEST_FILE = re.compile(r'\\.test\\.(ts|js)$')\nFAILURE = ':no_test_files'\n", encoding="utf-8"
        )
        hooks = self.root / "scripts"
        hooks.mkdir()
        (hooks / "pre-exit.sh").write_text("#!/bin/sh\ngit diff --name-only | grep -E '\\\\.test\\\\.(ts|js)$'\n", encoding="utf-8")
        (self.root / "tests" / "test_names.py").write_text("NAMES = ['a.test.ts']\n", encoding="utf-8")
        (self.root / "docs.md").write_text("Test files end in .test.ts\n", encoding="utf-8")
        _commit_all(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_quoted_text_is_found_in_code_and_in_files_skyhook_does_not_parse(self):
        quoted = {q["text"]: q["at"] for q in _route(self.root, self.TASK).get("quoted", [])}
        self.assertEqual(quoted.get(".test."), ["scripts/pre-exit.sh:2", "src/gate/names.py:3"])
        self.assertEqual(quoted.get(":no_test_files"), ["src/gate/names.py:4"])

    def test_quoted_text_found_everywhere_is_left_out(self):
        for n in range(12):
            (self.root / "src" / "misc" / f"m{n}.py").write_text("x = config.get('a')\n", encoding="utf-8")
        _commit_all(self.root)
        route = _route(self.root, "Bug report: `config.get` returns the wrong default for missing keys in the gate rules.")
        self.assertNotIn("config.get", [q["text"] for q in route.get("quoted", [])])

    def test_the_brief_lists_where_quoted_text_appears(self):
        from skyhook.render import render_route_brief

        brief = render_route_brief(_route(self.root, self.TASK))
        self.assertIn("scripts/pre-exit.sh:2", brief)


@unittest.skipUnless(_has_python(), "python grammar not installed")
class CommentedCodeRouteTests(unittest.TestCase):
    """Where a function's purpose is written in the comment above it."""

    TASK = (
        "Bug report: a dependency that resolved to a merged pull request is reported as open. "
        "A merged dependency must count as satisfied, exactly like a closed issue."
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        _repo(self.root)
        filler = "".join(f"def step_{n}(value):\n    return value + {n}\n\n\n" for n in range(20))
        notes = "".join(f"# Note {n}: the scheduler wakes every minute and logs its queue.\n" for n in range(60))
        (self.root / "src" / "gate" / "deps.py").write_text(
            notes
            + "\n\n"
            + "def resolve(ref):\n"
            "    # look the dependency up, an issue or a pull request\n"
            "    return ref\n\n\n"
            + filler
            + "# A merged pull request satisfies a dependency exactly like a closed issue;\n"
            "# only a dependency that is still open is reported.\n"
            "def open_dependencies(deps):\n"
            "    return [d for d in deps if d.state != 'CLOSED']\n",
            encoding="utf-8",
        )
        _commit_all(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_start_is_the_function_its_comment_describes(self):
        first = _route(self.root, self.TASK)["startHere"][0]
        self.assertEqual(first["path"], "src/gate/deps.py")
        self.assertIn("open_dependencies", first.get("symbols", []))
        source = (self.root / "src" / "gate" / "deps.py").read_text(encoding="utf-8").splitlines()
        comment = next(i for i, line in enumerate(source, start=1) if line.startswith("# A merged pull request"))
        self.assertEqual(first["lines"][0], comment)


class CompactRouteTests(unittest.TestCase):
    def test_the_mcp_route_names_lines_for_files_past_the_starts(self):
        from skyhook.mcp_server import compact_edit_route

        pack = {
            "task": "t",
            "startHere": [{"path": "a.py", "lines": [1, 9]}],
            "likelyEditTargets": ["a.py", "b.py", "c.py"],
            "alsoLikelyAt": {"b.py": [40, 52]},
        }
        self.assertEqual(compact_edit_route(pack)["alsoLikely"], ["b.py:40-52", "c.py"])


class TermTests(unittest.TestCase):
    def test_identifiers_split_and_stem_like_prose(self):
        # A report's prose and the code's identifiers land on the same terms.
        query = terms.query_terms("force-approved commits")
        self.assertEqual(len(query), 3)
        self.assertTrue(set(query) <= set(terms.tokens("force_approve(:no_commits)")), query)
        self.assertEqual(terms.query_terms("ghost recoveries"), [terms.stem("ghost"), terms.stem("recovery")])
        self.assertTrue({terms.stem("ghost"), terms.stem("recovery")} <= set(terms.tokens("countGhostRecovery")))

    def test_short_plurals_meet_their_singular(self):
        self.assertEqual(terms.stem("maps"), terms.stem("map"))
        self.assertEqual(terms.stem("bugs"), terms.stem("bug"))
        self.assertEqual(terms.stem("status"), "status")
        self.assertEqual(terms.stem("class"), "class")

    def test_task_boilerplate_is_not_a_query_term(self):
        q = terms.query_terms("Find the cause and fix it in this repository. Keep the change minimal.")
        self.assertEqual(q, [])

    def test_a_nested_def_owns_its_lines(self):
        source = "class A:\n    note = 'outer words'\n    def m(self):\n        return 'inner words'\n"
        defs = [SimpleNamespace(start_line=1, end_line=4), SimpleNamespace(start_line=3, end_line=4)]
        units = {index: counts for index, counts, _length, _first, _last in terms.unit_terms(source, defs)}
        self.assertIn("outer", units[0])
        self.assertNotIn("inner", units[0])
        self.assertEqual(units[1], Counter({"inner": 1, "word": 1}))

    def test_the_comment_above_a_def_is_part_of_it(self):
        # A function's own comment says what it is for; on the module's lines it
        # would be one paragraph among hundreds.
        source = (
            "LIMIT = 3\n"
            "\n"
            "# A merged pull request satisfies a dependency,\n"
            "# exactly like a closed issue.\n"
            "def open_dependencies(deps):\n"
            "    return [d for d in deps if d.state != 'CLOSED']\n"
        )
        defs = [SimpleNamespace(start_line=5, end_line=6, structural_kind="function")]
        units = {index: (counts, first, last) for index, counts, _length, first, last in terms.unit_terms(source, defs)}
        counts, first, last = units[0]
        self.assertIn(terms.stem("satisfies"), counts)
        self.assertEqual((first, last), (3, 6))
        self.assertNotIn(terms.stem("satisfies"), units[None][0])

    def test_a_containers_own_lines_split_where_its_defs_sit(self):
        # Module attributes between functions are separate facts: the blocking
        # list and its comment rank on their own, with their own lines.
        source = (
            "class Gate:\n"
            "    # Time pressure must escalate these, never convert them into success.\n"
            "    BLOCKING = ('build_ok', 'diff_substance')\n"
            "\n"
            "    def evaluate(self):\n"
            "        return 1\n"
            "\n"
            "    ROUTED = ('verdict',)\n"
        )
        defs = [
            SimpleNamespace(start_line=1, end_line=8, structural_kind="class"),
            SimpleNamespace(start_line=5, end_line=6, structural_kind="function"),
        ]
        runs = sorted((first, last, counts) for index, counts, _length, first, last in terms.unit_terms(source, defs) if index == 0)
        self.assertEqual([(first, last) for first, last, _counts in runs], [(1, 4), (7, 8)])
        self.assertIn(terms.stem("success"), runs[0][2])
        self.assertNotIn(terms.stem("success"), runs[1][2])


INCIDENT_FIRST = (
    "Bug report: work item alpha-7 sat at captain_required for 2h12m behind #42, which had already landed. "
    "The dependency check listed #42 as an open dependency with state MERGED. "
    "#42 turned out to be a pull request. "
    "A manual advance let the next version park again within minutes, behind the same landed change; "
    "it sat at captain_required again. "
    "A dependency that resolved to a merged pull request must count as satisfied, exactly like a closed issue."
)


def _incident_repo(root: Path) -> None:
    """The incident's words (parked, captain_required, sat behind) are rare and fill four
    small files; the cause's words (dependency, open, state, check) are common, and the
    function they meet in sits in a longer file."""
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    shift = root / "src" / "shift"
    shift.mkdir(parents=True)
    (root / "src" / "__init__.py").write_text("", encoding="utf-8")
    (shift / "__init__.py").write_text("", encoding="utf-8")
    (shift / "parking.py").write_text(
        "def park_at_captain_required(item):\n"
        "    # A work item parks at captain_required and sits behind the captain until\n"
        "    # a manual advance. Items that sat for hours behind a landed change park again.\n"
        "    item.state = 'captain_required'\n    return item\n\n\n"
        + "".join(f"def slot_{n}(row):\n    return row[{n}]\n\n\n" for n in range(10))
        + "def count_captain_parks(items):\n"
        "    # How many work items sat parked at captain_required, and for how many minutes.\n"
        "    return sum(1 for item in items if item.state == 'captain_required')\n",
        encoding="utf-8",
    )
    (shift / "station.py").write_text(
        "def advance_parked(item):\n"
        "    # A manual advance moves a parked work item past captain_required; the next\n"
        "    # version can park again within minutes.\n"
        "    item.version += 1\n    return item\n",
        encoding="utf-8",
    )
    (shift / "captain.py").write_text(
        "def captain_queue(items):\n"
        "    # The captain sees every work item parked at captain_required, oldest first,\n"
        "    # with how long each sat behind its blocker before a manual advance.\n"
        "    return sorted(items, key=lambda item: item.parked_at)\n",
        encoding="utf-8",
    )
    (shift / "requeue.py").write_text(
        "def requeue_after_advance(item):\n"
        "    # After a manual advance the next version of a work item is queued; if it\n"
        "    # parks again within minutes, it goes back to captain_required.\n"
        "    return item\n",
        encoding="utf-8",
    )
    (root / "src" / "watch.py").write_text(
        "def stalled_items(items):\n"
        "    # Work items that sat behind a change that already landed, for hours.\n"
        "    return [item for item in items if item.stalled]\n",
        encoding="utf-8",
    )
    lib = root / "src" / "lib"
    lib.mkdir()
    (lib / "__init__.py").write_text("", encoding="utf-8")
    common = ["dependency", "open", "state", "check", "closed", "issue", "listed"]
    for n in range(28):
        (lib / f"mod_{n}.py").write_text(
            f"def step_{n}(ctx):\n    # the {common[n % 7]} of this step, and its payload\n    return ctx\n", encoding="utf-8"
        )
    filler = "".join(f"def rule_{n}(ctx):\n    return ctx.get('value_{n}') is not None\n\n\n" for n in range(10))
    (root / "src" / "evidence.py").write_text(
        filler
        + "def issue_deps_closed(states):\n"
        "    # The dependency check: a dependency counts as satisfied once its issue is\n"
        "    # closed; one whose state is not CLOSED is listed as an open dependency.\n"
        "    return [dep for dep in states if dep.state != 'CLOSED']\n\n\n"
        + filler.replace("rule_", "probe_"),
        encoding="utf-8",
    )


@unittest.skipUnless(_has_python(), "python grammar not installed")
class SentenceRouteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _incident_repo(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_cause_gets_a_start_when_the_incident_has_the_rarer_words(self):
        start = _route(self.root, INCIDENT_FIRST)["startHere"]
        symbols = [name for entry in start for name in entry.get("symbols", [])]
        self.assertIn("issue_deps_closed", symbols, start)
        self.assertEqual(start[0]["path"], "src/shift/parking.py")

    def test_a_report_splits_into_sentences_that_carry_words(self):
        from skyhook.route import task_sentences

        self.assertEqual(
            task_sentences(INCIDENT_FIRST + "\n\nFind the cause and fix it. Keep the change minimal."),
            [
                "Bug report: work item alpha-7 sat at captain_required for 2h12m behind #42, which had already landed.",
                "The dependency check listed #42 as an open dependency with state MERGED.",
                "#42 turned out to be a pull request.",
                "A manual advance let the next version park again within minutes, behind the same landed change; "
                "it sat at captain_required again.",
                "A dependency that resolved to a merged pull request must count as satisfied, exactly like a closed issue.",
            ],
        )

    def test_two_sentences_that_agree_displace_the_last_start_no_sentence_holds(self):
        from skyhook.route import _fuse_sentences

        def ranked(*names):
            return {
                "files": [f"src/{name}.py" for name in names],
                "startHere": [{"path": f"src/{name}.py", "lines": [1, 5]} for name in names],
                "startIds": [[index] for index, _name in enumerate(names)],
            }

        whole = ranked("a", "b", "c", "d")
        fused = _fuse_sentences(whole, [ranked("x", "a"), ranked("x", "b")])
        self.assertEqual([entry["path"] for entry in fused["startHere"]], ["src/a.py", "src/b.py", "src/c.py", "src/x.py"])
        self.assertEqual(fused["files"][:4], ["src/a.py", "src/b.py", "src/c.py", "src/x.py"])

        lone = _fuse_sentences(whole, [ranked("x", "a"), None])
        self.assertEqual([entry["path"] for entry in lone["startHere"]], ["src/a.py", "src/b.py", "src/c.py", "src/d.py"])


if __name__ == "__main__":
    unittest.main()
