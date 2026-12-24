"""Which other repositories a change crosses into, and whether what it changes breaks them."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from skyhook.astextract import extract_file
from skyhook.cli import main
from skyhook.wirelink import _Calls, _cut

try:
    from tests.test_wirelink import _commit_repo, _git, _has, _run
except ImportError:  # run from inside tests/
    from test_wirelink import _commit_repo, _git, _has, _run

CONTROLLER = "src/main/kotlin/demo/api/BillController.kt"
DTOS = "src/main/kotlin/demo/api/BillDtos.kt"
SERVICE = "src/main/kotlin/demo/api/BillService.kt"

SERVER = {
    CONTROLLER: (
        "package demo.api\n\n"
        "@RestController\n"
        "@RequestMapping(\"/api/bills\")\n"
        "class BillController(private val service: BillService) {\n"
        "    @GetMapping\n"
        "    fun listBills(\n"
        "        @RequestParam(defaultValue = \"date\") order: String,\n"
        "        @RequestParam q: String?,\n"
        "        pageable: Pageable,\n"
        "    ): Page<BillDto> {\n"
        "        val rows = service.list(order, q)\n"
        "        return PageImpl(rows)\n"
        "    }\n\n"
        "    @GetMapping(\"/{billId}\")\n"
        "    fun getBill(@PathVariable billId: Long): ResponseEntity<BillDto> = ResponseEntity.ok(service.detail(billId))\n\n"
        "    @GetMapping(\"/prioritized\")\n"
        "    fun prioritized(): PriorityPageDto = service.prioritized()\n\n"
        "    @PostMapping(\"/{billId}/notes\")\n"
        "    fun addNote(@PathVariable billId: Long, @RequestBody note: NoteRequest): NoteDto = service.addNote(billId, note)\n\n"
        "    @GetMapping(\"/{billId}/raw\")\n"
        "    fun raw(@PathVariable billId: Long): ResponseEntity<Map<String, Any>> {\n"
        "        return ResponseEntity.ok(mapOf(\"id\" to billId))\n"
        "    }\n"
        "}\n"
    ),
    "src/main/kotlin/demo/api/BillSearchController.kt": (
        "package demo.api\n\n"
        "@RestController\n"
        "class BillSearchController(private val service: BillService) {\n"
        "    @GetMapping(\"/bills\")\n"
        "    fun searchBills(): SearchPageDto = service.search()\n"
        "}\n"
    ),
    DTOS: (
        "package demo.api\n\n"
        "data class BillDto(\n"
        "    val id: Long,\n"
        "    val title: String,\n"
        "    val stage: BillStage,\n"
        "    val summary: String? = null,\n"
        ") {\n"
        "    fun shortTitle(): String = title.take(20)\n"
        "}\n\n"
        "enum class BillStage { FILED, PASSED }\n\n"
        "data class PriorityPageDto(\n"
        "    val rows: List<BillDto>,\n"
        ")\n\n"
        "data class SearchPageDto(\n"
        "    val hits: Int,\n"
        ")\n\n"
        "data class NoteRequest(\n"
        "    val text: String,\n"
        ")\n\n"
        "data class NoteDto(\n"
        "    val noteId: Long,\n"
        ")\n"
    ),
    SERVICE: (
        "package demo.api\n\n"
        "class BillService {\n"
        "    fun list(order: String, q: String?): List<BillDto> = TODO()\n"
        "    fun detail(id: Long): BillDto = TODO()\n"
        "    fun prioritized(): PriorityPageDto = TODO()\n"
        "    fun search(): SearchPageDto = TODO()\n"
        "    fun addNote(id: Long, note: NoteRequest): NoteDto = TODO()\n"
        "}\n"
    ),
}

BILLS_API = "src/features/bills/billsApi.ts"

# Its `getJson` adds the `/api`, so `/bills` is `/api/bills` and never the server's own `/bills`.
WEB = {
    BILLS_API: (
        "import { getJson, getPaged, postJson } from \"@/lib/api\";\n\n"
        "export async function fetchBills() {\n"
        "  return getPaged(\"/bills\", { item: billSchema });\n"
        "}\n\n"
        "export async function fetchBill(billId: number) {\n"
        "  return getJson(`/bills/${billId}`, { schema: billSchema });\n"
        "}\n\n"
        "export async function fetchPrioritized() {\n"
        "  return getPaged(\"/bills/prioritized\", { item: billSchema });\n"
        "}\n\n"
        "export async function addNote(billId: number, text: string) {\n"
        "  return postJson(`/bills/${billId}/notes`, { text });\n"
        "}\n\n"
        "export async function fetchRaw(billId: number) {\n"
        "  return getJson(`/bills/${billId}/raw`);\n"
        "}\n"
    ),
}


def _android(calls: int) -> dict:
    """A client with ``calls`` functions that list the bills, each in its own file."""
    return {
        f"app/src/main/kotlin/demo/Bills{n:02d}.kt": (
            "package demo\n\n"
            f"class Bills{n:02d}(private val client: HttpClient) {{\n"
            f"    suspend fun load{n:02d}() = client.get(\"/api/bills\")\n"
            "}\n"
        ) for n in range(calls)
    }


@unittest.skipUnless(_has("Kotlin", "TypeScript"), "needs the Kotlin and TypeScript grammars")
class ScopeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)

    def repo(self, name: str, files) -> Path:
        root = _commit_repo(self.home / name, files)
        self.assertEqual(_run(["init", "--provider", "static", "--repo", str(root)])[0], 0)
        return root

    def edit(self, root: Path, rel: str, old: str, new: str) -> None:
        path = root / rel
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1, f"{old!r} in {rel}")
        path.write_text(text.replace(old, new), encoding="utf-8")

    def impact(self, root: Path, **peers: Path):
        argv = ["impact", "--repo", str(root), "--json"]
        for name, path in peers.items():
            argv += ["--peer", f"{name}={path}"]
        code, out = _run(argv)
        self.assertEqual(code, 0)
        return json.loads(out)

    @staticmethod
    def sites(impact, endpoint: str):
        return [(s["peer"], s["name"]) for e in impact["wire"] if e["endpoint"] == endpoint for s in e["sites"]]


class ClientPrefixTests(ScopeCase):
    def test_a_call_whose_helper_adds_the_prefix_is_not_a_call_to_the_shorter_route(self):
        server, web = self.repo("server", SERVER), self.repo("web", WEB)
        self.edit(server, CONTROLLER, "val rows = service.list(order, q)", "val rows = service.list(order.lowercase(), q)")
        self.assertEqual(self.sites(self.impact(server, web=web), "GET /api/bills"), [("web", "fetchBills")])

    def test_the_shorter_route_does_not_name_that_client(self):
        server, web = self.repo("server", SERVER), self.repo("web", WEB)
        self.edit(server, DTOS, "val hits: Int", "val hits: Long")
        self.assertEqual(self.sites(self.impact(server, web=web), "GET /bills"), [])

    def test_the_clients_side_names_the_route_its_helper_reaches(self):
        server, web = self.repo("server", SERVER), self.repo("web", WEB)
        self.edit(web, BILLS_API, "getPaged(\"/bills\", { item: billSchema })", "getPaged(\"/bills\", { item: billSchema, size: 50 })")
        impact = self.impact(web, api=server)
        self.assertEqual(self.sites(impact, "ANY /bills") or self.sites(impact, "GET /bills"), [("api", "listBills")])

    def test_a_call_with_nothing_to_show_a_prefix_is_read_as_it_is_spelled(self):
        web = self.repo("web", {BILLS_API: "export async function fetchBills() {\n  return getPaged(\"/bills\");\n}\n"})
        server = self.repo("server", SERVER)
        self.edit(server, DTOS, "val hits: Int", "val hits: Long")
        self.edit(server, CONTROLLER, "val rows = service.list(order, q)", "val rows = service.list(order.lowercase(), q)")
        impact = self.impact(server, web=web)
        self.assertEqual(self.sites(impact, "GET /bills"), [("web", "fetchBills")])
        self.assertEqual(self.sites(impact, "GET /api/bills"), [])

    def test_a_client_that_calls_both_ways_is_named_for_both_routes(self):
        files = dict(SERVER)
        files["src/main/kotlin/demo/api/HealthController.kt"] = (
            "package demo.api\n\n@RestController\nclass HealthController {\n"
            "    @GetMapping(\"/health/live\")\n    fun live(): String = \"ok\"\n}\n")
        web = {BILLS_API: WEB[BILLS_API] + "\nexport async function fetchHealth() {\n  return getText(\"/health/live\");\n}\n"}
        server, web = self.repo("server", files), self.repo("web", web)
        self.edit(server, DTOS, "val hits: Int", "val hits: Long")
        self.edit(server, CONTROLLER, "val rows = service.list(order, q)", "val rows = service.list(order.lowercase(), q)")
        impact = self.impact(server, web=web)
        self.assertEqual(self.sites(impact, "GET /bills"), [("web", "fetchBills")])
        self.assertEqual(self.sites(impact, "GET /api/bills"), [("web", "fetchBills")])


class CallsTests(unittest.TestCase):
    """The reading of a client's calls against a backend's routes, without a repository around it."""

    @staticmethod
    def read(calls, routes, call):
        called = [{"method": None, "path": path, "file": file, "line": line} for line, (file, path) in enumerate(calls, 1)]
        served = [{"method": "GET", "path": path, "file": "C.kt", "line": line} for line, path in enumerate(routes, 1)]
        found = _Calls(called, served).routes(next(c for c in called if c["path"] == call))
        return [(route["path"], approximate) for route, approximate in found]

    def test_one_word_behind_the_clients_prefix_is_a_call_to_that_route(self):
        calls = [("a.ts", "/bills/{}"), ("a.ts", "/bills/search"), ("b.ts", "/notifications")]
        routes = ["/api/bills/{}", "/api/bills/search", "/api/notifications"]
        self.assertEqual(self.read(calls, routes, "/notifications"), [("/api/notifications", True)])

    def test_a_word_no_route_has_is_not_a_call_to_a_parameter_behind_the_prefix(self):
        calls = [("a.ts", "/bills/search"), ("a.ts", "/bills/{}"), ("b.ts", "/office")]
        routes = ["/api/bills/search", "/api/bills/{}", "/api/{}"]
        self.assertEqual(self.read(calls, routes, "/office"), [])

    def test_a_path_spelled_with_its_prefix_is_not_read_behind_another(self):
        calls = [("a.ts", "/{}/focus"), ("a.ts", "/api/clients")]
        routes = ["/api/bills/{}/focus", "/api/bills/{}/clients", "/api/clients"]
        self.assertEqual(self.read(calls, routes, "/api/clients"), [("/api/clients", False)])

    def test_a_file_with_another_helper_is_read_by_its_own_calls(self):
        calls = [("main.ts", "/bills/search"), ("main.ts", "/bills/{}"), ("main.ts", "/bills/{}/notes"),
                 ("operator.ts", "/clients/audit"), ("operator.ts", "/clients/{}/access"), ("operator.ts", "/clients")]
        routes = ["/api/bills/search", "/api/bills/{}", "/api/bills/{}/notes", "/api/clients", "/clients",
                  "/api/operator/clients/audit", "/api/operator/clients/{}/access", "/api/operator/clients"]
        self.assertEqual(self.read(calls, routes, "/clients"), [("/api/operator/clients", True)])

    def test_a_file_whose_calls_are_sent_as_they_are_spelled_keeps_them_so(self):
        calls = [("main.ts", "/bills/search"), ("main.ts", "/bills/{}"), ("ops.ts", "/health/live"), ("ops.ts", "/bills")]
        routes = ["/api/bills/search", "/api/bills/{}", "/api/bills", "/bills", "/health/live"]
        self.assertEqual(self.read(calls, routes, "/bills"), [("/bills", False)])

    def test_one_odd_call_does_not_set_the_repositorys_prefix(self):
        calls = [("a.ts", f"/bills/part{n}") for n in range(12)] + [("b.ts", "/sync/now"), ("c.ts", "/matches")]
        routes = [f"/api/bills/part{n}" for n in range(12)] + ["/internal/sync/now", "/internal/matches", "/api/matches"]
        self.assertEqual(self.read(calls, routes, "/matches"), [("/api/matches", True)])

    def test_a_route_behind_the_prefix_that_answers_another_method_is_not_the_one_called(self):
        called = [{"method": "GET", "path": path, "file": "a.ts", "line": line} for line, path in enumerate(("/bills/search", "/bills/{}", "/bills"), 1)]
        served = [{"method": method, "path": path, "file": "C.kt", "line": line} for line, (method, path) in enumerate(
            (("GET", "/api/bills/search"), ("GET", "/api/bills/{}"), ("POST", "/api/bills"), ("GET", "/bills")), 1)]
        self.assertEqual([(route["path"], approximate) for route, approximate in _Calls(called, served).routes(called[2])], [("/bills", False)])


class SiteLimitTests(ScopeCase):
    def test_a_repository_with_many_calls_does_not_hide_the_others(self):
        server, web, android = self.repo("server", SERVER), self.repo("web", WEB), self.repo("android", _android(9))
        self.edit(server, CONTROLLER, "val rows = service.list(order, q)", "val rows = service.list(order.lowercase(), q)")
        impact = self.impact(server, android=android, web=web)
        [entry] = [e for e in impact["wire"] if e["endpoint"] == "GET /api/bills"]
        self.assertEqual({s["peer"] for s in entry["sites"]}, {"android", "web"})
        self.assertEqual(len(entry["sites"]), 6)
        self.assertEqual(entry["moreSites"], 4)

    def test_more_repositories_than_the_limit_are_all_listed(self):
        sites = [{"peer": f"p{n}", "line": line} for n in range(8) for line in (1, 2)]
        shown, more = _cut(sites, 6)
        self.assertEqual(([site["peer"] for site in shown], {site["line"] for site in shown}, more), ([f"p{n}" for n in range(8)], {1}, 8))


class VerdictTests(ScopeCase):
    """What a change to the server does to the repositories that call it."""

    def setUp(self):
        super().setUp()
        self.server, self.web = self.repo("server", SERVER), self.repo("web", WEB)

    def verdict(self, *edits):
        for rel, old, new in edits:
            self.edit(self.server, rel, old, new)
        impact = self.impact(self.server, web=self.web)
        scope = {row["peer"]: row for row in impact["wireScope"]}
        self.assertEqual(list(scope), ["web"], impact)
        return scope["web"]["verdict"], scope["web"]["why"]

    def test_a_field_gone_from_a_response_breaks_its_clients(self):
        self.assertEqual(self.verdict((DTOS, "    val title: String,\n", ""), (DTOS, " = title.take(20)", " = \"\"")),
                         ("breaks", ["BillDto.title is gone"]))

    def test_a_renamed_field_breaks_them_and_says_what_came(self):
        self.assertEqual(self.verdict((DTOS, "    val title: String,\n", "    val name: String,\n"), (DTOS, " = title.take(20)", " = name")),
                         ("breaks", ["BillDto.title is gone", "BillDto gains name"]))

    def test_a_field_renamed_only_in_code_is_no_change(self):
        self.assertEqual(self.verdict((DTOS, "    val title: String,\n", "    @JsonProperty(\"title\")\n    val name: String,\n"),
                                      (DTOS, " = title.take(20)", " = name")), ("none", []))

    def test_a_field_of_another_type_breaks_them(self):
        self.assertEqual(self.verdict((DTOS, "    val id: Long,\n", "    val id: String,\n")),
                         ("breaks", ["BillDto.id: Long is now String"]))

    def test_a_wider_whole_number_is_the_same_on_the_wire(self):
        self.assertEqual(self.verdict((DTOS, "val noteId: Long", "val noteId: Int")), ("none", []))

    def test_a_field_that_can_now_be_null_breaks_them(self):
        self.assertEqual(self.verdict((DTOS, "    val title: String,\n", "    val title: String?,\n"), (DTOS, " = title.take(20)", " = \"\"")),
                         ("breaks", ["BillDto.title can now be null"]))

    def test_a_new_field_only_adds(self):
        self.assertEqual(self.verdict((DTOS, "    val title: String,\n", "    val title: String,\n    val sponsor: String?,\n")),
                         ("adds", ["BillDto gains sponsor"]))

    def test_a_new_enum_value_breaks_a_strict_reader(self):
        self.assertEqual(self.verdict((DTOS, "FILED, PASSED", "FILED, PASSED, VETOED")),
                         ("breaks", ["BillStage gains the value VETOED"]))

    def test_a_types_own_function_reaches_no_other_repository(self):
        self.edit(self.server, DTOS, "title.take(20)", "title.take(30)")
        impact = self.impact(self.server, web=self.web)
        self.assertEqual(impact["wire"], [])
        self.assertNotIn("wireScope", impact)

    def test_a_type_that_only_the_handler_takes_is_not_part_of_the_request(self):
        self.edit(self.server, CONTROLLER, "fun prioritized(): PriorityPageDto",
                  "fun prioritized(@AuthenticationPrincipal caller: Caller): PriorityPageDto")
        (self.server / "src/main/kotlin/demo/api/Caller.kt").write_text("package demo.api\n\ndata class Caller(\n    val id: Long,\n)\n", encoding="utf-8")
        _git(self.server, "add", "src")
        _git(self.server, "commit", "-m", "caller")
        self.edit(self.server, "src/main/kotlin/demo/api/Caller.kt", "val id: Long,", "val id: Long,\n    val firm: String,")
        self.assertEqual(self.impact(self.server, web=self.web)["wire"], [])

    def test_the_route_beside_a_changed_annotation_did_not_change(self):
        self.edit(self.server, CONTROLLER, "@GetMapping(\"/prioritized\")", "@GetMapping(\"/prioritized\", produces = [\"application/json\"])")
        self.assertEqual([e["endpoint"] for e in self.impact(self.server, web=self.web)["wire"]], ["GET /api/bills/prioritized"])

    def test_a_handlers_body_changes_nothing_when_its_response_is_typed(self):
        self.assertEqual(self.verdict((CONTROLLER, "val rows = service.list(order, q)", "val rows = service.list(order.lowercase(), q)")),
                         ("none", []))

    def test_a_handler_that_builds_its_response_by_hand_is_to_be_checked(self):
        verdict, why = self.verdict((CONTROLLER, "mapOf(\"id\" to billId)", "mapOf(\"billId\" to billId)"))
        self.assertEqual((verdict, why), ("check", ["raw changed, and its response names no type: Map<String, Any>"]))

    def test_a_map_that_becomes_a_type_is_to_be_checked(self):
        self.assertEqual(self.verdict((CONTROLLER, "fun raw(@PathVariable billId: Long): ResponseEntity<Map<String, Any>> {",
                                       "fun raw(@PathVariable billId: Long): ResponseEntity<NoteDto> {")),
                         ("check", ["raw: Map<String, Any> is now NoteDto"]))

    def test_text_that_becomes_a_number_breaks_them(self):
        self.assertEqual(self.verdict((DTOS, "    val title: String,\n", "    val title: Int,\n"), (DTOS, " = title.take(20)", " = \"\"")),
                         ("breaks", ["BillDto.title: String is now Int"]))

    def test_a_new_optional_parameter_only_adds_and_a_required_one_breaks(self):
        old = "        @RequestParam q: String?,\n"
        self.assertEqual(self.verdict((CONTROLLER, old, old + "        @RequestParam(required = false) party: String?,\n")),
                         ("adds", ["listBills takes the parameter party"]))
        self.assertEqual(self.verdict((CONTROLLER, "@RequestParam(required = false) party: String?", "@RequestParam party: String")),
                         ("breaks", ["listBills now needs the parameter party"]))

    def test_a_parameter_that_is_gone_breaks_the_clients_that_send_it(self):
        self.assertEqual(self.verdict((CONTROLLER, "        @RequestParam q: String?,\n", "")), ("breaks", ["listBills no longer takes the parameter q"]))

    def test_a_parameter_with_a_default_only_adds(self):
        old = "        @RequestParam q: String?,\n"
        self.assertEqual(self.verdict((CONTROLLER, old, old + "        @RequestParam limit: Int = 20,\n")), ("adds", ["listBills takes the parameter limit"]))

    def test_a_route_that_answers_another_method_is_gone(self):
        self.edit(self.server, CONTROLLER, "@GetMapping(\"/prioritized\")", "@PostMapping(\"/prioritized\")")
        impact = self.impact(self.server, web=self.web)
        self.assertEqual([e["endpoint"] for e in impact["wire"] if e.get("removed")], ["GET /api/bills/prioritized"])

    def test_another_method_on_a_path_that_was_served_is_a_new_route(self):
        rel = "src/features/bills/dropApi.ts"
        web = self.repo("admin", {**WEB, rel: "export async function dropBill(id: number) {\n  return client.delete(`/api/bills/${id}`);\n}\n"})
        self.edit(self.server, CONTROLLER, "    @GetMapping(\"/{billId}\")\n", "    @DeleteMapping(\"/{billId}\")\n    fun drop(@PathVariable billId: Long): NoteDto = TODO()\n\n    @GetMapping(\"/{billId}\")\n")
        impact = self.impact(self.server, web=web)
        self.assertEqual([(e["verdict"], e["why"]) for e in impact["wire"] if e["endpoint"] == "DELETE /api/bills/{}"], [("adds", ["DELETE /api/bills/{} is new"])])

    def test_a_request_body_that_needs_more_breaks_them(self):
        self.assertEqual(self.verdict((DTOS, "    val text: String,\n", "    val text: String,\n    val author: String,\n")),
                         ("breaks", ["NoteRequest now needs author"]))

    def test_a_request_body_with_a_new_optional_field_only_adds(self):
        self.assertEqual(self.verdict((DTOS, "    val text: String,\n", "    val text: String,\n    val author: String? = null,\n")),
                         ("adds", ["NoteRequest takes author"]))

    def test_a_stricter_request_field_is_to_be_checked(self):
        self.assertEqual(self.verdict((DTOS, "    val text: String,\n", "    @field:Size(max = 80)\n    val text: String,\n")),
                         ("check", ["NoteRequest.text's annotations changed"]))

    def test_a_response_of_another_type_is_compared_by_what_it_holds(self):
        self.assertEqual(self.verdict(
            (DTOS, "data class NoteDto(\n    val noteId: Long,\n", "data class NoteReceipt(\n    val noteId: Long,\n    val at: String,\n"),
            (CONTROLLER, "note: NoteRequest): NoteDto", "note: NoteRequest): NoteReceipt")), ("adds", ["NoteReceipt gains at"]))

    def test_a_list_that_becomes_a_page_breaks_them(self):
        self.assertEqual(self.verdict((CONTROLLER, "): Page<BillDto> {", "): List<BillDto> {")),
                         ("breaks", ["listBills: Page<BillDto> is now List<BillDto>"]))

    def test_a_route_that_is_gone_breaks_the_clients_that_call_it(self):
        self.edit(self.server, CONTROLLER, "    @GetMapping(\"/prioritized\")\n    fun prioritized(): PriorityPageDto = service.prioritized()\n\n", "")
        impact = self.impact(self.server, web=self.web)
        [entry] = [e for e in impact["wire"] if e["endpoint"] == "GET /api/bills/prioritized"]
        self.assertTrue(entry["removed"])
        self.assertEqual([(s["peer"], s["name"]) for s in entry["sites"]], [("web", "fetchPrioritized")])
        self.assertEqual([(r["peer"], r["verdict"], r["why"]) for r in impact["wireScope"]],
                         [("web", "breaks", ["GET /api/bills/prioritized is gone"])])

    def test_a_route_that_moves_to_another_path_breaks_them(self):
        self.assertEqual(self.verdict((CONTROLLER, "@GetMapping(\"/prioritized\")", "@GetMapping(\"/ranked\")")),
                         ("breaks", ["GET /api/bills/prioritized is gone"]))

    def test_a_deleted_controllers_routes_are_gone(self):
        (self.server / CONTROLLER).unlink()
        impact = self.impact(self.server, web=self.web)
        self.assertEqual([r["verdict"] for r in impact["wireScope"]], ["breaks"])
        self.assertEqual({e["endpoint"] for e in impact["wire"] if e.get("removed")},
                         {"GET /api/bills", "GET /api/bills/{}", "GET /api/bills/prioritized", "POST /api/bills/{}/notes", "GET /api/bills/{}/raw"})

    def test_a_route_that_moves_to_another_controller_is_not_gone(self):
        route = "    @GetMapping(\"/prioritized\")\n    fun prioritized(): PriorityPageDto = service.prioritized()\n\n"
        self.edit(self.server, CONTROLLER, route, "")
        path = self.server / "src/main/kotlin/demo/api/PriorityController.kt"
        path.write_text("package demo.api\n\n@RestController\n@RequestMapping(\"/api/bills\")\n"
                        "class PriorityController(private val service: BillService) {\n" + route + "}\n", encoding="utf-8")
        impact = self.impact(self.server, web=self.web)
        self.assertEqual([e for e in impact["wire"] if e.get("removed")], [])
        self.assertEqual([r["verdict"] for r in impact["wireScope"]], ["none"])

    def test_the_worst_of_several_changes_is_the_verdict_and_every_repository_is_named(self):
        ios = self.repo("ios", _android(2))
        self.edit(self.server, DTOS, "val noteId: Long", "val noteId: String")
        self.edit(self.server, DTOS, "    val title: String,\n", "    val title: String,\n    val sponsor: String?,\n")
        impact = self.impact(self.server, ios=ios, web=self.web)
        self.assertEqual([(r["peer"], r["verdict"], r["why"]) for r in impact["wireScope"]],
                         [("web", "breaks", ["NoteDto.noteId: Long is now String", "BillDto gains sponsor"]),
                          ("ios", "adds", ["BillDto gains sponsor"])])

    def test_the_text_leads_with_the_verdicts(self):
        self.edit(self.server, DTOS, "val noteId: Long", "val noteId: String")
        code, out = _run(["impact", "--repo", str(self.server), "--peer", f"web={self.web}"])
        self.assertEqual(code, 0)
        self.assertIn("Other repositories this change reaches:\n  - web: can break it. NoteDto.noteId: Long is now String\n", out)

    def test_a_base_that_is_a_range_gives_no_verdict_and_no_route_that_is_new(self):
        self.edit(self.server, DTOS, "val noteId: Long", "val noteId: String")
        code, out = _run(["impact", "--repo", str(self.server), "--base", "HEAD...", "--json", "--peer", f"web={self.web}"])
        self.assertEqual(code, 0)
        self.assertNotIn("wireScope", json.loads(out))

    def test_a_change_against_an_older_commit_is_judged_against_it(self):
        self.edit(self.server, DTOS, "val noteId: Long", "val noteId: String")
        _git(self.server, "commit", "-am", "retype")
        self.assertNotIn("wireScope", self.impact(self.server, web=self.web))
        code, out = _run(["impact", "--repo", str(self.server), "--base", "HEAD~1", "--json", "--peer", f"web={self.web}"])
        self.assertEqual((code, [(r["verdict"], r["why"]) for r in json.loads(out)["wireScope"]]),
                         (0, [("breaks", ["NoteDto.noteId: Long is now String"])]))

    def test_a_clients_own_change_has_no_verdict(self):
        self.edit(self.web, BILLS_API, "{ item: billSchema });\n}\n\nexport async function fetchBill(", "{ item: billSchema, size: 5 });\n}\n\nexport async function fetchBill(")
        impact = self.impact(self.web, api=self.server)
        self.assertTrue(impact["wire"])
        self.assertNotIn("wireScope", impact)

    def test_a_changed_serializer_is_to_be_checked_in_every_client(self):
        path = self.server / "build.gradle.kts"
        path.write_text("dependencies {\n    implementation(\"com.fasterxml.jackson.module:jackson-module-kotlin\")\n}\n", encoding="utf-8")
        _git(self.server, "add", "build.gradle.kts")
        self.assertEqual(self.verdict(), ("check", ["build.gradle.kts:2 changes how every response is serialized"]))


@unittest.skipUnless(_has("Kotlin", "Java", "TypeScript"), "needs the Kotlin, Java and TypeScript grammars")
class ShapeTests(ScopeCase):
    """What a declaration says of the wire, in the forms that are easy to read as no change."""

    def verdict(self, handler, types, *edits, language="kt", extra=None, call="/api/events/${id}"):
        """The verdict for the client of one route after ``edits`` to the file of ``types``, or of the handler."""
        api = f"src/main/{'kotlin' if language == 'kt' else 'java'}/demo/api"
        head = "package demo.api" + (";" if language == "java" else "") + "\n\n"
        files = {
            f"{api}/EventController.{language}": head + "@RestController\n@RequestMapping(\"/api/events\")\npublic class EventController {\n" + handler + "}\n",
            f"{api}/EventDtos.{language}": head + types,
            **{name if name.startswith("src/") else f"{api}/{name}": text for name, text in (extra or {}).items()},
        }
        self.count = getattr(self, "count", 0) + 1
        server = self.repo(f"server{self.count}", files)
        web = self.repo(f"web{self.count}", {"src/eventsApi.ts": (
            "export async function fetchEvent(id: number) {\n  return getJson(`" + call + "`);\n}\n")})
        for rel, before, after in edits:
            self.edit(server, rel if rel.startswith("src/") else f"{api}/{rel}" if "." in rel else f"{api}/{rel}.{language}", before, after)
        scope = self.impact(server, web=web).get("wireScope", [])
        return [(row["verdict"], row["why"]) for row in scope]

    GET = "    @GetMapping(\"/{id}\")\n    fun event(@PathVariable id: Long): EventDto = TODO()\n"

    def test_a_path_variable_of_another_type_breaks_its_clients(self):
        types = "data class EventDto(\n    val at: String,\n)\n"
        self.assertEqual(self.verdict(self.GET, types, ("EventController", "id: Long", "id: UUID")),
                         [("breaks", ["event's path variable id: Long is now UUID"])])
        self.assertEqual(self.verdict(self.GET, types, ("EventController", "id: Long", "eventId: String")), [("none", [])])
        self.assertEqual(self.verdict(self.GET.replace("Long", "String"), types, ("EventController", "id: String", "id: UUID")),
                         [("check", ["event's path variable id: String is now UUID"])])

    def test_a_path_variable_is_compared_when_the_handler_reads_another_too(self):
        handler = "    @GetMapping(\"/{kind}/{id}\")\n    fun event(@PathVariable id: String): EventDto = TODO()\n"
        web = "data class EventDto(\n    val at: String,\n)\n"
        self.assertEqual(self.verdict(handler, web, ("EventController", "@PathVariable id: String", "@PathVariable kind: String, @PathVariable id: Long"), call="/api/events/votes/${id}"),
                         [("check", ["event's path variable id: String is now Long"])])

    def test_a_parameter_that_takes_any_text_still_takes_what_it_took(self):
        handler = "    @GetMapping(\"/{id}\")\n    fun event(@PathVariable id: Long, @RequestParam page: Int, @RequestParam tags: List<String>): EventDto = TODO()\n"
        types = "data class EventDto(\n    val at: String,\n)\n"
        self.assertEqual(self.verdict(handler, types, ("EventController", "page: Int", "page: String")), [("none", [])])
        self.assertEqual(self.verdict(handler, types, ("EventController", "tags: List<String>", "tags: List<Long>")),
                         [("check", ["event's parameter tags: String is now Long"])])

    def test_a_field_gone_from_one_kind_of_a_sealed_response_breaks_its_clients(self):
        types = ("sealed interface EventDto {\n    val at: String\n}\n\n"
                 "data class VoteDto(\n    override val at: String,\n    val yeas: Int,\n) : EventDto\n\n"
                 "data class HearingDto(\n    override val at: String,\n) : EventDto\n")
        self.assertEqual(self.verdict(self.GET, types, ("EventDtos", "    val yeas: Int,\n", "")), [("breaks", ["VoteDto.yeas is gone"])])
        self.assertEqual(self.verdict(self.GET, types, ("EventDtos", "data class HearingDto", "data class NoticeDto(\n    override val at: String,\n) : EventDto\n\ndata class HearingDto")),
                         [("breaks", ["EventDto gains the kind NoticeDto"])])

    def test_a_changed_kind_of_an_open_type_is_to_be_checked(self):
        types = "interface EventDto {\n    val at: String\n}\n\ndata class VoteDto(\n    override val at: String,\n    val yeas: Int,\n) : EventDto\n"
        self.assertEqual(self.verdict(self.GET, types, ("EventDtos", "    val yeas: Int,\n", "")), [("check", ["VoteDto.yeas is gone"])])

    def test_a_type_beside_the_one_a_response_holds_did_not_change_it(self):
        types = ("abstract class Timed {\n    val at: String = \"\"\n}\n\nclass EventDto(\n    val name: String,\n) : Timed()\n\n"
                 "class ClockDto(\n    val zone: String,\n) : Timed()\n")
        self.assertEqual(self.verdict(self.GET, types, ("EventDtos", "    val zone: String,\n", "    val place: String,\n")), [])

    def test_the_type_of_the_same_name_that_a_field_names_is_the_one_compared(self):
        types = ("object Votes {\n    data class Row(\n        val name: String,\n    )\n}\n\n"
                 "object Notes {\n    data class Row(\n        val text: String,\n        val by: String,\n    )\n}\n\n"
                 "data class EventDto(\n    val rows: List<Notes.Row>,\n)\n")
        self.assertEqual(self.verdict(self.GET, types, ("EventDtos", "        val by: String,\n", "")), [("breaks", ["Row.by is gone"])])

    def test_a_change_to_one_of_several_types_a_name_may_mean_is_to_be_checked(self):
        types = "import demo.votes.*\nimport demo.notes.*\n\ndata class EventDto(\n    val row: RowDto,\n    val at: String,\n)\n"
        extra = {"Votes.kt": "package demo.api\n\ndata class RowDto(\n    val name: String,\n)\n", "Notes.kt": "package demo.api\n\ndata class RowDto(\n    val text: String,\n    val by: String,\n)\n"}
        self.assertEqual(self.verdict(self.GET, types, ("Notes.kt", "    val by: String,\n", ""), ("EventDtos", "    val at: String,\n", "    val at: String,\n    val on: String,\n"), extra=extra),
                         [("check", ["RowDto.by is gone", "EventDto gains on"])])

    def test_of_two_types_of_one_name_the_imported_one_is_compared(self):
        extra = {"votes/RowDto.kt": "package demo.api.votes\n\ndata class RowDto(\n    val name: String,\n)\n", "notes/RowDto.kt": "package demo.api.notes\n\ndata class RowDto(\n    val text: String,\n    val by: String,\n)\n"}
        types = "import demo.api.notes.RowDto\n\ndata class EventDto(\n    val row: RowDto,\n)\n"
        self.assertEqual(self.verdict(self.GET, types, ("notes/RowDto.kt", "    val by: String,\n", ""), extra=extra), [("breaks", ["RowDto.by is gone"])])

    def test_a_field_gone_from_what_a_response_extends_breaks_its_clients(self):
        types = "abstract class Timed {\n    val at: String = \"\"\n    val zone: String = \"\"\n}\n\nclass EventDto(\n    val name: String,\n) : Timed()\n"
        self.assertEqual(self.verdict(self.GET, types, ("EventDtos", "    val zone: String = \"\"\n", "")), [("breaks", ["EventDto.zone is gone"])])

    def test_a_field_moved_to_a_generic_base_keeps_the_response(self):
        base = "open class Paged<T>(\n    val items: List<T>,\n)\n\n"
        self.assertEqual(self.verdict(self.GET, base + "class EventDto(\n    val items: List<String>,\n)\n",
                                      ("EventDtos", "class EventDto(\n    val items: List<String>,\n)", "class EventDto(rows: List<String>) : Paged<String>(rows)")),
                         [("none", [])])

    def test_a_generic_base_of_another_type_breaks_its_clients(self):
        types = ("open class Listed<R>(\n    val items: List<R>,\n)\n\nopen class Paged<K, T>(rows: List<T>, val next: K) : Listed<T>(rows)\n\n"
                 "class EventDto(rows: List<Int>) : Paged<String, Int>(rows, \"\")\n")
        self.assertEqual(self.verdict(self.GET, types, ("EventDtos", "class EventDto(rows: List<Int>) : Paged<String, Int>", "class EventDto(rows: List<Boolean>) : Paged<String, Boolean>")),
                         [("breaks", ["EventDto.items: Int is now Boolean"])])

    def test_a_field_gone_from_a_base_that_shares_its_name_breaks_the_clients(self):
        types = ("object Votes {\n    open class Base(\n        val yeas: Int,\n        val nays: Int,\n    )\n}\n\n"
                 "object Notes {\n    open class Base(\n        val text: String,\n    )\n}\n\nclass EventDto : Votes.Base(1, 2)\n")
        self.assertEqual(self.verdict(self.GET, types, ("EventDtos", "        val nays: Int,\n", "")), [("breaks", ["EventDto.nays is gone"])])

    def test_a_request_field_a_generic_base_is_given_as_nullable_may_be_left_out(self):
        handler = self.GET.replace("id: Long", "id: Long, @RequestBody change: EventChange")
        base = "data class EventDto(\n    val at: String,\n)\n\nopen class Noted<T>(\n    val note: T,\n)\n\n"
        own = ("EventDtos", "class EventChange(\n    val note: String?,\n)")
        for given, expected in (("String?", ("none", [])), ("String", ("breaks", ["EventChange now needs note"]))):
            with self.subTest(given=given):
                self.assertEqual(self.verdict(handler, base + own[1] + "\n", (*own, f"class EventChange(text: {given}) : Noted<{given}>(text)")), [expected])

    def test_a_java_field_of_a_generic_base_takes_the_type_it_is_given(self):
        handler = "    @GetMapping(\"/{id}\")\n    public EventDto event(@PathVariable Long id) { return null; }\n"
        types = "class Paged<T> {\n    public T first;\n}\n\nclass EventDto extends Paged<Integer> {\n    public String at;\n}\n"
        self.assertEqual(self.verdict(handler, types, ("EventDtos", "Paged<Integer>", "Paged<Boolean>"), language="java"),
                         [("breaks", ["EventDto.first: Integer is now Boolean"])])

    def test_a_field_that_is_now_left_out_breaks_its_clients(self):
        types = "data class EventDto(\n    val at: String,\n    val by: String,\n)\n"
        self.assertEqual(self.verdict(self.GET, types, ("EventDtos", "    val by: String,\n", "    @JsonIgnore\n    val by: String,\n")), [("breaks", ["EventDto.by is gone"])])

    def test_a_request_that_takes_less_than_it_did_breaks_its_clients(self):
        handler = self.GET.replace("id: Long", "id: Long, @RequestBody change: EventChange")
        types = ("data class EventDto(\n    val at: String,\n)\n\nenum class EventKind { VOTE, HEARING }\n\n"
                 "data class EventChange(\n    val kind: EventKind,\n    val note: String = \"\",\n)\n")
        self.assertEqual(self.verdict(handler, types, ("EventDtos", "VOTE, HEARING", "VOTE")), [("breaks", ["EventKind loses the value HEARING"])])
        self.assertEqual(self.verdict(handler, types, ("EventDtos", "note: String = \"\"", "note: String")), [("breaks", ["EventChange now needs note"])])

    def test_a_handler_that_lists_maps_is_to_be_checked(self):
        handler = "    @GetMapping(\"/{id}\")\n    fun event(@PathVariable id: Long): List<Map<String, Any>> {\n        return rows(id)\n    }\n"
        self.assertEqual(self.verdict(handler, "class EventDto\n", ("EventController", "return rows(id)", "return rows(id).take(5)")),
                         [("check", ["event changed, and its response names no type: List<Map<String, Any>>"])])

    def test_a_changed_tests_type_of_the_same_name_is_not_the_one_on_the_wire(self):
        types = "interface EventDto {\n    val at: String\n    val by: String\n}\n"
        fake = "src/test/kotlin/demo/api/EventTest.kt"
        extra = {fake: "package demo.api\n\nclass EventTest {\n    class EventDto(val at: String)\n}\n\nclass FakeEvent : EventDto\n"}
        self.assertEqual(self.verdict(self.GET, types, ("EventDtos", "    val by: String\n", ""), (fake, "class FakeEvent : EventDto\n", "class FakeEvent : EventDto\n\nclass OtherEvent : EventDto\n"), extra=extra),
                         [("breaks", ["EventDto.by is gone"])])

    def test_a_type_alias_is_the_type_it_stands_for(self):
        types = "typealias Rows = List<RowDto>\n\ndata class RowDto(\n    val name: String,\n    val by: String,\n)\n\ndata class EventDto(\n    val rows: Rows,\n    val at: String,\n)\n"
        self.assertEqual(self.verdict(self.GET, types, ("EventDtos", "    val by: String,\n", ""), ("EventDtos", "    val at: String,\n", "    val at: String,\n    val on: String,\n")),
                         [("breaks", ["RowDto.by is gone", "EventDto gains on"])])

    def test_a_java_getter_is_a_field_of_the_response(self):
        handler = "    @GetMapping(\"/{id}\")\n    public EventDto event(@PathVariable Long id) { return null; }\n"
        types = ("public class EventDto {\n    private String at;\n    private String secret;\n    public String getAt() { return at; }\n"
                 "    public String getLabel() { return at; }\n    public boolean isOpen() { return true; }\n    @JsonIgnore\n    public String getHidden() { return at; }\n}\n")
        label = "    public String getLabel() { return at; }\n"
        self.assertEqual(self.verdict(handler, types, ("EventDtos", label, ""), language="java"), [("breaks", ["EventDto.label is gone"])])
        self.assertEqual(self.verdict(handler, types, ("EventDtos", label, "    @JsonProperty(\"title\")\n" + label), language="java"),
                         [("breaks", ["EventDto.label is gone", "EventDto gains title"])])
        self.assertEqual(self.verdict(handler, types, ("EventDtos", "    private String secret;\n", ""), ("EventDtos", "getHidden", "getVeiled"), language="java"), [("none", [])])

    def test_an_object_that_holds_the_parameters_is_compared(self):
        types = "data class EventDto(\n    val at: String,\n)\n\ndata class EventFilter(\n    val q: String?,\n)\n"
        for annotation, effect in (("@ModelAttribute ", "breaks"), ("", "check")):  # without one it may be the caller's identity
            with self.subTest(annotation=annotation):
                handler = self.GET.replace("id: Long", f"id: Long, {annotation}filter: EventFilter")
                self.assertEqual(self.verdict(handler, types, ("EventDtos", "val q: String?", "val q: String")), [(effect, ["EventFilter now needs q"])])

    def test_a_simple_parameter_without_an_annotation_is_an_optional_one(self):
        types = "data class EventDto(\n    val at: String,\n)\n"
        self.assertEqual(self.verdict(self.GET, types, ("EventController", "id: Long", "id: Long, page: Int?")), [("adds", ["event takes the parameter page"])])
        self.assertEqual(self.verdict(self.GET, types, ("EventController", "id: Long", "id: Long, request: HttpServletRequest")), [("none", [])])

    def test_a_request_field_that_no_longer_takes_null_breaks_the_clients_that_send_it(self):
        handler = self.GET.replace("id: Long", "id: Long, @RequestBody change: EventChange")
        types = "data class EventDto(\n    val at: String,\n)\n\ndata class EventChange(\n    val note: String? = null,\n)\n"
        self.assertEqual(self.verdict(handler, types, ("EventDtos", "note: String? = null", "note: String = \"\"")),
                         [("breaks", ["EventChange.note can no longer be null"])])
        types = types.replace("note: String? = null", "tags: List<String?>")
        self.assertEqual(self.verdict(handler, types, ("EventDtos", "List<String?>", "List<String>")),
                         [("breaks", ["EventChange.tags: List<String?> is now List<String>"])])


class SiblingQueryTests(ScopeCase):
    """``graph query ... --in NAME``: a question about a sibling repository, answered from its map."""

    def setUp(self):
        super().setUp()
        self.server, self.web, self.admin = self.repo("server", SERVER), self.repo("web", WEB), self.repo("admin", {
            "src/bills.ts": "export function fetchBills() {\n  return 1;\n}\n\nexport function show() {\n  return fetchBills();\n}\n"})

    def query(self, *argv, code=0):
        err = io.StringIO()
        with redirect_stderr(err):
            out = io.StringIO()
            with redirect_stdout(out):
                got = main(["graph", "query", *argv, "--repo", str(self.server),
                            "--peer", f"acme-web={self.web}", "--peer", f"acme-admin={self.admin}"])
        self.assertEqual(got, code, err.getvalue())
        return out.getvalue() if code == 0 else err.getvalue()

    def test_it_answers_from_the_named_repositorys_map(self):
        rows = json.loads(self.query("defs", "fetchBills", "--in", "acme-web", "--json"))
        self.assertEqual([row["path"] for row in rows], [BILLS_API])
        rows = json.loads(self.query("callers", "fetchBills", "--in", "acme-admin", "--json"))
        self.assertEqual([(row["name"], row["path"]) for row in rows], [("show", "src/bills.ts")])
        self.assertEqual(json.loads(self.query("defs", "fetchBills", "--json")), [])  # this one has none

    def test_a_part_of_the_name_is_enough_when_it_is_one_repositorys(self):
        rows = json.loads(self.query("defs", "fetchBills", "--in", "Web", "--json"))
        self.assertEqual([row["path"] for row in rows], [BILLS_API])

    def test_a_name_that_is_none_or_several_is_refused_with_the_names_there_are(self):
        for name in ("acme", "ios"):
            error = self.query("defs", "fetchBills", "--in", name, code=2)
            self.assertIn("acme-web, acme-admin", error)
            self.assertIn(name, error)

    def test_the_text_says_whose_paths_they_are(self):
        self.assertEqual(self.query("defs", "fetchBills", "--in", "acme-web").splitlines(),
                         ["in acme-web:", f"  fetchBills  [function]  {BILLS_API}:3"])

    def test_a_repository_without_a_map_says_so(self):
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = main(["graph", "query", "defs", "x", "--in", "ios", "--repo", str(self.server), "--peer", f"ios={self.home / 'nowhere'}"])
        self.assertEqual(code, 2)
        self.assertIn("ios: no Skyhook map there", err.getvalue())

    def test_the_other_side_of_the_wire_is_not_asked_of_a_sibling(self):
        self.assertIn("--in", self.query("consumers", "/api/bills", "--in", "acme-web", code=2))

    def test_it_needs_no_map_here(self):
        bare = _commit_repo(self.home / "bare", {"a.py": "x = 1\n"})
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["graph", "query", "defs", "fetchBills", "--in", "web", "--json", "--repo", str(bare), "--peer", f"web={self.web}"])
        self.assertEqual((code, len(json.loads(out.getvalue()))), (0, 1))
        self.assertFalse((bare / ".skyhook").exists())


@unittest.skipUnless(_has("Kotlin"), "needs the Kotlin grammar")
class KotlinFieldTests(unittest.TestCase):
    def test_a_constructor_propertys_default_is_not_a_field(self):
        source = b"class Bill(\n    val stage: Stage? = null,\n    val limit: Int = DEFAULT_LIMIT,\n    var open: Boolean,\n)\n"
        fields = [d.name for d in extract_file("Bill.kt", "Kotlin", source).defs if d.structural_kind == "field"]
        self.assertEqual(fields, ["stage", "limit", "open"])


if __name__ == "__main__":
    unittest.main()
