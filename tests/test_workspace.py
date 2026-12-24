import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from skyhook import astextract, grammars
from skyhook.cli import main

try:
    import mcp  # noqa: F401

    _HAS_MCP = True
except Exception:
    _HAS_MCP = False


def _has_python():
    return grammars.get_language("Python", "") is not None


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout


def _repo(root: Path, adopt: bool = True) -> None:
    """A committed repo. ``adopt`` runs `skyhook init` and commits `.skyhook/`."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init")
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    (root / "src" / "billing").mkdir(parents=True)
    (root / "src" / "billing" / "invoice_service.py").write_text(
        "class InvoiceService:\n    def total(self, amount):\n        return amount\n", encoding="utf-8"
    )
    if adopt:
        with redirect_stdout(io.StringIO()):
            assert main(["init", "--repo", str(root), "--provider", "static"]) == 0
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")


def _route(root: Path, task: str) -> dict:
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        rc = main(["route", "--repo", str(root), "--task", task, "--format", "json"])
    assert rc == 0, rc
    return json.loads(out.getvalue())


def _query(root: Path, kind: str, arg: str, *flags: str):
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        assert main(["graph", "query", "--repo", str(root), kind, arg, "--json", *flags]) == 0
    return json.loads(out.getvalue())


@unittest.skipUnless(_has_python(), "python grammar not installed")
class GraphFreshnessTests(unittest.TestCase):
    """graph.db is built once per worktree. It must follow the files after that."""

    def test_route_names_a_file_added_after_the_graph_was_built(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            _route(root, "Fix InvoiceService totals")  # graph exists from init; warm it up
            (root / "src" / "ledger").mkdir()
            (root / "src" / "ledger" / "refund_reconciler.py").write_text(
                "class RefundReconciler:\n    def reconcile(self, refund):\n        return refund\n", encoding="utf-8"
            )

            targets = _route(root, "RefundReconciler double-counts partial refunds")["likelyEditTargets"]

            self.assertTrue(targets, "route returned no edit targets")
            self.assertEqual(targets[0], "src/ledger/refund_reconciler.py")

    def test_edits_and_deletions_reach_graph_queries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            self.assertEqual(_query(root, "defs", "void_invoice"), [])
            service = root / "src" / "billing" / "invoice_service.py"
            service.write_text(
                service.read_text() + "\n    def void_invoice(self, invoice):\n        return self.total(0)\n",
                encoding="utf-8",
            )

            defs = _query(root, "defs", "void_invoice")
            self.assertEqual([d["path"] for d in defs], ["src/billing/invoice_service.py"])
            self.assertIn("void_invoice", {c["name"] for c in _query(root, "callers", "total")})

            service.unlink()
            self.assertEqual(_query(root, "defs", "InvoiceService"), [])
            self.assertFalse(_query(root, "exists", "src/billing/invoice_service.py")["exists"])

    def test_an_unchanged_repo_is_not_parsed_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            _route(root, "Fix InvoiceService totals")
            parsed = []
            real = astextract.extract_file

            def spy(path, language, source, topics=None, **options):
                parsed.append(path)
                return real(path, language, source, topics, **options)

            with patch.object(astextract, "extract_file", side_effect=spy):
                _route(root, "Fix InvoiceService totals")
                _query(root, "defs", "InvoiceService")

            self.assertEqual(parsed, [])

    def test_only_the_changed_file_is_parsed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            (root / "src" / "billing" / "tax.py").write_text("def vat(amount):\n    return amount\n", encoding="utf-8")
            _query(root, "defs", "vat")
            (root / "src" / "billing" / "tax.py").write_text("def vat(amount):\n    return amount * 2\n", encoding="utf-8")
            parsed = []
            real = astextract.extract_file

            def spy(path, language, source, topics=None, **options):
                parsed.append(path)
                return real(path, language, source, topics, **options)

            with patch.object(astextract, "extract_file", side_effect=spy):
                _query(root, "defs", "vat")

            self.assertEqual(parsed, ["src/billing/tax.py"])

    def test_no_refresh_answers_from_the_graph_as_built_without_looking_at_the_files(self):
        from skyhook import scanner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            service = root / "src" / "billing" / "invoice_service.py"
            service.write_text(service.read_text() + "\n    def void_invoice(self):\n        return 0\n", encoding="utf-8")
            with patch.object(scanner, "_git_paths", side_effect=AssertionError("listed the files")):
                self.assertEqual(_query(root, "defs", "void_invoice", "--no-refresh"), [])
                self.assertEqual([d["path"] for d in _query(root, "defs", "InvoiceService", "--no-refresh")],
                                 ["src/billing/invoice_service.py"])
            # Without it the edit is seen.
            self.assertEqual([d["path"] for d in _query(root, "defs", "void_invoice")], ["src/billing/invoice_service.py"])

    def test_no_refresh_routes_and_counts_from_the_graph_as_built(self):
        from skyhook import scanner

        def stats(*flags):
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["graph", "stats", "--repo", str(root), "--json", *flags]), 0)
            return json.loads(out.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            built = stats()
            service = root / "src" / "billing" / "invoice_service.py"
            service.write_text(service.read_text() + "\n    def void_invoice(self):\n        return 0\n", encoding="utf-8")
            err, out = io.StringIO(), io.StringIO()
            with patch.object(scanner, "_git_paths", side_effect=AssertionError("listed the files")):
                self.assertEqual(stats("--no-refresh"), built)
                with redirect_stdout(out), redirect_stderr(err):
                    rc = main(["route", "--repo", str(root), "--task", "Void an invoice in InvoiceService",
                               "--format", "json", "--no-refresh"])
            self.assertEqual(rc, 0)
            self.assertNotIn("graph unavailable", err.getvalue())
            self.assertIn("src/billing/invoice_service.py", json.loads(out.getvalue())["likelyEditTargets"])
            self.assertEqual(stats()["symbols"], built["symbols"] + 1)

    def test_route_reports_the_share_of_resolved_calls_that_are_precise(self):
        from skyhook.graphstore import GraphStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            (root / "src" / "billing" / "runner.py").write_text(
                "from src.billing.invoice_service import InvoiceService\n\n"
                "def helper():\n    return 1\n\n"
                "def run():\n    helper()\n    mystery()\n    return InvoiceService().total(helper())\n",
                encoding="utf-8")
            coverage = _route(root, "Fix InvoiceService totals")["graphCoverage"]
            store = GraphStore(str(root / ".skyhook" / "graph.db"), read_only=True)
            try:
                rows = store.conn.execute("SELECT resolution, resolved_symbol_id FROM calls WHERE kind='call'").fetchall()
            finally:
                store.close()
            resolved = sum(1 for _res, target in rows if target is not None)
            precise = sum(1 for res, _target in rows if res in {"scip", "same_file", "qualified", "imported", "same_package"})
            self.assertGreater(resolved, 0)
            self.assertEqual(coverage["precisionOfResolvedPct"], round(100 * precise / resolved, 1))

    def test_no_refresh_still_builds_a_graph_that_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root, adopt=False)
            self.assertEqual([d["path"] for d in _query(root, "defs", "InvoiceService", "--no-refresh")],
                             ["src/billing/invoice_service.py"])

    def test_an_exclude_added_after_the_graph_was_built_drops_what_it_excludes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            self.assertTrue(_query(root, "defs", "InvoiceService"))
            config = root / ".skyhook" / "config.yaml"
            before = config.read_text(encoding="utf-8") if config.exists() else ""
            self.assertNotIn("scan:", before)
            config.write_text(before + "\nscan:\n  exclude:\n    - src/billing\n", encoding="utf-8")
            self.assertEqual(_query(root, "defs", "InvoiceService"), [])

    def test_sqlite_side_files_never_show_as_untracked(self):
        # While sqlite writes graph.db it keeps graph.db-journal beside it. An adopted
        # repo's committed .skyhook/.gitignore lists only graph.db, so a `git status`
        # during a refresh would report the journal and trip clean-tree gates.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root)
            (root / ".skyhook" / "graph.db").unlink()
            _query(root, "defs", "InvoiceService")
            (root / ".skyhook" / "graph.db-journal").write_text("", encoding="utf-8")

            self.assertEqual(_git(root, "status", "--porcelain").strip(), "")


@unittest.skipUnless(_has_python(), "python grammar not installed")
class OlderGraphTests(unittest.TestCase):
    """`--no-rebuild`: a graph of an older schema this Skyhook reads is used as it was built."""

    def _map(self, tmp: Path):
        """A checkout and a map of it kept outside it, as a tool that keeps maps builds one."""
        tree, out = tmp / "tree", tmp / "map"
        _repo(tree, adopt=False)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["init", "--repo", str(tree), "--output-dir", str(out), "--provider", "static"]), 0)
        return tree, out

    def _age(self, db: Path, version: int, without: str = "") -> None:
        """Make ``db`` look built by an older Skyhook: its schema, and ``symbols`` ``without`` a column added since."""
        import sqlite3

        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE meta SET value=? WHERE key='schemaVersion'", (str(version),))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('builtBy', 'an older Skyhook')")
        if without:
            conn.execute(f"ALTER TABLE symbols DROP COLUMN {without}")
        conn.commit()
        conn.close()

    def _meta(self, db: Path) -> dict:
        import sqlite3

        conn = sqlite3.connect(str(db))
        try:
            return dict(conn.execute("SELECT key, value FROM meta").fetchall())
        finally:
            conn.close()

    def _run(self, *argv: str):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    @unittest.skipUnless(_has_python(), "tree-sitter-python not installed")
    def test_queries_read_a_graph_of_an_older_schema_it_reads_as_it_is(self):
        from skyhook.graphstore import SCHEMA_VERSION

        with tempfile.TemporaryDirectory() as tmp, patch("skyhook.graphstore.READS_FROM", SCHEMA_VERSION - 1):
            tree, out = self._map(Path(tmp))
            db = out / "graph.db"
            self._age(db, SCHEMA_VERSION - 1)
            rc, printed, _ = self._run("graph", "query", "defs", "InvoiceService", "--repo", str(tree),
                                       "--output-dir", str(out), "--json", "--no-rebuild")
            self.assertEqual(rc, 0)
            self.assertIn("invoice_service.py", printed)
            rc, printed, _ = self._run("route", "--repo", str(tree), "--output-dir", str(out), "--format", "json",
                                       "--task", "change the invoice total", "--no-rebuild")
            self.assertEqual(rc, 0)
            self.assertIn("invoice_service.py", printed)
            meta = self._meta(db)
            self.assertEqual((meta["schemaVersion"], meta.get("builtBy")), (str(SCHEMA_VERSION - 1), "an older Skyhook"))
            # Without it, the graph is rebuilt in this Skyhook's schema, as before.
            rc, _, _ = self._run("graph", "query", "defs", "InvoiceService", "--repo", str(tree), "--output-dir", str(out))
            self.assertEqual(rc, 0)
            meta = self._meta(db)
            self.assertEqual((meta["schemaVersion"], meta.get("builtBy")), (str(SCHEMA_VERSION), None))

    @unittest.skipUnless(_has_python(), "tree-sitter-python not installed")
    @unittest.skipUnless(_has_python(), "tree-sitter-python not installed")
    def test_a_graph_built_in_schema_12_is_read_as_built(self):
        # Schema 13 added symbols.arity_min, nullable: a graph built in 12 is read without a rebuild.
        import sqlite3

        from skyhook.graphstore import READS_FROM, SCHEMA_VERSION

        self.assertEqual((READS_FROM, SCHEMA_VERSION), (12, 13))
        with tempfile.TemporaryDirectory() as tmp:
            tree, out = self._map(Path(tmp))
            self._age(out / "graph.db", 12, without="arity_min")
            rc, printed, err = self._run("graph", "query", "defs", "InvoiceService", "--repo", str(tree),
                                         "--output-dir", str(out), "--json", "--no-rebuild")
            self.assertEqual(rc, 0, err)
            self.assertIn("invoice_service.py", printed)
            meta = self._meta(out / "graph.db")
            self.assertEqual((meta["schemaVersion"], meta.get("builtBy")), ("12", "an older Skyhook"))
            conn = sqlite3.connect(str(out / "graph.db"))
            try:
                self.assertIn("arity_min", {row[1] for row in conn.execute("PRAGMA table_info(symbols)")})
            finally:
                conn.close()

    def test_two_readers_bring_an_older_graph_up_to_date_at_once_and_neither_fails(self):
        import sqlite3
        import threading

        from skyhook.graphstore import SCHEMA_VERSION, GraphStore

        with tempfile.TemporaryDirectory() as tmp, patch("skyhook.graphstore.READS_FROM", SCHEMA_VERSION - 1):
            _tree, out = self._map(Path(tmp))
            db = out / "graph.db"
            self._age(db, SCHEMA_VERSION - 1, without="receiver")
            # One reader is adding what the graph lacks while the other opens it.
            first = sqlite3.connect(str(db), isolation_level=None, check_same_thread=False)
            first.execute("BEGIN IMMEDIATE")
            first.execute("ALTER TABLE symbols ADD COLUMN receiver TEXT")
            done = threading.Timer(0.5, lambda: first.execute("COMMIT"))
            done.start()
            try:
                store = GraphStore(str(db), older=True)
                columns = [row[1] for row in store.conn.execute("PRAGMA table_info(symbols)")]
                store.close()
            finally:
                done.join()
                first.close()
            self.assertEqual(columns.count("receiver"), 1)
            self.assertEqual(self._meta(db)["schemaVersion"], str(SCHEMA_VERSION - 1))

    def test_impact_brings_a_copy_of_an_older_graph_up_to_date_with_what_changed_and_keeps_its_schema(self):
        import shutil
        import sqlite3

        from skyhook.graphstore import SCHEMA_VERSION

        with tempfile.TemporaryDirectory() as tmp, patch("skyhook.graphstore.READS_FROM", SCHEMA_VERSION - 1):
            tree, out = self._map(Path(tmp))
            self._age(out / "graph.db", SCHEMA_VERSION - 1, without="receiver")
            copy = Path(tmp) / "copy"
            copy.mkdir()
            shutil.copy(out / "graph.db", copy / "graph.db")
            (tree / "src" / "billing" / "invoice_service.py").write_text(
                "class InvoiceService:\n    def total(self, amount):\n        return amount + 1\n", encoding="utf-8")
            rc, printed, err = self._run("impact", "--repo", str(tree), "--output-dir", str(copy), "--json",
                                         "--no-rebuild")
            self.assertEqual(rc, 0, err)
            self.assertIn("total", {c["name"] for c in json.loads(printed)["changed"]})
            meta = self._meta(copy / "graph.db")
            self.assertEqual((meta["schemaVersion"], meta.get("builtBy")), (str(SCHEMA_VERSION - 1), "an older Skyhook"))
            conn = sqlite3.connect(str(copy / "graph.db"))
            try:  # the column it lacked is there now, for what the refresh wrote
                self.assertIn("receiver", {row[1] for row in conn.execute("PRAGMA table_info(symbols)")})
            finally:
                conn.close()

    @unittest.skipUnless(_has_python(), "tree-sitter-python not installed")
    def test_route_keeps_an_older_graph_it_generates_the_missing_map_for(self):
        import sqlite3

        from skyhook.graphstore import SCHEMA_VERSION

        with tempfile.TemporaryDirectory() as tmp, patch("skyhook.graphstore.READS_FROM", SCHEMA_VERSION - 1):
            tree, out = self._map(Path(tmp))
            db = out / "graph.db"
            self._age(db, SCHEMA_VERSION - 1)
            (out / "map.json").unlink()
            conn = sqlite3.connect(str(db))
            conn.execute("DELETE FROM meta WHERE key='staticMap'")  # built by `graph build`: no map kept with it
            conn.commit()
            conn.close()
            rc, printed, _ = self._run("route", "--repo", str(tree), "--output-dir", str(out), "--format", "json",
                                       "--task", "change the invoice total", "--no-rebuild")
            self.assertEqual(rc, 0)
            self.assertIn("invoice_service.py", printed)
            meta = self._meta(db)
            self.assertEqual((meta["schemaVersion"], meta.get("builtBy")), (str(SCHEMA_VERSION - 1), "an older Skyhook"))
            self.assertIn("staticMap", meta)

    def test_a_graph_of_a_schema_it_does_not_read_is_an_error_and_left_as_it_is(self):
        from skyhook.graphstore import READS_FROM, SCHEMA_VERSION

        with tempfile.TemporaryDirectory() as tmp:
            tree, out = self._map(Path(tmp))
            db = out / "graph.db"
            self._age(db, READS_FROM - 1)
            rc, _, err = self._run("graph", "query", "defs", "InvoiceService", "--repo", str(tree),
                                   "--output-dir", str(out), "--no-rebuild")
            self.assertEqual(rc, 2)
            self.assertIn(f"graph schema {READS_FROM - 1}", err)
            self.assertEqual(self._meta(db).get("builtBy"), "an older Skyhook")
            self._age(db, SCHEMA_VERSION + 1)  # written by a newer Skyhook
            rc, _, err = self._run("graph", "query", "defs", "InvoiceService", "--repo", str(tree),
                                   "--output-dir", str(out), "--no-rebuild")
            self.assertEqual(rc, 2)
            self.assertIn(f"graph schema {SCHEMA_VERSION + 1}", err)
            rc, _, err = self._run("graph", "query", "defs", "InvoiceService", "--repo", str(tree),
                                   "--output-dir", str(Path(tmp) / "none"), "--no-rebuild")
            self.assertEqual(rc, 2)  # no graph at all: nothing is built either
            self.assertFalse((Path(tmp) / "none" / "graph.db").exists())


class MapFallbackTests(unittest.TestCase):
    """A repo may keep map.json out of git. Route must still work from the graph."""

    def test_cli_route_works_without_a_committed_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root, adopt=False)

            pack = _route(root, "Fix InvoiceService totals")

            self.assertEqual(pack["likelyEditTargets"][0], "src/billing/invoice_service.py")
            self.assertEqual(_git(root, "status", "--porcelain").strip(), "")

    def test_open_workspace_returns_a_map_and_a_fresh_graph(self):
        from skyhook.route import build_route
        from skyhook.workspace import open_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root, adopt=False)
            workspace = open_workspace(root)
            try:
                self.assertEqual(workspace.map_source, "generated")
                pack = build_route(workspace.map, "Fix InvoiceService totals", graph=workspace.graph)
                self.assertEqual(pack["likelyEditTargets"][0], "src/billing/invoice_service.py")
            finally:
                workspace.close()

            _repo_map = root / ".skyhook" / "map.json"
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["init", "--repo", str(root), "--provider", "static"]), 0)
            self.assertTrue(_repo_map.exists())
            workspace = open_workspace(root)
            try:
                self.assertEqual(workspace.map_source, "committed")
            finally:
                workspace.close()

    @unittest.skipUnless(_HAS_MCP and sys.version_info >= (3, 10), "mcp extra not installed / py<3.10")
    def test_mcp_route_works_without_a_committed_map_and_sees_new_files(self):
        import asyncio

        from skyhook.mcp_server import build_server
        from skyhook.workspace import live_graph

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root, adopt=False)
            live = live_graph(root, refresh_interval=0)
            server = build_server(live)

            async def targets(task):
                res = await server.call_tool("route", {"task": task})
                content = res[0] if isinstance(res, tuple) else res
                pack = json.loads(content[0].text)
                self.assertNotIn("error", pack)
                return [entry.split(" ", 1)[0].split(":", 1)[0] for entry in pack["startHere"]]

            try:
                self.assertEqual(asyncio.run(targets("Fix InvoiceService totals"))[0], "src/billing/invoice_service.py")
                (root / "src" / "billing" / "refund_reconciler.py").write_text(
                    "class RefundReconciler:\n    def reconcile(self, refund):\n        return refund\n", encoding="utf-8"
                )
                self.assertEqual(
                    asyncio.run(targets("RefundReconciler double-counts partial refunds"))[0],
                    "src/billing/refund_reconciler.py",
                )
            finally:
                live.close()


class RouteScoringCostTests(unittest.TestCase):
    def test_the_task_is_analysed_once_not_once_per_map_item(self):
        # A caller may route a whole prompt (tens of KB). Re-normalising the task
        # for each of ~1,600 map items made one route take seven seconds.
        import skyhook.route as route_mod

        data = {
            "codeAreas": [{"id": "src", "name": "src", "paths": ["src"]}],
            "docs": [{"path": f"docs/d{i}.md", "kind": "design", "title": f"Design {i}"} for i in range(40)],
            "architecture": [],
            "symbols": [{"name": f"Handler{i}", "kind": "service", "path": f"src/h{i}.py", "areaId": "src"} for i in range(1000)],
            "tests": [{"path": f"tests/test_h{i}.py"} for i in range(500)],
            "orientation": {},
        }
        calls = {"fragments": 0}
        real = route_mod._path_fragments

        def counting(task):
            calls["fragments"] += 1
            return real(task)

        with patch.object(route_mod, "_path_fragments", side_effect=counting):
            route_mod.build_route(data, "Fix src/h7.py Handler7 retries. " * 200)

        self.assertLessEqual(calls["fragments"], 10)


if __name__ == "__main__":
    unittest.main()
