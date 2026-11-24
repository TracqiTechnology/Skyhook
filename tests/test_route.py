import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from skyhook import grammars
from skyhook.cli import main


def _has_python():
    return grammars.get_language("Python", "") is not None


def _git_init(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _large_single_area_repo(root: Path) -> None:
    """One `src/` area whose first 1,200 symbols (path order) are unrelated billing code.

    Mirrors the real repos: the map keeps the first 1,000 symbols in path order, so a
    file that sorts later in the same area has no symbol in map.json.
    """
    _git_init(root)
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    billing = root / "src" / "billing"
    billing.mkdir(parents=True)
    for index in range(60):
        body = "".join(f"def compute_invoice_total_{index}_{n}(amount):\n    return amount\n\n" for n in range(20))
        (billing / f"invoice_handler_{index:02d}.py").write_text(body, encoding="utf-8")
    vehicle = root / "src" / "vehicle"
    vehicle.mkdir(parents=True)
    (vehicle / "vehicle_spec_service.py").write_text(
        "class VehicleSpecService:\n    def lookup_trim(self, vin):\n        return vin\n", encoding="utf-8"
    )
    tests = root / "tests"
    tests.mkdir()
    (tests / "test_vehicle_spec_service.py").write_text(
        "class VehicleSpecServiceTest:\n    def test_lookup_trim(self):\n        pass\n", encoding="utf-8"
    )


def _route(root: Path, task: str) -> dict:
    output = io.StringIO()
    with redirect_stdout(output):
        rc = main(["route", "--repo", str(root), "--task", task, "--format", "json"])
    assert rc == 0, rc
    return json.loads(output.getvalue())


@unittest.skipUnless(_has_python(), "python grammar not installed")
class RouteTargetTests(unittest.TestCase):
    TASK = "Fix VehicleSpecService trim lookup returning stale specs"
    TARGET = "src/vehicle/vehicle_spec_service.py"

    def test_route_finds_file_beyond_the_map_symbol_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _large_single_area_repo(root)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["init", "--repo", str(root), "--provider", "static"]), 0)
            mapped = {s["path"] for s in json.loads((root / ".skyhook" / "map.json").read_text())["symbols"]}
            self.assertNotIn(self.TARGET, mapped, "fixture must put the target past the map symbol cap")

            targets = _route(root, self.TASK)["likelyEditTargets"]

            self.assertTrue(targets, "route returned no edit targets")
            self.assertEqual(targets[0], self.TARGET)
            self.assertNotIn("tests/test_vehicle_spec_service.py", targets)

    def test_route_rebuilds_the_graph_in_a_fresh_worktree(self):
        # graph.db is gitignored, so a fresh clone or worktree has the committed map
        # but no graph. `skyhook route` must still rank over the whole repo.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _large_single_area_repo(root)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["init", "--repo", str(root), "--provider", "static"]), 0)
            (root / ".skyhook" / "graph.db").unlink()

            targets = _route(root, self.TASK)["likelyEditTargets"]

            self.assertTrue(targets, "route returned no edit targets")
            self.assertEqual(targets[0], self.TARGET)

    def test_route_matches_whole_terms_not_substrings(self):
        # "read", "each" and "ci" are substrings of thREAD / tEACHer / preCIsion.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            (root / "README.md").write_text("# Demo\n", encoding="utf-8")
            (root / "scripts").mkdir()
            (root / "scripts" / "device_inventory.py").write_text(
                "def read_device_inventory(host):\n    return host\n", encoding="utf-8"
            )
            (root / "src" / "threading").mkdir(parents=True)
            (root / "src" / "threading" / "precision_teacher.py").write_text(
                "def spread_reach(value):\n    return value\n", encoding="utf-8"
            )
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["init", "--repo", str(root), "--provider", "static"]), 0)

            targets = _route(root, "Read Android device inventory on each CI host")["likelyEditTargets"]

            self.assertTrue(targets, "route returned no edit targets")
            self.assertEqual(targets[0], "scripts/device_inventory.py")
            self.assertNotIn("src/threading/precision_teacher.py", targets)


if __name__ == "__main__":
    unittest.main()
