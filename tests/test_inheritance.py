"""Supertypes, overrides and the dispatch through them (skyhook.links).

A call bound to an interface's method runs one of its implementations: a change
to an implementation reaches the callers of the method it overrides.
"""
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Dict

from skyhook import grammars
from skyhook.cli import main
from skyhook.config import default_config
from skyhook.graphstore import GraphStore
from skyhook.impact import diff_impact
from skyhook.resolve import resolve_calls
from skyhook.scanner import scan_repo
from test_affected import Case


def _has(language: str) -> bool:
    return grammars.get_language(language, "") is not None


def _graph(root: Path, files: Dict[str, str]) -> GraphStore:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    store = GraphStore(":memory:")
    store.build(scan_repo(root, default_config()), full=True)
    resolve_calls(store, repo_root=root, scip=[])
    return store


def _has_mcp() -> bool:
    try:
        import mcp  # noqa: F401
    except Exception:
        return False
    return True


def _line(text: str, needle: str) -> int:
    return next(n for n, line in enumerate(text.splitlines(), 1) if needle in line)


def _exclusive(store: GraphStore) -> set:
    """Each override and whether it is the one implementation a call of its base runs."""
    return {(r[0], r[1], r[2]) for r in store.conn.execute(
        "SELECT a.scope || '.' || a.name, b.scope || '.' || b.name, l.exclusive FROM links l "
        "JOIN symbols a ON a.id=l.src_symbol_id JOIN symbols b ON b.id=l.dst_symbol_id WHERE l.kind='overrides'")}


def _links(store: GraphStore, kind: str):
    """``{(source scope.name, target scope.name)}`` of the links of a kind."""
    rows = store.conn.execute(
        "SELECT s.scope AS ss, s.name AS sn, t.scope AS ts, t.name AS tn, l.resolution AS resolution "
        "FROM links l JOIN symbols s ON l.src_symbol_id=s.id JOIN symbols t ON l.dst_symbol_id=t.id WHERE l.kind=?",
        (kind,),
    ).fetchall()
    return {(f"{r['ss']}.{r['sn']}" if r["ss"] else r["sn"], f"{r['ts']}.{r['tn']}" if r["ts"] else r["tn"]) for r in rows}


REPOSITORY = "package shop.data\n\ninterface Repository {\n    fun save(item: String)\n}\n"
ROOM = (
    "package shop.data\n\n"
    "class RoomRepository : Repository {\n"
    "    override fun save(item: String) {\n"
    "        println(item)\n"
    "    }\n"
    "}\n"
)
NETWORK = (
    "package shop.data\n\n"
    "class NetworkRepository : Repository {\n"
    "    override fun save(item: String) {\n"
    "        post(item)\n"
    "    }\n"
    "}\n"
)
USE_CASE = (
    "package shop.domain\n\n"
    "import shop.data.Repository\n\n"
    "class SaveUseCase(private val repo: Repository) {\n"
    "    fun run(item: String) {\n"
    "        repo.save(item)\n"
    "    }\n"
    "}\n"
)
USE_CASE_TEST = (
    "package shop.domain\n\n"
    "class SaveUseCaseTest {\n"
    "    @Test\n"
    "    fun savesTheItem() {\n"
    "        val useCase = SaveUseCase(FakeRepository())\n"
    "        useCase.run(\"a\")\n"
    "    }\n"
    "}\n"
)
FAKE = (
    "package shop.domain\n\n"
    "import shop.data.Repository\n\n"
    "class FakeRepository : Repository {\n"
    "    override fun save(item: String) {}\n"
    "}\n"
)
MODULE = (
    "package shop.di\n\n"
    "import dagger.Binds\n"
    "import dagger.Module\n"
    "import shop.data.Repository\n"
    "import shop.data.RoomRepository\n\n"
    "@Module\n"
    "abstract class DataModule {\n"
    "    @Binds\n"
    "    abstract fun bindRepository(impl: RoomRepository): Repository\n"
    "}\n"
)
MAIN = "src/main/kotlin/shop"
TEST = "src/test/kotlin/shop"


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class KotlinDispatchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _shop(self, **extra: str) -> GraphStore:
        files = {
            f"{MAIN}/data/Repository.kt": REPOSITORY,
            f"{MAIN}/data/RoomRepository.kt": ROOM,
            f"{MAIN}/domain/SaveUseCase.kt": USE_CASE,
            f"{TEST}/domain/SaveUseCaseTest.kt": USE_CASE_TEST,
            f"{TEST}/domain/FakeRepository.kt": FAKE,
        }
        files.update(extra)
        return _graph(self.root, files)

    def test_a_class_names_its_supertypes_and_a_method_the_one_it_overrides(self):
        store = self._shop()
        self.assertEqual(_links(store, "inherits"), {("RoomRepository", "Repository"), ("FakeRepository", "Repository")})
        self.assertEqual(
            _links(store, "overrides"),
            {("RoomRepository.save", "Repository.save"), ("FakeRepository.save", "Repository.save")},
        )

    def test_a_change_to_an_implementation_reaches_the_callers_of_the_interface(self):
        store = self._shop()
        impact = diff_impact(store, {f"{MAIN}/data/RoomRepository.kt": [_line(ROOM, "println")]}, self.root)
        self.assertEqual([c["name"] for c in impact["changed"]], ["save"])
        callers = [(c["path"], c["name"], c["reaches"], c["approximate"]) for c in impact["callers"]]
        # The one production implementation: a call to Repository.save runs it.
        self.assertEqual(callers, [(f"{MAIN}/domain/SaveUseCase.kt", "run", "save", False)])
        self.assertIn(f"{TEST}/domain/SaveUseCaseTest.kt", impact["tests"])

    def test_with_two_implementations_the_reach_through_the_interface_is_a_guess(self):
        store = self._shop(**{f"{MAIN}/data/NetworkRepository.kt": NETWORK})
        impact = diff_impact(store, {f"{MAIN}/data/RoomRepository.kt": [_line(ROOM, "println")]}, self.root)
        self.assertEqual([(c["name"], c["approximate"]) for c in impact["callers"]], [("run", True)])

    def test_a_hilt_binding_says_which_implementation_the_interface_runs(self):
        store = self._shop(**{f"{MAIN}/data/NetworkRepository.kt": NETWORK, f"{MAIN}/di/DataModule.kt": MODULE})
        self.assertEqual(_links(store, "binds"), {("RoomRepository", "Repository")})
        bound = diff_impact(store, {f"{MAIN}/data/RoomRepository.kt": [_line(ROOM, "println")]}, self.root)
        other = diff_impact(store, {f"{MAIN}/data/NetworkRepository.kt": [_line(NETWORK, "post")]}, self.root)
        self.assertEqual([(c["name"], c["approximate"]) for c in bound["callers"]], [("run", False)])
        self.assertEqual([(c["name"], c["approximate"]) for c in other["callers"]], [("run", True)])

    def test_callers_of_an_implementation_include_those_of_the_method_it_overrides(self):
        store = self._shop()
        room = store.conn.execute(
            "SELECT s.id FROM symbols s JOIN files f ON s.file_id=f.id WHERE s.name='save' AND f.path LIKE '%RoomRepository.kt'"
        ).fetchone()["id"]
        edges = [e for e in store.callers_of_ids([room]) if e.get("via")]
        self.assertEqual([(e["name"], e["target"], e["viaName"]) for e in edges], [("run", room, "Repository.save")])

    def test_two_bindings_of_one_interface_make_neither_implementation_sure(self):
        module = (
            "package shop.di\n\n"
            "@Module\n"
            "abstract class DataModule {\n"
            "    @Binds @Named(\"local\")\n"
            "    abstract fun bindLocal(impl: RoomRepository): Repository\n\n"
            "    @Binds @Named(\"remote\")\n"
            "    abstract fun bindRemote(impl: NetworkRepository): Repository\n"
            "}\n"
        )
        store = self._shop(**{f"{MAIN}/data/NetworkRepository.kt": NETWORK, f"{MAIN}/di/DataModule.kt": module})
        self.assertEqual(_links(store, "binds"), {("RoomRepository", "Repository"), ("NetworkRepository", "Repository")})
        for path, text, needle in ((f"{MAIN}/data/RoomRepository.kt", ROOM, "println"),
                                   (f"{MAIN}/data/NetworkRepository.kt", NETWORK, "post")):
            impact = diff_impact(store, {path: [_line(text, needle)]}, self.root)
            self.assertEqual([(c["name"], c["approximate"]) for c in impact["callers"]], [("run", True)], path)

    def test_a_binding_in_test_sources_says_nothing_of_production(self):
        module = MODULE.replace("RoomRepository", "NetworkRepository")
        store = self._shop(**{f"{MAIN}/data/NetworkRepository.kt": NETWORK, f"{TEST}/di/TestModule.kt": module})
        self.assertEqual(_links(store, "binds"), set())
        impact = diff_impact(store, {f"{MAIN}/data/NetworkRepository.kt": [_line(NETWORK, "post")]}, self.root)
        self.assertEqual([(c["name"], c["approximate"]) for c in impact["callers"]], [("run", True)])

    def test_a_method_with_a_body_of_its_own_may_run_instead_of_its_one_override(self):
        base = "package shop.data\n\nopen class Store {\n    open fun save(item: String) {\n        println(item)\n    }\n}\n"
        child = ("package shop.data\n\nclass CachedStore : Store() {\n"
                 "    override fun save(item: String) {\n        cache(item)\n    }\n}\n")
        user = ("package shop.domain\n\nimport shop.data.Store\n\n"
                "class Saver(private val store: Store) {\n    fun run() {\n        store.save(\"a\")\n    }\n}\n")
        store = _graph(self.root, {f"{MAIN}/data/Store.kt": base, f"{MAIN}/data/CachedStore.kt": child,
                                   f"{MAIN}/domain/Saver.kt": user})
        impact = diff_impact(store, {f"{MAIN}/data/CachedStore.kt": [_line(child, "cache(")]}, self.root)
        self.assertEqual([(c["name"], c["approximate"]) for c in impact["callers"]], [("run", True)])

    def test_an_annotation_on_its_own_line_hides_neither_an_interface_nor_a_body(self):
        dao = ("package shop.data\n\n@Dao\ninterface Repository {\n    fun save(item: String)\n\n"
               "    @Transaction\n    fun twice(item: String) {\n        save(item)\n    }\n}\n")
        room = ("package shop.data\n\nclass RoomRepository : Repository {\n    override fun save(item: String) {\n"
                "        println(item)\n    }\n\n    override fun twice(item: String) {\n        println(item)\n    }\n}\n")
        use = USE_CASE.replace("        repo.save(item)\n", "        repo.save(item)\n        repo.twice(item)\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _graph(root, {f"{MAIN}/data/Repository.kt": dao, f"{MAIN}/data/RoomRepository.kt": room,
                                  f"{MAIN}/domain/SaveUseCase.kt": use})
            path = f"{MAIN}/data/RoomRepository.kt"
            save = diff_impact(store, {path: [5]}, root)["callers"]
            twice = diff_impact(store, {path: [9]}, root)["callers"]
            self.assertEqual({(c["name"], c["approximate"]) for c in save}, {("run", False), ("twice", False)})
            self.assertEqual([(c["name"], c["approximate"]) for c in twice], [("run", True)])  # its own body may run

    def test_a_default_argument_is_no_body(self):
        repository = REPOSITORY.replace("fun save(item: String)", "fun save(item: String = \"\")")
        room = ROOM.replace("override fun save(item: String)", "override fun save(item: String)")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _graph(root, {f"{MAIN}/data/Repository.kt": repository, f"{MAIN}/data/RoomRepository.kt": room,
                                  f"{MAIN}/domain/SaveUseCase.kt": USE_CASE})
            impact = diff_impact(store, {f"{MAIN}/data/RoomRepository.kt": [_line(room, "println")]}, root)
            self.assertEqual([(c["name"], c["approximate"]) for c in impact["callers"]], [("run", False)])

    def test_a_class_below_the_bound_one_is_no_sure_reach_of_the_interface(self):
        # Repository is bound to RoomRepository; CachedRepository extends that and overrides save again.
        room = ROOM.replace("class RoomRepository", "open class RoomRepository").replace("override fun save", "override open fun save")
        cached = ("package shop.data\n\nclass CachedRepository : RoomRepository() {\n    override fun save(item: String) {\n"
                  "        println(item.trim())\n    }\n}\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _graph(root, {f"{MAIN}/data/Repository.kt": REPOSITORY, f"{MAIN}/data/RoomRepository.kt": room,
                                  f"{MAIN}/data/CachedRepository.kt": cached, f"{MAIN}/domain/SaveUseCase.kt": USE_CASE,
                                  f"{MAIN}/di/DataModule.kt": MODULE})
            self.assertEqual(_links(store, "overrides"), {("RoomRepository.save", "Repository.save"),
                                                          ("CachedRepository.save", "RoomRepository.save")})
            bound = diff_impact(store, {f"{MAIN}/data/RoomRepository.kt": [_line(room, "println")]}, root)
            below = diff_impact(store, {f"{MAIN}/data/CachedRepository.kt": [_line(cached, "println")]}, root)
            self.assertEqual([(c["name"], c["approximate"]) for c in bound["callers"]], [("run", False)])
            self.assertEqual([(c["name"], c["approximate"]) for c in below["callers"]], [("run", True)])

    def test_which_of_two_overloads_a_method_overrides_is_a_guess(self):
        repository = ("package shop.data\n\ninterface Repository {\n    fun save(item: String)\n\n"
                      "    fun save(item: String, times: Int) {\n        save(item)\n    }\n}\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _graph(root, {f"{MAIN}/data/Repository.kt": repository, f"{MAIN}/data/RoomRepository.kt": ROOM,
                                  f"{MAIN}/domain/SaveUseCase.kt": USE_CASE})
            impact = diff_impact(store, {f"{MAIN}/data/RoomRepository.kt": [_line(ROOM, "println")]}, root)
            self.assertEqual({(c["name"], c["approximate"]) for c in impact["callers"]}, {("run", True), ("save", True)})

    def test_the_one_override_found_by_a_guess_of_its_interface_is_still_a_guess(self):
        # RoomRepository names Repository with no import of shop.data: which Repository it is, is a guess.
        room = ROOM.replace("package shop.data", "package shop.store")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _graph(root, {f"{MAIN}/data/Repository.kt": REPOSITORY, f"{MAIN}/store/RoomRepository.kt": room,
                                  f"{MAIN}/domain/SaveUseCase.kt": USE_CASE})
            impact = diff_impact(store, {f"{MAIN}/store/RoomRepository.kt": [_line(room, "println")]}, root)
            self.assertEqual([(c["name"], c["approximate"]) for c in impact["callers"]], [("run", True)])

    def test_the_one_override_of_an_abstract_method_is_what_its_calls_run(self):
        base = "package shop.data\n\nabstract class Store {\n    abstract fun save(item: String)\n}\n"
        child = ("package shop.data\n\nclass CachedStore : Store() {\n"
                 "    override fun save(item: String) {\n        cache(item)\n    }\n}\n")
        user = ("package shop.domain\n\nimport shop.data.Store\n\n"
                "class Saver(private val store: Store) {\n    fun run() {\n        store.save(\"a\")\n    }\n}\n")
        store = _graph(self.root, {f"{MAIN}/data/Store.kt": base, f"{MAIN}/data/CachedStore.kt": child,
                                   f"{MAIN}/domain/Saver.kt": user})
        impact = diff_impact(store, {f"{MAIN}/data/CachedStore.kt": [_line(child, "cache(")]}, self.root)
        self.assertEqual([(c["name"], c["approximate"]) for c in impact["callers"]], [("run", False)])

    def test_a_private_member_overrides_nothing(self):
        builder = "package shop.data\n\ninterface Builder {\n    fun gap(runId: String, mark: Int): Int\n    val tag: String\n}\n"
        any_builder = (
            "package shop.data\n\n"
            "open class AnyBuilder : Builder {\n"
            "    override val tag: String = \"any\"\n"
            "    private val TAG = \"AnyBuilder\"\n\n"
            "    override fun gap(runId: String, mark: Int): Int = mark\n\n"
            "    private fun gap(summary: Double, mph: Int): Int = mph\n"
            "}\n\n"
            "class SomeBuilder : AnyBuilder() {\n"
            "    private val TAG = \"SomeBuilder\"\n"
            "}\n"
        )
        store = _graph(self.root, {f"{MAIN}/data/Builder.kt": builder, f"{MAIN}/data/AnyBuilder.kt": any_builder})
        rows = store.conn.execute(
            "SELECT s.scope, s.name, s.start_line FROM links l JOIN symbols s ON s.id=l.src_symbol_id "
            "WHERE l.kind='overrides' ORDER BY s.start_line").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("AnyBuilder", "tag", 4), ("AnyBuilder", "gap", 7)])

    def test_a_change_two_overrides_down_reaches_the_callers_of_each_method_above_it(self):
        room = ROOM.replace("class RoomRepository", "open class RoomRepository").replace("override fun", "override open fun")
        cached = ("package shop.data\n\nclass CachedRoomRepository : RoomRepository() {\n"
                  "    override fun save(item: String) {\n        cache(item)\n    }\n}\n")
        warmer = ("package shop.domain\n\nimport shop.data.RoomRepository\n\n"
                  "class Warmer(private val room: RoomRepository) {\n    fun warm() {\n        room.save(\"x\")\n    }\n}\n")
        store = self._shop(**{f"{MAIN}/data/RoomRepository.kt": room, f"{MAIN}/data/CachedRoomRepository.kt": cached,
                              f"{MAIN}/domain/Warmer.kt": warmer})
        impact = diff_impact(store, {f"{MAIN}/data/CachedRoomRepository.kt": [_line(cached, "cache(")]}, self.root)
        self.assertEqual(sorted((c["name"], c["approximate"]) for c in impact["callers"]), [("run", True), ("warm", True)])
        self.assertEqual([(r["name"], r["depth"]) for r in store.supertypes("CachedRoomRepository")],
                         [("RoomRepository", 1), ("Repository", 2)])

    def test_implementations_and_supertypes_are_queries(self):
        store = self._shop(**{f"{MAIN}/data/NetworkRepository.kt": NETWORK})
        found = store.implementations("Repository")
        self.assertEqual(sorted(r["name"] for r in found), ["FakeRepository", "NetworkRepository", "RoomRepository"])
        overriders = store.implementations("Repository.save")
        self.assertEqual(sorted(r["scope"] for r in overriders), ["FakeRepository", "NetworkRepository", "RoomRepository"])
        self.assertEqual([r["name"] for r in store.supertypes("RoomRepository")], ["Repository"])


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class AffectedThroughAnInterfaceTests(Case):
    def test_a_change_to_an_implementation_picks_the_tests_of_the_interfaces_callers(self):
        root = self.repo({
            ".gitignore": ".skyhook/\n",
            "gradlew": "",
            "settings.gradle.kts": 'include(":core")\n',
            "core/build.gradle.kts": 'plugins { kotlin("jvm") }\n',
            f"core/{MAIN}/data/Repository.kt": REPOSITORY,
            f"core/{MAIN}/data/RoomRepository.kt": ROOM,
            f"core/{MAIN}/domain/SaveUseCase.kt": USE_CASE,
            f"core/{TEST}/domain/SaveUseCaseTest.kt": USE_CASE_TEST,
            f"core/{TEST}/domain/FakeRepository.kt": FAKE,
        })
        self.edit(root, f"core/{MAIN}/data/RoomRepository.kt", "println(item)", "println(item.trim())")
        self.assertEqual(self.picked(root), {"SaveUseCaseTest": "reaches save"})


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class QueryTests(unittest.TestCase):
    def _query(self, root: Path, *args: str):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["graph", "query", *args, "--repo", str(root), "--json"]), 0)
        return json.loads(out.getvalue())

    def test_the_queries_by_name_follow_overrides_and_framework_links(self):
        from test_framework_links import MAILER, ORDER_PLACED, ORDER_SERVICE

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _graph(root, {f"{MAIN}/data/Repository.kt": REPOSITORY, f"{MAIN}/data/RoomRepository.kt": ROOM,
                          f"{MAIN}/domain/SaveUseCase.kt": USE_CASE, f"{MAIN}/order/OrderService.kt": ORDER_SERVICE,
                          f"{MAIN}/order/OrderPlaced.kt": ORDER_PLACED, f"{MAIN}/mail/Mailer.kt": MAILER}).close()
            self.assertEqual([(c["name"], c.get("via"), c["approximate"]) for c in self._query(root, "callers", "RoomRepository.save")],
                             [("run", "Repository.save", False)])
            self.assertEqual([c["name"] for c in self._query(root, "blast-radius", "RoomRepository.save")["impacted"]], ["run"])
            self.assertEqual([(c["name"], c["kind"]) for c in self._query(root, "callers", "Mailer.onOrderPlaced")],
                             [("place", "event")])
            events = {c["name"] for c in self._query(root, "callees", "OrderService.place") if c.get("kind") == "event"}
            self.assertEqual(events, {"onOrderPlaced", "onAnyOrder"})
            self.assertEqual([(r["scope"], r["name"], r["depth"]) for r in self._query(root, "supertypes", "RoomRepository.save")],
                             [("Repository", "save", 1)])

    @unittest.skipUnless(_has_mcp(), "mcp extra not installed")
    def test_the_mcp_server_answers_implementations_both_ways(self):
        import asyncio

        from skyhook.mcp_server import build_server

        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), {f"{MAIN}/data/Repository.kt": REPOSITORY, f"{MAIN}/data/RoomRepository.kt": ROOM})
            server = build_server(store, tools="all")

            async def ask(arguments):
                res = await server.call_tool("implementations", arguments)
                content = res[0] if isinstance(res, tuple) else res
                return json.loads(content[0].text)

            down = asyncio.run(ask({"name": "Repository.save"}))
            up = asyncio.run(ask({"name": "RoomRepository", "supertypes": True}))
            self.assertEqual([(r["scope"], r["name"]) for r in down["implementations"]], [("RoomRepository", "save")])
            self.assertEqual([r["name"] for r in up["supertypes"]], ["Repository"])
    def test_graph_query_and_the_export_name_implementations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _graph(root, {f"{MAIN}/data/Repository.kt": REPOSITORY, f"{MAIN}/data/RoomRepository.kt": ROOM}).close()
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["graph", "build", "--repo", str(root), "--export-json"]), 0)
            with redirect_stdout(out := io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["graph", "query", "implementations", "Repository.save", "--repo", str(root), "--json"]), 0)
            self.assertEqual([(r["scope"], r["name"]) for r in json.loads(out.getvalue())], [("RoomRepository", "save")])
            exported = json.loads((root / ".skyhook" / "graph.json").read_text(encoding="utf-8"))
            self.assertIn({"kind": "inherits", "path": f"{MAIN}/data/RoomRepository.kt", "name": "RoomRepository",
                           "scope": None, "target_path": f"{MAIN}/data/Repository.kt", "target": "Repository",
                           "target_scope": None, "line": None}, exported["links"])
            self.assertIn({"path": f"{MAIN}/data/RoomRepository.kt", "callee_name": "Repository", "line": 3,
                           "kind": "ref", "role": "super"}, exported["calls"])


@unittest.skipUnless(_has("Swift"), "swift grammar not installed")
class SwiftConformanceTests(unittest.TestCase):
    def test_an_extension_conforms_its_type_and_its_methods_implement_the_protocol(self):
        files = {
            "App/KeychainService.swift": "protocol KeychainService {\n    func delete(key: String)\n}\n",
            "App/SystemKeychainService.swift": (
                "final class SystemKeychainService {}\n\n"
                "extension SystemKeychainService: KeychainService {\n"
                "    func delete(key: String) {\n"
                "        print(key)\n"
                "    }\n"
                "}\n"
            ),
            "App/Logout.swift": (
                "struct Logout {\n"
                "    let keychain: KeychainService\n"
                "    func run() {\n"
                "        keychain.delete(key: \"token\")\n"
                "    }\n"
                "}\n"
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _graph(root, files)
            self.assertEqual(_links(store, "inherits"), {("SystemKeychainService", "KeychainService")})
            self.assertEqual(_links(store, "overrides"), {("SystemKeychainService.delete", "KeychainService.delete")})
            impact = diff_impact(store, {"App/SystemKeychainService.swift": [5]}, root)
            self.assertEqual([(c["path"], c["name"]) for c in impact["callers"]], [("App/Logout.swift", "run")])

    def test_an_extension_in_a_file_of_its_own_conforms_the_type_it_names(self):
        files = {
            "App/Named.swift": "protocol Named {\n    var name: String { get }\n    func greet() -> String\n}\n",
            "App/Dto.swift": "struct Dto {\n    let name: String\n}\n",
            "App/Dto+Named.swift": "extension Dto: Named {\n    func greet() -> String {\n        return name\n    }\n}\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            self.assertEqual(_links(store, "inherits"), {("Dto", "Named")})
            self.assertEqual(_links(store, "overrides"), {("Dto.greet", "Named.greet"), ("Dto.name", "Named.name")})

    def test_a_conformance_found_by_the_name_of_a_type_elsewhere_is_a_guess_all_the_way_down(self):
        files = {
            "App/Named.swift": "protocol Named {\n    func greet() -> String\n}\n",
            "App/Dto.swift": "struct Dto {\n    let name: String\n}\n",
            "App/Dto+Named.swift": "extension Dto: Named {\n    func greet() -> String {\n        return name\n    }\n}\n",
            "App/Hello.swift": "struct Hello {\n    let named: Named\n\n    func say() -> String {\n        return named.greet()\n    }\n}\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _graph(root, files)
            impact = diff_impact(store, {"App/Dto+Named.swift": [3]}, root)
            # Dto is the one implementation, but which Dto the extension adds to is a guess.
            self.assertEqual([(c["name"], c["approximate"]) for c in impact["callers"]], [("say", True)])

    def test_the_one_conformance_of_an_annotated_protocol_and_of_a_property_requirement_is_sure(self):
        files = {
            "App/Speaking.swift": "@MainActor\nprotocol Speaking {\n    func stop()\n    var volume: Int { get }\n}\n",
            "App/Speaker.swift": (
                "final class Speaker: Speaking {\n    func stop() {\n        print(1)\n    }\n\n"
                "    var volume: Int {\n        return 3\n    }\n}\n"),
            "App/Use.swift": (
                "struct Use {\n    let voice: Speaking\n\n    func hush() -> Int {\n        voice.stop()\n"
                "        return voice.volume\n    }\n}\n"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            exclusive = {(r[0], r[1]) for r in store.conn.execute(
                "SELECT a.scope || '.' || a.name, l.exclusive FROM links l JOIN symbols a ON a.id=l.src_symbol_id "
                "WHERE l.kind='overrides'")}
            self.assertEqual(exclusive, {("Speaker.stop", 1), ("Speaker.volume", 1)})

    def test_a_protocol_inherits_a_protocol(self):
        files = {"App/P.swift": "protocol Named {\n    var name: String { get }\n}\n\nprotocol Titled: Named {\n    var title: String { get }\n}\n"}
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(_links(_graph(Path(tmp), files), "inherits"), {("Titled", "Named")})


    def test_conforming_a_type_in_a_file_leaves_the_files_calls_where_they_were(self):
        # `extension Scanner: Radio {}` names Scanner, but a call on a `Radio` is still the protocol's.
        connector = (
            "protocol Radio {\n"
            "    func arm(deviceId: String)\n"
            "}\n\n"
            "final class Connector {\n"
            "    private let radio: any Radio\n\n"
            "    init(radio: any Radio) {\n"
            "        self.radio = radio\n"
            "    }\n\n"
            "    func connect(deviceId: String) {\n"
            "        radio.arm(deviceId: deviceId)\n"
            "    }\n"
            "}\n\n"
            "extension Scanner: Radio {}\n"
        )
        files = {
            "App/Connector.swift": connector,
            "Kit/Scanner.swift": "final class Scanner {\n    func arm(deviceId: String) {\n        print(deviceId)\n    }\n}\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            row = store.conn.execute(
                "SELECT s.scope, c.resolution FROM calls c JOIN symbols s ON s.id=c.resolved_symbol_id "
                "WHERE c.callee_name='arm' AND c.line=?", (_line(connector, "radio.arm"),)).fetchone()
            self.assertEqual(tuple(row) if row else None, ("Radio", "same_file"))
            self.assertEqual(_links(store, "overrides"), {("Scanner.arm", "Radio.arm")})

    def test_an_empty_conformance_changes_no_call_of_its_file(self):
        wrapper = (
            "final class MotionFilter {\n"
            "    private var inner: VehicleFilter?\n\n"
            "    func start() {\n"
            "        inner?.start()\n"
            "    }\n\n"
            "    func stop() {\n"
            "        inner?.stop()\n"
            "    }\n"
            "}\n"
        )
        estimating = "protocol Estimating {\n    func start()\n    func stop()\n}\n"

        def resolved(text):
            with tempfile.TemporaryDirectory() as tmp:
                store = _graph(Path(tmp), {"Kit/MotionFilter.swift": text, "Kit/Estimating.swift": estimating})
                return {(r[0], r[1]): (r[2], r[3], r[4]) for r in store.conn.execute(
                    "SELECT c.callee_name, c.line, c.resolved_symbol_id IS NOT NULL, c.resolution, "
                    "(SELECT COUNT(*) FROM call_candidates cc WHERE cc.call_id=c.id) FROM calls c "
                    "WHERE c.kind='call'")}

        conforming = resolved(wrapper + "\nextension MotionFilter: Estimating {}\n")
        self.assertEqual(conforming, resolved(wrapper))


@unittest.skipUnless(_has("Swift"), "swift grammar not installed")
class LinkedQueryTests(unittest.TestCase):
    def test_a_type_below_a_guessed_supertype_is_a_guess_too(self):
        files = {
            "App/Base.swift": "class Base {\n    func run() {}\n}\n",
            "App/UI/M.swift": "class Middle: Base {}\n\nclass Leaf: Middle {}\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            found = {r["name"]: r["approximate"] for r in store.implementations("Base")}
            self.assertTrue(found["Middle"])
            self.assertEqual(found, {"Middle": True, "Leaf": True})


@unittest.skipUnless(_has("Java"), "java grammar not installed")
class JavaSupertypeTests(unittest.TestCase):
    def test_a_superclass_and_interfaces_written_in_full_or_generic(self):
        files = {
            "src/main/java/shop/Base.java": "package shop;\n\npublic abstract class Base<T> {\n    public abstract void run();\n}\n",
            "src/main/java/shop/Task.java": "package shop;\n\npublic interface Task extends Named {\n    void run();\n}\n",
            "src/main/java/shop/Named.java": "package shop;\n\npublic interface Named {\n    String name();\n}\n",
            "src/main/java/shop/Job.java": (
                "package shop;\n\n"
                "public class Job extends shop.Base<String> implements Task {\n"
                "    @Override\n"
                "    public void run() {}\n"
                "    public String name() { return \"job\"; }\n"
                "}\n"
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            self.assertEqual(_links(store, "inherits"), {("Job", "Base"), ("Job", "Task"), ("Task", "Named")})
            self.assertEqual(
                _links(store, "overrides"),
                {("Job.run", "Base.run"), ("Job.run", "Task.run"), ("Job.name", "Named.name")},
            )

    def test_only_a_member_with_no_body_has_its_one_implementation_for_sure(self):
        files = {
            "src/main/java/shop/Base.java": ("package shop;\n\npublic abstract class Base {\n    public abstract void run();\n"
                                             "    public void stop() {}\n}\n"),
            "src/main/java/shop/Task.java": "package shop;\n\npublic interface Task {\n    void go();\n    default void rest() {}\n}\n",
            "src/main/java/shop/Job.java": (
                "package shop;\n\npublic class Job extends Base implements Task {\n    public void run() {}\n"
                "    public void stop() {}\n    public void go() {}\n    public void rest() {}\n}\n"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            self.assertEqual(_exclusive(store), {("Job.run", "Base.run", 1), ("Job.stop", "Base.stop", 0),
                                                 ("Job.go", "Task.go", 1), ("Job.rest", "Task.rest", 0)})


@unittest.skipUnless(_has("TypeScript"), "typescript grammar not installed")
class TypeScriptSupertypeTests(unittest.TestCase):
    def test_implements_and_extends_through_a_namespace(self):
        files = {
            "src/provider.ts": "export interface RobotProvider {\n  chooseAction(): string;\n}\n",
            "src/base.ts": "export class Base {\n  stop(): void {}\n}\n",
            "src/claude.ts": (
                "import * as base from './base';\n"
                "import { RobotProvider } from './provider';\n\n"
                "export class ClaudeProvider extends base.Base implements RobotProvider {\n"
                "  chooseAction(): string {\n    return 'go';\n  }\n"
                "  stop(): void {}\n"
                "}\n"
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            self.assertEqual(_links(store, "inherits"), {("ClaudeProvider", "Base"), ("ClaudeProvider", "RobotProvider")})
            self.assertEqual(
                _links(store, "overrides"),
                {("ClaudeProvider.chooseAction", "RobotProvider.chooseAction"), ("ClaudeProvider.stop", "Base.stop")},
            )

    def test_a_class_expression_is_a_class_with_its_supertype(self):
        for ext in ("js", "ts"):
            files = {
                f"src/base.{ext}": "export class Base {\n  run() {\n    return 0;\n  }\n}\n",
                f"src/ledger.{ext}": ("import { Base } from './base';\n\nexport const Ledger = class extends Base {\n"
                                      "  run() {\n    return 1;\n  }\n};\n\nlet Plain = class {\n  go() {}\n};\n"),
            }
            with tempfile.TemporaryDirectory() as tmp:
                store = _graph(Path(tmp), files)
                kinds = {tuple(r) for r in store.conn.execute("SELECT name, structural_kind, scope FROM symbols WHERE name IN ('Ledger', 'Plain', 'go')")}
                self.assertEqual(kinds, {("Ledger", "class", None), ("Plain", "class", None), ("go", "method", "Plain")}, ext)
                self.assertEqual(_links(store, "inherits"), {("Ledger", "Base")}, ext)
                self.assertEqual(_links(store, "overrides"), {("Ledger.run", "Base.run")}, ext)

    def test_an_interface_extends_others(self):
        files = {
            "src/named.ts": "export interface Named {\n  name(): string;\n}\n",
            "src/robot.ts": "import { Named } from './named';\n\nexport interface Robot extends Named {\n  name(): string;\n}\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            self.assertEqual(_links(store, "inherits"), {("Robot", "Named")})
            self.assertEqual(_links(store, "overrides"), {("Robot.name", "Named.name")})

    def test_only_a_member_with_no_body_has_its_one_implementation_for_sure(self):
        files = {
            "src/repo.ts": "export interface Repo {\n  save(): void;\n}\n",
            "src/base.ts": "export abstract class Base {\n  abstract run(): void;\n  stop(): void {}\n}\n",
            "src/room.ts": ("import { Base } from './base';\nimport { Repo } from './repo';\n\n"
                            "export class Room extends Base implements Repo {\n  save(): void {}\n  run(): void {}\n  stop(): void {}\n}\n"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            self.assertEqual(_exclusive(store), {("Room.save", "Repo.save", 1), ("Room.run", "Base.run", 1),
                                                 ("Room.stop", "Base.stop", 0)})


@unittest.skipUnless(_has("Python"), "python grammar not installed")
class PythonSupertypeTests(unittest.TestCase):
    def test_bases_through_a_module_and_the_nearest_definition_of_a_method(self):
        files = {
            "shop/base.py": "class Base:\n    def run(self):\n        return 1\n\n    def stop(self):\n        return 0\n",
            "shop/middle.py": "from shop import base\n\n\nclass Middle(base.Base):\n    def run(self):\n        return 2\n",
            "shop/leaf.py": (
                "from typing import Generic, TypeVar\n\nfrom shop.middle import Middle\n\nT = TypeVar('T')\n\n\n"
                "class Leaf(Middle, Generic[T], metaclass=type):\n"
                "    def run(self):\n        return 3\n\n"
                "    def stop(self):\n        return 4\n"
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            self.assertEqual(_links(store, "inherits"), {("Middle", "Base"), ("Leaf", "Middle")})
            # The nearest class that defines it: Leaf.run overrides Middle.run, Leaf.stop Base.stop.
            self.assertEqual(
                _links(store, "overrides"),
                {("Middle.run", "Base.run"), ("Leaf.run", "Middle.run"), ("Leaf.stop", "Base.stop")},
            )

    def test_the_one_implementation_of_an_abstractmethod_is_what_its_calls_run(self):
        files = {
            "py/shop/base.py": ("from abc import ABC, abstractmethod\n\n\nclass Store(ABC):\n    @abstractmethod\n"
                                "    def save(self, item):\n        ...\n\n    def twice(self, item):\n        self.save(item)\n"),
            "py/shop/disk.py": ("from shop.base import Store\n\n\nclass Disk(Store):\n    def save(self, item):\n"
                                "        print(item)\n\n    def twice(self, item):\n        print(item)\n"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            exclusive = {(r[0], r[1]) for r in store.conn.execute(
                "SELECT a.scope || '.' || a.name, l.exclusive FROM links l JOIN symbols a ON a.id=l.src_symbol_id "
                "WHERE l.kind='overrides'")}
            self.assertEqual(exclusive, {("Disk.save", 1), ("Disk.twice", 0)})

    def test_a_super_call_in_one_override_is_no_caller_of_another(self):
        files = {
            "shop/__init__.py": "",
            "shop/base.py": "class Base:\n    def setup(self):\n        return 1\n",
            "shop/a.py": "from shop.base import Base\n\n\nclass A(Base):\n    def setup(self):\n        return super().setup()\n",
            "shop/b.py": "from shop.base import Base\n\n\nclass B(Base):\n    def setup(self):\n        return super().setup() + 1\n",
            "shop/use.py": "from shop.base import Base\n\n\ndef go():\n    return Base().setup()\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            b = store.conn.execute("SELECT s.id FROM symbols s JOIN files f ON f.id=s.file_id "
                                   "WHERE s.name='setup' AND f.path='shop/b.py'").fetchone()[0]
            self.assertEqual(sorted((e["path"], e["name"]) for e in store.callers_of_ids([b])), [("shop/use.py", "go")])


@unittest.skipUnless(_has("Elixir"), "elixir grammar not installed")
class ElixirBehaviourTests(unittest.TestCase):
    def test_a_behaviour_is_a_supertype_of_the_module(self):
        files = {
            "lib/crew/scm.ex": "defmodule Crew.SCM do\n  @callback create(map()) :: :ok\nend\n",
            "lib/crew/github.ex": (
                "defmodule Crew.Adapters.GitHub do\n  @behaviour Crew.SCM\n\n  @impl true\n  def create(config), do: config\nend\n"
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            self.assertEqual(_links(store, "inherits"), {("Crew.Adapters.GitHub", "Crew.SCM")})

    RUNTIME = (
        "defmodule Crew.Runtime do\n"
        "  @callback create(config :: map()) :: {:ok, term()}\n"
        "  @callback destroy(handle :: term()) :: :ok\n\n"
        "  def create(adapter, config), do: adapter.create(config)\n"
        "  def destroy(adapter, handle), do: adapter.destroy(handle)\n"
        "end\n"
    )
    TMUX = (
        "defmodule Crew.Runtime.Tmux do\n  @behaviour Crew.Runtime\n\n"
        "  @impl true\n  def create(%{name: name}), do: {:ok, name}\n  def create(config), do: {:ok, config}\n\n"
        "  @impl true\n  def destroy(handle) do\n    IO.puts(handle)\n    :ok\n  end\nend\n"
    )
    SESSION = "defmodule Crew.Session do\n  def stop(handle), do: Crew.Runtime.destroy(Crew.Runtime.Tmux, handle)\nend\n"

    def _runtime(self, root: Path, **more):
        return _graph(root, {"lib/crew/runtime.ex": self.RUNTIME, "lib/crew/runtime/tmux.ex": self.TMUX,
                             "lib/crew/session.ex": self.SESSION, **more})

    def test_each_function_of_a_behaviour_implements_its_callback_of_that_arity(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._runtime(Path(tmp))
            rows = store.conn.execute(
                "SELECT a.name, a.start_line, b.start_line, l.exclusive FROM links l JOIN symbols a ON a.id=l.src_symbol_id "
                "JOIN symbols b ON b.id=l.dst_symbol_id WHERE l.kind='overrides' ORDER BY a.start_line").fetchall()
            # Both clauses of create/1 implement the callback, not create/2 beside it; one function, so the one implementation.
            self.assertEqual([tuple(r) for r in rows], [("create", 5, 2, 1), ("create", 6, 2, 1), ("destroy", 9, 3, 1)])

    def test_a_change_to_the_one_implementation_reaches_what_calls_through_the_behaviour(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self._runtime(root)
            impact = diff_impact(store, {"lib/crew/runtime/tmux.ex": [_line(self.TMUX, "IO.puts")]}, root)
            # What `adapter` holds no one says: the facade is a caller, by a guess.
            self.assertEqual([(c["name"], c["path"], c["approximate"]) for c in impact["callers"]],
                             [("destroy", "lib/crew/runtime.ex", True)])
            # By name, both destroy/1 (the callback, which destroy/2 calls) and destroy/2 (which stop calls).
            self.assertEqual(sorted(c["name"] for c in store.callers_of("Crew.Runtime.destroy")), ["destroy", "stop"])

    def test_a_function_with_defaults_or_a_spec_with_when_still_pairs_with_its_callback(self):
        files = {
            "lib/crew/scm.ex": ("defmodule Crew.SCM do\n  @callback open(map()) :: :ok\n"
                                "  @callback close(h) :: :ok when h: term()\nend\n"),
            "lib/crew/github.ex": ("defmodule Crew.GitHub do\n  @behaviour Crew.SCM\n\n"
                                   "  def open(config, opts \\\\ []), do: {config, opts}\n  def close(h), do: h\n"
                                   "  def close(h, _why), do: h\nend\n"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            rows = store.conn.execute(
                "SELECT a.name, a.start_line, b.start_line FROM links l JOIN symbols a ON a.id=l.src_symbol_id "
                "JOIN symbols b ON b.id=l.dst_symbol_id WHERE l.kind='overrides' ORDER BY a.start_line").fetchall()
            self.assertEqual([tuple(r) for r in rows], [("open", 4, 2), ("close", 5, 3)])

    def test_only_a_call_on_a_module_held_in_a_variable_is_of_the_callback(self):
        runtime = ("defmodule Crew.Runtime do\n  @callback create(map()) :: :ok\n  @callback open(map()) :: :ok\n"
                   "  @callback open(map(), keyword()) :: :ok\n\n"
                   "  def default(config), do: Crew.Runtime.Tmux.create(config)\n"
                   "  def open(adapter, config), do: adapter.open(config)\n"
                   "  def open(adapter, config, opts), do: adapter.open(config, opts)\n"
                   "  def piped(adapter, config), do: config |> adapter.open()\nend\n")
        tmux = "defmodule Crew.Runtime.Tmux do\n  @behaviour Crew.Runtime\n\n  def create(config), do: config\nend\n"
        other = "defmodule Crew.Jobs do\n  def run(mod, job), do: mod.create(job)\nend\n"
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), {"lib/crew/runtime.ex": runtime, "lib/crew/runtime/tmux.ex": tmux,
                                       "lib/crew/jobs.ex": other})
            rows = store.conn.execute(
                "SELECT s.name, c.callee_name, f.path, t.start_line FROM calls c JOIN symbols s ON s.id=c.src_symbol_id "
                "LEFT JOIN symbols t ON t.id=c.resolved_symbol_id LEFT JOIN files f ON f.id=t.file_id "
                "WHERE c.kind='call' AND c.callee_name IN ('create', 'open') ORDER BY s.name, t.start_line").fetchall()
            # The module named is the one called; of two `open` callbacks, the one of as many arguments;
            # what `mod` holds, no one says.
            self.assertEqual([tuple(r) for r in rows], [("default", "create", "lib/crew/runtime/tmux.ex", 4),
                                                        ("open", "open", "lib/crew/runtime.ex", 3),
                                                        ("open", "open", "lib/crew/runtime.ex", 4),
                                                        ("piped", "open", "lib/crew/runtime.ex", 3),
                                                        ("run", "create", None, None)])

    def test_a_call_on_a_module_held_in_a_variable_is_of_the_callback_by_a_guess(self):
        files = {"lib/store.ex": ("defmodule Store do\n  @callback get(term()) :: term()\n\n"
                                  "  def fetch(jar), do: jar.get(1)\nend\n")}
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            rows = store.conn.execute("SELECT c.resolution, t.start_line FROM calls c JOIN symbols t ON t.id=c.resolved_symbol_id "
                                      "WHERE c.callee_name='get' AND c.kind='call'").fetchall()
            self.assertEqual([tuple(r) for r in rows], [("global", 2)])

    def test_defaults_make_a_function_of_each_arity_they_allow_and_a_head_is_one_with_its_clauses(self):
        files = {
            "lib/b.ex": ("defmodule Shop.B do\n  @callback open(term()) :: :ok\n  @callback open(term(), term()) :: :ok\n"
                         "  @callback open(term(), term(), term()) :: :ok\n"
                         "  @callback go(term(), term()) :: :ok\nend\n"),
            "lib/i.ex": ("defmodule Shop.I do\n  @behaviour Shop.B\n\n  def open(config, opts \\\\ []), do: {config, opts}\n\n"
                         "  def go(a, b \\\\ nil)\n  def go(a, nil), do: a\n  def go(a, b), do: {a, b}\nend\n"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            rows = store.conn.execute(
                "SELECT a.name, a.start_line, b.start_line, l.resolution, l.exclusive FROM links l JOIN symbols a ON a.id=l.src_symbol_id "
                "JOIN symbols b ON b.id=l.dst_symbol_id WHERE l.kind='overrides' ORDER BY a.start_line, b.start_line").fetchall()
            # open/1..2 implements open/1 and open/2, not open/3; the head and both clauses of go/2 are one
            # function, its one implementation.
            self.assertEqual([tuple(r) for r in rows], [("open", 4, 2, "qualified", 1), ("open", 4, 3, "qualified", 1),
                                                        ("go", 6, 5, "qualified", 1), ("go", 7, 5, "qualified", 1),
                                                        ("go", 8, 5, "qualified", 1)])

    def test_each_clause_behind_a_head_with_defaults_implements_the_callback_of_its_fewest(self):
        files = {"lib/b.ex": "defmodule Shop.B do\n  @callback go(term()) :: :ok\nend\n",
                 "lib/i.ex": ("defmodule Shop.I do\n  @behaviour Shop.B\n\n  def go(a, b \\\\ nil)\n  def go(a, nil), do: a\n"
                              "  def go(a, b), do: {a, b}\nend\n")}
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            rows = store.conn.execute(
                "SELECT a.start_line, b.start_line, l.exclusive FROM links l JOIN symbols a ON a.id=l.src_symbol_id "
                "JOIN symbols b ON b.id=l.dst_symbol_id WHERE l.kind='overrides' ORDER BY a.start_line").fetchall()
            self.assertEqual([tuple(r) for r in rows], [(4, 2, 1), (5, 2, 1), (6, 2, 1)])

    def test_a_do_block_is_one_more_argument(self):
        files = {"lib/b.ex": ("defmodule B do\n  @callback run(term()) :: :ok\n  @callback run(term(), term()) :: :ok\n\n"
                              "  def go(adapter, x) do\n    adapter.run x do\n      :ok\n    end\n  end\nend\n"),
                 "lib/m.ex": "defmodule M do\n  @macrocallback build(term()) :: Macro.t()\nend\n"}
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            rows = store.conn.execute("SELECT t.start_line FROM calls c JOIN symbols t ON t.id=c.resolved_symbol_id "
                                      "WHERE c.callee_name='run' AND c.kind='call'").fetchall()
            self.assertEqual([r[0] for r in rows], [3])
            self.assertEqual([tuple(r) for r in store.conn.execute(
                "SELECT name, abstract, arity FROM symbols WHERE scope='M'")], [("build", 1, 1)])

    def test_with_two_implementations_the_reach_is_a_guess(self):
        local = ("defmodule Crew.Runtime.Local do\n  @behaviour Crew.Runtime\n\n  def create(config), do: {:ok, config}\n"
                 "  def destroy(_handle), do: :ok\nend\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self._runtime(root, **{"lib/crew/runtime/local.ex": local})
            impact = diff_impact(store, {"lib/crew/runtime/tmux.ex": [_line(self.TMUX, "IO.puts")]}, root)
            self.assertEqual([(c["name"], c["approximate"]) for c in impact["callers"]], [("destroy", True)])


if __name__ == "__main__":
    unittest.main()
