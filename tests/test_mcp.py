import asyncio
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from skyhook import grammars
from skyhook.config import default_config
from skyhook.graphstore import GraphStore
from skyhook.resolve import resolve_calls
from skyhook.scanner import scan_repo

try:
    import mcp  # noqa: F401

    _HAS_MCP = True
except Exception:
    _HAS_MCP = False


def _has_python():
    return grammars.get_language("Python", "") is not None


@unittest.skipUnless(_HAS_MCP and sys.version_info >= (3, 10), "mcp extra not installed / py<3.10")
@unittest.skipUnless(_has_python(), "python grammar not installed")
class McpServerTests(unittest.TestCase):
    def _store(self, tmp):
        root = Path(tmp)
        subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (root / "a.py").write_text("def helper(x):\n    return x\n\ndef foo(x):\n    return helper(x)\n", encoding="utf-8")
        store = GraphStore(":memory:")
        store.build(scan_repo(root, default_config()))
        resolve_calls(store)
        return store

    def test_a_client_sees_only_the_core_tools_by_default(self):
        from skyhook.mcp_server import CORE_TOOLS, build_server

        with tempfile.TemporaryDirectory() as tmp:
            server = build_server(self._store(tmp))

            async def run():
                return {t.name for t in await server.list_tools()}

            self.assertEqual(asyncio.run(run()), set(CORE_TOOLS))

    def test_tools_register_and_query(self):
        from skyhook.mcp_server import build_server

        with tempfile.TemporaryDirectory() as tmp:
            server = build_server(self._store(tmp), tools="all")

            async def run():
                tools = {t.name for t in await server.list_tools()}
                self.assertIn("callers_of", tools)
                self.assertIn("blast_radius", tools)
                self.assertIn("file_exists", tools)
                self.assertIn("route", tools)
                res = await server.call_tool("callers_of", {"name": "helper"})
                content = res[0] if isinstance(res, tuple) else res
                callers = json.loads(content[0].text)
                self.assertEqual(callers["total"], 1)
                self.assertIn("foo", {c["name"] for c in callers["callers"]})

            asyncio.run(run())

    def test_route_tool_without_map_errors(self):
        from skyhook.mcp_server import build_server

        with tempfile.TemporaryDirectory() as tmp:
            server = build_server(self._store(tmp))  # no map_data

            async def run():
                res = await server.call_tool("route", {"task": "fix the helper"})
                content = res[0] if isinstance(res, tuple) else res
                pack = json.loads(content[0].text)
                self.assertIn("error", pack)
                self.assertIn("skyhook init", pack["error"])

            asyncio.run(run())

    def test_route_tool_with_map_returns_pack(self):
        from skyhook.mcp_server import build_server

        with tempfile.TemporaryDirectory() as tmp:
            map_data = {"codeAreas": [], "docs": [], "architecture": [],
                        "symbols": [], "tests": [], "orientation": {}}
            server = build_server(self._store(tmp), map_data=map_data)

            async def run():
                res = await server.call_tool(
                    "route", {"task": "fix the helper", "profile": "bug_hunt"})
                content = res[0] if isinstance(res, tuple) else res
                pack = json.loads(content[0].text)
                self.assertEqual(pack["task"], "fix the helper")
                self.assertEqual(pack["profile"], "bug_hunt")
                self.assertTrue(pack["startHere"][0].startswith("a.py:"), pack)

            asyncio.run(run())


    def _db(self, tmp) -> Path:
        from skyhook.graphstore import build_graph

        root = Path(tmp)
        subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (root / "a.py").write_text("def helper(x):\n    return x\n\ndef foo(x):\n    return helper(x)\n", encoding="utf-8")
        db = root / ".skyhook" / "graph.db"
        build_graph(scan_repo(root, default_config()), db, full=True, export_json=False)
        return db

    def test_lists_tools_while_the_graph_is_still_building(self):
        from skyhook.mcp_server import LazyGraphStore, build_server

        with tempfile.TemporaryDirectory() as tmp:
            db = self._db(tmp)
            release = threading.Event()
            built = []

            def ensure():
                release.wait(timeout=30)
                built.append(True)
                return db

            lazy = LazyGraphStore(ensure)
            server = build_server(lazy)
            lazy.start()

            async def run():
                try:
                    tools = {t.name for t in await server.list_tools()}
                    self.assertIn("route", tools)
                    self.assertEqual(built, [], "listing tools must not wait for the graph build")
                finally:
                    release.set()
                res = await server.call_tool("callers_of", {"name": "helper"})
                content = res[0] if isinstance(res, tuple) else res
                self.assertIn("foo", {c["name"] for c in json.loads(content[0].text)["callers"]})
                self.assertEqual(built, [True])

            asyncio.run(run())

    def test_failed_graph_build_is_reported_by_the_tool_call(self):
        from skyhook.mcp_server import LazyGraphStore

        def ensure():
            raise OSError("disk full")

        lazy = LazyGraphStore(ensure)
        with self.assertRaisesRegex(RuntimeError, "graph build failed: disk full"):
            lazy.callers_of("helper")


if __name__ == "__main__":
    unittest.main()
