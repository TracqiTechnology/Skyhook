import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skyhook import grammars
from skyhook.config import default_config
from skyhook.graphstore import GraphStore
from skyhook.resolve import resolve_calls
from skyhook.scanner import scan_repo


def _has_python():
    return grammars.get_language("Python", "") is not None


def _make_repo(tmp: str) -> Path:
    root = Path(tmp)
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (root / "pkg").mkdir()
    (root / "pkg" / "a.py").write_text(
        "def helper(x):\n    return x + 1\n\ndef foo(x):\n    return helper(x)\n", encoding="utf-8"
    )
    (root / "pkg" / "b.py").write_text(
        "from pkg.a import foo\n\ndef run():\n    return foo(2)\n", encoding="utf-8"
    )
    return root


@unittest.skipUnless(_has_python(), "python grammar not installed")
class GraphStoreTests(unittest.TestCase):
    def _scan(self, root):
        return scan_repo(root, default_config())

    def test_build_query_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            scan = self._scan(root)
            store = GraphStore(":memory:")
            summary = store.build(scan)
            self.assertGreaterEqual(summary["symbols"], 3)
            self.assertTrue(store.file_exists("pkg/a.py"))
            self.assertFalse(store.file_exists("pkg/nope.py"))
            self.assertTrue(any(s["name"] == "helper" for s in store.find_symbol("helper")))
            self.assertEqual(
                {s["name"] for s in store.symbols_in_file("pkg/a.py")}, {"helper", "foo"}
            )

    def test_build_creates_missing_parent_dir(self):
        # Fresh worktree scenario: .skyhook/ does not exist yet. build_graph
        # must create it rather than crash on sqlite3.connect (the shell/Codex
        # `skyhook graph build` path, which — unlike `skyhook mcp` — never
        # mkdir'd the output dir before opening the db).
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            scan = self._scan(root)
            from skyhook.graphstore import build_graph

            db = root / ".skyhook" / "graph.db"
            self.assertFalse(db.parent.exists())
            build_graph(scan, db)  # must not raise
            self.assertTrue(db.exists())
            self.assertTrue(db.with_suffix(".json").exists())

    def test_build_can_skip_json_export(self):
        # Transient builds (mcp / query self-bootstrap) only need graph.db to
        # serve queries; graph.json is a commit-artifact and must NOT be written
        # into a worktree that has not adopted Skyhook (would dirty the tree).
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            scan = self._scan(root)
            from skyhook.graphstore import build_graph

            db = root / ".skyhook" / "graph.db"
            build_graph(scan, db, export_json=False)
            self.assertTrue(db.exists())
            self.assertFalse(db.with_suffix(".json").exists())

    def test_incremental_skips_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            scan = self._scan(root)
            store = GraphStore(":memory:")
            store.build(scan)
            second = store.build(self._scan(root))
            self.assertEqual(second["files"], 0)
            self.assertGreater(second["skipped"], 0)

    def test_export_is_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            store = GraphStore(":memory:")
            store.build(self._scan(root))
            d1 = store.digest()
            store2 = GraphStore(":memory:")
            store2.build(self._scan(root))
            self.assertEqual(d1, store2.digest())

    def test_resolution_and_callers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            store = GraphStore(":memory:")
            store.build(self._scan(root))
            res = resolve_calls(store)
            self.assertGreaterEqual(res["resolved"], 2)  # helper<-foo, foo<-run
            callers = {c["name"] for c in store.callers_of("helper")}
            self.assertIn("foo", callers)
            callees = {c["name"] for c in store.callees_of("foo")}
            self.assertIn("helper", callees)
            blast = store.blast_radius("pkg/a.py", depth=3)
            # Every edge in this fixture resolves precisely, so the blanket
            # approximate flag is gone.
            self.assertFalse(blast["approximate"])
            impacted = {i["name"] for i in blast["impacted"]}
            self.assertIn("run", impacted)  # run -> foo -> helper (transitive)

    def _indexes(self, conn):
        return sorted(tuple(row) for row in conn.execute("SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index'"))

    def test_a_build_into_an_empty_graph_ends_with_every_index_and_the_rows_an_existing_one_gets(self):
        import sqlite3

        from skyhook.graphstore import _SCHEMA

        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            scan = self._scan(root)
            fresh = GraphStore(str(Path(tmp) / "fresh.db"))
            fresh.build(scan, full=True)
            # The same scan built over a graph that already has rows, which keeps its indexes throughout.
            again = GraphStore(str(Path(tmp) / "again.db"))
            again.build(scan, full=True)
            again.build(scan, full=True)
            wanted = sqlite3.connect(":memory:")
            wanted.executescript(_SCHEMA)
            self.assertEqual(self._indexes(fresh.conn), self._indexes(wanted))
            self.assertGreater(len(self._indexes(wanted)), 10)
            views = {  # each table's rows, with the files and symbols they point at by name
                "files": "SELECT path, language, content_hash, is_test, package FROM files",
                "symbols": "SELECT f.path, s.symbol_uid, s.name, s.kind, s.structural_kind, s.scope, s.start_line,"
                           " s.end_line, s.signature FROM symbols s JOIN files f ON f.id=s.file_id",
                "calls": "SELECT f.path, s.symbol_uid, c.callee_name, c.qualifier, c.line, c.kind, c.role FROM calls c"
                         " JOIN files f ON f.id=c.src_file_id LEFT JOIN symbols s ON s.id=c.src_symbol_id",
                "imports": "SELECT f.path, i.target, i.line, i.opens FROM imports i JOIN files f ON f.id=i.file_id",
                "terms": "SELECT f.path, u.start_line, u.end_line, u.length, t.term, t.tf FROM terms t"
                         " JOIN term_units u ON u.id=t.unit_id JOIN files f ON f.id=u.file_id",
            }
            for table, view in views.items():
                rows = lambda store: sorted(tuple(r) for r in store.conn.execute(view))
                self.assertEqual(rows(fresh), rows(again), table)
                self.assertTrue(rows(fresh), table)
            self.assertGreater(fresh.stats()["calls"], 0)
            fresh.close()
            again.close()

    def test_a_build_into_an_empty_graph_that_fails_keeps_every_index(self):
        import sqlite3

        from skyhook.graphstore import _SCHEMA

        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            scan = self._scan(root)
            store = GraphStore(str(Path(tmp) / "graph.db"))
            with patch.object(GraphStore, "_prune_unbound_refs", side_effect=RuntimeError("disk full")):
                with self.assertRaises(RuntimeError):
                    store.build(scan, full=True)
            store.close()
            reopened = sqlite3.connect(str(Path(tmp) / "graph.db"))
            wanted = sqlite3.connect(":memory:")
            wanted.executescript(_SCHEMA)
            self.assertEqual(self._indexes(reopened), self._indexes(wanted))
            self.assertEqual(reopened.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)

    def test_resolving_ends_with_every_index_and_a_resolve_that_fails_changes_nothing(self):
        import sqlite3

        from skyhook import links
        from skyhook.graphstore import _SCHEMA

        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            db = str(Path(tmp) / "graph.db")
            wanted = sqlite3.connect(":memory:")
            wanted.executescript(_SCHEMA)
            store = GraphStore(db)
            store.build(self._scan(root), full=True)
            resolve_calls(store)
            self.assertEqual(self._indexes(store.conn), self._indexes(wanted))
            before = sorted(tuple(r) for r in store.conn.execute("SELECT id, resolved_symbol_id, resolution FROM calls"))
            self.assertTrue(any(r[1] is not None for r in before))
            with patch.object(links, "compute", side_effect=RuntimeError("disk full")):
                with self.assertRaises(RuntimeError):
                    resolve_calls(store)
            store.close()
            reopened = sqlite3.connect(db)
            self.assertEqual(self._indexes(reopened), self._indexes(wanted))
            self.assertEqual(sorted(reopened.execute("SELECT id, resolved_symbol_id, resolution FROM calls")), before)

    def _while_another_writer_holds_the_lock(self, db, work):
        """Run ``work`` while another connection holds the write lock on ``db`` for 0.3 s."""
        import sqlite3
        import threading

        other = sqlite3.connect(db, check_same_thread=False, isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        other.execute("INSERT INTO meta(key, value) VALUES('other', 'writer')")
        timer = threading.Timer(0.3, other.execute, args=("COMMIT",))
        timer.start()
        try:
            return work()
        finally:
            timer.join()
            other.close()

    def test_a_build_into_an_empty_graph_waits_for_another_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            db = str(Path(tmp) / "graph.db")
            scan = self._scan(root)
            store = GraphStore(db)
            summary = self._while_another_writer_holds_the_lock(db, lambda: store.build(scan, full=True))
            self.assertGreater(summary["files"], 0)
            self.assertGreater(store.conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0], 0)
            store.close()

    def test_resolving_waits_for_another_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            db = str(Path(tmp) / "graph.db")
            store = GraphStore(db)
            store.build(self._scan(root), full=True)
            store.conn.commit()
            self._while_another_writer_holds_the_lock(db, lambda: resolve_calls(store))
            resolved = store.conn.execute("SELECT COUNT(*) FROM calls WHERE resolved_symbol_id IS NOT NULL")
            self.assertGreater(resolved.fetchone()[0], 0)
            store.close()

    def test_call_precision_counts_the_resolved_and_precise_calls_by_hand(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            (root / "pkg" / "c.py").write_text(
                "import os\n\ndef loose():\n    unknown_thing()\n    os.getcwd()\n    return helper()\n", encoding="utf-8")
            store = GraphStore(":memory:")
            store.build(self._scan(root))
            resolve_calls(store)
            rows = store.conn.execute("SELECT kind, resolution, resolved_symbol_id FROM calls").fetchall()
            resolved = sum(1 for kind, _res, target in rows if kind == "call" and target is not None)
            precise = sum(1 for kind, res, _target in rows
                          if kind == "call" and res in {"scip", "same_file", "qualified", "imported", "same_package"})
            self.assertGreater(len([r for r in rows if r[0] == "call" and r[2] is None]), 0)  # some calls stay unresolved
            self.assertGreater(precise, 0)
            self.assertEqual(store.call_precision(), (resolved, precise))
            self.assertEqual(store.call_precision(), (store.stats()["resolved_calls"], store.stats()["precise_calls"]))

    def test_graded_resolution_surface(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            store = GraphStore(":memory:")
            store.build(self._scan(root))
            resolve_calls(store)

            # callers/callees rows carry a resolution grade; precise stages
            # clear the approximate flag.
            callers = store.callers_of("helper")
            self.assertTrue(callers)
            for row in callers:
                self.assertIn("resolution", row)
            foo_edge = next(c for c in callers if c["name"] == "foo")
            self.assertEqual(foo_edge["resolution"], "same_file")
            self.assertFalse(foo_edge["approximate"])

            # stats breaks resolution down by stage.
            stats = store.stats()
            self.assertIn("byResolution", stats)
            self.assertGreaterEqual(stats["precise_calls"], 1)

            # blast radius reports the precise/heuristic edge split.
            blast = store.blast_radius("pkg/a.py", depth=3)
            self.assertIn("resolutionSummary", blast)
            self.assertGreaterEqual(blast["resolutionSummary"]["preciseEdges"], 1)

            # export carries qualifiers; the digest ignores resolutionSummary.
            export = store.export_dict()
            self.assertIn("resolutionSummary", export)
            digest_before = store.digest()
            store.conn.execute("UPDATE calls SET resolution=NULL")
            store.conn.commit()
            self.assertEqual(store.digest(), digest_before)
            store.close()

    def test_schema_mismatch_resets_db_and_incremental_build_repopulates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            db = Path(tmp) / "graph.db"
            store = GraphStore(str(db))
            store.build(self._scan(root))
            self.assertGreater(store.stats()["symbols"], 0)
            # Simulate a db written by an older Skyhook.
            store.conn.execute("UPDATE meta SET value='0' WHERE key='schemaVersion'")
            store.conn.commit()
            store.close()

            # Reopening writeable must reset, and an *incremental* build must
            # still repopulate everything (empty files table -> nothing skipped).
            store = GraphStore(str(db))
            self.assertEqual(store.stats()["symbols"], 0)
            summary = store.build(self._scan(root), full=False)
            self.assertEqual(summary["skipped"], 0)
            self.assertGreater(store.stats()["symbols"], 0)
            store.close()

    def test_graph_db_version_reports_schema_version(self):
        from skyhook.graphstore import SCHEMA_VERSION, graph_db_version

        with tempfile.TemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            db = Path(tmp) / "graph.db"
            self.assertIsNone(graph_db_version(db))  # missing db
            store = GraphStore(str(db))
            store.build(self._scan(root))
            store.close()
            self.assertEqual(graph_db_version(db), str(SCHEMA_VERSION))


if __name__ == "__main__":
    unittest.main()
