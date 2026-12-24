"""Limits that used to cut real code out of the scan without saying so."""
import io
import os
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


class ClassifyPathTests(unittest.TestCase):
    def test_paths_are_classified_by_their_last_name_and_suffix_as_pathlib_reads_them(self):
        from pathlib import PurePosixPath

        from skyhook.scanner import DOC_EXTENSIONS, MANIFEST_NAMES, SOURCE_EXTENSIONS, classify_path

        def expected(path):  # the rule, with pathlib's name and suffix
            name, ext = PurePosixPath(path).name, PurePosixPath(path).suffix.lower()
            if ext in DOC_EXTENSIONS:
                return "doc"
            if name in MANIFEST_NAMES or path.endswith(".xcodeproj/project.pbxproj"):
                return "manifest"
            if ext in SOURCE_EXTENSIONS:
                return "source"
            return "config" if ext in {".json", ".yaml", ".yml", ".toml", ".xml"} else "other"

        paths = ["src/app.py", "README.md", "docs/guide.MD", ".env", ".py", "a/.py", "x.", "a.b/c", "a.b/c.Kt",
                 "lib/x.tar.gz", "Makefile", "package.json", "App.xcodeproj/project.pbxproj", "dir.py/file",
                 "src/main.swift", "conf/app.yml", "noext", "a/b/c.d.ts", "..", "a..py"]
        for name in MANIFEST_NAMES:
            paths.append(f"sub/{name}")
        self.assertEqual({p: classify_path(p) for p in paths}, {p: expected(p) for p in paths})


def _mixed_repo(root: Path) -> None:
    """Python and Kotlin sources of different sizes, tests, docs and a manifest: enough files for
    a scan to share them out, and big files next to small ones."""
    _init(root)
    for n in range(24):
        body = "".join(f"    def step_{k}(self, value):\n        return helper_{n}(value) + {k}\n" for k in range(n * 3))
        body = body or "    pass\n"
        _write(root, f"app/mod_{n:02d}.py",
               f"from app.util import helper_{n}\n\nclass Service{n}:\n    \"\"\"Billing service {n}.\"\"\"\n{body}")
    _write(root, "app/util.py", "".join(f"def helper_{n}(value):\n    return value * {n}\n\n" for n in range(24)))
    for n in range(6):
        _write(root, f"tests/test_mod_{n}.py", f"from app.mod_{n:02d} import Service{n}\n\ndef test_it():\n    assert Service{n}\n")
        _write(root, f"src/main/kotlin/demo/Repo{n}.kt",
               f"package demo\n\nclass Repo{n}(private val api: Api) {{\n    fun load(id: String) = api.fetch(id)\n}}\n")
    _write(root, "README.md", "# Demo\n\nA billing demo.\n")
    _write(root, "docs/architecture.md", "# Architecture\n\nServices call helpers.\n")
    _write(root, "pyproject.toml", "[project]\nname = 'demo'\n")


class ParallelScanTests(unittest.TestCase):
    """A full scan parses files in worker processes; what it records is the same as parsing them here."""

    def _scan(self, root: Path, workers: int, per_worker: int = 1):
        import dataclasses
        import os

        from skyhook import scanner

        cfg = load_config(root, None)
        cfg.scan.workers = workers
        with patch.object(scanner, "_FILES_PER_WORKER", per_worker), \
                patch.dict(os.environ, {"SKYHOOK_SCAN_WORKERS": ""}), patch("os.cpu_count", return_value=8):
            scan = scan_repo(root, cfg)
        return scan, [dataclasses.asdict(record) for record in scan.files]

    def _deep_repo(self, root: Path) -> None:
        """Enough files under a long path that a worker's share of them fills a pipe's buffer."""
        _init(root)
        deep = "services/billing/subscriptions/internal/handlers/renewals/notifications"
        for n in range(800):
            _write(root, f"{deep}/renewal_reminder_handler_{n:03d}.py", f"def remind_{n}(account):\n    return account\n")

    def _with_first_worker(self, command, root: Path, workers: int = 2, exited: bool = False):
        """Scan ``root`` with its first worker replaced by ``command`` (``exited``: one that has
        exited by the time its job is written): the records and what went to stderr."""
        import sys

        from skyhook import scanner

        real = scanner._start_worker
        started = []

        def first_replaced():
            started.append(1)
            if len(started) == 1:
                proc = subprocess.Popen([sys.executable, "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                if exited:
                    proc.wait()
                return proc
            return real()

        with patch.object(scanner, "_start_worker", side_effect=first_replaced), redirect_stderr(io.StringIO()) as err:
            _scan, records = self._scan(root, workers=workers)
        self.assertEqual(len(started), workers)
        return records, err.getvalue()

    @unittest.skipUnless(_has("Python") and _has("Kotlin"), "grammars not installed")
    def test_a_scan_in_workers_records_what_a_scan_in_this_process_does(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _mixed_repo(root)
            serial, serial_records = self._scan(root, workers=1)
            from skyhook import scanner

            with patch.object(scanner, "scan_file", side_effect=AssertionError("parsed here")), \
                    redirect_stderr(io.StringIO()) as err:
                parallel, parallel_records = self._scan(root, workers=3)
            self.assertEqual(err.getvalue(), "")
            self.assertGreater(len(serial_records), 30)
            self.assertTrue(any(r["file_ast"] and r["file_ast"]["defs"] for r in serial_records))
            self.assertEqual([r["path"] for r in parallel_records], sorted(r["path"] for r in serial_records))
            self.assertEqual(parallel_records, serial_records)
            self.assertEqual(parallel.digest, serial.digest)
            self.assertEqual((parallel.language_counts, parallel.top_dirs, parallel.frameworks),
                             (serial.language_counts, serial.top_dirs, serial.frameworks))

    @unittest.skipUnless(_has("Python") and _has("Kotlin"), "grammars not installed")
    def test_a_missing_grammar_is_reported_once_when_workers_parse(self):
        import importlib
        import warnings

        real = importlib.import_module

        def without_kotlin(name, *args, **kwargs):
            if name == "tree_sitter_kotlin":
                raise ImportError(name)
            return real(name, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _mixed_repo(root)
            with patch.dict(grammars._LANGUAGE_CACHE, clear=True), patch.object(grammars, "_WARNED", set()), \
                    patch.object(grammars.importlib, "import_module", side_effect=without_kotlin), \
                    warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                self._scan(root, workers=3)
            self.assertEqual(len([w for w in caught if "grammar for Kotlin not installed" in str(w.message)]), 1)

    @unittest.skipUnless(_has("Python"), "python grammar not installed")
    def test_a_script_that_scans_at_its_top_level_runs_once(self):
        # A worker must not import the caller's main module: a script without a
        # `__name__ == "__main__"` guard would run again in each of them.
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _mixed_repo(root)
            ran = Path(tmp) / "ran.txt"
            script = Path(tmp) / "scan_it.py"
            script.write_text(
                "import sys\n"
                f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})\n"
                "from pathlib import Path\n"
                "from skyhook import scanner\n"
                "from skyhook.config import load_config\n"
                f"with open({str(ran)!r}, 'a') as out:\n"
                "    out.write('ran\\n')\n"
                "scanner._FILES_PER_WORKER = 1\n"
                f"cfg = load_config(Path({str(root)!r}), None)\n"
                "cfg.scan.workers = 3\n"
                f"print(len(scanner.scan_repo(Path({str(root)!r}), cfg).files))\n",
                encoding="utf-8")
            done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, cwd=tmp, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertGreater(int(done.stdout.strip()), 30)
            self.assertEqual(ran.read_text(), "ran\n")

    @unittest.skipUnless(_has("Python") and _has("Kotlin"), "grammars not installed")
    def test_a_worker_that_fails_leaves_its_files_to_this_process(self):
        from skyhook import scanner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _mixed_repo(root)
            _serial, expected = self._scan(root, workers=1)
            real = scanner._start_worker
            started = []

            def one_broken():
                started.append(1)
                if len(started) == 2:  # exits at once, without a result
                    return subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(3)"],
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                return real()

            import sys
            with patch.object(scanner, "_start_worker", side_effect=one_broken):
                _scan, records = self._scan(root, workers=3)
            self.assertEqual(len(started), 3)
            self.assertEqual(records, expected)

    @unittest.skipUnless(_has("Python"), "python grammar not installed")
    def test_a_worker_gone_before_it_reads_its_job_leaves_its_files_to_this_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._deep_repo(root)
            _serial, expected = self._scan(root, workers=1)
            # Gone before its job is written: the write fails part way through.
            records, err = self._with_first_worker("pass", root, exited=True)
            self.assertEqual(records, expected)
            self.assertIn("a scan worker failed", err)

    @unittest.skipUnless(_has("Python"), "python grammar not installed")
    def test_a_worker_that_returns_too_few_records_leaves_its_files_to_this_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._deep_repo(root)
            _serial, expected = self._scan(root, workers=1)
            records, err = self._with_first_worker(
                "import pickle, sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(pickle.dumps([None]))", root)
            self.assertEqual(records, expected)
            self.assertIn("a scan worker failed (exit 0)", err)

    def test_a_worker_that_cannot_start_stops_the_ones_that_did(self):
        from skyhook import scanner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _mixed_repo(root)
            _serial, expected = self._scan(root, workers=1)
            real = scanner._start_worker
            started = []

            def second_fails():
                if started:
                    raise OSError("too many processes")
                started.append(real())
                return started[0]

            with patch.object(scanner, "_start_worker", side_effect=second_fails):
                _scan, records = self._scan(root, workers=3)
            self.assertEqual(records, expected)
            self.assertIsNotNone(started[0].poll())
            self.assertTrue(started[0].stdin.closed and started[0].stdout.closed)

    @unittest.skipUnless(_has("Python") and _has("Kotlin"), "grammars not installed")
    def test_a_worker_warns_of_what_this_process_has_not_and_of_nothing_it_has(self):
        import pickle
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _mixed_repo(root)
            job = {"root": str(root), "config": load_config(root, None),
                   "paths": ["app/mod_01.py", "src/main/kotlin/demo/Repo1.kt"],
                   "warned": ["tree_sitter_kotlin"]}
            worker = (
                "import importlib, pickle, sys\n"
                "sys.path[:] = pickle.load(sys.stdin.buffer)\n"
                "from skyhook import grammars, scanner\n"
                "real = importlib.import_module\n"
                "def without_kotlin(name, *args):\n"
                "    if name == 'tree_sitter_kotlin':\n"
                "        raise ImportError(name)\n"
                "    return real(name, *args)\n"
                "grammars.importlib.import_module = without_kotlin\n"
                "def broken(lang, source):\n"
                "    raise ValueError('bad pattern')\n"
                "grammars._compile_query_cached = broken\n"
                "scanner._work(pickle.load(sys.stdin.buffer))\n")
            here = [str(Path(__file__).resolve().parents[1])] + sys.path
            done = subprocess.run([sys.executable, "-I", "-c", worker],
                                  input=pickle.dumps(here) + pickle.dumps(job), capture_output=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(len(pickle.loads(done.stdout)), 2)
            self.assertIn(b"invalid tree-sitter query for Python: bad pattern", done.stderr)
            self.assertNotIn(b"grammar for Kotlin not installed", done.stderr)

    @unittest.skipUnless(_has("Python") and hasattr(os, "getppid") and os.name != "nt", "needs POSIX parents")
    def test_a_worker_ends_when_the_process_that_started_it_is_killed(self):
        # A timeout kills the scan's own process; nothing then tells its workers, which have
        # read their whole job, to stop.
        import signal
        import sys
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init(root)
            _write(root, "billing/ledger.py", "".join(
                f"def entry_{n}(book, amount):\n    return book.post(amount * {n}) + entry_{max(n - 1, 0)}(book, 1)\n\n"
                for n in range(300)))
            parent = (
                "import pickle, sys, time\n"
                f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})\n"
                "from pathlib import Path\n"
                "from skyhook import scanner\n"
                "from skyhook.config import load_config\n"
                f"root = Path({str(root)!r})\n"
                "worker = scanner._start_worker()\n"
                "pickle.dump(list(sys.path), worker.stdin)\n"
                "pickle.dump({'root': str(root), 'config': load_config(root, None), 'warned': [],\n"
                "             'paths': ['billing/ledger.py'] * 20000}, worker.stdin)\n"
                "worker.stdin.close()\n"
                "print(worker.pid, flush=True)\n"
                "time.sleep(600)\n")
            started = subprocess.Popen([sys.executable, "-c", parent], stdout=subprocess.PIPE, text=True)
            worker = int(started.stdout.readline())
            time.sleep(1.0)  # parsing by now
            started.kill()
            started.wait()
            deadline = time.monotonic() + 5
            alive = True
            while alive and time.monotonic() < deadline:
                try:
                    os.kill(worker, 0)
                    time.sleep(0.1)
                except ProcessLookupError:
                    alive = False
            if alive:
                os.kill(worker, signal.SIGKILL)
            self.assertFalse(alive, "the worker went on parsing for its killed parent")

    def test_one_worker_parses_in_this_process(self):
        from skyhook import scanner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _mixed_repo(root)
            with patch.object(scanner, "_start_worker", side_effect=AssertionError("started workers")):
                self._scan(root, workers=1)

    def test_a_small_repo_parses_in_this_process(self):
        from skyhook import scanner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _mixed_repo(root)
            files = len(scanner._scan_paths(root, load_config(root, None))[0])
            with patch.object(scanner, "_start_worker", side_effect=AssertionError("started workers")):
                self._scan(root, workers=8, per_worker=files)  # one worker's worth of files

    def test_workers_that_cannot_start_leave_the_scan_to_this_process(self):
        from skyhook import scanner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _mixed_repo(root)
            _serial, expected = self._scan(root, workers=1)
            with patch.object(scanner, "_start_worker", side_effect=OSError("cannot start a process here")):
                _scan, records = self._scan(root, workers=4)
            self.assertEqual(records, expected)

    def test_the_worker_count_comes_from_the_environment_then_the_config_and_never_exceeds_the_cpus(self):
        import os

        from skyhook.scanner import scan_workers

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(load_config(root, None).scan.workers, 8)
            (root / ".skyhook").mkdir()
            (root / ".skyhook" / "config.yaml").write_text("scan:\n  workers: 3\n", encoding="utf-8")
            cfg = load_config(root, None)
            self.assertEqual(cfg.scan.workers, 3)
            with patch.dict(os.environ, {"SKYHOOK_SCAN_WORKERS": ""}), patch("os.cpu_count", return_value=16):
                self.assertEqual(scan_workers(cfg), 3)
            with patch.dict(os.environ, {"SKYHOOK_SCAN_WORKERS": "5"}), patch("os.cpu_count", return_value=16):
                self.assertEqual(scan_workers(cfg), 5)
            with patch.dict(os.environ, {"SKYHOOK_SCAN_WORKERS": "12"}), patch("os.cpu_count", return_value=4):
                self.assertEqual(scan_workers(cfg), 4)
            with patch.dict(os.environ, {"SKYHOOK_SCAN_WORKERS": "0"}), patch("os.cpu_count", return_value=16):
                self.assertEqual(scan_workers(cfg), 3)  # not a count: the config's stands
            with patch.dict(os.environ, {"SKYHOOK_SCAN_WORKERS": "many"}), patch("os.cpu_count", return_value=16):
                self.assertEqual(scan_workers(cfg), 3)
            with patch.dict(os.environ, {"SKYHOOK_SCAN_WORKERS": ""}), patch("os.cpu_count", return_value=None):
                self.assertEqual(scan_workers(cfg), 1)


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
