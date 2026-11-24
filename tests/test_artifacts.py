"""What Skyhook leaves in the repo, and how route copes when it has gone stale."""
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from skyhook import grammars
from skyhook.cli import main


def _has_python():
    return grammars.get_language("Python", "") is not None


def _run(*argv) -> str:
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        rc = main(list(argv))
    assert rc == 0, (argv, rc)
    return out.getvalue()


def _repo(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "product-design.md").write_text("# Product Design\n\nProduct spec lookup design.", encoding="utf-8")
    (root / "src" / "product").mkdir(parents=True)
    (root / "src" / "product" / "product_spec_service.py").write_text(
        "class ProductSpecService:\n    def lookup_size(self, sku):\n        return sku\n", encoding="utf-8"
    )
    (root / "tests").mkdir()
    for i in range(30):
        (root / "tests" / f"test_billing_handler_{i:02d}.py").write_text(
            f"def test_invoice_total_{i}():\n    assert True\n", encoding="utf-8"
        )
    (root / "tests" / "test_product_spec_service.py").write_text(
        "def test_lookup_size():\n    assert True\n", encoding="utf-8"
    )


@unittest.skipUnless(_has_python(), "python grammar not installed")
class GraphJsonTests(unittest.TestCase):
    """graph.json is a multi-megabyte export nothing reads. It is opt-in."""

    def test_init_and_graph_build_do_not_write_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            _run("init", "--repo", str(root), "--provider", "static")
            _run("graph", "build", "--repo", str(root))
            self.assertTrue((root / ".skyhook" / "graph.db").exists())
            self.assertFalse((root / ".skyhook" / "graph.json").exists())
            _run("check", "--repo", str(root))

    def test_it_is_written_on_request_and_then_kept_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            _run("init", "--repo", str(root), "--provider", "static")
            _run("graph", "build", "--repo", str(root), "--export-json")
            exported = root / ".skyhook" / "graph.json"
            self.assertTrue(exported.exists())
            # A repo that keeps the file keeps getting it refreshed, so `check` holds.
            (root / "src" / "product" / "size.py").write_text("def size_name(v):\n    return v\n", encoding="utf-8")
            _run("init", "--repo", str(root), "--provider", "static")
            self.assertIn("size_name", exported.read_text())
            _run("check", "--repo", str(root))


    def test_the_repo_config_turns_it_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            (root / ".skyhook").mkdir()
            (root / ".skyhook" / "config.yaml").write_text("version: 1\ngraph:\n  exportJson: true\n", encoding="utf-8")
            _run("init", "--repo", str(root), "--provider", "static")
            self.assertTrue((root / ".skyhook" / "graph.json").exists())
            _run("check", "--repo", str(root))


@unittest.skipUnless(_has_python(), "python grammar not installed")
class StaleMapTests(unittest.TestCase):
    """The committed map is as old as its last commit. Route must not serve its dead paths."""

    TASK = "Fix ProductSpecService size lookup returning stale specs"

    def _pack(self, root: Path) -> dict:
        return json.loads(_run("route", "--repo", str(root), "--task", self.TASK, "--format", "json"))

    def test_paths_deleted_since_the_map_was_written_are_left_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            _run("init", "--repo", str(root), "--provider", "static")
            self.assertIn("docs/product-design.md", self._pack(root)["readFirst"])
            (root / "docs" / "product-design.md").unlink()
            (root / "tests" / "test_billing_handler_00.py").unlink()

            pack = self._pack(root)

            listed = pack["readFirst"] + pack["relevantTests"] + pack["architecture"] + pack["likelyEditTargets"]
            self.assertNotIn("docs/product-design.md", listed)
            self.assertNotIn("tests/test_billing_handler_00.py", listed)
            self.assertEqual([p for p in listed if not (root / p).exists()], [])

    def test_the_test_for_an_edit_target_comes_first(self):
        # The map lists an area's first twenty tests in path order, whatever the task.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            _run("init", "--repo", str(root), "--provider", "static")
            pack = self._pack(root)
            self.assertEqual(pack["likelyEditTargets"][0], "src/product/product_spec_service.py")
            self.assertEqual(pack["relevantTests"][0], "tests/test_product_spec_service.py")

    def test_a_test_added_after_the_map_was_written_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            (root / "tests" / "test_product_spec_service.py").unlink()
            _run("init", "--repo", str(root), "--provider", "static")
            (root / "tests" / "test_product_spec_service.py").write_text("def test_lookup_size():\n    assert True\n", encoding="utf-8")
            self.assertEqual(self._pack(root)["relevantTests"][0], "tests/test_product_spec_service.py")


if __name__ == "__main__":
    unittest.main()
