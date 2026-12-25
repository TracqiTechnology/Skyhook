"""A search of the code for a name comes back with what the map knows of it."""
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from skyhook import grammars
from skyhook.cli import main
from skyhook.searches import names_in, repository_searches

ROOT = Path(tempfile.gettempdir()).resolve() / "checkout"


def _names(command, cwd=ROOT, root=ROOT):
    found = repository_searches({"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}, root)
    return [name for search in found for name in search.names]


class SearchedNamesTests(unittest.TestCase):
    def test_a_name_is_read_out_of_its_pattern(self):
        for pattern, names in {
            "AppBranding": ["AppBranding"],
            r"\bAppBranding\b": ["AppBranding"],
            r"\<app_branding\>": ["app_branding"],
            "struct ProfileChip": ["ProfileChip"],
            r"^\s*private static func renderAll\(": ["renderAll"],
            r"\.renderAll(": ["renderAll"],
            "GetTrackingList {": ["GetTrackingList"],
            r"isEnabled *=": ["isEnabled"],
            "Crew.Workflows.Store": ["Crew.Workflows.Store"],
            "Foo::bar": ["Foo::bar"],
            r"fun OrderRow\|class InvoiceRow": ["OrderRow", "InvoiceRow"],
            "find_symbol|callers_of": ["find_symbol", "callers_of"],
        }.items():
            with self.subTest(pattern):
                self.assertEqual(names_in(pattern), names)

    def test_a_plain_word_counts_only_as_a_whole_declaration(self):
        self.assertEqual(names_in("func report("), ["report"])
        self.assertEqual(names_in(r"class Order\b"), ["Order"])
        for pattern in ("report", "Report", "test(", ".light", "func test", "One tracked bill moved"):
            with self.subTest(pattern):
                self.assertEqual(names_in(pattern), [])

    def test_a_pattern_that_is_no_name_is_left_out(self):
        for pattern in ("foo.*Bar", "0xFF3F6A00", r"class \(Order\|Invoice\)Test", "(getTotal|setTotal|addTotal)s", "aB", "", "|"):
            with self.subTest(pattern):
                self.assertEqual(names_in(pattern), [])

    def test_the_searches_of_a_shell_command(self):
        for command in (
            "grep -rn 'fooBar' src 2>/dev/null | head",
            "grep -rnE -A3 --include='*.kt' fooBar .",
            "grep -rn -e fooBar .",
            "grep -rn -A 3 fooBar .",
            "grep -rn --include '*.kt' fooBar .",
            "sed -n 1p a#b; grep -rn fooBar .",
            "grep -rn --regexp=fooBar .",
            "grep -n fooBar a.py b.py",
            "grep -n fooBar src/*.py",
            "rg -t py -g '*.x' fooBar",
            "rg fooBar",
            "git grep -n fooBar -- src",
            "find . -name '*.kt' | xargs grep -l fooBar",
            "echo $(grep -rl fooBar .)",
            "if grep -rq fooBar src; then echo yes; fi",
            "cd src && LC_ALL=C grep -rn fooBar .",
            "D=src; cd $D; grep -rn fooBar \"${D}\"",
            "ls\ngrep -rn fooBar .",
            "sed -n 1,20p a.py; grep -rn fooBar . | grep -v test",
        ):
            with self.subTest(command):
                self.assertEqual(_names(command), ["fooBar"])

    def test_what_is_no_search_of_the_repository_is_left_out(self):
        for command in (
            "cat a.py | grep fooBar",
            "cat a.py | grep fooBar 2>/dev/null",
            "echo " + "x" * 20_000 + "; grep -rn fooBar .",
            "grep -n fooBar a.py",
            "rg fooBar a.py",
            "grep -rv fooBar .",
            "grep -rf fooBar .",
            "rg --files -g fooBar",
            "cd /elsewhere && grep -rn fooBar .",
            "git -C /elsewhere grep fooBar",
            "grep -rn fooBar /elsewhere/src",
            "grep -rn fooBar ../sibling",
            "cd $SOMEWHERE && grep -rn fooBar .",
            "cat > run.sh <<'EOF'\ngrep -rn fooBar .\nEOF\nls",
            "echo 'grep -rn fooBar .'",
            "grep -rn 'fooBar",
            "git log --grep fooBar",
            "",
        ):
            with self.subTest(command):
                self.assertEqual(_names(command), [])

    def test_a_search_tools_own_input(self):
        def names(**given):
            found = repository_searches({"tool_name": "Grep", "cwd": str(ROOT), "tool_input": given}, ROOT)
            return [name for search in found for name in search.names]

        self.assertEqual(names(pattern=r"fooBar\("), ["fooBar"])
        self.assertEqual(names(pattern="fooBar", path=str(ROOT / "src")), ["fooBar"])
        self.assertEqual(names(pattern="fooBar", path="src/a.py"), [])
        self.assertEqual(names(pattern="fooBar", path="/elsewhere"), [])


FILES = {
    "src/billing/ledger.py": "class LedgerRow:\n    pass\n\n\ndef round_refund(cents):\n    return cents // 100 * 100\n\n\n"
    "def halve(cents):\n    return round_refund(cents // 2)\n",
    "src/billing/refunds.py": "from src.billing.ledger import round_refund\n\n\ndef pay(cents):\n    return round_refund(cents)\n",
    "src/api/orders.py": "from src.billing.ledger import round_refund\n\n\ndef refund(order):\n    return round_refund(order)\n",
    "src/api/totals.py": "from src.billing.ledger import round_refund\n\n\ndef total(order):\n    return round_refund(order)\n",
    "src/web/cart.py": "from src.billing.ledger import round_refund\n\n\ndef cart(order):\n    return round_refund(order)\n",
    "src/api/loose.py": "def guess(anything):\n    return anything.round_refund(1)\n",
    "src/api/test_orders.py": "from src.billing.ledger import round_refund\n\n\ndef test_round():\n    assert round_refund(1) == 0\n",
    **{f"src/jobs/job_{n}.py": "def run_once():\n    return 1\n" for n in range(4)},
}


@unittest.skipUnless(grammars.get_language("Python", "") is not None, "python grammar not installed")
class SearchHookTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve() / "repo"
        for path, text in FILES.items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text, encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["graph", "build", "--repo", str(self.root)]), 0)

    def _hook(self, command, output="", *arguments, **payload):
        payload = {"hook_event_name": "PostToolUse", "session_id": "one", "cwd": str(self.root), "tool_name": "Bash",
                   "tool_input": {"command": command}, "tool_response": {"stdout": output, "stderr": ""}, **payload}
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out):
            self.assertEqual(main(["hook", "search", *arguments]), 0)
        if not out.getvalue():
            return ""
        answer = json.loads(out.getvalue())["hookSpecificOutput"]
        self.assertEqual(set(answer), {"hookEventName", "additionalContext"})
        self.assertEqual(answer["hookEventName"], payload["hook_event_name"])
        return answer["additionalContext"]

    def test_a_search_that_missed_a_name_is_told_where_it_is(self):
        text = self._hook("grep -rn 'def round_refund' src/api")
        self.assertIn("- round_refund: defined at src/billing/ledger.py:5-6; used in ", text)
        # The code that uses it before its tests, and a count for the rest: not a call
        # that only shares the name (loose.py), nor one where it is defined.
        self.assertIn("used in src/api/orders.py:5, src/api/totals.py:5, src/billing/refunds.py:5 and 2 more files "
                      "(`skyhook graph query callers round_refund`)", text)

    def test_it_leaves_out_the_files_the_search_showed(self):
        shown = "src/billing/ledger.py:5:def round_refund(cents):\nsrc/api/orders.py:5:    return round_refund(order)\n"
        text = self._hook("grep -rn round_refund . | head -2", shown)
        self.assertIn("- round_refund: also used in src/api/totals.py:5, src/billing/refunds.py:5, src/web/cart.py:5 "
                      "and 1 more file (", text)
        self.assertNotIn("ledger.py:5", text)

    def test_uses_left_out_because_the_search_showed_them_are_not_denied(self):
        shown = "src/api/orders.py:5:    return round_refund(order)\n"
        text = self._hook("grep -rn round_refund src/api | head -1", shown)
        self.assertIn("- round_refund: defined at src/billing/ledger.py:5-6; also used in src/api/totals.py:5, ", text)

    def test_a_file_shown_from_another_directory_is_shown(self):
        for command, cwd in (("grep -rn round_refund .", self.root / "src/billing"),
                             ("cd src/billing && grep -rn round_refund .", self.root)):
            with self.subTest(command):
                text = self._hook(command, "./ledger.py:5:def round_refund(cents):", cwd=str(cwd), session_id=command)
                self.assertNotIn("defined at", text)
                self.assertIn("also used in src/api/orders.py:5", text)

    def test_a_checkout_reached_through_a_link(self):
        link = self.root.parent / "link"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("no symbolic links here")
        text = self._hook("grep -rn round_refund .", "./ledger.py:5:def round_refund(cents):", cwd=str(link / "src/billing"))
        self.assertNotIn("defined at", text)
        self.assertIn("also used in src/api/orders.py:5", text)

    def test_a_definition_that_moved_to_another_file_is_not_placed_in_the_old_one(self):
        ledger = self.root / "src/billing/ledger.py"
        kept = ledger.read_text(encoding="utf-8").replace("def round_refund(cents):", "from .rounding import round_refund\ndef other(cents):")
        ledger.write_text(kept, encoding="utf-8")
        (self.root / "src/billing/rounding.py").write_text("def round_refund(cents):\n    return cents\n", encoding="utf-8")
        text = self._hook("grep -rn 'round_refund(' .", "./src/billing/rounding.py:1:def round_refund(cents):")
        self.assertNotIn("defined at", text)
        self.assertNotIn("ledger.py", text)
        self.assertIn("- round_refund: also used in src/api/orders.py:5, ", text)

    def test_a_name_only_a_test_defines_is_said_to_be_a_tests(self):
        test = self.root / "tests/test_refunds.py"
        test.parent.mkdir(exist_ok=True)
        test.write_text("def paid_order():\n    return 3\n", encoding="utf-8")
        self._rebuild()
        self.assertIn("- paid_order: defined in a test, at tests/test_refunds.py:1-2", self._hook("grep -rn paid_order src"))

    def _rebuild(self, **files):
        for path, text in files.items():
            (self.root / path).write_text(text, encoding="utf-8")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["graph", "build", "--repo", str(self.root)]), 0)

    def test_definitions_outside_tests_come_first(self):
        self._rebuild(**{"src/api/test_a.py": "def open_books():\n    return 3\n",
                         "src/web/books.py": "def open_books():\n    return 4\n"})
        self.assertIn("- open_books: defined at src/web/books.py:1-2, src/api/test_a.py:1-2",
                      self._hook("grep -rn open_books docs"))

    def test_two_definitions_in_a_file_that_changed(self):
        first, second = "class A:\n    def close_books(self):\n        return 1\n", "class B:\n    def close_books(self):\n        return 2\n"
        self._rebuild(**{"src/web/books.py": first + "\n\n" + second})
        books = self.root / "src/web/books.py"
        books.write_text("import math\n" + first + "\n\n" + second, encoding="utf-8")
        self.assertIn("defined at src/web/books.py:3-4, src/web/books.py:8-9", self._hook("grep -rn close_books docs"))
        books.write_text(first, encoding="utf-8")
        text = self._hook("grep -rn close_books docs", session_id="two")
        self.assertEqual(text.count("src/web/books.py:2-3"), 1)

    def test_a_file_too_large_to_read_at_each_search_is_not_named(self):
        with patch("skyhook.hooks._MAX_FILE_BYTES", 100):
            text = self._hook("grep -rn round_refund docs")
        self.assertNotIn("ledger.py", text)

    def test_a_search_that_showed_everything_gets_nothing(self):
        self.assertEqual(self._hook("grep -rn round_refund .", "\n".join(FILES)), "")

    def test_a_name_is_told_once_in_a_conversation(self):
        search = "grep -rn round_refund docs"
        self.assertIn("round_refund", self._hook(search))
        self.assertEqual(self._hook(search), "")
        self.assertIn("LedgerRow", self._hook("grep -rn 'round_refund\\|LedgerRow' docs"))
        # A subagent, or another session, has not read it.
        self.assertIn("round_refund", self._hook(search, agent_id="scout"))
        self.assertIn("round_refund", self._hook(search, session_id="two"))
        status = subprocess.run(["git", "status", "--porcelain", "--ignored"], cwd=self.root, text=True, capture_output=True)
        self.assertNotIn("told", status.stdout)

    def test_the_names_told_are_kept_where_it_is_asked_and_dropped_in_time(self):
        told = self.root.parent / "told"
        told.mkdir()
        old, other = told / "old.told", told / "notes.txt"
        for path in (old, other):
            path.write_text("x\n", encoding="utf-8")
            os.utime(path, (time.time() - 8 * 86400,) * 2)
        self._hook("grep -rn round_refund docs", "", "--told", str(told), session_id="../../one")
        self.assertFalse(old.exists())
        self.assertTrue(other.exists())
        kept = [path for path in told.iterdir() if path != other]
        self.assertEqual([path.read_text(encoding="utf-8") for path in kept], ["round_refund\n"])
        self.assertFalse((self.root / ".git" / "skyhook-told").exists())

    def test_places_are_checked_against_the_checkout(self):
        ledger, orders = self.root / "src/billing/ledger.py", self.root / "src/api/orders.py"
        ledger.write_text("import math\n\n" + FILES["src/billing/ledger.py"], encoding="utf-8")
        orders.write_text("def refund(order):\n    return 0\n", encoding="utf-8")
        (self.root / "src/api/totals.py").unlink()
        text = self._hook("grep -rn round_refund docs")
        self.assertIn("defined at src/billing/ledger.py:7-8; used in src/billing/refunds.py:5, src/web/cart.py:5, "
                      "src/api/test_orders.py:5", text)
        self.assertNotIn("more file", text)
        self.assertNotIn("api/orders.py", text)
        self.assertNotIn("totals.py", text)

    def test_a_name_with_many_definitions_or_none_gets_nothing(self):
        self.assertEqual(self._hook("grep -rn 'run_once\\|no_such_name' docs"), "")

    def test_a_search_of_another_repository_gets_nothing(self):
        other = self.root.parent / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=other, check=True)
        self.assertEqual(self._hook(f"grep -rn round_refund '{other}'"), "")
        # Its own checkout, asked of this one's map: no such files there.
        self.assertEqual(self._hook("grep -rn round_refund .", "", "--output-dir", str(self.root / ".skyhook"),
                                    cwd=str(other)), "")

    def test_a_map_kept_elsewhere_and_the_command_to_ask_it(self):
        maps = self.root.parent / "maps"
        (self.root / ".skyhook").rename(maps)
        self.assertEqual(self._hook("grep -rn round_refund docs"), "")
        text = self._hook("grep -rn round_refund docs", "", "--output-dir", str(maps), "--ask", "crew-map callers")
        self.assertIn("defined at src/billing/ledger.py:5-6", text)
        self.assertIn("(`crew-map callers round_refund`)", text)
        self.assertFalse((self.root / ".skyhook").exists())  # it built none

    def test_a_graph_of_another_schema_is_not_read(self):
        with patch("skyhook.graphstore.SCHEMA_VERSION", 999):
            self.assertEqual(self._hook("grep -rn round_refund docs"), "")

    def test_a_search_that_failed_is_answered_too(self):
        text = self._hook("grep -rn round_refund docs", hook_event_name="PostToolUseFailure",
                          tool_response=None, error="Exit code 2\ngrep: docs: No such file or directory")
        self.assertIn("defined at src/billing/ledger.py:5-6", text)
        text = self._hook("grep -rn round_refund docs src", hook_event_name="PostToolUseFailure", session_id="two",
                          tool_response=None, error="Exit code 2\ngrep: docs: No such file\nsrc/billing/ledger.py:5:def")
        self.assertNotIn("defined at", text)

    def test_the_grep_tool_and_what_it_showed(self):
        text = self._hook("", tool_name="Grep", tool_input={"pattern": "round_refund", "path": "src"},
                          tool_response={"mode": "files_with_matches", "filenames": ["src/billing/ledger.py"]})
        self.assertIn("- round_refund: also used in src/api/orders.py:5", text)

    def test_any_other_call_gets_nothing(self):
        self.assertEqual(self._hook("python -m pytest"), "")
        self.assertEqual(self._hook("", tool_name="Read", tool_input={"file_path": "src/api/orders.py"}), "")
        self.assertEqual(self._hook("grep -rn round_refund docs", hook_event_name="PreToolUse"), "")
        self.assertEqual(self._hook("grep -rn round_refund docs", tool_input=None), "")


if __name__ == "__main__":
    unittest.main()
