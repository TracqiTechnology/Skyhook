"""Wire edges: the other side of a changed HTTP route or call, in a sibling repo's map."""
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from skyhook import grammars
from skyhook.cli import main
from skyhook.wirelink import best_matches, match, parse_peer_args


def _has(*langs):
    return all(grammars.get_language(lang, "") is not None for lang in langs)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _write(root: Path, files) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _commit_repo(root: Path, files) -> Path:
    root.mkdir(parents=True)
    _git(root, "init")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _write(root, files)
    (root / ".gitignore").write_text(".skyhook/\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "base")
    return root


def _run(argv):
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        code = main(argv)
    return code, out.getvalue()


SERVER = {
    "build.gradle.kts": (
        "dependencies {\n"
        "    implementation(\"org.springframework.boot:spring-boot-starter-web\")\n"
        "    implementation(\"com.fasterxml.jackson.module:jackson-module-kotlin\")\n"
        "}\n"
    ),
    "src/main/kotlin/demo/api/BillController.kt": (
        "package demo.api\n\n"
        "@RestController\n"
        "@RequestMapping(\"/api/bills\")\n"
        "class BillController(private val service: BillService) {\n"
        "    @GetMapping(\"/{billId}\")\n"
        "    fun get(@PathVariable billId: Long): ResponseEntity<BillDetailDto> = ResponseEntity.ok(service.detail(billId))\n"
        "\n"
        "    @GetMapping(\"/prioritized\")\n"
        "    fun prioritized(): PrioritizedPageDto = service.prioritized()\n"
        "\n"
        "    @GetMapping(\"/search\")\n"
        "    fun search(): List<BillDetailDto> = TODO()\n"
        "}\n"
    ),
    "src/main/kotlin/demo/api/BillDtos.kt": (
        "package demo.api\n\n"
        "data class BillDetailDto(\n"
        "    val id: Long,\n"
        "    val title: String,\n"
        "    val committee: CommitteeDto,\n"
        "    val sponsors: List<SponsorDto>,\n"
        ")\n"
        "\n"
        "data class CommitteeDto(\n"
        "    val code: String,\n"
        ")\n"
        "\n"
        "data class SponsorDto(\n"
        "    val name: String,\n"
        "    val party: String?,\n"
        "    val office: OfficeDto?,\n"
        ")\n"
        "\n"
        "fun SponsorDto.label(): String = name\n"
        "\n"
        "data class PrioritizedPageDto(\n"
        "    val rows: List<PrioritizedRowDto>,\n"
        ")\n"
        "\n"
        "data class PrioritizedRowDto(\n"
        "    val matchId: Long,\n"
        ")\n"
        "\n"
        "data class OfficeDto(\n"
        "    val address: AddressDto,\n"
        ")\n"
        "\n"
        "data class AddressDto(\n"
        "    val street: String,\n"
        "    val geo: GeoDto,\n"
        ")\n"
        "\n"
        "data class GeoDto(\n"
        "    val lat: Double,\n"
        ")\n"
    ),
    "src/main/kotlin/demo/api/BillService.kt": (
        "package demo.api\n\n"
        "class BillService {\n"
        "    fun detail(id: Long): BillDetailDto = TODO()\n"
        "    fun prioritized(): PrioritizedPageDto = TODO()\n"
        "}\n"
    ),
    "src/test/kotlin/demo/api/BillControllerTest.kt": (
        "package demo.api\n\n"
        "class BillControllerTest {\n"
        "    fun detail() {\n"
        "        mockMvc.perform(get(\"/api/bills/1\"))\n"
        "    }\n"
        "}\n"
    ),
}

CLIENT = {
    "src/features/bills/api/schemas.ts": (
        "import { z } from \"zod\";\n\n"
        "export const sponsorSchema = z.object({\n"
        "  name: z.string(),\n"
        "  party: z.string().nullable(),\n"
        "});\n\n"
        "export const billSchema = z.object({\n"
        "  id: z.number(),\n"
        "  title: z.string(),\n"
        "  sponsors: z.array(sponsorSchema),\n"
        "});\n\n"
        "export const rowSchema = z.object({\n"
        "  id: z.number(),\n"
        "});\n\n"
        "export const billSearchSchema = z.object({\n"
        "  bills: z.array(billSchema),\n"
        "});\n"
    ),
    "src/features/bills/api/billApi.ts": (
        "import { getJson, getPaged } from \"@/lib/api\";\n"
        "import { billSchema, billSearchSchema, rowSchema } from \"./schemas\";\n\n"
        "export async function fetchBill(billId: number) {\n"
        "  return getJson(`/bills/${billId}`, { schema: billSchema });\n"
        "}\n\n"
        "export async function fetchPrioritized() {\n"
        "  return getPaged(\"/bills/prioritized\", { item: rowSchema });\n"
        "}\n\n"
        "export async function fetchBillSearch() {\n"
        "  return getJson(\"/bills/search\", { schema: billSearchSchema });\n"
        "}\n"
    ),
    "src/features/bills/api/__tests__/billApi.test.ts": (
        "import { fetchBill } from \"../billApi\";\n\n"
        "it(\"parses a bill\", async () => {\n"
        "  await fetchBill(1);\n"
        "});\n"
    ),
    "src/features/bills/api/__tests__/server.test.ts": (
        "it(\"talks to the server\", async () => {\n"
        "  await fetch(\"/api/bills/7\");\n"
        "});\n"
    ),
}


class MatchTests(unittest.TestCase):
    def test_a_call_reaches_a_route_whose_tail_it_spells(self):
        self.assertIsNotNone(match("/bills/{}", "/api/bills/{}"))
        self.assertIsNotNone(match("/api/bills/{}", "/api/bills/{}"))

    def test_an_exact_match_is_not_approximate_and_a_prefix_or_param_match_is(self):
        self.assertFalse(match("/api/bills/{}", "/api/bills/{}")[1])
        self.assertTrue(match("/bills/{}", "/api/bills/{}")[1])
        self.assertTrue(match("/api/bills/prioritized", "/api/bills/{}")[1])

    def test_a_calls_interpolated_segment_never_matches_a_literal_route_segment(self):
        self.assertIsNone(match("/api/bills/{}", "/api/bills/prioritized"))

    def test_one_shared_segment_is_not_enough_across_a_prefix(self):
        self.assertIsNone(match("/bills", "/api/bills"))
        self.assertIsNotNone(match("/bills", "/bills"))

    def test_segments_must_agree(self):
        self.assertIsNone(match("/api/clients/{}", "/api/bills/{}"))

    def test_a_page_path_is_not_a_call_to_a_shorter_route(self):
        self.assertIsNone(match("/dashboard/vehicles/{}", "/vehicles/{}"))
        self.assertIsNotNone(match("/{}/catalog/makes", "/catalog/makes"))  # an unresolved base URL

    def test_a_proxys_api_service_prefix_is_skipped(self):
        result = match("/api/billfold/reports/{}", "/api/reports/{}")
        self.assertIsNotNone(result)
        self.assertTrue(result[1])

    def test_a_literal_route_wins_over_a_parameter_route(self):
        routes = [{"method": "GET", "path": "/api/bills/{}"}, {"method": "GET", "path": "/api/bills/prioritized"}]
        found = best_matches({"method": "GET", "path": "/bills/prioritized"}, routes, True)
        self.assertEqual([r["path"] for r, _ in found], ["/api/bills/prioritized"])

    def test_routes_behind_different_literal_prefixes_are_both_kept(self):
        # The client's helper may add either prefix; nothing says which.
        routes = [{"method": "GET", "path": "/admin/admiral/plans/{}"}, {"method": "GET", "path": "/api/operator/admiral/plans/{}"}]
        found = best_matches({"method": "GET", "path": "/admiral/plans/{}"}, routes, True)
        self.assertEqual(sorted(r["path"] for r, _ in found), ["/admin/admiral/plans/{}", "/api/operator/admiral/plans/{}"])

    def test_a_route_the_call_spells_in_full_beats_one_with_an_extra_prefix(self):
        routes = [{"method": "POST", "path": "/batch/diagnostic/snapshots"}, {"method": "POST", "path": "/diagnostic/snapshots"}]
        found = best_matches({"method": None, "path": "/diagnostic/snapshots"}, routes, True)
        self.assertEqual([r["path"] for r, _ in found], ["/diagnostic/snapshots"])

    def test_a_route_whose_prefix_holds_a_parameter_the_call_never_fills_loses(self):
        routes = [{"method": "GET", "path": "/api/clients/{}/bills/prioritized"}, {"method": "GET", "path": "/api/bills/prioritized"}]
        found = best_matches({"method": "GET", "path": "/bills/prioritized"}, routes, True)
        self.assertEqual([r["path"] for r, _ in found], ["/api/bills/prioritized"])
        found = best_matches({"method": "GET", "path": "/clients/{}/bills/prioritized"}, routes, True)
        self.assertEqual([r["path"] for r, _ in found], ["/api/clients/{}/bills/prioritized"])

    def test_methods_must_agree_when_both_are_known(self):
        routes = [{"method": "POST", "path": "/api/bills/{}"}, {"method": None, "path": "/api/bills/{}"}]
        found = best_matches({"method": "GET", "path": "/bills/{}"}, routes, True)
        self.assertEqual([r["method"] for r, _ in found], [None])

    def test_peer_arguments(self):
        self.assertEqual(parse_peer_args(["web=../web", "ios = ../ios/.skyhook "]), {"web": "../web", "ios": "../ios/.skyhook"})
        for bad in ("web", "=x", "web="):
            with self.assertRaises(ValueError):
                parse_peer_args([bad])


@unittest.skipUnless(_has("Kotlin", "TypeScript"), "kotlin and typescript grammars not installed")
class WireImpactTests(unittest.TestCase):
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
            _git(root, "checkout", "--", ".")
            (root / ".skyhook" / "config.yaml").unlink(missing_ok=True)

    def _edit(self, root: Path, rel: str, old: str, new: str) -> None:
        path = root / rel
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path.write_text(text.replace(old, new), encoding="utf-8")

    def _impact(self, root: Path, *extra: str):
        code, out = _run(["impact", "--repo", str(root), "--json", "--next", "0", *extra])
        self.assertEqual(code, 0)
        return json.loads(out)

    def test_a_changed_response_dto_names_the_clients_that_call_its_route_and_their_tests(self):
        self._edit(self.server, "src/main/kotlin/demo/api/BillDtos.kt", "val party: String?,", "val party: String? = null,")
        impact = self._impact(self.server, "--peer", f"web={self.client}")
        entries = {e["endpoint"]: e for e in impact["wire"]}
        # Both routes whose response holds SponsorDto: the detail, and the search's List<BillDetailDto>.
        self.assertEqual(sorted(entries), ["GET /api/bills/search", "GET /api/bills/{}"])
        entry = entries["GET /api/bills/{}"]
        self.assertEqual((entry["kind"], entry["side"]), ("http", "consumers"))
        self.assertEqual((entry["local"]["name"], entry["local"]["path"]),
                         ("get", "src/main/kotlin/demo/api/BillController.kt"))
        self.assertIn("SponsorDto", entry["local"]["via"])
        [site] = entry["sites"]  # the client's own test that sends /api/bills/7 is a test, not a client
        self.assertEqual((site["peer"], site["path"], site["name"]), ("web", "src/features/bills/api/billApi.ts", "fetchBill"))
        self.assertEqual(site["types"], [{"name": "billSchema", "path": "src/features/bills/api/schemas.ts", "line": 8}])
        self.assertTrue(site["approximate"])
        self.assertEqual(site["tests"], ["src/features/bills/api/__tests__/billApi.test.ts",  # reaches fetchBill
                                         "src/features/bills/api/__tests__/server.test.ts"])  # sends the route itself
        self.assertEqual([s["name"] for s in entries["GET /api/bills/search"]["sites"]], ["fetchBillSearch"])

    def test_a_type_three_levels_below_the_response_changes_the_route_and_four_does_not(self):
        rel = "src/main/kotlin/demo/api/BillDtos.kt"
        self._edit(self.server, rel, "val street: String,", "val street: String?,")
        endpoints = {e["endpoint"] for e in self._impact(self.server, "--peer", f"web={self.client}")["wire"]}
        self.assertEqual(endpoints, {"GET /api/bills/{}", "GET /api/bills/search"})
        _git(self.server, "checkout", "--", ".")
        self._edit(self.server, rel, "val lat: Double,", "val lat: Double?,")
        self.assertEqual(self._impact(self.server, "--peer", f"web={self.client}")["wire"], [])

    def test_a_changed_dto_counts_when_a_function_in_its_file_changed_too(self):
        rel = "src/main/kotlin/demo/api/BillDtos.kt"
        self._edit(self.server, rel, "val party: String?,", "val party: String? = null,")
        self._edit(self.server, rel, "label(): String = name", "label(): String = name.trim()")
        self.assertEqual({e["endpoint"] for e in self._impact(self.server, "--peer", f"web={self.client}")["wire"]},
                         {"GET /api/bills/{}", "GET /api/bills/search"})

    def test_a_client_of_a_literal_route_is_not_a_client_of_the_parameter_route_beside_it(self):
        self._edit(self.server, "src/main/kotlin/demo/api/BillDtos.kt", "val title: String,", "val title: String?,")
        sites = [s["name"] for e in self._impact(self.server, "--peer", f"web={self.client}")["wire"] for s in e["sites"]]
        self.assertEqual(sorted(sites), ["fetchBill", "fetchBillSearch"])  # not fetchPrioritized, which calls /bills/prioritized

    def test_a_changed_schema_names_the_route_that_answers_it_and_the_dto_behind_it(self):
        self._edit(self.client, "src/features/bills/api/schemas.ts", "  id: z.number(),\n});\n", "  id: z.number().optional(),\n});\n")
        impact = self._impact(self.client, "--peer", f"api={self.server}")
        entries = {e["endpoint"]: e for e in impact["wire"]}
        self.assertEqual(list(entries), ["GET /bills/prioritized"])
        entry = entries["GET /bills/prioritized"]
        self.assertEqual(entry["side"], "producers")
        self.assertIn("rowSchema", entry["local"]["via"])
        [site] = entry["sites"]
        self.assertEqual((site["name"], site["endpoint"]), ("prioritized", "GET /api/bills/prioritized"))
        self.assertEqual([t["name"] for t in site["types"]], ["PrioritizedPageDto", "PrioritizedRowDto"])

    def test_a_schema_change_reaches_the_schemas_built_from_it(self):
        self._edit(self.client, "src/features/bills/api/schemas.ts", "party: z.string().nullable()", "party: z.string().nullish()")
        entries = {e["endpoint"]: e for e in self._impact(self.client, "--peer", f"api={self.server}")["wire"]}
        # billSchema holds sponsorSchema, and billSearchSchema holds billSchema: two rounds.
        self.assertEqual({k: e["sites"][0]["name"] for k, e in entries.items()},
                         {"GET /bills/{}": "get", "GET /bills/search": "search"})
        site = entries["GET /bills/{}"]["sites"][0]
        # The response type, then the types it holds, the one named like the changed schema first.
        self.assertEqual([t["name"] for t in site["types"]], ["BillDetailDto", "SponsorDto", "CommitteeDto"])
        self.assertEqual(site["tests"], ["src/test/kotlin/demo/api/BillControllerTest.kt"])  # the server's test of the route

    def test_a_changed_calling_function_names_the_route_that_answers(self):
        self._edit(self.client, "src/features/bills/api/billApi.ts",
                   "fetchBill(billId: number) {", "fetchBill(billId: number, signal?: AbortSignal) {")
        entries = self._impact(self.client, "--peer", f"api={self.server}")["wire"]
        self.assertEqual([(e["endpoint"], e["local"]["via"], e["sites"][0]["name"]) for e in entries],
                         [("GET /bills/{}", ["fetchBill"], "get")])

    def test_a_new_call_outside_any_function_names_the_route_that_answers(self):
        self.addCleanup(self._impact, self.client)  # the map without that call again: a peer's is read as it is
        path = self.client / "src/features/bills/api/billApi.ts"
        path.write_text(path.read_text(encoding="utf-8") + "\nvoid getJson(\"/bills/prioritized\");\n", encoding="utf-8")
        entries = self._impact(self.client, "--peer", f"api={self.server}")["wire"]
        self.assertEqual([(e["endpoint"], e["local"]["name"], e["sites"][0]["name"]) for e in entries],
                         [("GET /bills/prioritized", "(top level)", "prioritized")])

    def test_a_serializer_dependency_change_is_reported_against_every_route(self):
        self._edit(self.server, "build.gradle.kts", "jackson-module-kotlin", "jackson-module-kotlin:2.18.0")
        impact = self._impact(self.server, "--peer", f"web={self.client}")
        self.assertEqual(impact["wireWide"]["at"], "build.gradle.kts:3")
        self.assertEqual(impact["wireWide"]["routes"], 3)
        self.assertEqual(impact["wireWide"]["peers"], [{"peer": "web", "calls": 3, "files": 1}])

    def test_without_peers_the_output_is_what_it_was(self):
        self._edit(self.server, "src/main/kotlin/demo/api/BillDtos.kt", "val party: String?,", "val party: String? = null,")
        impact = self._impact(self.server)
        self.assertEqual(sorted(impact), ["alsoChange", "callers", "changed", "naming", "tests"])

    def test_the_config_names_peers_and_the_text_report_shows_the_other_side(self):
        (self.server / ".skyhook" / "config.yaml").write_text("peers:\n  web: ../client\n", encoding="utf-8")
        self._edit(self.server, "src/main/kotlin/demo/api/BillDtos.kt", "val party: String?,", "val party: String? = null,")
        code, out = _run(["impact", "--repo", str(self.server), "--next", "0"])
        self.assertEqual(code, 0)
        self.assertIn("Other side of the wire", out)
        self.assertIn("web:src/features/bills/api/billApi.ts:", out)
        self.assertIn("test web:src/features/bills/api/__tests__/billApi.test.ts", out)
        self.assertNotIn(str(self.client), out)

    def test_a_missing_peer_is_a_note_not_an_error(self):
        self._edit(self.server, "src/main/kotlin/demo/api/BillDtos.kt", "val party: String?,", "val party: String? = null,")
        impact = self._impact(self.server, "--peer", f"ios={self.server.parent / 'nowhere'}")
        self.assertEqual(impact["wire"], [])
        self.assertEqual(len(impact["wireNotes"]), 1)
        self.assertTrue(impact["wireNotes"][0].startswith("ios: no Skyhook map there"))
        self.assertNotIn(str(self.server.parent), impact["wireNotes"][0])

    def _peer_copy(self, name: str) -> Path:
        """A copy of the client's map, to damage without touching the shared one."""
        import shutil

        copy = self.server.parent / name
        shutil.rmtree(copy, ignore_errors=True)
        shutil.copytree(self.client / ".skyhook", copy)
        self.addCleanup(shutil.rmtree, copy, True)
        return copy

    def test_a_corrupt_peer_map_is_a_note_not_an_error(self):
        peer = self._peer_copy("corrupt-map")
        (peer / "graph.db").write_bytes(b"this is not a sqlite database" * 200)
        self._edit(self.server, "src/main/kotlin/demo/api/BillDtos.kt", "val party: String?,", "val party: String? = null,")
        impact = self._impact(self.server, "--peer", f"web={peer}")
        self.assertEqual(impact["wire"], [])
        self.assertEqual(len(impact["wireNotes"]), 1)
        self.assertTrue(impact["wireNotes"][0].startswith("web: could not open its map"), impact["wireNotes"])
        self.assertNotIn(str(self.server.parent), impact["wireNotes"][0])

    def test_a_peer_map_from_an_older_skyhook_is_a_note_naming_both_versions(self):
        import sqlite3

        from skyhook.graphstore import SCHEMA_VERSION

        peer = self._peer_copy("old-map")
        conn = sqlite3.connect(str(peer / "graph.db"))
        conn.execute("UPDATE meta SET value='5' WHERE key='schemaVersion'")
        conn.commit()
        conn.close()
        self._edit(self.server, "src/main/kotlin/demo/api/BillDtos.kt", "val party: String?,", "val party: String? = null,")
        impact = self._impact(self.server, "--peer", f"web={peer}")
        self.assertEqual(impact["wire"], [])
        self.assertEqual(impact["wireNotes"], [
            f"web: its map is from another Skyhook (graph schema 5, this one reads 12 to {SCHEMA_VERSION}); rebuild it"])
        self.assertEqual(SCHEMA_VERSION, 13)  # endpoints arrived with 6; 7 scoped the name-only rungs; 8 topics; 9 receiver types; 10 private; 11 functions as values; 12 links and fields; 13 arity ranges

    def test_a_peer_map_of_an_older_schema_this_skyhook_reads_is_read_as_built_and_left_as_it_is(self):
        import sqlite3
        from unittest.mock import patch

        from skyhook.graphstore import SCHEMA_VERSION, graph_db_version
        from skyhook.wirelink import close_peers, open_peers

        self._edit(self.server, "src/main/kotlin/demo/api/BillDtos.kt", "val party: String?,", "val party: String? = null,")
        current = self._impact(self.server, "--peer", f"web={self._peer_copy('current-map')}")
        self.assertTrue(current["wire"])
        older = self._peer_copy("older-map")
        conn = sqlite3.connect(str(older / "graph.db"))
        conn.execute("UPDATE meta SET value=? WHERE key='schemaVersion'", (str(SCHEMA_VERSION - 1),))
        conn.commit()
        conn.close()
        with patch("skyhook.graphstore.READS_FROM", SCHEMA_VERSION - 1):
            impact = self._impact(self.server, "--peer", f"web={older}")
            self.assertEqual((impact["wire"], impact["wireNotes"]), (current["wire"], current["wireNotes"]))
            # A column it lacks (one its schema had not added) reads as empty, not an error.
            conn = sqlite3.connect(str(older / "graph.db"))
            conn.execute("ALTER TABLE endpoints DROP COLUMN types")
            conn.commit()
            conn.close()
            [peer] = open_peers({"web": str(older)})
            try:
                self.assertIsNone(peer.note)
                called = peer.store.endpoints("called")
            finally:
                close_peers([peer])
            self.assertTrue(called)
            self.assertEqual([e["types"] for e in called], [[] for _ in called])
        conn = sqlite3.connect(str(older / "graph.db"))
        try:
            self.assertNotIn("types", {row[1] for row in conn.execute("PRAGMA table_info(endpoints)")})
        finally:
            conn.close()
        self.assertEqual(graph_db_version(older / "graph.db"), str(SCHEMA_VERSION - 1))

    def test_serializer_words_in_tests_and_docs_change_no_route(self):
        _write(self.server, {
            "README.md": "Responses go through ObjectMapper with PropertyNamingStrategy.\n",
            "src/test/kotlin/demo/api/BillJsonTest.kt": "package demo.api\n\nclass BillJsonTest\n",
        })
        _git(self.server, "add", "README.md", "src/test/kotlin/demo/api/BillJsonTest.kt")
        _git(self.server, "commit", "-m", "test fixture")
        self.addCleanup(_git, self.server, "reset", "--hard", "HEAD~1")
        self._edit(self.server, "README.md", "ObjectMapper", "the ObjectMapper")
        self._edit(self.server, "src/test/kotlin/demo/api/BillJsonTest.kt", "class BillJsonTest\n",
                   "class BillJsonTest {\n    val mapper = ObjectMapper().setSerializationInclusion(NON_NULL)\n}\n")
        impact = self._impact(self.server, "--peer", f"web={self.client}")
        self.assertNotIn("wireWide", impact)

    def test_a_mapper_used_as_a_type_or_imported_changes_no_route(self):
        rel = "src/main/kotlin/demo/api/BillService.kt"
        self._edit(self.server, rel, "package demo.api\n\n",
                   "package demo.api\n\nimport com.fasterxml.jackson.databind.ObjectMapper\n"
                   "import com.fasterxml.jackson.databind.PropertyNamingStrategies\n\n")
        self._edit(self.server, rel, "class BillService {\n", "class BillService(private val mapper: ObjectMapper) {\n")
        self.assertNotIn("wireWide", self._impact(self.server, "--peer", f"web={self.client}"))

    def _app_mapper(self) -> str:
        rel = "src/main/kotlin/demo/api/JsonConfig.kt"
        _write(self.server, {rel: "package demo.api\n\n@Configuration\nclass JsonConfig {\n    @Bean\n"
                                  "    fun mapper() = ObjectMapper()\n}\n"})
        _git(self.server, "add", rel)
        _git(self.server, "commit", "-m", "json config")
        self.addCleanup(_git, self.server, "reset", "--hard", "HEAD~1")
        return rel

    def test_the_apps_mapper_configured_in_code_is_reported_against_every_route(self):
        rel = self._app_mapper()
        self._edit(self.server, rel, "fun mapper() = ObjectMapper()\n",
                   "fun mapper() = ObjectMapper()\n        .setSerializationInclusion(Include.NON_NULL)\n")
        self.assertEqual(self._impact(self.server, "--peer", f"web={self.client}")["wireWide"]["at"], f"{rel}:7")

    def test_a_type_adapter_on_the_apps_gson_is_reported(self):
        rel = self._app_mapper()
        self._edit(self.server, rel, "fun mapper() = ObjectMapper()\n",
                   "fun mapper() = ObjectMapper()\n\n    @Bean\n    fun gson(builder: GsonBuilder): Gson =\n"
                   "        builder.registerTypeAdapter(Instant::class.java, InstantAdapter).create()\n")
        self.assertEqual(self._impact(self.server, "--peer", f"web={self.client}")["wireWide"]["at"], f"{rel}:10")

    def test_the_apps_mapper_configured_in_a_constructor_chain_is_reported(self):
        rel = self._app_mapper()
        self._edit(self.server, rel, "fun mapper() = ObjectMapper()\n",
                   "fun mapper() = ObjectMapper()\n        .configure(SerializationFeature.WRITE_DATES_AS_TIMESTAMPS, false)\n")
        self.assertEqual(self._impact(self.server, "--peer", f"web={self.client}")["wireWide"]["at"], f"{rel}:7")

    def test_a_private_mapper_a_comment_or_a_neighbouring_library_changes_no_route(self):
        _write(self.server, {
            "src/main/kotlin/demo/ingest/FeedClient.kt": (
                "package demo.ingest\n\nclass FeedClient {\n    private val xml = XmlMapper()\n}\n"),
            "src/main/kotlin/demo/api/Notes.kt": "package demo.api\n\n/** notes */\nclass Notes\n",
            "src/testFixtures/kotlin/demo/Json.kt": "package demo\n\nobject Json\n",
            "src/main/kotlin/demo/pdc/PdcClientConfig.kt": (
                "package demo.pdc\n\n@Configuration\nclass PdcClientConfig {\n    @Bean\n    fun pdcWebClient(\n"
                "        @Value(\"\\${pdc.base-url:https://data.example}\")\n        baseUrl: String,\n    ): WebClient {\n"
                "        val mapper = JsonMapper.builder()\n            .build()\n"
                "        return WebClient.builder().baseUrl(baseUrl).build()\n    }\n}\n"),
        })
        _git(self.server, "add", "src")
        _git(self.server, "commit", "-m", "more")
        self.addCleanup(_git, self.server, "reset", "--hard", "HEAD~1")
        self._edit(self.server, "src/main/kotlin/demo/ingest/FeedClient.kt", "XmlMapper()", "XmlMapper().registerKotlinModule()")
        # A service's own mapper for something it reads or writes is not the routes' mapper.
        self._edit(self.server, "src/main/kotlin/demo/api/BillService.kt", "class BillService {\n",
                   "class BillService {\n    private val gson = GsonBuilder().serializeNulls().create()\n")
        self._edit(self.server, "src/main/kotlin/demo/api/Notes.kt", "/** notes */", "/** serializeNulls is off */")
        self._edit(self.server, "src/testFixtures/kotlin/demo/Json.kt", "object Json\n",
                   "object Json {\n    val gson = GsonBuilder().serializeNulls().create()\n}\n")
        # A mapper built for a client the app calls decodes that client's responses.
        self._edit(self.server, "src/main/kotlin/demo/pdc/PdcClientConfig.kt", "JsonMapper.builder()\n",
                   "JsonMapper.builder()\n            .propertyNamingStrategy(PropertyNamingStrategies.SNAKE_CASE)\n")
        self._edit(self.server, "build.gradle.kts", "dependencies {\n",
                   "dependencies {\n    // jackson stays on the Boot BOM\n    implementation(\"io.jsonwebtoken:jjwt-jackson:0.12.6\")\n"
                   "    gatlingImplementation(\"com.google.code.gson:gson:2.10.1\")\n"
                   "    testImplementation(\"com.fasterxml.jackson.module:jackson-module-kotlin\")\n")
        self.assertNotIn("wireWide", self._impact(self.server, "--peer", f"web={self.client}"))

    def test_a_relative_peer_on_the_command_line_is_relative_to_the_working_directory(self):
        import os

        self._edit(self.server, "src/main/kotlin/demo/api/BillDtos.kt", "val party: String?,", "val party: String? = null,")
        cwd = os.getcwd()
        os.chdir(self.client.parent)
        self.addCleanup(os.chdir, cwd)
        impact = self._impact(self.server, "--peer", "web=client")
        self.assertEqual(impact["wireNotes"], [])
        self.assertTrue(impact["wire"])

    def test_a_serializer_setting_in_the_application_config_is_reported_against_every_route(self):
        _write(self.server, {"src/main/resources/application.yml": "spring:\n  jackson:\n    serialization: {}\n"})
        _git(self.server, "add", "src/main/resources/application.yml")
        _git(self.server, "commit", "-m", "config")
        self.addCleanup(_git, self.server, "reset", "--hard", "HEAD~1")
        self._edit(self.server, "src/main/resources/application.yml", "    serialization: {}\n",
                   "    serialization: {}\n    default-property-inclusion: non_null\n")
        impact = self._impact(self.server, "--peer", f"web={self.client}")
        self.assertEqual(impact["wireWide"]["at"], "src/main/resources/application.yml:4")

    def test_graph_query_consumers_of_a_dto(self):
        code, out = _run(["graph", "query", "consumers", "SponsorDto", "--repo", str(self.server), "--json",
                          "--peer", f"web={self.client}"])
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual([(e["endpoint"], [s["name"] for s in e["sites"]]) for e in result["wire"]],
                         [("GET /api/bills/{}", ["fetchBill"]), ("GET /api/bills/search", ["fetchBillSearch"])])

    def test_graph_query_producers_of_a_path(self):
        code, out = _run(["graph", "query", "producers", "/bills/prioritized", "--repo", str(self.client), "--json",
                          "--peer", f"api={self.server}"])
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual([(e["endpoint"], [s["name"] for s in e["sites"]]) for e in result["wire"]],
                         [("GET /bills/prioritized", ["prioritized"])])


PHOENIX = {
    "lib/crew_web/router.ex": (
        "defmodule CrewWeb.Router do\n"
        "  use Phoenix.Router\n\n"
        "  scope \"/api/operator\", CrewWeb do\n"
        "    get \"/admiral/plans/:id\", AdmiralController, :show\n"
        "    post \"/admiral/plans/:id/cancel\", AdmiralController, :cancel\n"
        "  end\n\n"
        "  scope \"/admin\", CrewWeb.Admin do\n"
        "    get \"/admiral/plans/:id\", AdmiralController, :show\n"
        "  end\n"
        "end\n"
    ),
    "lib/crew_web/controllers/admin/admiral_controller.ex": (
        "defmodule CrewWeb.Admin.AdmiralController do\n"
        "  def show(conn, %{\"id\" => id}) do\n"
        "    json(conn, %{admin_plan: id})\n"
        "  end\n"
        "end\n"
    ),
    "lib/crew_web/controllers/admiral_controller.ex": (
        "defmodule CrewWeb.AdmiralController do\n"
        "  def show(conn, %{\"id\" => id}) do\n"
        "    json(conn, %{plan: id, state: :draft})\n"
        "  end\n\n"
        "  def cancel(conn, %{\"id\" => id}) do\n"
        "    json(conn, %{plan: id})\n"
        "  end\n"
        "end\n"
    ),
}

KOTLIN_CLIENT = {
    "src/commonMain/kotlin/demo/CrewApi.kt": (
        "package demo\n\n"
        "class CrewApi {\n"
        "    suspend fun plan(id: String): JsonObject = request(HttpMethod.Get, listOf(\"admiral\", \"plans\", id))\n"
        "    suspend fun cancel(id: String): JsonObject = request(HttpMethod.Post, listOf(\"admiral\", \"plans\", id, \"cancel\"))\n"
        "}\n"
    ),
}


@unittest.skipUnless(_has("Elixir", "Kotlin"), "elixir and kotlin grammars not installed")
class PhoenixWireTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        parent = Path(cls._tmp.name).resolve()
        cls.server = _commit_repo(parent / "server", PHOENIX)
        cls.client = _commit_repo(parent / "client", KOTLIN_CLIENT)
        for root in (cls.server, cls.client):
            code, _ = _run(["init", "--repo", str(root), "--provider", "static"])
            assert code == 0, root

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def tearDown(self):
        _git(self.server, "checkout", "--", ".")

    def test_a_changed_controller_action_names_the_client_that_calls_its_route(self):
        path = self.server / "lib/crew_web/controllers/admiral_controller.ex"
        path.write_text(path.read_text(encoding="utf-8").replace("state: :draft", "state: :proposed"), encoding="utf-8")
        code, out = _run(["impact", "--repo", str(self.server), "--json", "--next", "0", "--peer", f"desktop={self.client}"])
        self.assertEqual(code, 0)
        wire = json.loads(out)["wire"]
        self.assertEqual([(e["endpoint"], e["local"]["name"], [(s["name"], s["endpoint"]) for s in e["sites"]]) for e in wire],
                         [("GET /api/operator/admiral/plans/{}", "show", [("plan", "GET /admiral/plans/{}")])])


@unittest.skipUnless(_has("Kotlin", "TypeScript"), "kotlin and typescript grammars not installed")
class McpWireTests(unittest.TestCase):
    def test_the_impact_tool_adds_the_other_side_when_the_config_names_peers(self):
        import asyncio
        import importlib.util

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
            (server_root / ".skyhook" / "config.yaml").write_text("peers:\n  web: ../client\n", encoding="utf-8")
            dtos = server_root / "src/main/kotlin/demo/api/BillDtos.kt"
            dtos.write_text(dtos.read_text(encoding="utf-8").replace("val party: String?,", "val party: String? = null,"),
                            encoding="utf-8")
            store = GraphStore(str(server_root / ".skyhook" / "graph.db"), read_only=True)
            try:
                server = build_server(store, repo_root=server_root)

                async def run():
                    res = await server.call_tool("impact", {})
                    content = res[0] if isinstance(res, tuple) else res
                    return json.loads(content[0].text)

                result = asyncio.run(run())
            finally:
                store.close()
        self.assertTrue(any("web:src/features/bills/api/billApi.ts:" in line for line in result["wire"]), result)


if __name__ == "__main__":
    unittest.main()
