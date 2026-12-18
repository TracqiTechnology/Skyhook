"""Endpoint extraction: the routes a file serves and the paths it calls."""
import unittest

from skyhook import grammars
from skyhook.astextract import extract_file
from skyhook.endpoints import normalize_path


def _has(lang):
    return grammars.get_language(lang, "") is not None


def _endpoints(name, lang, src):
    fa = extract_file(name, lang, src.encode("utf-8"))
    return [(e.role, e.method, e.path, e.enclosing or e.handler, e.types) for e in fa.endpoints]


class NormalizeTests(unittest.TestCase):
    def test_parameters_of_every_framework_become_one_placeholder(self):
        self.assertEqual(normalize_path("/api/bills/{billId}"), "/api/bills/{}")
        self.assertEqual(normalize_path("/api/items/{id:\\d+}/tags"), "/api/items/{}/tags")
        self.assertEqual(normalize_path("/api/runs/:id/files/*path"), "/api/runs/{}/files/{}")
        self.assertEqual(normalize_path("/reports/\x00/rows"), "/reports/{}/rows")

    def test_query_fragment_scheme_and_host_are_dropped(self):
        self.assertEqual(normalize_path("https://api.example.com/v1/bills?page=2#top"), "/v1/bills")

    def test_a_query_string_appended_to_the_last_segment_is_dropped(self):
        # `/activities${query}`: the interpolation is a query string, not a segment.
        self.assertEqual(normalize_path("/api/activities\x00"), "/api/activities")

    def test_an_unresolved_base_url_is_dropped_only_when_asked(self):
        self.assertEqual(normalize_path("\x00/catalog/makes", leading_base=True), "/catalog/makes")
        self.assertEqual(normalize_path("\x00/catalog/makes"), "/{}/catalog/makes")

    def test_api_roots_that_are_also_directory_names_are_paths(self):
        for text, want in (("/users/{id}", "/users/{}"), ("/system/health", "/system/health"),
                           ("/library/items", "/library/items"), ("/private/notes/{id}", "/private/notes/{}")):
            self.assertEqual(normalize_path(text), want)

    def test_text_that_is_not_a_path_is_rejected(self):
        for text in ("application/json", "/usr/local/bin", "hello world/x", "/{id}", "", "/a b/c"):
            self.assertIsNone(normalize_path(text), text)


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class SpringKotlinTests(unittest.TestCase):
    SRC = (
        "package a\n"
        "@RestController\n"
        "@RequestMapping(\"/api/bills\")\n"
        "class BillController {\n"
        "    @GetMapping(\"/{billId}\")\n"
        "    fun get(@PathVariable billId: Long): ResponseEntity<BillDetailDto> = TODO()\n"
        "    @PostMapping(path = [\"/tune-files\", \"/tune_files\"])\n"
        "    fun add(): List<TuneFileJson> = TODO()\n"
        "    @RequestMapping(value = [\"/x\"], method = [RequestMethod.PUT])\n"
        "    fun put() {}\n"
        "}\n"
    )

    def test_class_prefix_method_paths_aliases_and_methods(self):
        served = [(m, p, h) for r, m, p, h, _ in _endpoints("BillController.kt", "Kotlin", self.SRC) if r == "served"]
        self.assertEqual(served, [
            ("GET", "/api/bills/{}", "get"),
            ("POST", "/api/bills/tune-files", "add"),
            ("POST", "/api/bills/tune_files", "add"),
            ("PUT", "/api/bills/x", "put"),
        ])

    def test_the_handlers_response_types_are_kept(self):
        types = {p: t for r, _, p, _, t in _endpoints("BillController.kt", "Kotlin", self.SRC) if r == "served"}
        self.assertEqual(types["/api/bills/{}"], ["ResponseEntity", "BillDetailDto"])
        self.assertEqual(types["/api/bills/tune-files"], ["List", "TuneFileJson"])

    def test_a_mapping_with_no_path_serves_the_class_prefix_and_every_verb_is_read(self):
        src = (
            "@RestController\n@RequestMapping(\"/api/bills\")\nclass BillController {\n"
            "    @GetMapping\n    fun list(): List<BillDto> = TODO()\n"
            "    @PutMapping(\"/{id}\")\n    fun put(): BillDto = TODO()\n"
            "    @PatchMapping(\"/{id}\")\n    fun patch(): BillDto = TODO()\n"
            "}\n"
        )
        served = [(m, p, h) for r, m, p, h, _ in _endpoints("BillController.kt", "Kotlin", src) if r == "served"]
        self.assertEqual(served, [("GET", "/api/bills", "list"), ("PUT", "/api/bills/{}", "put"), ("PATCH", "/api/bills/{}", "patch")])

    def test_the_class_prefix_survives_the_grammars_misparse_of_stacked_class_annotations(self):
        # A marker annotation after `@RequestMapping(...)` makes the grammar read
        # the class's annotations as an expression before the class.
        src = (
            "package a\n\n@RestController\n@RequestMapping(\"/api/search\")\n@LobbyistOnly\n"
            "class BillSearchController(\n    private val service: BillSearchService,\n) {\n"
            "    @GetMapping(\"/bills\")\n    fun search(): SearchPageDto = TODO()\n}\n"
        )
        served = [(m, p) for r, m, p, _, _ in _endpoints("BillSearchController.kt", "Kotlin", src) if r == "served"]
        self.assertEqual(served, [("GET", "/api/search/bills")])

    def test_one_mapping_with_two_methods_serves_both(self):
        src = (
            "@RestController\n@RequestMapping(\"/api/items\")\nclass C {\n"
            "    @RequestMapping(\"/{id}\", method = [RequestMethod.POST, RequestMethod.PUT])\n    fun save() {}\n}\n"
        )
        served = [(m, p) for r, m, p, _, _ in _endpoints("C.kt", "Kotlin", src) if r == "served"]
        self.assertEqual(served, [("POST", "/api/items/{}"), ("PUT", "/api/items/{}")])

    def test_a_class_prefix_does_not_leak_into_the_next_class(self):
        # The grammar swallows `@RequestMapping(value = [...]) class ClientController {...}`
        # into an expression; the class after it has its own annotations and no prefix.
        src = (
            "package a\n\n@RestController\n@RequestMapping(value = [\"/api/clients\"])\n"
            "class ClientController {\n    @GetMapping(\"/{id}/interests\")\n    fun interests(): List<InterestDto> = TODO()\n}\n\n"
            "@RestController\nclass NoPrefix {\n    @PostMapping(\"/webhooks/stripe\")\n    fun hook(): String = \"\"\n}\n"
        )
        served = [(m, p) for r, m, p, _, _ in _endpoints("C.kt", "Kotlin", src) if r == "served"]
        self.assertIn(("POST", "/webhooks/stripe"), served)
        self.assertNotIn(("POST", "/api/clients/webhooks/stripe"), served)

    def test_a_mapping_path_from_a_constant(self):
        src = (
            "const val BILL_PATH = \"/bills/{id}\"\n\n@RestController\n@RequestMapping(\"/api/v1\")\nclass C {\n"
            "    @GetMapping(BILL_PATH)\n    fun one(): BillDto = TODO()\n"
            "    @GetMapping(Paths.ELSEWHERE)\n    fun other(): BillDto = TODO()\n}\n"
        )
        served = [(m, p, h) for r, m, p, h, _ in _endpoints("C.kt", "Kotlin", src) if r == "served"]
        # A constant from another file is unknown: no route, rather than the bare class prefix.
        self.assertEqual(served, [("GET", "/api/v1/bills/{}", "one")])

    def test_annotation_strings_are_not_called_paths(self):
        self.assertEqual([e for e in _endpoints("BillController.kt", "Kotlin", self.SRC) if e[0] == "called"], [])


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class KotlinClientTests(unittest.TestCase):
    def test_templates_constants_and_segment_lists(self):
        src = (
            "const val CALENDAR = \"/api/committee-calendar\"\n"
            "class Api(val baseUrl: String) {\n"
            "    suspend fun load(id: String) {\n"
            "        client.get(\"$baseUrl/catalog/model-years/${id}\")\n"
            "        client.get(\"$CALENDAR/meetings\")\n"
            "        request(HttpMethod.Post, listOf(\"admiral\", \"plans\", id))\n"
            "    }\n"
            "}\n"
        )
        called = {(m, p, enc) for r, m, p, enc, _ in _endpoints("Api.kt", "Kotlin", src) if r == "called"}
        self.assertIn(("GET", "/catalog/model-years/{}", "load"), called)
        self.assertIn(("GET", "/api/committee-calendar/meetings", "load"), called)
        self.assertIn(("POST", "/admiral/plans/{}", "load"), called)

    def test_a_path_constant_passed_by_name(self):
        src = (
            "object Paths { const val PLANS = \"/api/admiral/plans\" }\n"
            "const val RUNS = \"/api/admiral/runs\"\n"
            "class A {\n    suspend fun list() = client.get(Paths.PLANS)\n    suspend fun runs() = client.get(RUNS)\n}\n"
        )
        called = [(m, p, enc) for r, m, p, enc, _ in _endpoints("A.kt", "Kotlin", src) if r == "called"]
        self.assertIn(("GET", "/api/admiral/plans", "list"), called)
        self.assertIn(("GET", "/api/admiral/runs", "runs"), called)

    def test_a_literal_made_only_of_constants_keeps_its_call(self):
        src = (
            "class AmendmentClient(private val baseUrl: String) {\n"
            "    fun amendments(id: String) = rest.get(\"$baseUrl$PATH_AMENDMENTS\")\n"
            "    companion object { const val PATH_AMENDMENTS = \"/api/amendments/list\" }\n"
            "}\n"
        )
        called = [(m, p, enc) for r, m, p, enc, _ in _endpoints("A.kt", "Kotlin", src) if r == "called"]
        self.assertIn(("GET", "/api/amendments/list", "amendments"), called)

    def test_security_rules_are_not_calls(self):
        src = (
            "class Security {\n    fun chain(http: HttpSecurity) = http.authorizeHttpRequests {\n"
            "        it.requestMatchers(\"/api/admin/users\").hasRole(\"ADMIN\")\n"
            "        it.requestMatchers(HttpMethod.GET, \"/api/public/bills\").permitAll()\n    }\n}\n"
        )
        self.assertEqual([e for e in _endpoints("Security.kt", "Kotlin", src) if e[0] == "called"], [])

    def test_each_class_sees_its_own_companion_constant(self):
        src = (
            "class BillsApi {\n    fun load() = http.get(PATH)\n\n"
            "    companion object {\n        private const val PATH = \"/api/bills\"\n    }\n}\n\n"
            "class ClientsApi {\n    fun load() = http.get(PATH)\n\n"
            "    companion object {\n        private const val PATH = \"/api/clients\"\n    }\n}\n\n"
            "object Paths {\n    const val PLANS = \"/api/plans\"\n}\n\n"
            "class PlansApi {\n    fun list() = http.get(Paths.PLANS)\n}\n"
        )
        found = {(e.path, e.enclosing, e.line) for e in extract_file("Api.kt", "Kotlin", src.encode()).endpoints if e.method}
        self.assertEqual(found, {("/api/bills", "load", 2), ("/api/clients", "load", 10), ("/api/plans", "list", 22)})

    def test_class_constants_in_java_and_swift_stay_in_their_class(self):
        java = (
            "class BillsApi {\n    private static final String PATH = \"/api/bills\";\n    void load() { http.get(PATH); }\n}\n"
            "class ClientsApi {\n    private static final String PATH = \"/api/clients\";\n    void load() { http.get(PATH); }\n}\n"
        )
        swift = (
            "struct BillsApi {\n    static let path = \"/api/bills\"\n    func load() { client.get(Self.path) }\n}\n"
            "struct ClientsApi {\n    static let path = \"/api/clients\"\n    func load() { client.get(path: Self.path) }\n}\n"
        )
        for name, language, src in (("Api.java", "Java", java), ("Api.swift", "Swift", swift)):
            found = [(e.method, e.path, e.enclosing, e.line) for e in extract_file(name, language, src.encode()).endpoints]
            self.assertEqual(found, [("GET", "/api/bills", "load", 3), ("GET", "/api/clients", "load", 7)], name)

    def test_a_parameter_shadows_a_file_constant(self):
        src = "private const val path = \"/api/bills\"\nclass Http {\n    fun call(path: String) = client.get(path)\n}\n"
        self.assertEqual([e for e in _endpoints("Http.kt", "Kotlin", src) if e[0] == "called" and e[1]], [])

    def test_a_list_of_words_is_not_a_path(self):
        src = "fun f() { show(listOf(\"draft\" to \"Draft\", \"done\" to \"Done\")); pick(listOf(\"PENDING\", \"DONE\")) }\n"
        self.assertEqual(_endpoints("F.kt", "Kotlin", src), [])


@unittest.skipUnless(_has("Java"), "java grammar not installed")
class SpringJavaTests(unittest.TestCase):
    def test_class_and_method_mappings(self):
        src = (
            "@RestController\n@RequestMapping(\"/api/v1\")\n"
            "class C {\n"
            "  @GetMapping(\"/b/{id}\") public ResponseEntity<Foo> b() { return null; }\n"
            "  @DeleteMapping(value = {\"/c\", \"/d\"}) public void c() {}\n"
            "}\n"
        )
        served = [(m, p, h, t) for r, m, p, h, t in _endpoints("C.java", "Java", src) if r == "served"]
        self.assertEqual(served, [
            ("GET", "/api/v1/b/{}", "b", ["ResponseEntity", "Foo"]),
            ("DELETE", "/api/v1/c", "c", []),
            ("DELETE", "/api/v1/d", "c", []),
        ])

    def test_client_calls_in_java(self):
        src = (
            "class BillClient {\n"
            "  BillDto get(long id) { return rest.getForObject(\"/api/bills/{id}\", BillDto.class, id); }\n"
            "}\n"
        )
        called = [(m, p, enc) for r, m, p, enc, _ in _endpoints("BillClient.java", "Java", src) if r == "called"]
        self.assertEqual(called, [("GET", "/api/bills/{}", "get")])


@unittest.skipUnless(_has("TypeScript"), "typescript grammar not installed")
class TypeScriptClientTests(unittest.TestCase):
    def test_calls_with_schemas_and_type_arguments(self):
        src = (
            "export async function fetchL2Period(period: string) {\n"
            "  return getJson(`/reports/l2/periods/${period}`, { schema: periodSchema });\n"
            "}\n"
            "export async function listRows() {\n"
            "  return getPaged(\"/bills/prioritized\", { item: rowSchema, query: { limit: 10 } });\n"
            "}\n"
            "export const save = (vin: string) => postJson<VehicleJson>(`/vehicles/vin/${vin}`, {});\n"
        )
        called = [(m, p, enc, t) for r, m, p, enc, t in _endpoints("api.ts", "TypeScript", src) if r == "called"]
        self.assertEqual(called, [
            ("GET", "/reports/l2/periods/{}", "fetchL2Period", ["periodSchema"]),
            ("GET", "/bills/prioritized", "listRows", ["rowSchema"]),
            ("POST", "/vehicles/vin/{}", "save", ["VehicleJson"]),
        ])

    def test_tsx_and_javascript_files(self):
        tsx = (
            "export function Bill({ id }: { id: number }) {\n"
            "  const bill = useQuery(() => getJson(`/bills/${id}`, { schema: billSchema }));\n"
            "  return <div>{bill.title}</div>;\n"
            "}\n"
        )
        called = [(p, t) for r, _, p, _, t in _endpoints("Bill.tsx", "TypeScript", tsx) if r == "called"]
        self.assertEqual(called, [("/bills/{}", ["billSchema"])])
        js = "export async function load(id) {\n  return fetch(`/api/bills/${id}/votes`);\n}\n"
        called = [(p, enc) for r, _, p, enc, _ in _endpoints("load.js", "JavaScript", js) if r == "called"]
        self.assertEqual(called, [("/api/bills/{}/votes", "load")])

    def test_an_array_labelled_as_path_segments(self):
        src = "export function report(id: string) {\n  return request({ pathSegments: [\"reports\", \"l2\", id] });\n}\n"
        called = [(p, enc) for r, _, p, enc, _ in _endpoints("report.ts", "TypeScript", src) if r == "called"]
        self.assertEqual(called, [("/reports/l2/{}", "report")])

    def test_a_path_constant_passed_by_name(self):
        src = "const PREFS = \"/notifications/preferences\";\nexport function save(s) { return putJson(PREFS, s); }\n"
        called = [(m, p, enc) for r, m, p, enc, _ in _endpoints("prefs.ts", "TypeScript", src) if r == "called"]
        self.assertIn(("PUT", "/notifications/preferences", "save"), called)

    def test_local_constants_are_scoped_to_their_function(self):
        src = (
            "export function getBills() { const url = \"/api/bills\"; return fetch(url); }\n"
            "export function getClients() { const url = \"/api/clients\"; return fetch(url); }\n"
        )
        called = [(p, enc) for r, _, p, enc, _ in _endpoints("api.ts", "TypeScript", src) if r == "called"]
        self.assertEqual(called, [("/api/bills", "getBills"), ("/api/clients", "getClients")])

    def test_many_literals_in_one_call_stay_linear(self):
        import time

        items = ", ".join(f'"/api/items/{i}/detail"' for i in range(3000))
        src = f"export function register() {{ return routes.add([{items}]); }}\n"
        start = time.perf_counter()
        _endpoints("routes.ts", "TypeScript", src)
        self.assertLess(time.perf_counter() - start, 5.0)

    def test_a_parameter_shadows_a_module_constant(self):
        src = (
            "const endpoint = \"/api/bills\";\n"
            "export function request(endpoint: string) { return fetch(endpoint); }\n"
            "export function bills() { return fetch(endpoint); }\n"
        )
        called = [(p, enc) for r, _, p, enc, _ in _endpoints("http.ts", "TypeScript", src) if r == "called" and enc]
        self.assertEqual(called, [("/api/bills", "bills")])

    def test_enums_navigation_and_string_tests_are_not_calls(self):
        src = (
            "const state = z.enum([\"PENDING\", \"INCLUDED\", \"EXCLUDED\"]);\n"
            "function go(router, p) { router.push(\"/office/clients\"); if (p.startsWith(\"/api/x\")) return; }\n"
        )
        self.assertEqual([e for e in _endpoints("x.ts", "TypeScript", src) if e[0] == "called"], [])

    def test_a_top_level_schema_constant_is_a_symbol(self):
        src = (
            "export const rowSchema = z.object({ id: z.number() }) satisfies z.ZodType<Row>;\n"
            "export const pageSchema = z.object({ rows: z.array(rowSchema) });\n"
            "export const handler = makeHandler(() => 1);\n"
        )
        fa = extract_file("schemas.ts", "TypeScript", src.encode())
        self.assertEqual([(d.name, d.structural_kind) for d in fa.defs], [
            ("rowSchema", "constant"), ("pageSchema", "constant"),
            ("handler", "function"),  # a call wrapping a function stays one function, not a constant too
        ])


@unittest.skipUnless(_has("Swift"), "swift grammar not installed")
class SwiftClientTests(unittest.TestCase):
    def test_static_path_labelled_paths_and_declared_types(self):
        src = (
            "struct ClientsClient {\n"
            "    static let path = \"/api/clients\"\n"
            "    func list(id: Int) async throws -> [ClientBackendDto] {\n"
            "        let dtos: [ClientBackendDto] = try await send(path: \"/api/clients/\\(id)/bills\")\n"
            "        return dtos\n"
            "    }\n"
            "}\n"
        )
        called = [(p, enc, t) for r, _, p, enc, t in _endpoints("Clients.swift", "Swift", src) if r == "called"]
        self.assertIn(("/api/clients", "ClientsClient", []), called)
        self.assertIn(("/api/clients/{}/bills", "list", ["ClientBackendDto"]), called)

    def test_segments_and_constants_passed_by_name(self):
        src = (
            "struct Reports {\n"
            "    static let briefings = \"/api/reports/briefings\"\n"
            "    func list() async throws { try await send(path: Self.briefings) }\n"
            "    func one(id: String) async throws { try await send(pathSegments: [\"api\", \"reports\", id]) }\n"
            "}\n"
        )
        called = {(p, enc) for r, _, p, enc, _ in _endpoints("Reports.swift", "Swift", src) if r == "called"}
        self.assertIn(("/api/reports/briefings", "list"), called)
        self.assertIn(("/api/reports/{}", "one"), called)


@unittest.skipUnless(_has("Elixir"), "elixir grammar not installed")
class PhoenixRouterTests(unittest.TestCase):
    def test_scopes_nest_paths_and_controller_aliases(self):
        src = (
            "defmodule Crew.Web.Router do\n"
            "  use Phoenix.Router\n"
            "  scope \"/api/operator\", Crew.Web do\n"
            "    pipe_through :api\n"
            "    get \"/workflows/:id\", WorkflowController, :show\n"
            "    scope \"/admiral\" do\n"
            "      post \"/plans/:plan_id/members/:id/run\", AdmiralController, :run\n"
            "    end\n"
            "  end\n"
            "end\n"
        )
        served = [(m, p, h) for r, m, p, h, _ in _endpoints("router.ex", "Elixir", src) if r == "served"]
        self.assertEqual(served, [
            ("GET", "/api/operator/workflows/{}", "Crew.Web.WorkflowController.show"),
            ("POST", "/api/operator/admiral/plans/{}/members/{}/run", "Crew.Web.AdmiralController.run"),
        ])

    def test_every_verb(self):
        src = (
            "defmodule R do\n  use Phoenix.Router\n  scope \"/api\", W do\n"
            "    put \"/plans/:id\", PlanController, :update\n"
            "    patch \"/plans/:id\", PlanController, :patch\n"
            "    delete \"/plans/:id\", PlanController, :delete\n"
            "  end\nend\n"
        )
        served = [m for r, m, _, _, _ in _endpoints("router.ex", "Elixir", src) if r == "served"]
        self.assertEqual(served, ["PUT", "PATCH", "DELETE"])

    def test_resources_serve_the_rest_actions_and_honour_only_and_except(self):
        src = (
            "defmodule R do\n  use Phoenix.Router\n  scope \"/api\", W do\n"
            "    resources \"/posts\", PostController, except: [:new, :edit]\n"
            "    resources \"/tags\", TagController, only: [:index]\n"
            "  end\nend\n"
        )
        served = [(m, p, h) for r, m, p, h, _ in _endpoints("router.ex", "Elixir", src) if r == "served"]
        self.assertEqual(served, [
            ("GET", "/api/posts", "W.PostController.index"),
            ("GET", "/api/posts/{}", "W.PostController.show"),
            ("POST", "/api/posts", "W.PostController.create"),
            ("PATCH", "/api/posts/{}", "W.PostController.update"),
            ("PUT", "/api/posts/{}", "W.PostController.update"),
            ("DELETE", "/api/posts/{}", "W.PostController.delete"),
            ("GET", "/api/tags", "W.TagController.index"),
        ])

    def test_resources_with_sigil_lists_and_singletons(self):
        src = (
            "defmodule R do\n  use Phoenix.Router\n  scope \"/api\", W do\n"
            "    resources \"/posts\", PostController, only: ~w(index show)a\n"
            "    resources \"/tags\", TagController, except: ~w(new edit create update delete show)a\n"
            "    resources \"/profile\", ProfileController, singleton: true, only: [:show, :update]\n"
            "  end\nend\n"
        )
        served = [(m, p, h) for r, m, p, h, _ in _endpoints("router.ex", "Elixir", src) if r == "served"]
        self.assertEqual(served, [
            ("GET", "/api/posts", "W.PostController.index"),
            ("GET", "/api/posts/{}", "W.PostController.show"),
            ("GET", "/api/tags", "W.TagController.index"),
            ("GET", "/api/profile", "W.ProfileController.show"),
            ("PATCH", "/api/profile", "W.ProfileController.update"),
            ("PUT", "/api/profile", "W.ProfileController.update"),
        ])

    def test_a_module_that_is_not_a_router_serves_nothing(self):
        src = "defmodule M do\n  def get(path), do: path\n  def x, do: get(\"/a/b\")\nend\n"
        self.assertEqual([e for e in _endpoints("m.ex", "Elixir", src) if e[0] == "served"], [])


class NeverRaisesTests(unittest.TestCase):
    @unittest.skipUnless(_has("TypeScript"), "typescript grammar not installed")
    def test_a_failing_extractor_leaves_the_rest_of_the_file(self):
        from unittest import mock

        import skyhook.endpoints as endpoints

        src = b"export function f(id) { return getJson(`/bills/${id}`); }\n"
        with mock.patch.object(endpoints, "_called", side_effect=RecursionError("deep")):
            fa = extract_file("f.ts", "TypeScript", src)
        self.assertEqual(fa.endpoints, [])
        self.assertEqual([d.name for d in fa.defs], ["f"])


if __name__ == "__main__":
    unittest.main()
