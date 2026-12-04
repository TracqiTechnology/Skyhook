import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


# Claude Code rejects a tool result it estimates above MAX_MCP_OUTPUT_TOKENS and
# spills it to a file. Measured with the cap at 5,000: a 6,822-character result
# was accepted and a 10,798-character one rejected.
ACCEPTED_CHARS_AT_5000_TOKENS = 8000


def _large_repo(root: Path) -> None:
    """120 modules of sync handlers that all call one shared helper, plus one module
    with 150 functions: enough that every unbounded tool result runs to tens of KB."""
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    core = root / "src" / "core"
    core.mkdir(parents=True)
    (core / "sync_state.py").write_text("def record_sync_state(value):\n    return value\n", encoding="utf-8")
    handlers = root / "src" / "handlers"
    handlers.mkdir(parents=True)
    for index in range(120):
        body = "from src.core.sync_state import record_sync_state\n\n" + "".join(
            f"def handle_sync_state_{index}_{n}(payload):\n    return record_sync_state(payload)\n\n" for n in range(5)
        )
        (handlers / f"sync_state_handler_{index:03d}.py").write_text(body, encoding="utf-8")
    (core / "registry.py").write_text(
        "".join(f"def register_sync_state_{n}(entry):\n    return entry\n\n" for n in range(150)), encoding="utf-8"
    )


@unittest.skipUnless(_HAS_MCP and sys.version_info >= (3, 10), "mcp extra not installed / py<3.10")
@unittest.skipUnless(_has_python(), "python grammar not installed")
class McpResultBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        _large_repo(root)
        cls.store = GraphStore(":memory:")
        cls.store.build(scan_repo(root, default_config()))
        resolve_calls(cls.store)

    @classmethod
    def tearDownClass(cls):
        cls.store.close()
        cls._tmp.cleanup()

    def _call(self, tool: str, arguments: dict, env=None, map_data=None) -> str:
        """The text a client receives for one tool call."""
        from skyhook.mcp_server import build_server

        environ = {k: v for k, v in os.environ.items() if k not in ("MAX_MCP_OUTPUT_TOKENS", "SKYHOOK_MCP_MAX_CHARS")}
        environ.update(env or {"MAX_MCP_OUTPUT_TOKENS": "5000"})
        with patch.dict(os.environ, environ, clear=True):
            server = build_server(self.store, map_data=map_data, tools="all")

            async def run():
                res = await server.call_tool(tool, arguments)
                content = res[0] if isinstance(res, tuple) else res
                return "".join(block.text for block in content)

            return asyncio.run(run())

    def test_every_graph_tool_fits_the_clients_result_cap(self):
        calls = [
            ("search", {"query": "sync_state"}),
            ("find_symbol", {"name": "record_sync_state"}),
            ("symbols_in_file", {"path": "src/core/registry.py"}),
            ("callers_of", {"name": "record_sync_state"}),
            ("callees_of", {"name": "handle_sync_state_0_0"}),
            ("blast_radius", {"target": "src/core/sync_state.py"}),
        ]
        for tool, arguments in calls:
            with self.subTest(tool=tool):
                text = self._call(tool, arguments)
                self.assertLessEqual(len(text), ACCEPTED_CHARS_AT_5000_TOKENS, f"{tool} returned {len(text)} chars")
                json.loads(text)

    def test_truncated_results_say_so_and_report_the_full_count(self):
        search = json.loads(self._call("search", {"query": "sync_state"}))
        self.assertTrue(search["truncated"])
        self.assertGreater(search["total"], len(search["results"]))
        self.assertTrue(all({"name", "path", "line"} <= set(row) for row in search["results"]))

        callers = json.loads(self._call("callers_of", {"name": "record_sync_state"}))
        self.assertTrue(callers["truncated"])
        self.assertEqual(callers["total"], 600)
        self.assertIn("handle_sync_state_0_0", {row["name"] for row in callers["callers"]})

        blast = json.loads(self._call("blast_radius", {"target": "src/core/sync_state.py"}))
        self.assertEqual(blast["impactedSymbols"], 600)
        self.assertEqual(blast["impactedFiles"], 120)
        self.assertTrue(blast["truncated"])

    def test_search_pages_through_the_remaining_matches(self):
        first = json.loads(self._call("search", {"query": "sync_state", "limit": 5}))
        second = json.loads(self._call("search", {"query": "sync_state", "limit": 5, "offset": 5}))
        self.assertEqual(len(first["results"]), 5)
        self.assertEqual(len(second["results"]), 5)
        self.assertFalse({(r["path"], r["line"]) for r in first["results"]} & {(r["path"], r["line"]) for r in second["results"]})

    def test_results_shrink_to_a_smaller_client_cap(self):
        text = self._call("callers_of", {"name": "record_sync_state"}, env={"MAX_MCP_OUTPUT_TOKENS": "1500"})
        self.assertLessEqual(len(text), 2400)
        self.assertTrue(json.loads(text)["truncated"])

    def test_route_pack_fits_the_cap_and_keeps_every_start_entry(self):
        task = "Fix record_sync_state so the sync state handlers stop dropping payloads. " + ("Background detail. " * 1200)
        text = self._call("route", {"task": task, "profile": "bug_hunt"}, map_data=_MAP_DATA)
        self.assertLessEqual(len(text), ACCEPTED_CHARS_AT_5000_TOKENS, f"route returned {len(text)} chars")
        pack = json.loads(text)
        self.assertLess(len(pack["task"]), 600)
        self.assertTrue(pack["startHere"][0].startswith("src/core/sync_state.py:1-2 record_sync_state"), pack["startHere"])

    def test_edit_route_is_small_and_drops_the_map_boilerplate(self):
        text = self._call("route", {"task": "record_sync_state drops payloads", "profile": "bug_hunt"}, map_data=_MAP_DATA)
        pack = json.loads(text)
        self.assertLessEqual(len(text), 2000, text)
        for key in ("readFirst", "architecture", "constraints", "searchTerms", "profileGuidance", "likelyEditTargets"):
            self.assertNotIn(key, pack)
        self.assertIn("tests", pack)
        # record_sync_state is called from 120 handler modules: the pack names some.
        callers = pack["callers"]["src/core/sync_state.py:1-2"]
        self.assertTrue(callers and all(c.startswith("src/handlers/") for c in callers), callers)


_SYMBOLS = [
    {"name": f"handle_sync_state_{i}_0", "kind": "service", "path": f"src/handlers/sync_state_handler_{i:03d}.py", "areaId": "src"}
    for i in range(120)
]
_MAP_DATA = {
    "codeAreas": [
        {
            "id": "src",
            "name": "src",
            "purpose": "Sync handlers.",
            "paths": ["src"],
            "entrypoints": [s["path"] for s in _SYMBOLS[:8]],
            "relatedDocs": [f"docs/sync/design-{i}.md" for i in range(12)],
            "relevantTests": [f"tests/handlers/test_sync_state_handler_{i:03d}.py" for i in range(20)],
            "changeRules": ["Read related docs before changing this area."],
            "evidence": [{"kind": "path", "path": s["path"], "reason": "Area path"} for s in _SYMBOLS[:20]],
        }
    ],
    "docs": [
        {"path": f"docs/sync/design-{i}.md", "kind": "design", "title": f"Sync state design {i}", "summary": "sync state " * 20}
        for i in range(40)
    ],
    "architecture": [
        {"name": f"Sync state architecture {i}", "kind": "architecture", "paths": [f"docs/architecture/sync-state-{i}.md"], "summary": "sync state"}
        for i in range(25)
    ],
    "symbols": _SYMBOLS,
    "tests": [{"path": f"tests/handlers/test_sync_state_handler_{i:03d}.py", "targetHints": ["sync_state"]} for i in range(120)],
    "orientation": {"agentStartHere": ["AGENTS.md", "CLAUDE.md"], "knownGotchas": ["Static map."]},
}

if __name__ == "__main__":
    unittest.main()
