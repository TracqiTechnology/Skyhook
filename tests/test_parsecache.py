"""The parse cache: records of source files kept between scans under what they were parsed from
(skyhook.parsecache)."""
import dataclasses
import io
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from skyhook import grammars, parsecache, scanner
from skyhook.cli import main
from skyhook.config import load_config
from skyhook.scanner import classify_path, scan_repo


def _has(language: str) -> bool:
    return grammars.get_language(language, "") is not None


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    for n in range(8):
        _write(root, f"billing/invoice_{n}.py",
               f"from billing.tax import rate\n\nclass Invoice{n}:\n    def total(self, amount):\n"
               f"        return amount * rate({n})\n\n    def publish(self, client):\n"
               f"        client.publish('invoices/{n}/upsert', self)\n")
    _write(root, "billing/tax.py", "def rate(region):\n    return 0.2 + region / 100\n")
    _write(root, "tests/test_invoice.py", "from billing.invoice_0 import Invoice0\n\ndef test_total():\n"
                                          "    assert Invoice0().total(10) > 10\n")
    _write(root, "android/src/main/kotlin/demo/InvoiceRepo.kt",
           "package demo\n\nclass InvoiceRepo(private val api: Api) {\n    val cached: Int = 0\n"
           "    fun load(id: String) = api.fetch(id)\n}\n")
    _write(root, "README.md", "# Billing\n\nInvoices and tax.\n")
    _write(root, "pyproject.toml", "[project]\nname = 'billing'\n")


SOURCES = {f"billing/invoice_{n}.py" for n in range(8)} | {
    "billing/tax.py", "tests/test_invoice.py", "android/src/main/kotlin/demo/InvoiceRepo.kt"}


@unittest.skipUnless(_has("Python") and _has("Kotlin"), "grammars not installed")
class ParseCacheTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "repo"
        self.cache = str(self.tmp / "cache")
        _repo(self.root)
        env = patch.dict(os.environ, {"SKYHOOK_PARSE_CACHE": "", "SKYHOOK_SCAN_WORKERS": ""})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._tmp.cleanup)

    def _scan(self, root=None, cache="", workers=1, config=None, **scan_settings):
        """``(records as dicts, the source files parsed, stderr)`` of a scan of ``root``."""
        root = root or self.root
        cfg = load_config(root, config)
        cfg.scan.workers = workers
        cfg.scan.parse_cache = cache
        for name, value in scan_settings.items():
            setattr(cfg.scan, name, value)
        with patch.object(scanner, "scan_file", wraps=scanner.scan_file) as scan_file, \
                patch.object(scanner, "_FILES_PER_WORKER", 1), patch("os.cpu_count", return_value=8), \
                redirect_stderr(io.StringIO()) as err:
            scan = scan_repo(root, cfg)
        parsed = {call.args[1] for call in scan_file.call_args_list if classify_path(call.args[1]) == "source"}
        return [dataclasses.asdict(record) for record in scan.files], parsed, err.getvalue()

    def _rows(self):
        conn = sqlite3.connect(os.path.join(self.cache, parsecache.FILE_NAME))
        try:
            return conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        finally:
            conn.close()

    def test_a_second_scan_parses_no_file_and_records_what_parsing_them_does(self):
        expected, parsed, _err = self._scan()
        self.assertEqual(parsed, SOURCES)
        self.assertTrue(any(r["file_ast"] and r["file_ast"]["defs"] for r in expected))
        first, parsed, err = self._scan(cache=self.cache)
        self.assertEqual((first, parsed, err), (expected, SOURCES, ""))
        self.assertEqual(self._rows(), len(SOURCES))
        again, parsed, err = self._scan(cache=self.cache)
        self.assertEqual((again, parsed, err), (expected, set(), ""))

    def test_workers_parse_what_the_cache_does_not_hold(self):
        expected, _parsed, _err = self._scan()
        self._scan(cache=self.cache)
        tax = self.root / "billing" / "tax.py"
        tax.write_text(tax.read_text() + "\ndef exempt(region):\n    return region == 0\n", encoding="utf-8")
        for n in range(4):
            _write(self.root, f"billing/refund_{n}.py", f"def refund_{n}(invoice):\n    return -invoice\n")
        expected, _parsed, _err = self._scan()
        with patch.object(scanner, "_start_worker", wraps=scanner._start_worker) as start:
            records, _parsed, err = self._scan(cache=self.cache, workers=3)
        self.assertEqual(start.call_count, 3)  # five files to parse, in workers
        self.assertEqual((records, err), (expected, ""))

    def test_a_changed_file_is_parsed_again_and_the_others_come_from_the_cache(self):
        self._scan(cache=self.cache)
        tax = self.root / "billing" / "tax.py"
        tax.write_text(tax.read_text() + "\ndef exempt(region):\n    return region == 0\n", encoding="utf-8")
        (self.root / "billing" / "invoice_7.py").unlink()
        _write(self.root, "billing/refund.py", "def refund(invoice):\n    return -invoice.total(1)\n")
        expected, _parsed, _err = self._scan()
        records, parsed, _err = self._scan(cache=self.cache)
        self.assertEqual(parsed, {"billing/tax.py", "billing/refund.py"})
        self.assertEqual(records, expected)
        self.assertIn("exempt", [s["name"] for r in records if r["path"] == "billing/tax.py" for s in r["symbols"]])

    def test_a_file_edited_to_the_same_size_is_parsed_again(self):
        self._scan(cache=self.cache)
        tax = self.root / "billing" / "tax.py"
        before = tax.read_bytes()
        tax.write_text(tax.read_text().replace("0.2", "0.3"), encoding="utf-8")
        self.assertEqual(len(tax.read_bytes()), len(before))
        expected, _parsed, _err = self._scan()
        records, parsed, _err = self._scan(cache=self.cache)
        self.assertEqual((records, parsed), (expected, {"billing/tax.py"}))

    def test_files_alike_at_two_paths_each_have_their_own_record(self):
        same = "def check(invoice):\n    return invoice.total(1) > 0\n"
        _write(self.root, "billing/checks.py", same)
        _write(self.root, "tests/checks.py", same)
        expected, _parsed, _err = self._scan()
        self._scan(cache=self.cache)
        records, parsed, _err = self._scan(cache=self.cache)
        self.assertEqual((records, parsed), (expected, set()))
        tests = {r["path"]: r["is_test"] for r in records if r["path"].endswith("/checks.py")}
        self.assertEqual(tests, {"billing/checks.py": False, "tests/checks.py": True})

    def test_a_file_that_grows_past_the_bytes_a_scan_reads_is_parsed_again(self):
        # Its first bytes are the same, and they are all a scan reads of it; its size is not.
        invoice = self.root / "billing" / "invoice_3.py"
        self.assertGreater(len(invoice.read_bytes()), 120)
        self._scan(cache=self.cache, max_file_bytes=120)
        invoice.write_text(invoice.read_text() + "#" * 200 + "\n", encoding="utf-8")
        expected, _parsed, _err = self._scan(max_file_bytes=120)
        records, parsed, _err = self._scan(cache=self.cache, max_file_bytes=120)
        self.assertEqual((records, parsed), (expected, {"billing/invoice_3.py"}))

    def test_another_checkout_uses_what_one_parsed(self):
        self._scan(cache=self.cache)
        other = self.tmp / "other"
        shutil.copytree(self.root, other, ignore=shutil.ignore_patterns(".git"))
        subprocess.run(["git", "init", "-q"], cwd=other, check=True)
        expected, _parsed, _err = self._scan(root=other)
        records, parsed, _err = self._scan(root=other, cache=self.cache)
        self.assertEqual((records, parsed), (expected, set()))

    def test_a_file_parsed_under_other_settings_or_by_other_code_is_parsed_again(self):
        self._scan(cache=self.cache)
        config = self.tmp / "config.yaml"
        changes = {
            "the topics": lambda: self._scan(cache=self.cache, config=str(config)),
            "fields": lambda: self._scan(cache=self.cache, config=str(self.tmp / "nofields.yaml")),
            "the bytes a file is read to": lambda: self._scan(cache=self.cache, max_file_bytes=100),
        }
        config.write_text("wire:\n  topics:\n    publish:\n      - send\n", encoding="utf-8")
        (self.tmp / "nofields.yaml").write_text("graph:\n  fields: false\n", encoding="utf-8")
        for change, scan in changes.items():
            with self.subTest(change):
                self.assertEqual(scan()[1], SOURCES)
        with patch.object(parsecache, "code_fingerprint", return_value="another skyhook"):
            self.assertEqual(self._scan(cache=self.cache)[1], SOURCES)
        with patch.object(parsecache, "grammar_fingerprint", return_value="another grammar"):
            self.assertEqual(self._scan(cache=self.cache)[1], SOURCES)
        self.assertEqual(self._scan(cache=self.cache)[1], set())  # each of them kept apart

    def test_a_grammar_that_does_not_load_is_told_from_one_that_does(self):
        parsecache.grammar_fingerprint.cache_clear()
        self.addCleanup(parsecache.grammar_fingerprint.cache_clear)
        loaded = parsecache.grammar_fingerprint("Kotlin", ".kt")
        parsecache.grammar_fingerprint.cache_clear()
        with patch.object(grammars, "get_language", return_value=None):
            missing = parsecache.grammar_fingerprint("Kotlin", ".kt")
        self.assertEqual(missing, "none")
        self.assertNotEqual(loaded, missing)
        self.assertNotEqual(loaded, parsecache.grammar_fingerprint("Python", ".py"))

    def test_a_grammar_installed_over_another_is_told_from_it(self):
        import sys

        module_name = grammars._capsule_attr("Kotlin", ".kt")[0]
        stand_in = self.tmp / "grammar.so"
        stand_in.write_bytes(b"grammar, first build")
        parsecache.grammar_fingerprint.cache_clear()
        self.addCleanup(parsecache.grammar_fingerprint.cache_clear)
        with patch.object(sys.modules[module_name], "__file__", str(stand_in)):
            first = parsecache.grammar_fingerprint("Kotlin", ".kt")
            stand_in.write_bytes(b"grammar, the next release")
            parsecache.grammar_fingerprint.cache_clear()
            self.assertNotEqual(parsecache.grammar_fingerprint("Kotlin", ".kt"), first)

    def test_the_code_fingerprint_follows_the_code_and_the_queries(self):
        package = Path(parsecache.__file__).resolve().parent
        hashed = []
        real = Path.read_bytes

        def reading(path):
            hashed.append(path.relative_to(package).as_posix())
            return real(path)

        parsecache.code_fingerprint.cache_clear()
        self.addCleanup(parsecache.code_fingerprint.cache_clear)
        with patch.object(Path, "read_bytes", reading):
            parsecache.code_fingerprint()
        self.assertIn("astextract.py", hashed)
        self.assertIn("queries/python/calls.scm", hashed)

    def test_a_file_that_changes_while_it_is_parsed_is_not_kept_under_the_bytes_it_had(self):
        real = scanner.scan_file
        tax = self.root / "billing" / "tax.py"

        def edited_first(root, rel, config):
            if rel == "billing/tax.py" and "edited" not in tax.read_text():
                tax.write_text(tax.read_text() + "\n# edited\n", encoding="utf-8")
            return real(root, rel, config)

        with patch.object(scanner, "scan_file", side_effect=edited_first):
            cfg = load_config(self.root, None)
            cfg.scan.workers, cfg.scan.parse_cache = 1, self.cache
            scan_repo(self.root, cfg)
        self.assertEqual(self._rows(), len(SOURCES) - 1)
        expected, _parsed, _err = self._scan()
        records, parsed, _err = self._scan(cache=self.cache)
        self.assertEqual((records, parsed), (expected, {"billing/tax.py"}))

    def test_a_cache_another_user_could_write_is_not_read(self):
        expected, _parsed, _err = self._scan()
        self._scan(cache=self.cache)
        db = Path(self.cache) / parsecache.FILE_NAME
        for target in (db, Path(self.cache)):
            with self.subTest(target.name):
                mode = target.stat().st_mode
                target.chmod(mode | 0o022)
                try:
                    records, parsed, err = self._scan(cache=self.cache)
                finally:
                    target.chmod(mode)
                self.assertEqual((records, parsed), (expected, SOURCES))
                self.assertIn("could be written by another user", err)
                self.assertIn("parsing every file", err)

    def test_a_cache_made_where_new_files_are_group_writable_is_used(self):
        # umask 002, the default where each user has a group of their own.
        old = os.umask(0o002)
        try:
            first, parsed, err = self._scan(cache=self.cache)
            self.assertEqual((parsed, err), (SOURCES, ""))
            again, parsed, err = self._scan(cache=self.cache)
        finally:
            os.umask(old)
        self.assertEqual((again, parsed, err), (first, set(), ""))

    def test_a_new_cache_another_scan_is_reading_is_used(self):
        # Two scans that open a new cache at once: the other has made it and is reading it.
        import threading

        expected, _parsed, _err = self._scan()
        os.makedirs(self.cache, mode=0o700)
        other = sqlite3.connect(os.path.join(self.cache, parsecache.FILE_NAME), check_same_thread=False,
                                isolation_level=None)
        other.execute("BEGIN")
        other.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        timer = threading.Timer(0.3, other.execute, args=("COMMIT",))
        timer.start()
        try:
            records, parsed, err = self._scan(cache=self.cache)
        finally:
            timer.join()
            other.close()
        self.assertEqual((records, parsed, err), (expected, SOURCES, ""))
        self.assertEqual(self._rows(), len(SOURCES))

    def test_a_cache_another_user_owns_is_not_read(self):
        expected, _parsed, _err = self._scan()
        self._scan(cache=self.cache)
        with patch("os.getuid", return_value=os.getuid() + 1):
            records, parsed, err = self._scan(cache=self.cache)
        self.assertEqual((records, parsed), (expected, SOURCES))
        self.assertIn("could be written by another user", err)

    def test_a_cache_that_cannot_keep_records_or_be_made_leaves_the_scan_as_it_would_be(self):
        expected, _parsed, _err = self._scan()
        with patch.object(parsecache.ParseCache, "put", side_effect=parsecache.CacheUnusable("disk full")):
            records, parsed, err = self._scan(cache=self.cache)
        self.assertEqual((records, parsed), (expected, SOURCES))
        self.assertIn("disk full); this scan's records are not kept", err)
        not_a_directory = self.tmp / "a-file"
        not_a_directory.write_text("x", encoding="utf-8")
        records, parsed, err = self._scan(cache=str(not_a_directory))
        self.assertEqual((records, parsed), (expected, SOURCES))
        self.assertIn("the parse cache is not used", err)

    def test_the_flag_names_the_cache_before_the_environment_and_a_config_file_names_none(self):
        config = self.tmp / "config.yaml"
        config.write_text(f"scan:\n  parseCache: {self.tmp / 'from-config'}\n  parse_cache: {self.tmp / 'from-config'}\n",
                          encoding="utf-8")
        with patch.dict(os.environ, {"SKYHOOK_PARSE_CACHE": str(self.tmp / "from-the-environment")}):
            self._scan(cache=self.cache, config=str(config))
        self.assertEqual(self._rows(), len(SOURCES))
        self.assertFalse((self.tmp / "from-the-environment").exists())
        self.assertEqual(parsecache.cache_dir(load_config(self.root, str(config))), "")
        self.assertFalse((self.tmp / "from-config").exists())

    def test_a_damaged_cache_is_said_so_and_its_files_parsed(self):
        expected, _parsed, _err = self._scan()
        self._scan(cache=self.cache)
        db = Path(self.cache) / parsecache.FILE_NAME
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE records SET record = x'789c03000000000001' WHERE rowid = (SELECT MIN(rowid) FROM records)")
        conn.commit()
        conn.close()
        records, parsed, err = self._scan(cache=self.cache)
        self.assertEqual((records, parsed), (expected, SOURCES))
        self.assertIn("a record cannot be read", err)
        for name in os.listdir(self.cache):
            os.remove(os.path.join(self.cache, name))
        db.write_bytes(b"not a database, and longer than its header" * 4)
        records, parsed, err = self._scan(cache=self.cache)
        self.assertEqual((records, parsed), (expected, SOURCES))
        self.assertIn("the parse cache is not used", err)

    def test_a_record_no_scan_has_used_for_thirty_days_is_dropped(self):
        self._scan(cache=self.cache)
        conn = sqlite3.connect(os.path.join(self.cache, parsecache.FILE_NAME))
        stale = int(time.time()) - parsecache.KEEP_SECONDS - 60
        conn.execute("UPDATE records SET used = ?", (stale,))
        conn.execute("INSERT INTO records(key, record, used) VALUES('of a file long gone', x'00', ?)", (stale,))
        conn.commit()
        conn.close()
        tax = self.root / "billing" / "tax.py"
        tax.write_text(tax.read_text() + "\n# a change, so that the scan keeps a record\n", encoding="utf-8")
        self._scan(cache=self.cache)
        conn = sqlite3.connect(os.path.join(self.cache, parsecache.FILE_NAME))
        try:
            keys = [key for (key,) in conn.execute("SELECT key FROM records")]
        finally:
            conn.close()
        # tax.py as it was and the file long gone are dropped; what this scan used is kept.
        self.assertNotIn("of a file long gone", keys)
        self.assertEqual(len(keys), len(SOURCES))
        self.assertEqual(self._scan(cache=self.cache)[1], set())

    def test_init_keeps_its_parses_where_it_is_told_and_otherwise_where_the_environment_says(self):
        def init(*flags):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["init", "--repo", str(self.root), *flags]), 0)

        init("--parse-cache", self.cache)
        self.assertEqual(self._rows(), len(SOURCES))
        other = str(self.tmp / "from-the-environment")
        with patch.dict(os.environ, {"SKYHOOK_PARSE_CACHE": other}):
            init()
        self.assertTrue((Path(other) / parsecache.FILE_NAME).is_file())
        self.assertTrue((self.root / ".skyhook" / "graph.db").is_file())

    def test_without_a_cache_nothing_is_kept(self):
        self._scan()
        self.assertFalse(os.path.exists(self.cache))


if __name__ == "__main__":
    unittest.main()
