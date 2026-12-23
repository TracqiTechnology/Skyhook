"""Fields and properties: symbols of their own, and the code that reads them."""
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from skyhook.cli import main
from skyhook.config import load_config
from skyhook.graphstore import GraphStore
from skyhook.impact import diff_impact
from skyhook.resolve import resolve_calls
from skyhook.scanner import scan_repo

from test_affected import Case
from test_inheritance import _graph, _has, _line, _links

VEHICLE = "package shop.car\n\ndata class Vehicle(\n    val make: String,\n    val model: String,\n) {\n    var mileage: Int = 0\n}\n"
LABEL = (
    "package shop.ui\n\n"
    "import shop.car.Vehicle\n\n"
    "fun label(vehicle: Vehicle): String {\n"
    "    return vehicle.make\n"
    "}\n\n"
    "fun drive(vehicle: Vehicle) {\n"
    "    vehicle.mileage = vehicle.mileage + 1\n"
    "}\n"
)


def _fields(store: GraphStore):
    return sorted(
        (r["scope"], r["name"])
        for r in store.conn.execute("SELECT scope, name FROM symbols WHERE structural_kind='field'")
    )


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class KotlinFieldTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = _graph(self.root, {"src/main/kotlin/shop/car/Vehicle.kt": VEHICLE, "src/main/kotlin/shop/ui/Label.kt": LABEL})

    def tearDown(self):
        self._tmp.cleanup()

    def test_constructor_and_body_properties_are_fields(self):
        self.assertEqual(_fields(self.store), [("Vehicle", "make"), ("Vehicle", "mileage"), ("Vehicle", "model")])

    def test_a_changed_field_reaches_the_code_that_reads_it_on_a_typed_variable(self):
        path = "src/main/kotlin/shop/car/Vehicle.kt"
        impact = diff_impact(self.store, {path: [_line(VEHICLE, "val make")]}, self.root)
        self.assertEqual([c["name"] for c in impact["changed"]], ["make"])
        self.assertEqual([(c["name"], c["approximate"]) for c in impact["callers"]], [("label", False)])
        self.assertEqual(diff_impact(self.store, {path: [_line(VEHICLE, "val model")]}, self.root)["callers"], [])
        written = diff_impact(self.store, {path: [_line(VEHICLE, "var mileage")]}, self.root)
        self.assertEqual([c["name"] for c in written["callers"]], ["drive"])

    def test_a_field_written_on_one_line_with_others_changes_each_of_them(self):
        vehicle = "package shop.car\n\ndata class Vehicle(val make: String, val model: String)\n"
        store = _graph(self.root / "one", {"src/main/kotlin/shop/car/Vehicle.kt": vehicle,
                                           "src/main/kotlin/shop/ui/Label.kt": LABEL})
        impact = diff_impact(store, {"src/main/kotlin/shop/car/Vehicle.kt": [3]}, self.root / "one")
        self.assertEqual(sorted(c["name"] for c in impact["changed"]), ["make", "model"])
        self.assertEqual([c["name"] for c in impact["callers"]], ["label"])

    def test_a_type_of_its_name_in_two_other_files_is_no_ones_to_guess(self):
        other = VEHICLE.replace("package shop.car", "package shop.fleet")
        store = _graph(self.root / "two", {"src/main/kotlin/shop/car/Vehicle.kt": VEHICLE,
                                           "src/main/kotlin/shop/fleet/Vehicle.kt": other,
                                           "src/main/kotlin/shop/ui/Label.kt": LABEL})
        bound = store.conn.execute("SELECT COUNT(*) FROM calls WHERE kind='field' AND resolved_symbol_id IS NOT NULL")
        self.assertEqual(bound.fetchone()[0], 0)
        # Each field is its own file's type's.
        fields = [r[0] for r in store.conn.execute("SELECT id FROM symbols WHERE structural_kind='field' AND name='make'")]
        owners = store.field_owners(fields)
        self.assertEqual(sorted((store.symbol_rows([f])[f]["path"], o["path"]) for f, o in owners.items()), [
            ("src/main/kotlin/shop/car/Vehicle.kt", "src/main/kotlin/shop/car/Vehicle.kt"),
            ("src/main/kotlin/shop/fleet/Vehicle.kt", "src/main/kotlin/shop/fleet/Vehicle.kt"),
        ])

    def test_fields_stay_out_of_the_map_and_the_ranking(self):
        record = next(r for r in scan_repo(self.root, load_config(self.root)).sources if r.path.endswith("Vehicle.kt"))
        self.assertEqual([s["name"] for s in record.symbols], ["Vehicle"])
        files = {path: names for path, _test, names in self.store.file_symbols()}
        self.assertEqual(files["src/main/kotlin/shop/car/Vehicle.kt"], ["Vehicle"])
        ranked = self.store.conn.execute(
            "SELECT COUNT(*) FROM term_units u JOIN symbols s ON u.symbol_id=s.id WHERE s.structural_kind='field'"
        ).fetchone()[0]
        self.assertEqual(ranked, 0)


VEHICLE_TEST = (
    "package shop.car\n\n"
    "class GarageTest {\n"
    "    @Test\n"
    "    fun makesOne() {\n"
    "        Vehicle(make = \"a\", model = \"b\")\n"
    "    }\n"
    "}\n"
)


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class ChangedFieldTests(Case):
    """A field nothing reads is still part of its type: what makes one is reached."""

    FILES = {
        ".gitignore": ".skyhook/\n",
        "gradlew": "",
        "settings.gradle.kts": 'include(":core")\n',
        "core/build.gradle.kts": 'plugins { kotlin("jvm") }\n',
        "core/src/main/kotlin/shop/car/Vehicle.kt": VEHICLE,
        "core/src/test/kotlin/shop/car/GarageTest.kt": VEHICLE_TEST,
    }

    def test_impact_lists_the_tests_that_make_the_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {k[len("core/"):]: v for k, v in self.FILES.items() if k.startswith("core/src")}
            store = _graph(root, files)
            impact = diff_impact(store, {"src/main/kotlin/shop/car/Vehicle.kt": [_line(VEHICLE, "val model")]}, root)
            self.assertEqual([c["name"] for c in impact["changed"]], ["model"])
            self.assertEqual(impact["tests"], ["src/test/kotlin/shop/car/GarageTest.kt"])

    def test_affected_picks_the_tests_that_make_the_type(self):
        root = self.repo(self.FILES)
        self.edit(root, "core/src/main/kotlin/shop/car/Vehicle.kt", "val model: String,", "val model: String?,")
        self.assertEqual(self.picked(root), {"GarageTest": "calls Vehicle"})


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class RouteTests(unittest.TestCase):
    TRIP = ("package shop.trip\n\ndata class TripSummary(\n    val odometerStart: Int,\n    val odometerEnd: Int,\n"
            "    val fuelBurned: Double,\n)\n")

    def test_a_property_the_task_names_is_no_symbol_to_start_from_and_a_type_s_properties_are_its_lines(self):
        from skyhook import route

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = "src/main/kotlin/shop/trip/TripSummary.kt"
            store = _graph(root, {path: self.TRIP})
            self.assertEqual(route._named_symbols(store, "odometerEnd is read wrong"), [])
            [trip] = [r for r in store.symbols_in_file(path) if r["name"] == "TripSummary"]
            row = {"startLine": trip["startLine"], "endLine": trip["endLine"]}
            window = route._hit_window(store, root, path, row, {"odometer", "end"}, {"odometer": 1.0, "end": 1.0})
            self.assertTrue(window and window[0] <= _line(self.TRIP, "odometerEnd") <= window[1], window)


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class RefreshTests(unittest.TestCase):
    def _callers(self, root: Path, name: str):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["graph", "query", "--repo", str(root), "callers", name, "--json"]), 0)
        return sorted(c["name"] for c in json.loads(out.getvalue()))

    def test_a_field_taken_away_and_put_back_is_read_again_without_a_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path, text in {".gitignore": ".skyhook/\n", "src/main/kotlin/shop/car/Vehicle.kt": VEHICLE,
                               "src/main/kotlin/shop/ui/Label.kt": LABEL}.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text, encoding="utf-8")
            subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            vehicle = root / "src/main/kotlin/shop/car/Vehicle.kt"
            self.assertEqual(self._callers(root, "Vehicle.make"), ["label"])
            vehicle.write_text(VEHICLE.replace("    val make: String,\n", ""), encoding="utf-8")
            self.assertEqual(self._callers(root, "Vehicle.make"), [])
            vehicle.write_text(VEHICLE, encoding="utf-8")
            self.assertEqual(self._callers(root, "Vehicle.make"), ["label"])


@unittest.skipUnless(_has("Kotlin") and _has("Swift"), "kotlin and swift grammars not installed")
class BareReadTests(unittest.TestCase):
    """A property read by its bare name, with no `this.`: a change to it reaches the code in its file that reads it."""

    def test_a_local_in_a_computed_property_is_no_value_of_the_file(self):
        card = ("struct Card {\n    let title: String\n\n    var summary: String {\n        let count = 3\n"
                "        return title + String(count)\n    }\n}\n\nfunc unrelated(count: Int) -> Int {\n    return count\n}\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _graph(root, {"App/Card.swift": card})
            impact = diff_impact(store, {"App/Card.swift": [_line(card, "let count")]}, root)
            self.assertEqual([c["name"] for c in impact["changed"]], ["summary"])

    def test_kotlin_and_swift(self):
        cases = {
            "src/main/kotlin/shop/Retry.kt": (
                "package shop\n\nclass Retry {\n    private val limit = 3\n\n"
                "    fun run() {\n        repeat(limit) { println(it) }\n    }\n}\n"),
            "App/Retry.swift": (
                "final class Retry {\n    static let limit = 3\n    var tries = 0\n\n"
                "    static func run() {\n        for _ in 0..<limit { print(1) }\n    }\n\n"
                "    func bump() {\n        tries += 1\n    }\n}\n"),
        }
        readers = {"limit = 3": "run", "var tries": "bump"}
        for path, text in cases.items():
            with tempfile.TemporaryDirectory() as tmp:
                store = _graph(Path(tmp), {path: text})
                for needle, reader in readers.items():
                    if needle in text:
                        impact = diff_impact(store, {path: [_line(text, needle)]}, Path(tmp))
                        self.assertIn(reader, [c["name"] for c in impact["changed"]], (path, needle))


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class FieldSwitchTests(unittest.TestCase):
    def test_graph_fields_false_leaves_them_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".skyhook").mkdir()
            (root / ".skyhook" / "config.yaml").write_text("version: 1\ngraph:\n  fields: false\n", encoding="utf-8")
            for path, text in {"src/main/kotlin/shop/car/Vehicle.kt": VEHICLE, "src/main/kotlin/shop/ui/Label.kt": LABEL}.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text, encoding="utf-8")
            subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertFalse(load_config(root).graph.fields)
            store = GraphStore(":memory:")
            store.build(scan_repo(root, load_config(root)), full=True)
            resolve_calls(store, repo_root=root, scip=[])
            self.assertEqual(_fields(store), [])

    def test_turning_fields_on_or_off_rebuilds_every_file(self):
        from skyhook.workspace import graph_is_current

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path, text in {"src/main/kotlin/shop/car/Vehicle.kt": VEHICLE, "src/main/kotlin/shop/ui/Label.kt": LABEL}.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text, encoding="utf-8")
            subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            db = root / "graph.db"
            store = GraphStore(db)
            store.build(scan_repo(root, load_config(root)), full=True)
            self.assertEqual([f for _, f in _fields(store)], ["make", "mileage", "model"])
            store.close()
            (root / ".skyhook").mkdir()
            (root / ".skyhook" / "config.yaml").write_text("version: 1\ngraph:\n  fields: false\n", encoding="utf-8")
            off = load_config(root)
            self.assertFalse(graph_is_current(db, off))
            store = GraphStore(db)
            store.build(scan_repo(root, off))  # incremental, and no file changed
            self.assertEqual(_fields(store), [])
            store.close()
            self.assertTrue(graph_is_current(db, off))


@unittest.skipUnless(_has("Swift") and _has("TypeScript") and _has("Java") and _has("Go"), "grammars not installed")
class FieldDeclarationTests(unittest.TestCase):
    def test_each_language_declares_fields_in_its_types(self):
        files = {
            "App/Dto.swift": (
                "struct Dto: Codable {\n    let make: String\n    var count: Int { 0 }\n    static let shared = Dto(make: \"\")\n"
                "    func label() -> String {\n        let local = make\n        return local\n    }\n}\n"
                "protocol Named {\n    var name: String { get }\n}\n"
            ),
            "web/src/bill.ts": (
                "export interface Bill {\n  id: string;\n  total?: number;\n}\n"
                "export class Ledger {\n  private readonly bills: Bill[] = [];\n  count = 0;\n"
                "  add(bill: Bill): void {\n    const local = bill.id;\n    this.bills.push(bill);\n  }\n}\n"
            ),
            "src/main/java/shop/Account.java": (
                "package shop;\n\npublic class Account {\n    private final String owner;\n    int a, b;\n"
                "    public Account(String owner) { this.owner = owner; }\n}\n"
            ),
            "go/shop/order.go": "package shop\n\ntype Order struct {\n\tID    string\n\tLines []Line\n}\n",
            "py/shop/cart.py": (
                "class Cart:\n    currency: str = 'EUR'\n\n    def __init__(self):\n        self.items = []\n        self.items = list()\n\n"
                "    def total(self):\n        local = len(self.items)\n        return local\n"
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            self.assertEqual(_fields(store), [
                ("Account", "a"), ("Account", "b"), ("Account", "owner"),
                ("Bill", "id"), ("Bill", "total"),
                ("Cart", "currency"), ("Cart", "items"),
                ("Dto", "count"), ("Dto", "make"), ("Dto", "shared"),
                ("Ledger", "bills"), ("Ledger", "count"),
                ("Named", "name"),
                ("Order", "ID"), ("Order", "Lines"),
            ])
            # A call in a field's initializer or a method's assignment is the type's or the method's.
            holders = store.conn.execute(
                "SELECT c.callee_name, s.name FROM calls c JOIN symbols s ON c.src_symbol_id=s.id "
                "WHERE c.callee_name IN ('Dto', 'list') AND c.kind='call' ORDER BY c.callee_name"
            ).fetchall()
            self.assertEqual([tuple(r) for r in holders], [("Dto", "Dto"), ("list", "__init__")])
            for line in (5, 6):  # where the field is declared, and assigned again
                self.assertEqual([r["name"] for r in store.symbols_at("py/shop/cart.py", [line])], ["__init__"], line)
            # `self.items` in another method, and `this.bills`, read the field of the type the code is in.
            items = store.conn.execute("SELECT id FROM symbols WHERE structural_kind='field' AND name='items'").fetchone()["id"]
            self.assertEqual(sorted({e["name"] for e in store.callers_of_ids([items])}), ["__init__", "total"])
            bills = store.conn.execute("SELECT id FROM symbols WHERE structural_kind='field' AND name='bills'").fetchone()["id"]
            self.assertEqual([e["name"] for e in store.callers_of_ids([bills])], ["add"])

    def test_each_language_reads_a_field_of_the_type_its_code_is_in(self):
        files = {
            "App/Dto.swift": "struct Dto {\n    let make: String\n\n    func label() -> String {\n        return self.make\n    }\n}\n",
            "src/main/java/shop/Account.java": (
                "package shop;\n\npublic class Account {\n    private String owner;\n\n"
                "    public String who() {\n        return this.owner;\n    }\n}\n"),
            "web/src/base.js": "export class Base {\n  run() {\n    return 1;\n  }\n}\n",
            "web/src/ledger.js": (
                "import { Base } from './base';\n\nexport class Ledger extends Base {\n  bills = [];\n\n"
                "  run() {\n    return this.bills.length;\n  }\n}\n"),
            "go/shop/cart.go": (
                "package shop\n\ntype Cart struct {\n\titems []string\n}\n\n"
                "func (c *Cart) Count() int {\n\treturn len(c.items)\n}\n"),
            "lib/shop/cart.ex": "defmodule Shop.Cart do\n  defstruct [:items, total: 0]\nend\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            self.assertEqual(_fields(store), [("Account", "owner"), ("Cart", "items"), ("Dto", "make"), ("Ledger", "bills"),
                                              ("Shop.Cart", "items"), ("Shop.Cart", "total")])
            readers = {(r[0], r[1]) for r in store.conn.execute(
                "SELECT t.scope || '.' || t.name, s.name FROM calls c JOIN symbols t ON t.id=c.resolved_symbol_id "
                "JOIN symbols s ON s.id=c.src_symbol_id WHERE t.structural_kind='field'")}
            self.assertEqual(readers, {("Dto.make", "label"), ("Account.owner", "who"), ("Ledger.bills", "run"),
                                       ("Cart.items", "Count")})
            self.assertEqual(_links(store, "overrides"), {("Ledger.run", "Base.run")})

    TYPED = {
        "Swift": {
            "App/Vehicle.swift": "struct Vehicle {\n    let make: String\n}\n\nstruct Other {\n    let make: String\n}\n",
            "App/Garage.swift": (
                "struct Garage {\n    let car: Vehicle\n\n"
                "    func fromParam(v: Vehicle) -> String {\n        return v.make\n    }\n\n"
                "    func fromLabelled(of w: Vehicle) -> String {\n        return w.make\n    }\n\n"
                "    func fromLocal() -> String {\n        let x: Vehicle = car\n        return x.make\n    }\n\n"
                "    func fromCtor() -> String {\n        let y = Vehicle(make: \"a\")\n        return y.make\n    }\n\n"
                "    func fromProperty() -> String {\n        return car.make\n    }\n\n"
                "    func fromSelfProperty() -> String {\n        return self.car.make\n    }\n\n"
                "    func shadow(car: Other) -> String {\n        return car.make\n    }\n}\n"),
        },
        "Java": {
            "src/main/java/shop/Vehicle.java": "package shop;\n\npublic class Vehicle {\n    public String make;\n}\n",
            "src/main/java/shop/Other.java": "package shop;\n\npublic class Other {\n    public String make;\n}\n",
            "src/main/java/shop/Garage.java": (
                "package shop;\n\npublic class Garage {\n    private Vehicle car;\n\n"
                "    String fromParam(Vehicle v) {\n        return v.make;\n    }\n\n"
                "    String fromLocal() {\n        Vehicle x = new Vehicle();\n        return x.make;\n    }\n\n"
                "    String fromCtor() {\n        var y = new Vehicle();\n        return y.make;\n    }\n\n"
                "    String fromProperty() {\n        return car.make;\n    }\n\n"
                "    String fromSelfProperty() {\n        return this.car.make;\n    }\n\n"
                "    String shadow(Other car) {\n        return car.make;\n    }\n}\n"),
        },
        "TypeScript": {
            "web/src/vehicle.ts": "export class Vehicle {\n  make = '';\n}\n\nexport class Other {\n  make = '';\n}\n",
            "web/src/garage.ts": (
                "import { Other, Vehicle } from './vehicle';\n\nexport class Garage {\n  private car: Vehicle = new Vehicle();\n\n"
                "  fromParam(v: Vehicle): string {\n    return v.make;\n  }\n\n"
                "  fromLocal(): string {\n    const x: Vehicle = this.car;\n    return x.make;\n  }\n\n"
                "  fromCtor(): string {\n    const y = new Vehicle();\n    return y.make;\n  }\n\n"
                "  fromSelfProperty(): string {\n    return this.car.make;\n  }\n\n"
                "  shadow(car: Other): string {\n    return car.make;\n  }\n}\n\n"
                "export function fromOptional(v?: Vehicle): string {\n  return v ? v.make : '';\n}\n"),
        },
        "JavaScript": {
            "web/src/vehicle.js": "export class Vehicle {\n  make = '';\n}\n\nexport class Other {\n  make = '';\n}\n",
            "web/src/garage.js": (
                "import { Other, Vehicle } from './vehicle';\n\n"
                "export function fromCtor() {\n  const y = new Vehicle();\n  return y.make;\n}\n\n"
                "export function shadow(y) {\n  return y.make;\n}\n\n"
                "export function fromOther() {\n  let y = new Other();\n  return y.make;\n}\n"),
        },
        "Python": {
            "py/shop/__init__.py": "",
            "py/shop/vehicle.py": "class Vehicle:\n    make: str = ''\n\n\nclass Other:\n    make: str = ''\n",
            "py/shop/garage.py": (
                "from shop.vehicle import Other, Vehicle\n\n\nclass Garage:\n    car: Vehicle\n\n"
                "    def from_param(self, v: Vehicle):\n        return v.make\n\n"
                "    def from_default(self, v: Vehicle = None):\n        return v.make\n\n"
                "    def from_local(self):\n        x: Vehicle = self.car\n        return x.make\n\n"
                "    def from_ctor(self):\n        y = Vehicle()\n        return y.make\n\n"
                "    def from_self_property(self):\n        return self.car.make\n\n"
                "    def shadow(self, car: Other):\n        return car.make\n"),
        },
        "Go": {
            "go/shop/vehicle.go": "package shop\n\ntype Vehicle struct {\n\tMake string\n}\n\ntype Other struct {\n\tMake string\n}\n",
            "go/shop/garage.go": (
                "package shop\n\n"
                "func FromParam(v Vehicle) string {\n\treturn v.Make\n}\n\n"
                "func FromPointer(v *Vehicle) string {\n\treturn v.Make\n}\n\n"
                "func FromVar() string {\n\tvar x Vehicle\n\treturn x.Make\n}\n\n"
                "func FromLiteral() string {\n\ty := Vehicle{}\n\treturn y.Make\n}\n\n"
                "func FromAddress() string {\n\tz := &Vehicle{}\n\treturn z.Make\n}\n\n"
                "func Shadow(v Other) string {\n\treturn v.Make\n}\n"),
        },
    }
    TYPED_READERS = {
        "Swift": {"fromParam", "fromLabelled", "fromLocal", "fromCtor", "fromProperty", "fromSelfProperty"},
        "Java": {"fromParam", "fromLocal", "fromCtor", "fromProperty", "fromSelfProperty"},
        "TypeScript": {"fromParam", "fromLocal", "fromCtor", "fromSelfProperty", "fromOptional"},
        "JavaScript": {"fromCtor"},
        "Python": {"from_param", "from_default", "from_local", "from_ctor", "from_self_property"},
        "Go": {"FromParam", "FromPointer", "FromVar", "FromLiteral", "FromAddress"},
    }
    TYPED_OTHER = {"Swift": {"shadow"}, "Java": {"shadow"}, "TypeScript": {"shadow"}, "JavaScript": {"fromOther"},
                   "Python": {"shadow"}, "Go": {"Shadow"}}

    def test_each_language_reads_a_field_on_a_variable_whose_type_its_declaration_gives(self):
        for language, files in self.TYPED.items():
            with self.subTest(language), tempfile.TemporaryDirectory() as tmp:
                store = _graph(Path(tmp), files)

                def readers(owner: str) -> set:
                    return {r[0] for r in store.conn.execute(
                        "SELECT s.name FROM calls c JOIN symbols t ON t.id=c.resolved_symbol_id JOIN symbols s ON s.id=c.src_symbol_id "
                        "WHERE t.structural_kind='field' AND t.scope=? AND lower(t.name)='make'", (owner,))}

                self.assertEqual(readers("Vehicle"), self.TYPED_READERS[language])
                self.assertEqual(readers("Other"), self.TYPED_OTHER[language])

    def _typed_readers(self, files: dict, owner: str) -> set:
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), files)
            return {(r[0], r[1]) for r in store.conn.execute(
                "SELECT s.name, c.line FROM calls c JOIN symbols t ON t.id=c.resolved_symbol_id JOIN symbols s ON s.id=c.src_symbol_id "
                "WHERE t.structural_kind='field' AND t.scope=?", (owner,))}

    def test_a_name_bound_closer_hides_the_typed_one_further_out(self):
        vehicle = "struct Vehicle {\n    let make: String\n}\n"
        swift = (
            "struct Garage {\n    let car: Vehicle?\n\n"
            "    func unwrap() -> String {\n        if let car = car {\n            return car.make\n        }\n        return \"\"\n    }\n\n"
            "    func guarded() -> String {\n        guard let found = car else { return \"\" }\n        return found.make\n    }\n\n"
            "    func forced() -> String {\n        return car!.make\n    }\n\n"
            "    func closure(xs: [String]) -> [String] {\n        return xs.map { car in car.make }\n    }\n\n"
            "    func loop(xs: [String]) {\n        for car in xs {\n            print(car.make)\n        }\n    }\n}\n")
        self.assertEqual(self._typed_readers({"App/Vehicle.swift": vehicle, "App/Garage.swift": swift}, "Vehicle"),
                         {("unwrap", 6), ("guarded", 13), ("forced", 17)})
        java = ("package shop;\n\npublic class Garage {\n    private Vehicle car;\n\n"
                "    void each(java.util.List<String> xs) {\n        xs.forEach(car -> System.out.println(car.make));\n"
                "        for (String car : xs) {\n            System.out.println(car.make);\n        }\n    }\n}\n")
        self.assertEqual(self._typed_readers({"src/main/java/shop/Vehicle.java": "package shop;\n\npublic class Vehicle {\n    public String make;\n}\n",
                                              "src/main/java/shop/Garage.java": java}, "Vehicle"), set())
        python = ("from shop.vehicle import Vehicle\n\ncar = Vehicle()\n\n\n"
                  "def each(xs):\n    for car in xs:\n        print(car.make)\n    return [car.make for car in xs]\n\n\n"
                  "def top():\n    return car.make\n")
        self.assertEqual(self._typed_readers({"py/shop/__init__.py": "", "py/shop/vehicle.py": "class Vehicle:\n    make: str = ''\n",
                                              "py/shop/garage.py": python}, "Vehicle"), {("top", 13)})

    def test_a_local_is_named_only_once_its_declaration_ends(self):
        # `let car = car.make`: the car read is the parameter; the local is not there yet.
        swift = "func label(car: Vehicle) -> String {\n    let car = car.make\n    return car\n}\n"
        self.assertEqual(self._typed_readers({"App/Vehicle.swift": "struct Vehicle {\n    let make: String\n}\n",
                                              "App/Label.swift": swift}, "Vehicle"), {("label", 2)})
        ts = ("import { Vehicle } from './vehicle';\n\n"
              "export function label(car: Vehicle): string {\n  const car2 = car.make, car = car2;\n  return car;\n}\n")
        self.assertEqual(self._typed_readers({"web/src/vehicle.ts": "export class Vehicle {\n  make = '';\n}\n",
                                              "web/src/label.ts": ts}, "Vehicle"), {("label", 4)})

    def test_in_typescript_or_python_a_bare_name_is_no_field_of_the_class(self):
        ts = ("import { Vehicle } from './vehicle';\n\nconst car = { make: '' };\n\nexport class Garage {\n"
              "  private car: Vehicle = new Vehicle();\n\n  bare(): string {\n    return car.make;\n  }\n}\n")
        self.assertEqual(self._typed_readers({"web/src/vehicle.ts": "export class Vehicle {\n  make = '';\n}\n",
                                              "web/src/garage.ts": ts}, "Vehicle"), set())
        python = ("from shop.vehicle import Vehicle\n\n\nclass Garage:\n    car: Vehicle\n\n"
                  "    def bare(self, other):\n        car = other\n        return car.make\n")
        self.assertEqual(self._typed_readers({"py/shop/__init__.py": "", "py/shop/vehicle.py": "class Vehicle:\n    make: str = ''\n",
                                              "py/shop/garage.py": python}, "Vehicle"), set())

    def test_outside_kotlin_a_variable_type_binds_no_call(self):
        java = ("package shop;\n\npublic class Garage {\n    String drive(Vehicle v) {\n        return v.start();\n    }\n}\n")
        with tempfile.TemporaryDirectory() as tmp:
            store = _graph(Path(tmp), {"src/main/java/shop/Vehicle.java": (
                "package shop;\n\npublic class Vehicle {\n    public String start() { return \"\"; }\n}\n"),
                "src/main/java/shop/Garage.java": java})
            self.assertEqual([tuple(r) for r in store.conn.execute(
                "SELECT callee_name, qualifier, qualifier_type FROM calls WHERE kind='call'")], [("start", "v", None)])

    def test_a_read_through_the_name_of_the_type_is_of_its_field(self):
        files = {
            "py/retry.py": "class Retry:\n    LIMIT = 3\n\n\ndef run():\n    return Retry.LIMIT\n",
            "web/retry.ts": "export class Retry {\n  static LIMIT = 3;\n}\n\nexport function run(): number {\n  return Retry.LIMIT;\n}\n",
            "web/use.ts": "import { Retry } from './retry';\n\nexport function go(): number {\n  return Retry.LIMIT + 1;\n}\n",
            "src/main/kotlin/shop/Retry.kt": (
                "package shop\n\nobject Retry {\n    val LIMIT = 3\n}\n\nclass Backoff {\n    companion object {\n"
                "        const val STEP = 2\n    }\n}\n\nfun run(): Int = Retry.LIMIT + Backoff.STEP\n"),
            "src/main/java/shop/Pool.java": (
                "package shop;\n\npublic class Pool {\n    public static int SIZE = 4;\n\n"
                "    static int twice() {\n        return Pool.SIZE * 2;\n    }\n}\n"),
            "App/Theme.swift": "struct Theme {\n    static let gap = 8\n}\n\nfunc pad() -> Int {\n    return Theme.gap\n}\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _graph(root, files)
            for path, line, readers in [("py/retry.py", 2, ["run"]), ("web/retry.ts", 2, ["go", "run"]),
                                        ("src/main/kotlin/shop/Retry.kt", 4, ["run"]),
                                        ("src/main/kotlin/shop/Retry.kt", 9, ["run"]),
                                        ("src/main/java/shop/Pool.java", 4, ["twice"]), ("App/Theme.swift", 2, ["pad"])]:
                impact = diff_impact(store, {path: [line]}, root)
                found = sorted({c["name"] for c in impact["callers"]} | {c["name"] for c in impact["changed"]} - {"LIMIT", "STEP", "SIZE", "gap"})
                self.assertEqual(found, readers, (path, line))

    def test_a_read_on_a_subtype_is_of_the_field_its_supertype_declares(self):
        car = "package shop.car\n\nclass Car(make: String) : Vehicle(make, \"x\")\n"
        vehicle = VEHICLE.replace("data class Vehicle", "open class Vehicle")
        reader = "package shop.ui\n\nimport shop.car.Car\n\nfun badge(car: Car): String {\n    return car.make\n}\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _graph(root, {"src/main/kotlin/shop/car/Vehicle.kt": vehicle, "src/main/kotlin/shop/car/Car.kt": car,
                                  "src/main/kotlin/shop/ui/Badge.kt": reader})
            impact = diff_impact(store, {"src/main/kotlin/shop/car/Vehicle.kt": [_line(vehicle, "val make")]}, root)
            self.assertEqual([c["name"] for c in impact["callers"]], ["badge"])


# --- a protobuf writer for SCIP indexes (as in test_scip) ---------------------------------
def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _len(number: int, payload: bytes) -> bytes:
    return _varint(number << 3 | 2) + _varint(len(payload)) + payload


def _int(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def occurrence(symbol: str, line: int, definition: bool = False) -> bytes:
    return _len(1, b"".join(_varint(v) for v in (line, 4, 10))) + _len(2, symbol.encode()) + (_int(3, 1) if definition else b"")


def relationship(symbol: str, reference: bool = False, implementation: bool = False) -> bytes:
    return _len(1, symbol.encode()) + (_int(2, 1) if reference else b"") + (_int(3, 1) if implementation else b"")


def information(symbol: str, relationships=()) -> bytes:
    return _len(1, symbol.encode()) + b"".join(_len(4, r) for r in relationships)


def document(path: str, occurrences, symbols=()) -> bytes:
    return _len(1, path.encode()) + b"".join(_len(2, o) for o in occurrences) + b"".join(_len(3, s) for s in symbols)


def index(project_root: str, documents) -> bytes:
    return _len(1, _len(3, project_root.encode())) + b"".join(_len(2, d) for d in documents)


def sym(descriptors: str) -> str:
    return f"scip-python python shop 1.0.0 {descriptors}"


def write_index(root: Path, data: bytes) -> None:
    (root / "index.scip").write_bytes(data)
    later = time.time() + 60
    os.utime(root / "index.scip", (later, later))


def scip_graph(root: Path, files, data: bytes) -> GraphStore:
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    write_index(root, data)
    store = GraphStore(":memory:")
    store.build(scan_repo(root, load_config(root)), full=True)
    resolve_calls(store, repo_root=root, scip=["index.scip"])
    return store


CART = "class Cart:\n    items: list\n    total: int = 0\n"
CHECKOUT = "from shop.cart import Cart\n\n\ndef checkout(cart):\n    return len(cart.items)\n"


@unittest.skipUnless(_has("Python"), "python grammar not installed")
class ScipFieldReadTests(unittest.TestCase):
    def test_an_index_says_which_field_an_untyped_read_is(self):
        data = index("", [
            document("shop/cart.py", [
                occurrence(sym("`shop.cart`/Cart#"), 0, True), occurrence(sym("`shop.cart`/Cart#items."), 1, True),
                occurrence(sym("`shop.cart`/Cart#total."), 2, True),
            ]),
            document("shop/checkout.py", [
                occurrence(sym("`shop.cart`/Cart#"), 0), occurrence(sym("`shop.checkout`/checkout()."), 3, True),
                occurrence(sym("`shop.cart`/Cart#items."), 4),
            ]),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            files = {"shop/__init__.py": "", "shop/cart.py": CART, "shop/checkout.py": CHECKOUT}
            store = scip_graph(root, files, data)
            impact = diff_impact(store, {"shop/cart.py": [2]}, root)
            self.assertEqual([(c["path"], c["name"], c["approximate"]) for c in impact["callers"]],
                             [("shop/checkout.py", "checkout", False)])
            self.assertEqual(diff_impact(store, {"shop/cart.py": [3]}, root)["callers"], [])
            # By name alone, `cart.items` is no read of a field anyone can name.
            ladder = _graph(Path(tmp) / "ladder", files)
            self.assertEqual(diff_impact(ladder, {"shop/cart.py": [2]}, Path(tmp) / "ladder")["callers"], [])


LANE = (
    "from typing import Callable\n\n\n"
    "class Lane:\n"
    "    history: str = ''\n"
    "    on_tap: Callable[[], None] = print\n\n\n"
    "def history(n):\n"
    "    return str(n)\n\n\n"
    "def build(n):\n"
    "    lane = Lane(history=history(n))\n"
    "    lane.on_tap()\n"
    "    return lane\n"
)


@unittest.skipUnless(_has("Python"), "python grammar not installed")
class ScipCalledFieldTests(unittest.TestCase):
    def test_a_call_binds_to_a_field_only_when_the_field_holds_a_function(self):
        # `Lane(history=history(n))`: the index names the field for the argument's label, and
        # (as a Swift index names a private method by a mangled name) nothing else on that line.
        data = index("", [document("shop/lane.py", [
            occurrence(sym("`shop.lane`/Lane#"), 3, True), occurrence(sym("`shop.lane`/Lane#history."), 4, True),
            occurrence(sym("`shop.lane`/Lane#on_tap."), 5, True), occurrence(sym("`shop.lane`/history()."), 8, True),
            occurrence(sym("`shop.lane`/build()."), 12, True), occurrence(sym("`shop.lane`/Lane#"), 13),
            occurrence(sym("`shop.lane`/Lane#history."), 13), occurrence(sym("`shop.lane`/Lane#on_tap."), 14),
        ])])
        with tempfile.TemporaryDirectory() as tmp:
            store = scip_graph(Path(tmp).resolve(), {"shop/__init__.py": "", "shop/lane.py": LANE}, data)
            calls = {(r[0], r[1]): (r[2], r[3]) for r in store.conn.execute(
                "SELECT c.callee_name, c.line, s.structural_kind, s.scope FROM calls c "
                "JOIN symbols s ON s.id=c.resolved_symbol_id WHERE c.kind='call'")}
            self.assertEqual(calls[("history", 14)], ("function", None))  # not the field of its label
            self.assertEqual(calls[("on_tap", 15)], ("field", "Lane"))


BASE = "class Base:\n    def run(self):\n        return 1\n"
CHILD = "class Child:\n    def run(self):\n        return 2\n"


@unittest.skipUnless(_has("Python"), "python grammar not installed")
class ScipRelationshipTests(unittest.TestCase):
    def test_an_index_names_supertypes_and_overrides_and_its_reverse_edges_are_dropped(self):
        base, base_run = sym("`shop.base`/Base#"), sym("`shop.base`/Base#run().")
        child, child_run = sym("`shop.child`/Child#"), sym("`shop.child`/Child#run().")
        data = index("", [
            # scip-java also writes the overridden method's edge to the method overriding it.
            document("shop/base.py", [occurrence(base, 0, True), occurrence(base_run, 1, True)],
                     [information(base_run, [relationship(child_run, reference=True, implementation=True)])]),
            document("shop/child.py", [occurrence(child, 0, True), occurrence(child_run, 1, True)],
                     [information(child, [relationship(base, implementation=True)]),
                      information(child_run, [relationship(base_run, reference=True, implementation=True)])]),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            store = scip_graph(root, {"shop/__init__.py": "", "shop/base.py": BASE, "shop/child.py": CHILD}, data)
            rows = store.conn.execute(
                "SELECT l.kind, s.name AS src, s.scope AS src_scope, t.name AS dst, t.scope AS dst_scope, l.resolution "
                "FROM links l JOIN symbols s ON l.src_symbol_id=s.id JOIN symbols t ON l.dst_symbol_id=t.id "
                "WHERE l.kind IN ('inherits', 'overrides') ORDER BY l.kind"
            ).fetchall()
            self.assertEqual([tuple(r) for r in rows], [
                ("inherits", "Child", None, "Base", None, "scip"),
                ("overrides", "run", "Child", "run", "Base", "scip"),
            ])

    def test_a_witness_of_another_name_is_kept_when_nothing_says_otherwise(self):
        dto, carrying = sym("`shop.dto`/Dto#"), sym("`shop.carrying`/Carrying#")
        witness, requirement = sym("`shop.dto`/Dto#replacing_inline()."), sym("`shop.carrying`/Carrying#replacing().")
        data = index("", [
            document("shop/carrying.py", [occurrence(carrying, 0, True), occurrence(requirement, 1, True)]),
            document("shop/dto.py", [occurrence(dto, 0, True), occurrence(witness, 1, True)],
                     [information(witness, [relationship(requirement, reference=True, implementation=True)])]),
        ])
        files = {
            "shop/__init__.py": "",
            "shop/carrying.py": "class Carrying:\n    def replacing(self):\n        raise NotImplementedError\n",
            "shop/dto.py": "class Dto:\n    def replacing_inline(self):\n        return self\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = scip_graph(Path(tmp).resolve(), files, data)
            rows = store.conn.execute(
                "SELECT s.name, t.name FROM links l JOIN symbols s ON l.src_symbol_id=s.id "
                "JOIN symbols t ON l.dst_symbol_id=t.id WHERE l.kind='overrides'"
            ).fetchall()
            self.assertEqual([tuple(r) for r in rows], [("replacing_inline", "replacing")])

    def test_a_caller_of_the_requirement_reaches_the_witness_by_the_witness_name(self):
        dto, carrying = sym("`shop.dto`/Dto#"), sym("`shop.carrying`/Carrying#")
        witness, requirement = sym("`shop.dto`/Dto#replacing_inline()."), sym("`shop.carrying`/Carrying#replacing().")
        go = sym("`shop.use`/go().")
        data = index("", [
            document("shop/carrying.py", [occurrence(carrying, 0, True), occurrence(requirement, 1, True)]),
            document("shop/dto.py", [occurrence(dto, 0, True), occurrence(witness, 1, True)],
                     [information(witness, [relationship(requirement, reference=True, implementation=True)])]),
            document("shop/use.py", [occurrence(go, 0, True), occurrence(requirement, 1)]),
        ])
        files = {
            "shop/__init__.py": "",
            "shop/carrying.py": "class Carrying:\n    def replacing(self):\n        raise NotImplementedError\n",
            "shop/dto.py": "class Dto:\n    def replacing_inline(self):\n        return self\n",
            "shop/use.py": "def go(c):\n    return c.replacing()\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            store = scip_graph(root, files, data)
            impact = diff_impact(store, {"shop/dto.py": [3]}, root)
            self.assertEqual([(c["name"], c["reaches"]) for c in impact["callers"]], [("go", "replacing_inline")])

    def test_only_an_implementation_relationship_and_only_from_a_document_that_is_current(self):
        base, child = sym("`shop.base`/Base#"), sym("`shop.child`/Child#")
        conform = sym("`shop.conform`/x.")

        def links(relationship_doc_changed: bool, implementation: bool = True):
            data = index("", [
                document("shop/base.py", [occurrence(base, 0, True)]),
                document("shop/child.py", [occurrence(child, 0, True)]),
                # As scip-swift writes `extension Child: Base {}`: in the extension's own document.
                document("shop/conform.py", [occurrence(conform, 0, True)],
                         [information(child, [relationship(base, implementation=implementation)])]),
            ])
            files = {"shop/__init__.py": "", "shop/base.py": "class Base:\n    pass\n",
                     "shop/child.py": "class Child:\n    pass\n", "shop/conform.py": "x = 1\n"}
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                for path, text in files.items():
                    (root / path).parent.mkdir(parents=True, exist_ok=True)
                    (root / path).write_text(text, encoding="utf-8")
                subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                write_index(root, data)
                if relationship_doc_changed:  # edited after the index was written
                    later = time.time() + 120
                    os.utime(root / "shop/conform.py", (later, later))
                store = GraphStore(":memory:")
                store.build(scan_repo(root, load_config(root)), full=True)
                resolve_calls(store, repo_root=root, scip=["index.scip"])
                return _links(store, "inherits")

        self.assertEqual(links(False), {("Child", "Base")})
        self.assertEqual(links(True), set())
        self.assertEqual(links(False, implementation=False), set())


if __name__ == "__main__":
    unittest.main()
