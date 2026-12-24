"""The CI action in `affected/`: its scripts, against a fake `gh` and a fake Skyhook."""
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@unittest.skipUnless(all(map(shutil.which, ("bash", "git", "jq"))), "needs bash, git and jq")
class Scripts(unittest.TestCase):
    def script(self, name):
        # Not with what the action itself runs these tests under.
        env = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR", "LANG") if key in os.environ}
        done = subprocess.run(["bash", str(ROOT / "tests" / "action" / name)], capture_output=True, text=True, env=env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_what_it_asks_skyhook(self):
        self.script("test_affected.sh")

    def test_what_it_compares_with(self):
        self.script("test_affected_base.sh")

    def test_what_passed_before(self):
        self.script("test_passed.sh")

    def test_the_record_it_leaves(self):
        self.script("test_record.sh")

    def test_what_a_failed_job_still_passed(self):
        self.script("test_not_passed.sh")


class Inputs(unittest.TestCase):
    def test_no_description_holds_an_expression(self):
        """The runner evaluates it, and refuses the whole action."""
        for path in (ROOT / "affected").rglob("action.yml"):
            text = path.read_text(encoding="utf-8")
            for said in re.findall(r"^( *)description:(.*(?:\n\1 +.*)*)", text, re.M):
                self.assertNotIn("${{", said[1], path)

    def test_every_build_tool_is_named(self):
        from skyhook.buildtools import TOOLS

        described = re.sub(r"\s+", " ", (ROOT / "affected" / "action.yml").read_text(encoding="utf-8"))
        self.assertIn(", ".join(TOOLS), described)
