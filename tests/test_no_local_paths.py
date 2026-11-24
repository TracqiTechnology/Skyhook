"""Nothing Skyhook writes into the repo, or sends to a model, names the machine it ran on."""
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from skyhook.cli import main
from skyhook.config import default_config
from skyhook.model import StaticOrienter, build_prompt, scan_facts
from skyhook.scanner import scan_repo


def _repo(parent: Path) -> Path:
    # A checkout path that would give away a user name and a directory layout.
    root = parent.resolve() / "Users" / "someone" / "worktrees" / "checkout-7f3a"
    root.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (root / "README.md").write_text("# Demo\n\nBilling service.\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "billing.py").write_text("class BillingService:\n    def retry(self):\n        return 1\n", encoding="utf-8")
    return root


class NoLocalPathTests(unittest.TestCase):
    def test_artifacts_written_by_init_do_not_contain_the_checkout_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(Path(tmp))
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["init", "--repo", str(root), "--provider", "static"]), 0)
            written = [p for p in (root / ".skyhook").rglob("*") if p.is_file() and not p.name.startswith("graph.db")]
            self.assertIn(root / ".skyhook" / "map.json", written)
            for path in written:
                text = path.read_text(encoding="utf-8", errors="replace")
                self.assertNotIn(str(root), text, f"{path.name} contains the checkout path")
                self.assertNotIn("someone", text, f"{path.name} contains part of the checkout path")
            data = json.loads((root / ".skyhook" / "map.json").read_text(encoding="utf-8"))
            self.assertEqual(data["repo"]["root"], ".")

    def test_the_model_prompt_does_not_contain_the_checkout_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(Path(tmp))
            scan = scan_repo(root, default_config())
            prompt = build_prompt(scan_facts(scan))
            self.assertNotIn(str(root), prompt)
            self.assertNotIn("someone", prompt)

    def test_the_generated_map_does_not_contain_the_checkout_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(Path(tmp))
            data = StaticOrienter().orient(scan_repo(root, default_config()), previous=None)
            self.assertNotIn("someone", json.dumps(data))


if __name__ == "__main__":
    unittest.main()
