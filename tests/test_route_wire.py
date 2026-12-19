"""Wire edges in a route: the other side of the HTTP routes and calls where a task likely lands."""
import asyncio
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_wirelink import CLIENT, SERVER, _commit_repo, _has, _run

DTO_TASK = "Make the sponsor party optional in SponsorDto"
SCHEMA_TASK = "Make the row id optional in rowSchema for prioritized bills"


@unittest.skipUnless(_has("Kotlin", "TypeScript"), "kotlin and typescript grammars not installed")
class RouteWireTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        parent = Path(cls._tmp.name).resolve()
        cls.server = _commit_repo(parent / "server", SERVER)
        cls.client = _commit_repo(parent / "client", CLIENT)
        for root in (cls.server, cls.client):
            code, _ = _run(["init", "--repo", str(root), "--provider", "static"])
            assert code == 0, root

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def tearDown(self):
        for root in (self.server, self.client):
            (root / ".skyhook" / "config.yaml").unlink(missing_ok=True)

    def _route(self, root: Path, task: str, *extra: str, fmt: str = "json"):
        code, out = _run(["route", "--repo", str(root), "--task", task, "--format", fmt, *extra])
        self.assertEqual(code, 0)
        return json.loads(out) if fmt == "json" else out

    def test_a_task_on_a_response_dto_names_the_clients_that_call_its_routes(self):
        route = self._route(self.server, DTO_TASK, "--peer", f"web={self.client}")
        entries = {e["endpoint"]: e for e in route["wire"]}
        self.assertIn("GET /api/bills/{}", entries)
        entry = entries["GET /api/bills/{}"]
        self.assertEqual(entry["side"], "consumers")
        self.assertIn("SponsorDto", entry["local"]["via"])
        [site] = entry["sites"]
        self.assertEqual((site["peer"], site["path"], site["name"]), ("web", "src/features/bills/api/billApi.ts", "fetchBill"))
        self.assertEqual(site["tests"][0], "src/features/bills/api/__tests__/billApi.test.ts")
        self.assertEqual(route["wireNotes"], [])

    def test_a_task_on_a_client_schema_names_the_route_that_answers_it(self):
        route = self._route(self.client, SCHEMA_TASK, "--peer", f"api={self.server}")
        entries = {e["endpoint"]: e for e in route["wire"]}
        entry = entries["GET /bills/prioritized"]
        self.assertEqual(entry["side"], "producers")
        self.assertIn("rowSchema", entry["local"]["via"])
        self.assertEqual([(s["peer"], s["name"], s["endpoint"]) for s in entry["sites"]],
                         [("api", "prioritized", "GET /api/bills/prioritized")])
        self.assertEqual([t["name"] for t in entry["sites"][0]["types"]], ["PrioritizedPageDto", "PrioritizedRowDto"])

    def test_without_peers_the_route_is_what_it_was(self):
        plain = self._route(self.server, DTO_TASK)
        self.assertNotIn("wire", plain)
        self.assertNotIn("wireNotes", plain)
        wired = self._route(self.server, DTO_TASK, "--peer", f"web={self.client}")
        for key in ("wire", "wireNotes", "wireMore"):
            wired.pop(key, None)
        self.assertEqual(wired, plain)

    def test_the_config_names_the_peers(self):
        (self.server / ".skyhook" / "config.yaml").write_text("peers:\n  web: ../client\n", encoding="utf-8")
        route = self._route(self.server, DTO_TASK)
        self.assertIn("GET /api/bills/{}", {e["endpoint"] for e in route["wire"]})

    def test_a_missing_peer_is_a_note_not_an_error(self):
        route = self._route(self.server, DTO_TASK, "--peer", f"ios={self.server.parent / 'nowhere'}")
        self.assertEqual(route["wire"], [])
        [note] = route["wireNotes"]
        self.assertTrue(note.startswith("ios: no Skyhook map there"), note)
        self.assertNotIn(str(self.server.parent), note)

    def test_the_brief_names_the_other_side_in_a_few_lines(self):
        brief = self._route(self.server, DTO_TASK, "--peer", f"web={self.client}", fmt="brief")
        self.assertIn("Other side of the wire", brief)
        self.assertIn("- Clients that call GET /api/bills/{} (get, src/main/kotlin/demo/api/BillController.kt:", brief)
        self.assertIn("  - web:src/features/bills/api/billApi.ts:5 fetchBill GET /bills/{} (approximate) parses billSchema", brief)
        heads = [line for line in brief.splitlines() if line.startswith("- Clients that call") or line.startswith("- Routes that answer")]
        self.assertLessEqual(len(heads), 3)
        self.assertNotIn(str(self.client), brief)

    def test_the_brief_names_what_a_route_on_the_other_side_returns(self):
        brief = self._route(self.client, SCHEMA_TASK, "--peer", f"api={self.server}", fmt="brief")
        self.assertIn("- Routes that answer GET /bills/prioritized (fetchPrioritized, src/features/bills/api/billApi.ts:", brief)
        self.assertIn("  - api:src/main/kotlin/demo/api/BillController.kt:", brief)
        self.assertIn("prioritized GET /api/bills/prioritized (approximate) returns PrioritizedPageDto", brief)
        self.assertNotIn("parses PrioritizedPageDto", brief)

    def test_the_wire_follows_the_order_of_the_starts(self):
        # The route ranks its starts; the first few entries shown are those of
        # the best start, not the alphabetically first.
        from skyhook.graphstore import GraphStore
        from skyhook.wirelink import close_peers, for_route, open_peers

        controller = "src/main/kotlin/demo/api/BillController.kt"
        store = GraphStore(str(self.server / ".skyhook" / "graph.db"), read_only=True)
        peers = open_peers({"web": str(self.client)})
        try:
            ranked = for_route(store, peers, [
                {"path": controller, "lines": [9, 10]},
                {"path": controller, "lines": [6, 7]},
            ])
        finally:
            close_peers(peers)
            store.close()
        self.assertEqual([e["local"]["name"] for e in ranked["wire"]], ["prioritized", "get"])

    def test_a_route_reached_through_a_start_s_type_ranks_with_that_start(self):
        # The best start is the DTO: the route that returns it comes first,
        # though its handler sits in the controller, a later start.
        from skyhook.graphstore import GraphStore
        from skyhook.wirelink import close_peers, for_route, open_peers

        store = GraphStore(str(self.server / ".skyhook" / "graph.db"), read_only=True)
        peers = open_peers({"web": str(self.client)})
        try:
            ranked = for_route(store, peers, [
                {"path": "src/main/kotlin/demo/api/BillDtos.kt", "lines": [22, 24]},
                {"path": "src/main/kotlin/demo/api/BillController.kt", "lines": [6, 7]},
            ])
        finally:
            close_peers(peers)
            store.close()
        self.assertEqual([e["local"]["name"] for e in ranked["wire"]][:2], ["prioritized", "get"])

    def test_a_peer_with_no_map_and_no_wire_adds_nothing_to_the_brief(self):
        # A committed config's peers may not be beside a worktree: with no
        # other side found, the brief is the plain one; JSON keeps the note.
        nowhere = f"web={self.server.parent / 'nowhere'}"
        brief = self._route(self.server, DTO_TASK, "--peer", nowhere, fmt="brief")
        self.assertEqual(brief, self._route(self.server, DTO_TASK, fmt="brief"))
        text = self._route(self.server, DTO_TASK, "--peer", nowhere, fmt="markdown")
        self.assertNotIn("Other Side Of The Wire", text)
        self.assertNotIn("no Skyhook map there", text)

    def test_the_brief_without_peers_is_what_it_was(self):
        brief = self._route(self.server, DTO_TASK, fmt="brief")
        self.assertNotIn("Other side of the wire", brief)

    def test_the_markdown_route_has_a_section_for_the_other_side(self):
        text = self._route(self.server, DTO_TASK, "--peer", f"web={self.client}", fmt="markdown")
        self.assertIn("## Other Side Of The Wire", text)
        self.assertIn("web:src/features/bills/api/billApi.ts:5 fetchBill", text)


@unittest.skipUnless(_has("Kotlin", "TypeScript"), "kotlin and typescript grammars not installed")
class McpRouteWireTests(unittest.TestCase):
    def test_the_route_tool_adds_the_other_side_when_the_config_names_peers(self):
        if importlib.util.find_spec("mcp") is None:
            self.skipTest("mcp not installed")

        from skyhook.graphstore import GraphStore
        from skyhook.mcp_server import build_server

        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            server_root = _commit_repo(parent / "server", SERVER)
            client_root = _commit_repo(parent / "client", CLIENT)
            for root in (server_root, client_root):
                self.assertEqual(_run(["init", "--repo", str(root), "--provider", "static"])[0], 0)
            store = GraphStore(str(server_root / ".skyhook" / "graph.db"), read_only=True)
            try:
                map_data = json.loads((server_root / ".skyhook" / "map.json").read_text(encoding="utf-8"))
                server = build_server(store, map_data=map_data, repo_root=server_root)

                async def call():
                    res = await server.call_tool("route", {"task": DTO_TASK})
                    content = res[0] if isinstance(res, tuple) else res
                    return json.loads(content[0].text)

                plain = asyncio.run(call())
                (server_root / ".skyhook" / "config.yaml").write_text("peers:\n  web: ../client\n", encoding="utf-8")
                wired = asyncio.run(call())
            finally:
                store.close()
        self.assertNotIn("wire", plain)
        self.assertTrue(any("web:src/features/bills/api/billApi.ts:5 fetchBill" in line for line in wired["wire"]), wired)

    def test_a_route_near_the_budget_keeps_the_route_when_it_adds_the_wire(self):
        if importlib.util.find_spec("mcp") is None:
            self.skipTest("mcp not installed")

        from skyhook.graphstore import GraphStore
        from skyhook.mcp_server import build_server

        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            server_root = _commit_repo(parent / "server", SERVER)
            client_root = _commit_repo(parent / "client", CLIENT)
            for root in (server_root, client_root):
                self.assertEqual(_run(["init", "--repo", str(root), "--provider", "static"])[0], 0)
            store = GraphStore(str(server_root / ".skyhook" / "graph.db"), read_only=True)
            try:
                map_data = json.loads((server_root / ".skyhook" / "map.json").read_text(encoding="utf-8"))
                server = build_server(store, map_data=map_data, repo_root=server_root)

                async def call():
                    res = await server.call_tool("route", {"task": DTO_TASK})
                    content = res[0] if isinstance(res, tuple) else res
                    return content[0].text

                plain = asyncio.run(call())
                (server_root / ".skyhook" / "config.yaml").write_text("peers:\n  web: ../client\n", encoding="utf-8")
                with mock.patch.dict(os.environ, {"SKYHOOK_MCP_MAX_CHARS": str(len(plain) + 40)}):
                    wired = json.loads(asyncio.run(call()))
            finally:
                store.close()
        self.assertNotIn("error", wired)
        self.assertEqual(wired["startHere"], json.loads(plain)["startHere"])
        self.assertLessEqual(len(json.dumps(wired, separators=(",", ":"), ensure_ascii=False)), len(plain) + 40)

    def test_a_wire_cut_to_fit_keeps_its_first_entry_whole_or_is_left_out(self):
        if importlib.util.find_spec("mcp") is None:
            self.skipTest("mcp not installed")

        from skyhook.graphstore import GraphStore
        from skyhook.mcp_server import build_server

        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            server_root = _commit_repo(parent / "server", SERVER)
            client_root = _commit_repo(parent / "client", CLIENT)
            for root in (server_root, client_root):
                self.assertEqual(_run(["init", "--repo", str(root), "--provider", "static"])[0], 0)
            store = GraphStore(str(server_root / ".skyhook" / "graph.db"), read_only=True)
            try:
                map_data = json.loads((server_root / ".skyhook" / "map.json").read_text(encoding="utf-8"))
                server = build_server(store, map_data=map_data, repo_root=server_root)

                async def call():
                    res = await server.call_tool("route", {"task": DTO_TASK})
                    content = res[0] if isinstance(res, tuple) else res
                    return json.loads(content[0].text)

                plain = len(json.dumps(asyncio.run(call()), separators=(",", ":"), ensure_ascii=False))
                (server_root / ".skyhook" / "config.yaml").write_text("peers:\n  web: ../client\n", encoding="utf-8")
                results = []
                for extra in range(40, 600, 20):
                    with mock.patch.dict(os.environ, {"SKYHOOK_MCP_MAX_CHARS": str(plain + extra)}):
                        results.append(asyncio.run(call()))
            finally:
                store.close()
        wired = [r["wire"] for r in results if "wire" in r]
        self.assertTrue(wired, "the wire fits at some budget")
        for wire in wired:
            self.assertGreaterEqual(len(wire), 3, wire)
            self.assertTrue(wire[1].startswith("- "), wire)
            self.assertTrue(wire[2].startswith("  - web:"), wire)


if __name__ == "__main__":
    unittest.main()
