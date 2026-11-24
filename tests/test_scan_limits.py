"""Limits that used to cut real code out of the scan without saying so."""
import io
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from skyhook import grammars
from skyhook.config import default_config, load_config
from skyhook.graphstore import GraphStore
from skyhook.resolve import resolve_calls
from skyhook.cli import print_report
from skyhook.scanner import scan_repo


def _has(lang):
    return grammars.get_language(lang, "") is not None


def _init(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _write(root: Path, path: str, text: str) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


class FileCapTests(unittest.TestCase):
    def test_the_default_cap_fits_a_large_monorepo(self):
        # A 5,000-file default cut real monorepos, in path order.
        self.assertGreaterEqual(default_config().scan.max_files, 20000)

    @unittest.skipUnless(_has("Python"), "python grammar not installed")
    def test_over_the_cap_source_is_kept_and_the_drop_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init(root)
            for i in range(12):
                _write(root, f"assets/fixtures/sample_{i:02d}.dat", "x")
            for i in range(6):
                _write(root, f"weather/station_{i}.py", f"def read_station_{i}():\n    return {i}\n")
            cfg = default_config()
            cfg.scan.max_files = 10
            err = io.StringIO()
            with redirect_stderr(err):
                scan = scan_repo(root, cfg)
            scanned = {record.path for record in scan.files}
            # Path order would keep ten .dat fixtures and drop every source file.
            self.assertLessEqual({f"weather/station_{i}.py" for i in range(6)}, scanned)
            self.assertEqual(len(scan.files), 10)
            self.assertEqual(scan.dropped, 8)
            self.assertIn("8", err.getvalue())
            self.assertIn("maxFiles", err.getvalue())


@unittest.skipUnless(_has("Python"), "python grammar not installed")
class LargeFileTests(unittest.TestCase):
    def _big_module(self, methods: int) -> str:
        return "class Scheduler:\n" + "".join(
            f"    def step_{i}(self, run):\n        '''{'padding ' * 30}'''\n        return run\n\n" for i in range(methods)
        ) + "    def rebuild_queue(self, run):\n        return run\n"

    def test_a_file_over_50kb_is_parsed_to_its_end(self):
        # Read to 50 KB, a large module lost everything after the cut.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init(root)
            body = self._big_module(400)
            self.assertGreater(len(body), 100_000)
            _write(root, "lib/scheduler.py", body)
            store = GraphStore(":memory:")
            store.build(scan_repo(root, default_config()))
            resolve_calls(store)
            self.assertEqual([d["path"] for d in store.find_symbol("rebuild_queue")], ["lib/scheduler.py"])
            self.assertEqual(len(store.symbols_in_file("lib/scheduler.py")), 402)

    def test_the_size_limit_is_configurable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init(root)
            _write(root, "lib/scheduler.py", self._big_module(40))
            _write(root, ".skyhook/config.yaml", "version: 1\nscan:\n  maxFileBytes: 4000\n")
            cfg = load_config(root)
            self.assertEqual(cfg.scan.max_file_bytes, 4000)
            self.assertEqual(default_config().scan.max_file_bytes, 2_000_000)
            record = next(r for r in scan_repo(root, cfg).files if r.path == "lib/scheduler.py")
            # Over the limit: still a file in the map, with no symbols.
            self.assertEqual(record.symbols, [])
            record = next(r for r in scan_repo(root, default_config()).files if r.path == "lib/scheduler.py")
            self.assertTrue(record.symbols)

    @unittest.skipUnless(_has("JavaScript"), "javascript grammar not installed")
    def test_a_minified_bundle_is_not_parsed(self):
        # Reading whole files must not turn a one-line bundle into 20,000 symbols.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init(root)
            _write(root, "static/app.js", "".join(f"function f{i}(){{return {i}}};" for i in range(20000)) + "\n")
            scan = scan_repo(root, default_config())
            record = next(r for r in scan.files if r.path == "static/app.js")
            self.assertEqual(record.symbols, [])
            self.assertEqual(record.file_ast.defs, [])


class KeepTests(unittest.TestCase):
    """`scan.keep` scans what an exclude entry would hide.

    The default excludes are names (`build`, `coverage`, `vendor`) that are also
    ordinary module and package names. Whether one is source is the repo's call.
    """

    MODULE = "coverage/src/main/kotlin/com/example/coverage/Region.kt"

    def _repo(self, root: Path, git: bool = True) -> None:
        if git:
            _init(root)
        _write(root, "coverage/build.gradle.kts", "plugins { }\n")
        _write(root, self.MODULE, "package com.example.coverage\nclass Region\n")
        _write(root, "coverage/build/generated/Stub.kt", "package gen\nclass Stub\n")
        _write(root, "app/src/Main.kt", "package app\nclass Main\n")
        _write(root, "vendor/mylib/a.py", "def a():\n    return 1\n")
        _write(root, "vendor/mylib/node_modules/dep/index.js", "module.exports = 1\n")
        _write(root, "vendor/other/b.py", "def b():\n    return 2\n")

    def _scanned(self, root: Path, cfg) -> set:
        return {record.path for record in scan_repo(root, cfg).files}

    def test_by_default_excludes_apply_and_the_scan_says_what_they_hid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._repo(root)
            scan = scan_repo(root, default_config())
            scanned = {record.path for record in scan.files}
            self.assertIn("app/src/Main.kt", scanned)
            self.assertFalse(any(path.startswith(("coverage/", "vendor/")) for path in scanned))
            # Source files per excluded directory, most first.
            self.assertEqual(scan.excluded_source, {"vendor": 3, "coverage": 2})
            out = io.StringIO()
            with redirect_stdout(out):
                print_report("init", scan, root / ".skyhook", wrote=False)
            line = next(l for l in out.getvalue().splitlines() if "coverage (2)" in l)
            self.assertIn("vendor (3)", line)
            self.assertIn("scan.keep", line)

    def test_a_name_is_kept_wherever_it_appears(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._repo(root)
            cfg = default_config()
            cfg.scan.keep = ["coverage"]
            scan = scan_repo(root, cfg)
            scanned = {record.path for record in scan.files}
            # The module directory and the package directory share the name.
            self.assertIn(self.MODULE, scanned)
            self.assertIn("coverage/build.gradle.kts", scanned)
            # Other excludes still apply below it.
            self.assertNotIn("coverage/build/generated/Stub.kt", scanned)
            self.assertEqual(scan.excluded_source, {"vendor": 3, "coverage/build": 1})

    def test_a_path_keeps_that_directory_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._repo(root)
            cfg = default_config()
            cfg.scan.keep = ["vendor/mylib/"]
            scanned = self._scanned(root, cfg)
            self.assertIn("vendor/mylib/a.py", scanned)
            self.assertNotIn("vendor/other/b.py", scanned)
            self.assertNotIn("vendor/mylib/node_modules/dep/index.js", scanned)
            self.assertNotIn(self.MODULE, scanned)

    def test_it_is_read_from_the_repo_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._repo(root)
            _write(root, ".skyhook/config.yaml", "version: 1\nscan:\n  keep:\n    - coverage\n    - vendor/mylib\n")
            cfg = load_config(root)
            self.assertEqual(cfg.scan.keep, ["coverage", "vendor/mylib"])
            self.assertEqual(default_config().scan.keep, [])
            scanned = self._scanned(root, cfg)
            self.assertLessEqual({self.MODULE, "vendor/mylib/a.py"}, scanned)

    def test_it_works_outside_git(self):
        # Without git the tree is walked, and a walk prunes excluded directories.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plain"
            root.mkdir()
            self._repo(root, git=False)
            cfg = default_config()
            cfg.scan.keep = ["coverage", "vendor/mylib"]
            with patch("skyhook.scanner._git_paths", return_value=None):
                scanned = self._scanned(root, cfg)
            self.assertLessEqual({self.MODULE, "vendor/mylib/a.py"}, scanned)
            self.assertNotIn("vendor/other/b.py", scanned)
            self.assertNotIn("vendor/mylib/node_modules/dep/index.js", scanned)
            self.assertNotIn("coverage/build/generated/Stub.kt", scanned)


if __name__ == "__main__":
    unittest.main()
