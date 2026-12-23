import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from skyhook import grammars
from skyhook.config import default_config
from skyhook.graphstore import PRECISE_STAGES, GraphStore
from skyhook.resolve import resolve_calls
from skyhook.scanner import scan_repo


def _has(lang):
    return grammars.get_language(lang, "") is not None


def _build(root: Path) -> GraphStore:
    store = GraphStore(":memory:")
    store.build(scan_repo(root, default_config()), full=True)
    return store


def _git_init(root: Path) -> None:
    subprocess.run(
        ["git", "init"], cwd=root, check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _resolution_of(store: GraphStore, callee: str, src_path: str = None):
    q = (
        "SELECT c.resolution, s.name AS target, f.path AS target_path "
        "FROM calls c LEFT JOIN symbols s ON c.resolved_symbol_id=s.id "
        "LEFT JOIN files f ON s.file_id=f.id "
        "JOIN files sf ON c.src_file_id=sf.id WHERE c.callee_name=? AND c.kind='call'"
    )  # call sites only: a type named in a signature is a separate `ref` edge
    args = [callee]
    if src_path:
        q += " AND sf.path=?"
        args.append(src_path)
    return store.conn.execute(q, args).fetchall()


@unittest.skipUnless(_has("Python"), "python grammar not installed")
class PythonResolveTests(unittest.TestCase):
    def test_same_file_wins_over_global(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            (root / "pkg").mkdir()
            (root / "pkg" / "a.py").write_text(
                "def helper():\n    return 1\n\ndef foo():\n    return helper()\n"
            )
            (root / "pkg" / "b.py").write_text("def helper():\n    return 2\n")
            store = _build(root)
            resolve_calls(store)
            rows = _resolution_of(store, "helper", "pkg/a.py")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["resolution"], "same_file")
            self.assertEqual(rows[0]["target_path"], "pkg/a.py")
            store.close()

    def test_import_narrows_between_same_named_defs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            (root / "alpha").mkdir()
            (root / "beta").mkdir()
            (root / "alpha" / "util.py").write_text("def helper():\n    return 1\n")
            (root / "beta" / "util.py").write_text("def helper():\n    return 2\n")
            (root / "main.py").write_text(
                "from alpha.util import helper\n\ndef run():\n    return helper()\n"
            )
            store = _build(root)
            resolve_calls(store)
            rows = _resolution_of(store, "helper", "main.py")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["resolution"], "imported")
            self.assertEqual(rows[0]["target_path"], "alpha/util.py")
            store.close()

    def test_ambiguous_records_graded_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            (root / "a.py").write_text("def helper():\n    return 1\n")
            (root / "b.py").write_text("def helper():\n    return 2\n")
            (root / "main.py").write_text("def run():\n    return helper()\n")
            store = _build(root)
            res = resolve_calls(store)
            self.assertGreaterEqual(res["ambiguous"], 1)
            rows = store.conn.execute(
                "SELECT cc.rank FROM call_candidates cc "
                "JOIN calls c ON cc.call_id=c.id WHERE c.callee_name='helper'"
            ).fetchall()
            self.assertEqual(len(rows), 2)
            # global stage index is 4 — candidates carry a meaningful rank.
            self.assertTrue(all(r["rank"] == 4 for r in rows))
            store.close()

    def test_by_stage_counts_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            (root / "a.py").write_text(
                "def helper():\n    return 1\n\ndef foo():\n    return helper()\n"
            )
            store = _build(root)
            res = resolve_calls(store)
            self.assertIn("byStage", res)
            self.assertGreaterEqual(res["byStage"].get("same_file", 0), 1)
            store.close()


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class KotlinResolveTests(unittest.TestCase):
    def _repo(self, tmp: str) -> Path:
        root = Path(tmp)
        _git_init(root)
        (root / "engine").mkdir()
        (root / "app").mkdir()
        (root / "engine" / "Engine.kt").write_text(
            "package com.acme.engine\n\n"
            "class Engine {\n"
            "    fun start() {}\n"
            "}\n"
        )
        (root / "app" / "Car.kt").write_text(
            "package com.acme.app\n\n"
            "import com.acme.engine.Engine\n\n"
            "class Car(private val engine: Engine) {\n"
            "    companion object {\n"
            "        fun create(): Car = Car(Engine())\n"
            "    }\n"
            "    fun drive() {\n"
            "        engine.start()\n"
            "        stop()\n"
            "    }\n"
            "    fun stop() {}\n"
            "}\n"
        )
        (root / "app" / "Garage.kt").write_text(
            "package com.acme.app\n\n"
            "class Garage {\n"
            "    fun open() {\n"
            "        val car = Car.create()\n"
            "        helper()\n"
            "    }\n"
            "}\n"
            "fun helper() {}\n"
        )
        return root

    def test_member_call_resolves_via_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _build(self._repo(tmp))
            resolve_calls(store)
            # engine.start() in Car.kt -> Engine.start in the imported file.
            rows = _resolution_of(store, "start", "app/Car.kt")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["target_path"], "engine/Engine.kt")
            self.assertIn(rows[0]["resolution"], ("qualified", "imported"))
            store.close()

    def test_qualified_companion_call_resolves_to_class_member(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _build(self._repo(tmp))
            resolve_calls(store)
            # Car.create() in Garage.kt -> create scoped under Car (companion).
            rows = _resolution_of(store, "create", "app/Garage.kt")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["resolution"], "qualified")
            self.assertEqual(rows[0]["target_path"], "app/Car.kt")
            store.close()

    def test_another_files_private_function_is_never_the_target(self):
        for language, files in {
            "Kotlin": {"a/PageTest.kt": "package a\n\nclass PageTest {\n    @Suppress(\"x\")\n    private fun count(tag: String) = 1\n    fun one() = count(\"a\")\n    fun total() = 2\n}\n",
                       "a/RowsTest.kt": "package a\n\nfun rows(xs: List<Int>) = xs.count(1) + total()\n"},
            "Swift": {"a/PageTest.swift": "class PageTest {\n    fileprivate func count(_ tag: String) -> Int { 1 }\n    func one() -> Int { count(\"a\") }\n    func total() -> Int { 2 }\n}\n",
                      "a/RowsTest.swift": "func rows(_ xs: [Int]) {\n    xs.count(1)\n    total()\n}\n"},
        }.items():
            if not _has(language):
                continue
            with self.subTest(language), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _git_init(root)
                (root / "a").mkdir()
                for name, text in files.items():
                    (root / name).write_text(text)
                store = _build(root)
                resolve_calls(store)
                test, rows = files
                self.assertEqual([r["target"] for r in _resolution_of(store, "count", test)], ["count"], "its own file calls it")
                self.assertEqual([r["target"] for r in _resolution_of(store, "count", rows)], [None])
                self.assertEqual([r["target"] for r in _resolution_of(store, "total", rows)], ["total"])

    def test_same_package_resolves_without_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _build(self._repo(tmp))
            resolve_calls(store)
            # helper() in Garage.kt is top-level in the same file -> same_file;
            # constructor Car() / Car.create() cross-file needs no import.
            rows = _resolution_of(store, "helper", "app/Garage.kt")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["resolution"], "same_file")
            store.close()

    def test_constructor_call_binds_to_class(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _build(self._repo(tmp))
            resolve_calls(store)
            # Car(Engine()) inside Car.kt: Car -> class Car (same file).
            rows = _resolution_of(store, "Car", "app/Car.kt")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["target"], "Car")
            self.assertEqual(rows[0]["resolution"], "same_file")
            store.close()

    def test_qualified_disambiguates_same_method_name_across_classes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            (root / "M.kt").write_text(
                "package a\n\n"
                "object Foo {\n    fun run() {}\n}\n"
                "object Bar {\n    fun run() {}\n}\n"
                "fun main() {\n    Foo.run()\n}\n"
            )
            store = _build(root)
            resolve_calls(store)
            rows = _resolution_of(store, "run", "M.kt")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["resolution"], "qualified")
            # Bind target is Foo.run, not Bar.run.
            sid_scope = store.conn.execute(
                "SELECT s.scope FROM calls c JOIN symbols s ON c.resolved_symbol_id=s.id "
                "WHERE c.callee_name='run'"
            ).fetchone()
            self.assertEqual(sid_scope["scope"], "Foo")
            store.close()



def _bound(store: GraphStore, callee: str, src_path: str, line: int):
    """What the call to ``callee`` on ``line`` of ``src_path`` binds to: its grade
    and the target's signature, or (None, None) when it binds to nothing."""
    row = store.conn.execute(
        "SELECT c.resolution, s.signature, s.scope FROM calls c LEFT JOIN symbols s ON c.resolved_symbol_id=s.id "
        "JOIN files f ON c.src_file_id=f.id WHERE c.callee_name=? AND c.kind='call' AND f.path=? AND c.line=?",
        (callee, src_path, line),
    ).fetchone()
    assert row is not None, (callee, src_path, line)
    return row["resolution"], row["signature"]


class WhatANameCanMean(unittest.TestCase):
    def bound(self, files):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            for path, text in files.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text)
            store = _build(root)
            resolve_calls(store)
            rows = store.conn.execute(
                "SELECT sf.path || ':' || c.line AS source, c.callee_name AS name, tf.path AS target FROM calls c JOIN files sf ON sf.id=c.src_file_id "
                "JOIN symbols s ON s.id=c.resolved_symbol_id JOIN files tf ON tf.id=s.file_id WHERE c.kind!='ref' AND sf.id!=tf.id").fetchall()
            store.close()
            return {(row["source"], row["name"], row["target"]) for row in rows}

    @unittest.skipUnless(_has("Elixir"), "elixir grammar not installed")
    def test_a_bare_name_in_elixir_is_one_that_was_imported(self):
        test = "defmodule {0}Test do\n  {1}\n\n  setup do\n    made(1)\n  end\nend\n"
        found = self.bound({
            "lib/probe.ex": "defmodule Shop.Probe do\n  def setup(x), do: x\nend\n",
            "test/support/factory.ex": "defmodule Shop.Factory do\n  def made(x), do: x\nend\n",
            "test/support/case.ex": "defmodule Shop.Case do\n  defmacro __using__(_) do\n    quote do\n      import Shop.Factory\n    end\n  end\nend\n",
            "test/a_test.exs": test.format("A", "import Shop.Factory"),
            "test/b_test.exs": test.format("B", "alias Shop.Factory\n  import Factory"),
            "test/c_test.exs": test.format("C", "use Shop.Case"),
            "test/d_test.exs": test.format("D", "alias Shop.{Factory, Probe}\n  def f, do: [Probe, Factory]"),
            "test/e_test.exs": test.format("E", "import Shop.Probe"),
        })
        self.assertEqual(found, {(f"test/{name}_test.exs:{line}", "made", "test/support/factory.ex") for name, line in (("a", 5), ("b", 6), ("c", 5))}
                         | {("test/e_test.exs:4", "setup", "lib/probe.ex")})

    @unittest.skipUnless(_has("Elixir"), "elixir grammar not installed")
    def test_the_ways_a_name_gets_into_an_elixir_module(self):
        for how in ("import Shop.Outer.Inner", "alias Shop.Outer\n  import Outer.Inner", "alias Shop.Outer, as: O\n  import O.Inner", "alias Shop.Outer.Inner, as: I\n  import I",
                    "import Shop.Outer.Inner, only: [helper: 1]", "@before_compile Shop.Outer.Inner", "require Shop.Outer.Inner\n  Shop.Outer.Inner.bring()"):
            for outer in ("defmodule Shop.Outer do\n  defmodule Inner do\n    def helper(x), do: x\n  end\nend\n", "defmodule Shop.Outer.Inner do\n  def helper(x), do: x\nend\n"):
                with self.subTest(how, outer=outer):
                    found = self.bound({"lib/outer.ex": outer, "lib/case.ex": "defmodule Shop.Case do\n  import Shop.Other\nend\n",
                                        "lib/uses.ex": f"defmodule Shop.Uses do\n  use ExUnit.Case\n  {how}\n  def a(x), do: helper(x)\n  def b(x), do: other(x)\nend\n",
                                        "lib/other.ex": "defmodule Shop.Other do\n  def other(x), do: x\nend\n"})
                    self.assertEqual({(name, target) for _, name, target in found}, {("helper", "lib/outer.ex")})

    @unittest.skipUnless(_has("Python") and _has("TypeScript"), "python or typescript grammar not installed")
    def test_a_function_of_a_module_is_not_the_namesake_that_calls_it(self):
        found = self.bound({
            "shop/helpers.py": "def load(x):\n    return x\n", "shop/other.py": "def load(x):\n    return x\n",
            "shop/a.py": "from shop import helpers as h\n\n\nclass A:\n    def load(self, x):\n        return h.load(x)\n",
            "shop/b.py": "from shop.helpers import load\n\n\nclass B:\n    def load(self, x):\n        return load(x)\n",
            "src/helpers.ts": "export function load(x: number) { return x }\n",
            "src/a.ts": "import * as h from './helpers'\nexport class A {\n  load(x: number) { return h.load(x) }\n}\n",
        })
        self.assertEqual(found, {("shop/a.py:6", "load", "shop/helpers.py"), ("shop/b.py:6", "load", "shop/helpers.py"), ("src/a.ts:3", "load", "src/helpers.ts")})

    @unittest.skipUnless(_has("Python"), "python grammar not installed")
    def test_the_ways_to_import_a_python_module(self):
        files = {"src/shop/__init__.py": "", "src/shop/sub/__init__.py": "", "src/shop/sub/low.py": "def load(x):\n    return x\n", "src/shop/low.py": "def load(x):\n    return x + 1\n",
                 "tools/low.py": "def load(x):\n    return x + 2\n"}
        for path, how, target in (("tests/test_a.py", "from shop.low import load", "src/shop/low.py"), ("tests/test_a.py", "from shop.sub.low import load", "src/shop/sub/low.py"),
                                  ("src/shop/a.py", "from .low import load", "src/shop/low.py"), ("src/shop/a.py", "from .sub.low import load", "src/shop/sub/low.py"),
                                  ("src/shop/sub/a.py", "from ..low import load", "src/shop/low.py"), ("src/shop/sub/a.py", "from .low import load", "src/shop/sub/low.py"), ("tools/a.py", "from low import load", "tools/low.py")):
            with self.subTest(path, how=how):
                self.assertEqual(self.bound({**files, path: f"{how}\n\n\ndef a():\n    return load(1)\n"}), {(f"{path}:5", "load", target)})
                if "load" in how:
                    module = how.replace(".low import load", " import low" if "from .low" not in how and "from ..low" not in how else "")
                    module = {"from .low import load": "from . import low", "from ..low import load": "from .. import low", "from low import load": "import low"}.get(how, module)
                    for form, name in ((module, "low"), (module + " as other", "other")):
                        self.assertEqual(self.bound({**files, path: f"{form}\n\n\ndef load():\n    return {name}.load(1)\n"}), {(f"{path}:5", "load", target)}, form)

    @unittest.skipUnless(_has("Python"), "python grammar not installed")
    def test_a_repository_that_is_a_package_itself(self):
        # In a process of its own: what this found was a loop without end.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            for path, text in {"__init__.py": "", "a.py": "def f():\n    return 1\n", "pkg/__init__.py": "", "pkg/b.py": "from a import f\n\n\ndef g():\n    return f()\n"}.items():
                (root / path).parent.mkdir(exist_ok=True)
                (root / path).write_text(text)
            code = ("import sys\nfrom pathlib import Path\nfrom tests.test_resolve import _build, resolve_calls\nstore = _build(Path(sys.argv[1]))\nresolve_calls(store)\n"
                    "print([row['resolution'] for row in store.conn.execute(\"SELECT resolution FROM calls WHERE callee_name='f'\")])\n")
            done = subprocess.run([sys.executable, "-c", code, tmp], capture_output=True, text=True, timeout=30, cwd=Path(__file__).parent.parent)
            self.assertEqual(done.stdout.strip(), "['imported']", done.stderr)

    @unittest.skipUnless(_has("Python") and _has("TypeScript"), "python or typescript grammar not installed")
    def test_an_object_is_not_the_module_that_happens_to_have_its_name(self):
        found = self.bound({
            "app/config.py": "def load():\n    return 1\n", "app/settings.py": "class Settings:\n    def load(self):\n        return 2\n",
            "app/user.py": "from app.settings import Settings\n\n\ndef run(config):\n    return config.load()\n",
            "app/same.py": "from app.settings import Settings\n\n\ndef load():\n    return 4\n\n\ndef run(it: Settings):\n    return it.load()\n",
            "helpers.py": "def load():\n    return 3\n", "made.py": "from app.settings import Settings\n\n\ndef run():\n    return Settings().load()\n",
            "src/config.ts": "export function load() { return 1 }\n", "src/settings.ts": "export class Settings {\n  load() { return 2 }\n}\n",
            "src/user.ts": "import { Settings } from './settings'\nexport const run = (all: { config: Settings }) => all.config.load()\n",
        })
        self.assertEqual({each for each in found if each[1] == "load"}, {("app/user.py:5", "load", "app/settings.py"), ("made.py:5", "load", "app/settings.py"), ("app/same.py:9", "load", "app/settings.py"), ("src/user.ts:2", "load", "src/settings.ts")})

    @unittest.skipUnless(_has("Elixir"), "elixir grammar not installed")
    def test_what_a_module_quotes_calls_functions_of_those_that_use_it(self):
        base = "defmodule Shop.Base do\n  defmacro __using__(_) do\n    quote do\n      def run(x), do: convert(x)\n    end\n  end\nend\n"
        user = "defmodule Shop.{0} do\n  use Shop.Base\n  def convert(x), do: x\nend\n"
        self.assertEqual(self.bound({"lib/base.ex": base, "lib/o.ex": user.format("O"), "lib/p.ex": "defmodule Shop.P do\n  def other(x), do: x\nend\n"}), {("lib/base.ex:4", "convert", "lib/o.ex")})
        self.assertEqual(self.bound({"lib/base.ex": base, "lib/p.ex": "defmodule Shop.P do\n  def convert(x), do: x\nend\n"}), set(), "it does not use it")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            for name, text in {"base": base, "o": user.format("O"), "p": user.format("P")}.items():
                (root / f"{name}.ex").write_text(text)
            store = _build(root)
            resolve_calls(store)
            for id in [row["id"] for row in store.conn.execute("SELECT id FROM symbols WHERE name='convert'")]:
                self.assertEqual({row["path"] for row in store.callers_of_ids([id])}, {"base.ex"}, "in each of several")
            store.close()

    @unittest.skipUnless(_has("Go"), "go grammar not installed")
    def test_a_go_method_belongs_to_its_receiver(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            (root / "a.go").write_text("package x\n\ntype A struct{}\ntype B struct{}\n\nfunc (a *A) Run() {}\nfunc (b B) Run() {}\nfunc (l List[T]) Run() {}\n\nfunc use(b *B) {\n\tb.Run()\n}\n")
            store = _build(root)
            resolve_calls(store)
            self.assertEqual([row["scope"] for row in store.conn.execute("SELECT scope FROM symbols WHERE name='Run' ORDER BY start_line")], ["A", "B", "List"])
            call = store.conn.execute("SELECT id, resolved_symbol_id AS bound FROM calls WHERE callee_name='Run'").fetchone()
            self.assertIsNone(call["bound"], "either of them")
            self.assertEqual({row["name"] for id in [r["id"] for r in store.conn.execute("SELECT id FROM symbols WHERE name='Run' AND scope IN ('A', 'B')")] for row in store.callers_of_ids([id])}, {"use"})
            store.close()

    @unittest.skipUnless(_has("Elixir"), "elixir grammar not installed")
    def test_a_library_module_in_elixir_is_none_of_the_repo(self):
        found = self.bound({
            "lib/channel.ex": "defmodule Shop.Channel do\n  def join(x), do: x\nend\n",
            "lib/orders.ex": "defmodule Shop.Orders do\n  def total(x), do: x\nend\n",
            "lib/uses.ex": "defmodule Shop.Uses do\n  alias Shop.Channel\n  alias Shop.Orders, as: Bought\n  def a(x), do: Path.join(x, x)\n  def b(x), do: Channel.join(x)\n  def c(x), do: Bought.total(x)\nend\n",
        })
        self.assertEqual(found, {("lib/uses.ex:5", "join", "lib/channel.ex"), ("lib/uses.ex:6", "total", "lib/orders.ex")})

    @unittest.skipUnless(_has("Swift"), "swift grammar not installed")
    def test_a_property_is_not_a_function_of_its_name(self):
        found = self.bound({
            "S/Labels.swift": "enum Labels {\n    static func rpm(_ x: Double) -> String { \"\" }\n}\nfunc total(_ x: Int) -> Int { x }\n",
            "S/Store.swift": "class Store {\n    func refresh() {}\n}\n",
            "S/View.swift": "struct Row {\n    let store: Store\n    func body(point: Point) {\n        show(point.rpm, Labels.rpm, point.total, made().total)\n"
                            "        button(action: store.refresh)\n        rows.map(total)\n        rows.sum(\\.total)\n    }\n}\n",
            "S/Other.swift": "struct Other {\n    func body(point: Point) {\n        show(point.rpm, point.refresh)\n    }\n}\n",
        })
        self.assertEqual(found, {("S/View.swift:4", "rpm", "S/Labels.swift"), ("S/View.swift:5", "refresh", "S/Store.swift"), ("S/View.swift:6", "total", "S/Labels.swift")})

    @unittest.skipUnless(_has("TypeScript") and _has("Python"), "typescript or python grammar not installed")
    def test_a_property_may_be_a_function_of_an_imported_module(self):
        found = self.bound({
            "src/api.ts": "export function view(x: number) { return x }\nexport function outer() {\n  const inner = () => 1\n  return inner\n}\n",
            "src/uses.ts": "import * as api from './api'\nexport const a = () => run(api.view, x.inner)\n",
            "src/reads.ts": "export const b = (filter: Filter) => run(filter.view)\n",
            "py/jobs.py": "def sweep():\n    return 1\n\n\nclass Queue:\n    def list(self):\n        return []\n",
            "py/uses.py": "from py import jobs\n\n\ndef a():\n    return run(jobs.sweep, list)\n",
            "py/reads.py": "from py.jobs import Queue\n\n\ndef b(args):\n    return run(args.sweep, list)\n",
        })
        self.assertEqual(found, {("src/uses.ts:2", "view", "src/api.ts"), ("py/uses.py:5", "sweep", "py/jobs.py")})


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class ReceiverTypeTests(unittest.TestCase):
    """A call on a variable whose type its declaration gives binds to the
    extension function or method of that type, among many of the same name."""

    def _repo(self, tmp: str) -> Path:
        root = Path(tmp)
        _git_init(root)
        files = {
            "entity/Entities.kt": (
                "package com.acme.entity\n\n"
                "class Vehicle(val uuid: String)\n"
                "class Trip(val id: String)\n"
            ),
            "mapper/VehicleMapping.kt": (
                "package com.acme.mapper\n\n"
                "import com.acme.entity.Vehicle\n\n"
                "data class VehicleJson(val uuid: String)\n"
                "fun Vehicle.toJson(): VehicleJson = VehicleJson(uuid)\n"
            ),
            "mapper/TripMapping.kt": (
                "package com.acme.mapper\n\n"
                "import com.acme.entity.Trip\n\n"
                "data class TripJson(val id: String)\n"
                "fun Trip.toJson(): TripJson = TripJson(id)\n"
                "fun <T> List<T>.toJson(): String = joinToString()\n"
            ),
            "mqtt/Publishers.kt": (
                "package com.acme.mqtt\n\n"
                "class SyncEventPublisher {\n    fun publish(topic: String, payload: ByteArray) {}\n}\n"
                "class AuditPublisher {\n    fun publish(topic: String, payload: ByteArray) {}\n}\n"
            ),
            "sync/VehicleService.kt": (
                "package com.acme.sync\n\n"                                              # 1-2
                "import com.acme.entity.Trip\n"                                            # 3
                "import com.acme.entity.Vehicle\n"                                         # 4
                "import com.acme.mapper.toJson\n"                                          # 5
                "import com.acme.mqtt.SyncEventPublisher\n\n"                             # 6-7
                "class VehicleService(private val client: SyncEventPublisher, private val last: Trip, "
                "private val spare: Trip = defaultTrip) {\n"  # 8
                "    private val gson = Gson()\n\n"                                       # 9-10
                "    fun onPostInsert(event: PostInsertEvent) {\n"                         # 11
                "        val entity = event.entity as? Vehicle ?: return\n"                # 12
                "        val json = entity.toJson()\n"                                     # 13
                "        client.publish(\"a/b\", gson.toJson(json).toByteArray())\n"     # 14
                "    }\n\n"                                                               # 15-16
                "    fun onTrip(trip: Trip?) = trip!!.toJson()\n"                          # 17
                "    fun cast(event: PostInsertEvent) = (event.entity as Trip).toJson()\n" # 18
                "    fun typed(event: PostInsertEvent) {\n"                                # 19
                "        val entity: Vehicle = load(event)\n"                              # 20
                "        entity.toJson()\n"                                                # 21
                "    }\n"                                                                  # 22
                "    fun shadowed(entity: Vehicle, events: List<PostInsertEvent>) {\n"     # 23
                "        events.map { entity -> entity.toJson() }\n"                       # 24
                "    }\n"                                                                  # 25
                "    fun local(event: PostInsertEvent) {\n"                                # 26
                "        last.toJson()\n"                                                  # 27
                "        val last = event.entity as Vehicle\n"                             # 28
                "        last.toJson()\n"                                                  # 29
                "    }\n"                                                                  # 30
                "    fun untyped(event: PostInsertEvent) {\n"                              # 31
                "        val client = event.publisher()\n"                                 # 32
                "        client.publish(\"a/b\", ByteArray(0))\n"                        # 33
                "    }\n"                                                                  # 34
                "    fun defaulted(t: Trip = last) = last.toJson()\n"                      # 35
                "    fun member(last: Vehicle) = this.last.toJson()\n"                     # 36
                "    fun again() {\n"                                                      # 37
                "        val last = last.toJson()\n"                                       # 38
                "    }\n"                                                                  # 39
                "    fun full(event: PostInsertEvent) {\n"                                 # 40
                "        val entity: com.acme.entity.Vehicle = load(event)\n"              # 41
                "        entity.toJson()\n"                                                # 42
                "    }\n"                                                                  # 43
                "    fun built() {\n"                                                      # 44
                "        val t = build()\n"                                                # 45
                "        t.toJson()\n"                                                     # 46
                "    }\n"                                                                  # 47
                "    fun fallback() = defaultTrip.toJson()\n"                              # 48
                "    fun handled(failure: Vehicle) {\n"                                    # 49
                "        try { } catch (failure: Exception) { failure.toJson() }\n"        # 50
                "    }\n"                                                                  # 51
                "    var current: Vehicle? = null\n"                                       # 52
                "        set(current) { current.toJson() }\n"                              # 53
                "    fun shared() = cached.toJson()\n"                                     # 54
                "    companion object { private val cached: Trip = Trip(\"c\") }\n"      # 55
                "}\n"
                "val defaultTrip: Trip = Trip(\"x\")\n"
            ),
            "util/Builders.kt": (
                "package com.acme.util\n\n"
                "fun build(): Trip {\n"
                "    fun toJson(): String = \"\"\n"
                "    return Trip(\"a\")\n"
                "}\n"
            ),
            "mapper/Scoped.kt": (
                "package com.acme.mapper\n\n"
                "import com.acme.entity.Vehicle\n\n"
                "class JsonScope {\n    fun Vehicle.toJson(): String = \"\"\n}\n"
                "fun Vehicle.describe(): VehicleJson = VehicleJson(uuid)\n"
                "fun Trip.describe(): VehicleJson = VehicleJson(id)\n"
                "fun Trip.pair(a: VehicleJson, b: VehicleJson): VehicleJson = a\n"
            ),
            "mapper/Labels.kt": (
                "package com.acme.mapper\n\n"
                "import com.acme.entity.Vehicle\n\n"
                "fun Vehicle.label(): Int = 1\n"
            ),
            "sync/Labeller.kt": (
                "package com.acme.sync\n\n"                                          # 1-2
                "import com.acme.entity.Vehicle\n"                                     # 3
                "import com.acme.mapper.label\n\n"                                    # 4-5
                "class Labeller(val v: Vehicle) {\n"                                  # 6
                "    private fun Vehicle.label(): Int = 2\n"                           # 7
                "    fun f(v: Vehicle) = v.label()\n"                                  # 8
                "    val first = v.label()\n"                                          # 9
                "    init { v.label() }\n"                                             # 10
                "    inner class Row { fun g(v: Vehicle) = v.label() }\n"              # 11
                "    fun h() { fun local(v: Vehicle) = v.label() }\n"                  # 12
                "}\n"                                                                 # 13
            ),
            "sync/Outside.kt": (
                "package com.acme.sync\n\n"
                "import com.acme.entity.Vehicle\n"
                "import com.acme.mapper.label\n\n"
                "fun outside(v: Vehicle) = v.label()\n"                                # 6
            ),
            "sync/Shadow.kt": (
                "package com.acme.sync\n\n"                                          # 1-2
                "import com.acme.entity.Trip\n"                                        # 3
                "import com.acme.entity.Vehicle\n\n"                                  # 4-5
                "class Shadow(val item: Trip) {\n"                                    # 6
                "    fun f() = item.toJson()\n"                                       # 7
                "    fun g() = only.toJson()\n"                                       # 8
                "    companion object {\n"                                            # 9
                "        val item: Vehicle = Vehicle(\"v\")\n"                        # 10
                "        val only: Vehicle = Vehicle(\"o\")\n"                        # 11
                "    }\n"                                                             # 12
                "}\n"
            ),
            "web/File.ts": "export class File {\n  purge() {}\n}\n",
            "sync/Cleaner.kt": (
                "package com.acme.sync\n\n"
                "import java.io.File\n\n"
                "fun clean(f: File) {\n    f.purge()\n}\n"                               # 6
            ),
            "src/test/kotlin/Fakes.kt": (
                "package com.acme.sync\n\n"
                "import com.acme.entity.Trip\n\n"
                "fun Trip.archive(): Int = 0\n"
            ),
            "sync/Archiver.kt": (
                "package com.acme.sync\n\n"
                "import com.acme.entity.Trip\n\n"
                "fun archiveAll(t: Trip) {\n    t.archive()\n}\n"                         # 6
            ),
        }
        for rel, text in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text)
        return root

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = _build(self._repo(self._tmp.name))
        resolve_calls(self.store)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_a_cast_local_binds_to_the_extension_of_its_type(self):
        # `val entity = event.entity as? Vehicle ?: return` then `entity.toJson()`.
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 13),
                         ("qualified", "fun Vehicle.toJson(): VehicleJson = VehicleJson(uuid)"))

    def test_a_parameter_binds_to_the_extension_of_its_type(self):
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 17),
                         ("qualified", "fun Trip.toJson(): TripJson = TripJson(id)"))

    def test_a_declared_local_binds_to_the_extension_of_its_type(self):
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 21),
                         ("qualified", "fun Vehicle.toJson(): VehicleJson = VehicleJson(uuid)"))

    def test_a_constructor_property_binds_to_the_method_of_its_type(self):
        # SyncEventPublisher and AuditPublisher both have publish(); the package import sees both.
        row = self.store.conn.execute(
            "SELECT c.resolution, s.scope FROM calls c JOIN symbols s ON c.resolved_symbol_id=s.id "
            "JOIN files f ON c.src_file_id=f.id WHERE c.callee_name='publish' AND f.path='sync/VehicleService.kt' "
            "AND c.line=14").fetchone()
        self.assertEqual((row["resolution"], row["scope"]), ("qualified", "SyncEventPublisher"))

    def test_a_local_declared_later_does_not_type_an_earlier_call(self):
        # `last.toJson()` before `val last = ... as Vehicle` is the Trip property.
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 27),
                         ("qualified", "fun Trip.toJson(): TripJson = TripJson(id)"))
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 29),
                         ("qualified", "fun Vehicle.toJson(): VehicleJson = VehicleJson(uuid)"))

    def test_a_library_type_or_an_untyped_name_is_not_taken_for_a_typed_one(self):
        # gson is a Gson (no extension here); a lambda parameter hides the typed
        # `entity`; a local with no type hides the typed property `client`, so its
        # `publish` is only a guess, by the type this file names.
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 14)[0], None)
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 24)[0], None)
        self.assertEqual(_bound(self.store, "publish", "sync/VehicleService.kt", 33)[0], "named")
        self.assertNotIn("named", PRECISE_STAGES)

    def test_a_call_inside_one_of_several_same_named_functions_comes_from_that_one(self):
        # TripMapping.kt holds Trip.toJson and List<T>.toJson: TripJson(id) is Trip.toJson's call.
        row = self.store.conn.execute(
            "SELECT s.signature FROM calls c JOIN symbols s ON c.src_symbol_id=s.id JOIN files f ON c.src_file_id=f.id "
            "WHERE c.callee_name='TripJson' AND c.kind='call' AND f.path='mapper/TripMapping.kt'").fetchone()
        self.assertEqual(row["signature"], "fun Trip.toJson(): TripJson = TripJson(id)")
        row = self.store.conn.execute(
            "SELECT s.signature FROM calls c JOIN symbols s ON c.src_symbol_id=s.id JOIN files f ON c.src_file_id=f.id "
            "WHERE c.callee_name='joinToString' AND f.path='mapper/TripMapping.kt'").fetchone()
        self.assertEqual(row["signature"], "fun <T> List<T>.toJson(): String = joinToString()")

    def test_a_typed_call_in_a_same_named_method_binds_to_the_type_not_the_caller(self):
        # PerformanceVeSummary.cacheParts() calls veMean.cacheParts() on a
        # PerformanceMetricSummary: that type's method, not itself.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            (root / "Summaries.kt").write_text(
                "package a\n\n"                                                      # 1-2
                "class PerformanceMetricSummary(val rawCount: Int = 0) {\n"           # 3
                "    fun cacheParts(): List<Any?> = listOf(rawCount)\n"               # 4
                "}\n"                                                                # 5
                "class PerformanceVeSummary(val veMean: PerformanceMetricSummary) {\n"  # 6
                "    fun cacheParts(): List<Any?> = listOf(\n"                        # 7
                "        veMean.cacheParts(),\n"                                      # 8
                "    )\n"                                                             # 9
                "    fun rows(): List<Any?> = cacheParts()\n"                         # 10
                "}\n"
            )
            store = _build(root)
            resolve_calls(store)
            rows = {r["line"]: (r["resolution"], r["scope"]) for r in store.conn.execute(
                "SELECT c.line, c.resolution, s.scope FROM calls c JOIN symbols s ON c.resolved_symbol_id=s.id "
                "WHERE c.callee_name='cacheParts' AND c.kind='call'")}
            store.close()
        self.assertEqual(rows[8], ("same_file", "PerformanceMetricSummary"))
        self.assertEqual(rows[10], ("same_file", "PerformanceVeSummary"))

    def test_a_name_in_a_default_value_or_an_initializer_is_not_a_declaration(self):
        # `t: Trip = last` declares t, not last; `val last = last.toJson()` reads the outer last.
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 35),
                         ("qualified", "fun Trip.toJson(): TripJson = TripJson(id)"))
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 38),
                         ("qualified", "fun Trip.toJson(): TripJson = TripJson(id)"))

    def test_this_names_the_property_not_a_parameter_of_the_same_name(self):
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 36),
                         ("qualified", "fun Trip.toJson(): TripJson = TripJson(id)"))

    def test_a_type_written_in_full_is_its_simple_name(self):
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 42),
                         ("qualified", "fun Vehicle.toJson(): VehicleJson = VehicleJson(uuid)"))

    def test_a_function_call_is_not_a_constructor(self):
        # `val t = build()` says nothing of t's type: not build()'s local toJson().
        self.assertNotEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 46)[1], 'fun toJson(): String = ""')

    def test_an_extension_inside_a_class_is_not_the_type_s_own(self):
        # JsonScope's member `fun Vehicle.toJson()` is no rival to the top-level one.
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 13),
                         ("qualified", "fun Vehicle.toJson(): VehicleJson = VehicleJson(uuid)"))
        self.assertEqual(self.store.conn.execute(
            "SELECT receiver FROM symbols WHERE scope='JsonScope' AND name='toJson'").fetchone()["receiver"], "Vehicle")

    def test_each_same_named_function_keeps_its_own_type_references(self):
        rows = self.store.conn.execute(
            "SELECT s.signature FROM calls c JOIN symbols s ON c.src_symbol_id=s.id JOIN files f ON c.src_file_id=f.id "
            "WHERE c.kind='ref' AND c.callee_name='VehicleJson' AND f.path='mapper/Scoped.kt' AND s.name='describe' "
            "ORDER BY s.start_line").fetchall()
        self.assertEqual([r["signature"] for r in rows], ["fun Vehicle.describe(): VehicleJson = VehicleJson(uuid)",
                                                          "fun Trip.describe(): VehicleJson = VehicleJson(id)"])

    def test_a_constructor_parameter_s_default_value_is_not_a_declaration(self):
        # `spare: Trip = defaultTrip` declares spare; defaultTrip stays the top-level Trip.
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 48),
                         ("qualified", "fun Trip.toJson(): TripJson = TripJson(id)"))

    def test_a_catch_or_setter_parameter_hides_the_name_outside(self):
        # `catch (failure: Exception)` and `set(current)` are not the Vehicle outside.
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 50)[0], None)
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 53)[0], None)

    def test_a_companion_property_is_visible_to_the_class(self):
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 54),
                         ("qualified", "fun Trip.toJson(): TripJson = TripJson(id)"))

    def test_a_member_extension_wins_inside_its_class_only(self):
        # In a method, a property initializer, an init block, an inner class and a local function.
        for line in (8, 9, 10, 11, 12):
            self.assertEqual(_bound(self.store, "label", "sync/Labeller.kt", line),
                             ("same_file", "private fun Vehicle.label(): Int = 2"), line)
        self.assertEqual(_bound(self.store, "label", "sync/Outside.kt", 6),
                         ("qualified", "fun Vehicle.label(): Int = 1"))

    def test_an_instance_property_hides_a_companion_one_of_the_same_name(self):
        self.assertEqual(_bound(self.store, "toJson", "sync/Shadow.kt", 7),
                         ("qualified", "fun Trip.toJson(): TripJson = TripJson(id)"))
        self.assertEqual(_bound(self.store, "toJson", "sync/Shadow.kt", 8),
                         ("qualified", "fun Vehicle.toJson(): VehicleJson = VehicleJson(uuid)"))

    def test_a_type_match_stays_in_the_language_and_out_of_tests(self):
        # java.io.File is not web/File.ts; production code does not call a test extension.
        self.assertEqual(_bound(self.store, "purge", "sync/Cleaner.kt", 6)[0], None)
        self.assertEqual(_bound(self.store, "archive", "sync/Archiver.kt", 6)[0], None)

    def test_one_function_naming_a_type_twice_has_one_reference_to_it(self):
        count = self.store.conn.execute(
            "SELECT count(*) n FROM calls c JOIN symbols s ON c.src_symbol_id=s.id "
            "WHERE c.kind='ref' AND c.callee_name='VehicleJson' AND s.name='pair'").fetchone()["n"]
        self.assertEqual(count, 1)

    def test_a_call_on_an_expression_keeps_its_old_grade(self):
        # `(event.entity as Trip).toJson()` names no variable: nothing to type it by.
        self.assertEqual(_bound(self.store, "toJson", "sync/VehicleService.kt", 18)[0], None)

class NameGuessScopeTests(unittest.TestCase):
    """The rungs that bind by name alone keep a call within reach: production
    code does not call into a test file, and a TypeScript call does not land in
    a Python function that happens to share its name. ``global`` still needs
    the name to be unique across the whole repo."""

    @unittest.skipUnless(_has("Python"), "python grammar not installed")
    def test_production_call_does_not_bind_to_a_test_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            for folder in ("billing", "tests"):
                (root / folder).mkdir()
            # `name.strip()` is str.strip; the only repo function named strip is a test helper.
            (root / "billing" / "invoice.py").write_text(
                "def invoice_label(name):\n    return name.strip()\n"
            )
            (root / "tests" / "fakes.py").write_text("def strip(text):\n    return text\n")
            store = _build(root)
            res = resolve_calls(store)
            rows = _resolution_of(store, "strip", "billing/invoice.py")
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["target_path"])
            self.assertEqual(res["ambiguous"], 0)
            store.close()

    @unittest.skipUnless(_has("Python") and _has("TypeScript"), "python or typescript grammar not installed")
    def test_a_namesake_in_another_language_still_keeps_a_common_name_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            (root / "web").mkdir()
            (root / "tools").mkdir()
            # `parts.push` is Array.prototype.push. Leaving the Python namesake out of
            # the count would make web/sse.ts's push unique and bind it there.
            (root / "web" / "row.ts").write_text(
                "export function rowLabel(status: string) {\n  const parts: string[] = [];\n"
                "  parts.push(status);\n  return parts.join(\" \");\n}\n"
            )
            (root / "web" / "sse.ts").write_text("export function push(event: string) {\n  return event;\n}\n")
            (root / "tools" / "queue.py").write_text("def push(item):\n    return item\n")
            store = _build(root)
            resolve_calls(store)
            rows = _resolution_of(store, "push", "web/row.ts")
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["target_path"])
            store.close()

    @unittest.skipUnless(_has("Python"), "python grammar not installed")
    def test_a_test_call_still_sees_test_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            for folder in ("money", "tests"):
                (root / folder).mkdir()
            (root / "money" / "rounding.py").write_text(
                "def round_cents(amount):\n    return round(amount, 2)\n"
            )
            (root / "tests" / "fakes.py").write_text("def round_cents(amount):\n    return 0\n")
            (root / "tests" / "test_invoice.py").write_text(
                "def test_total():\n    assert round_cents(1.234) == 1.23\n"
            )
            store = _build(root)
            resolve_calls(store)
            rows = _resolution_of(store, "round_cents", "tests/test_invoice.py")
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["resolution"])  # two candidates: stays ambiguous
            store.close()

    @unittest.skipUnless(_has("Python") and _has("TypeScript"), "python or typescript grammar not installed")
    def test_global_match_stays_in_the_callers_language(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            (root / "web").mkdir()
            (root / "tools").mkdir()
            (root / "web" / "report.ts").write_text(
                "export function showReport(rows: number[]) {\n  return render(rows);\n}\n"
            )
            (root / "tools" / "render.py").write_text("def render(rows):\n    return rows\n")
            store = _build(root)
            resolve_calls(store)
            rows = _resolution_of(store, "render", "web/report.ts")
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["target_path"])  # not tools/render.py
            store.close()

    @unittest.skipUnless(_has("JavaScript") and _has("TypeScript"), "javascript or typescript grammar not installed")
    def test_typescript_and_javascript_share_a_family(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            (root / "web").mkdir()
            (root / "web" / "report.ts").write_text(
                "export function showReport(day: Date) {\n  return formatDay(day);\n}\n"
            )
            (root / "web" / "dates.js").write_text(
                "export function formatDay(day) {\n  return day.toISOString();\n}\n"
            )
            store = _build(root)
            resolve_calls(store)
            rows = _resolution_of(store, "formatDay", "web/report.ts")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["target_path"], "web/dates.js")
            store.close()

    @unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
    def test_same_package_skips_a_test_double_in_that_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git_init(root)
            main = root / "src" / "main" / "kotlin" / "com" / "acme"
            test = root / "src" / "test" / "kotlin" / "com" / "acme"
            main.mkdir(parents=True)
            test.mkdir(parents=True)
            (main / "Billing.kt").write_text(
                "package com.acme\n\nfun invoiceTotal(cents: Int): Int = roundCents(cents)\n"
            )
            (main / "Money.kt").write_text("package com.acme\n\nfun roundCents(cents: Int): Int = cents\n")
            # Kotlin tests share the package of the code they test.
            (test / "MoneyFakes.kt").write_text("package com.acme\n\nfun roundCents(cents: Int): Int = 0\n")
            store = _build(root)
            resolve_calls(store)
            rows = _resolution_of(store, "roundCents", "src/main/kotlin/com/acme/Billing.kt")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["resolution"], "same_package")
            self.assertEqual(rows[0]["target_path"], "src/main/kotlin/com/acme/Money.kt")
            store.close()


if __name__ == "__main__":
    unittest.main()
