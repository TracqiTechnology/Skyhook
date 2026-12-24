"""Edges the graph used to miss, found by auditing real repositories.

Each case is the shape of code that made `callers_of` return nothing: an Elixir
remote call, a React component used as JSX, a Kotlin or Swift type that is only
ever injected or annotated.
"""
import subprocess
import tempfile
import unittest
from pathlib import Path

from skyhook import grammars
from skyhook.astextract import extract_file
from skyhook.config import default_config
from skyhook.graphstore import GraphStore
from skyhook.resolve import resolve_calls
from skyhook.scanner import scan_repo


def _has(lang, ext=""):
    return grammars.get_language(lang, ext) is not None


def _graph(files: dict) -> GraphStore:
    """An in-memory, resolved graph over ``{path: source}``."""
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for path, source in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
    store = GraphStore(":memory:")
    store.build(scan_repo(root, default_config()))
    resolve_calls(store)
    store._tmp = tmp  # keep the directory alive as long as the store
    return store


def _callers(store, name):
    return {(edge["name"], edge["path"]) for edge in store.callers_of(name)}


@unittest.skipUnless(_has("Elixir"), "elixir grammar not installed")
class ElixirTests(unittest.TestCase):
    INVOICE = (
        "defmodule Shop.Billing.Invoice do\n"
        "  def total(invoice), do: invoice.amount\n"
        "  def void(invoice) when is_map(invoice), do: invoice\n"
        "end\n"
    )
    REPORT = (
        "defmodule Shop.Billing.Report do\n"
        "  alias Shop.Billing.{Invoice, Ledger}\n"
        "  @moduledoc \"Monthly report.\"\n"
        "  def run(invoices) do\n"
        "    if invoices == [], do: :empty\n"
        "    Enum.map(invoices, fn invoice -> Invoice.total(invoice) end)\n"
        "  end\n"
        "  defp audit(invoice), do: Shop.Billing.Invoice.void(invoice)\n"
        "end\n"
    )

    def test_remote_calls_are_edges_to_the_other_module(self):
        store = _graph({"lib/shop/billing/invoice.ex": self.INVOICE, "lib/shop/billing/report.ex": self.REPORT})
        # Through an alias, including the `alias A.{B, C}` form.
        self.assertIn(("run", "lib/shop/billing/report.ex"), _callers(store, "total"))
        # Through the full module name.
        self.assertIn(("audit", "lib/shop/billing/report.ex"), _callers(store, "void"))
        edge = next(e for e in store.callers_of("total") if e["name"] == "run")
        self.assertFalse(edge["approximate"], edge)

    def test_a_module_has_callers_through_its_functions_and_aliases(self):
        store = _graph({"lib/shop/billing/invoice.ex": self.INVOICE, "lib/shop/billing/report.ex": self.REPORT})
        users = _callers(store, "Shop.Billing.Invoice")
        self.assertIn(("run", "lib/shop/billing/report.ex"), users)       # Invoice.total(...)
        self.assertIn(("audit", "lib/shop/billing/report.ex"), users)     # Shop.Billing.Invoice.void(...)
        edge = next(e for e in store.callers_of("Shop.Billing.Invoice") if e["name"] == "run")
        self.assertEqual((edge["kind"], edge["approximate"]), ("ref", False), edge)

    def test_symbols_can_be_asked_for_by_qualified_name(self):
        # Agents ask the way the code reads: `Shop.Billing.Invoice.total`.
        store = _graph({"lib/shop/billing/invoice.ex": self.INVOICE, "lib/shop/billing/report.ex": self.REPORT})
        self.assertEqual([d["name"] for d in store.find_symbol("Shop.Billing.Invoice.total")], ["total"])
        self.assertIn(("run", "lib/shop/billing/report.ex"), _callers(store, "Shop.Billing.Invoice.total"))
        self.assertIn("total", {e["name"] for e in store.callees_of("Shop.Billing.Report.run")})

    def test_keywords_and_function_heads_are_not_calls(self):
        ast = extract_file("lib/shop/billing/report.ex", "Elixir", self.REPORT.encode())
        callees = {call.callee_name for call in ast.calls}
        for keyword in ("defmodule", "def", "defp", "alias", "if", "moduledoc"):
            self.assertNotIn(keyword, callees)
        # `def run(invoices)` defines run; it is not run calling itself.
        self.assertNotIn(("run", "run"), {(c.enclosing, c.callee_name) for c in ast.calls})

    def test_guarded_and_bare_function_heads_are_definitions(self):
        ast = extract_file(
            "lib/a.ex", "Elixir",
            b"defmodule A do\n  def void(x) when is_map(x), do: x\n  def version, do: 1\n  defmacrop twice(x), do: x\nend\n",
        )
        self.assertLessEqual({"void", "version", "twice"}, {d.name for d in ast.defs})


@unittest.skipUnless(_has("TypeScript", ".tsx"), "tsx grammar not installed")
class ReactTests(unittest.TestCase):
    ROW = "export const ProductRow = ({ item }: Props) => <li>{item.id}</li>;\n"
    LIST = (
        'import { ProductRow } from "./ProductRow";\n'
        "export const useProducts = () => fetchProducts();\n"
        "export const ProductList = memo(({ items }: Props) => {\n"
        "  const products = useProducts();\n"
        "  return <ul>{items.map((i) => <ProductRow key={i.id} item={i} />)}</ul>;\n"
        "});\n"
        "export type Props = { items: Item[] };\n"
    )

    def test_arrow_components_and_hooks_are_symbols(self):
        ast = extract_file("src/ProductList.tsx", "TypeScript", self.LIST.encode())
        names = {d.name for d in ast.defs}
        self.assertLessEqual({"useProducts", "ProductList", "Props"}, names)

    def test_jsx_usage_is_an_edge_from_the_enclosing_component(self):
        store = _graph({"src/ProductRow.tsx": self.ROW, "src/ProductList.tsx": self.LIST})
        self.assertIn(("ProductList", "src/ProductList.tsx"), _callers(store, "ProductRow"))
        self.assertIn(("ProductList", "src/ProductList.tsx"), _callers(store, "useProducts"))

    def test_html_elements_are_not_calls(self):
        ast = extract_file("src/ProductList.tsx", "TypeScript", self.LIST.encode())
        self.assertFalse({"ul", "li"} & {c.callee_name for c in ast.calls})

    def test_plain_typescript_still_extracts_calls(self):
        # The JSX patterns do not exist in the plain .ts grammar; they must not
        # take the rest of the calls query down with them.
        ast = extract_file("src/api.ts", "TypeScript", b"export function load() { return fetchProducts(); }\n")
        self.assertIn("fetchProducts", {c.callee_name for c in ast.calls})


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class KotlinTypeReferenceTests(unittest.TestCase):
    def test_an_injected_interface_has_callers(self):
        store = _graph({
            "data/src/main/java/com/example/orders/OrderRepository.kt":
                "package com.example.orders\ninterface OrderRepository {\n  suspend fun save(order: String)\n}\n",
            "app/src/main/java/com/example/ui/OrderDetailViewModel.kt":
                "package com.example.ui\nimport com.example.orders.OrderRepository\n"
                "class OrderDetailViewModel(private val repo: OrderRepository) {\n"
                "  fun load(names: List<String>) { }\n}\n",
        })
        edges = [e for e in store.callers_of("OrderRepository") if e["name"] == "OrderDetailViewModel"]
        self.assertTrue(edges, "no caller for a type that is only constructor-injected")
        self.assertEqual(edges[0]["kind"], "ref")
        self.assertFalse(edges[0]["approximate"], edges[0])
        # Types defined outside the repo (String, List) are not kept as dangling rows.
        dangling = store.conn.execute("SELECT COUNT(*) FROM calls WHERE kind='ref' AND callee_name IN ('String','List')").fetchone()[0]
        self.assertEqual(dangling, 0)


    def test_an_object_used_through_its_members_has_callers(self):
        store = _graph({
            "src/main/kotlin/com/acme/text/SlugMaker.kt":
                "package com.acme.text\nobject SlugMaker {\n  const val PREFIX = \"T\"\n  fun name(i: Int) = PREFIX + i\n}\n",
            "src/main/kotlin/com/acme/text/PageService.kt":
                "package com.acme.text\nclass PageService {\n"
                "  fun label(i: Int) = SlugMaker.name(i)\n"
                "  fun prefix() = SlugMaker.PREFIX\n"
                "  fun type() = SlugMaker::class\n}\n",
        })
        users = {e["name"] for e in store.callers_of("SlugMaker")}
        self.assertLessEqual({"label", "prefix", "type"}, users)


@unittest.skipUnless(_has("Swift"), "swift grammar not installed")
class SwiftTypeReferenceTests(unittest.TestCase):
    def test_a_property_type_has_callers(self):
        store = _graph({
            "Sources/Data/OrderRepository.swift": "protocol OrderRepository {\n  func save(_ order: String)\n}\n",
            "Sources/UI/OrderDetailViewModel.swift":
                "final class OrderDetailViewModel {\n  private let repo: OrderRepository\n"
                "  init(repo: OrderRepository) { self.repo = repo }\n}\n",
        })
        self.assertIn(("OrderDetailViewModel", "Sources/UI/OrderDetailViewModel.swift"), _callers(store, "OrderRepository"))


@unittest.skipUnless(_has("Python"), "python grammar not installed")
class SearchTests(unittest.TestCase):
    def test_search_matches_every_word_not_the_exact_phrase(self):
        # Agents search the way they would describe it: "retry policy".
        store = _graph({"lib/policy.py": "def retry_policy(run):\n    return run\n\ndef no_retry_mode():\n    return 1\n"})
        self.assertEqual([r["name"] for r in store.search("retry policy")], ["retry_policy"])
        self.assertEqual([r["name"] for r in store.search("Policy Retry")], ["retry_policy"])
        self.assertEqual({r["name"] for r in store.search("retry")}, {"retry_policy", "no_retry_mode"})


@unittest.skipUnless(_has("TypeScript", ".ts") and _has("Python"), "typescript and python grammars not installed")
class TopLevelCallerTests(unittest.TestCase):
    """A call outside every named function: a test's callback, a module's own code."""

    FILES = {
        "src/client.ts": "export function getJson(path: string) {\n  return fetch(path);\n}\n",
        "src/bills.ts": "import { getJson } from \"./client\";\n\nexport function fetchBills() {\n  return getJson(\"/bills\");\n}\n",
        "src/boot.ts": "import { getJson } from \"./client\";\n\ngetJson(\"/session\");\n",
        "src/client.test.ts": (
            "import { getJson } from \"./client\";\n\n"
            "describe(\"getJson\", () => {\n"
            "  it(\"reads\", async () => {\n    await getJson(\"/a\");\n  });\n"
            "  it(\"fails\", async () => {\n    await getJson(\"/b\");\n  });\n"
            "});\n"
        ),
    }

    def test_each_file_that_calls_it_there_is_listed_once_after_the_named_callers(self):
        rows = [(e["name"], e["path"], e["line"]) for e in _graph(self.FILES).callers_of("getJson")]
        self.assertEqual(rows[0], ("fetchBills", "src/bills.ts", 4))
        self.assertEqual(sorted(rows[1:]), [("(top level)", "src/boot.ts", 3), ("(top level)", "src/client.test.ts", 5)])

    def test_a_rendered_route_says_which_file_calls_it_there(self):
        from skyhook.render import _render_call_graph

        lines = []
        callers = [{key: edge[key] for key in ("name", "path", "resolution")} for edge in _graph(self.FILES).callers_of("getJson")]
        _render_call_graph(lines, {"callChains": [{"symbol": "getJson", "callers": sorted(callers, key=lambda c: c["path"]), "callees": [], "approximate": False}]})
        self.assertIn("- `getJson` — called by: `fetchBills`, `(top level)` in `src/boot.ts`, `(top level)` in `src/client.test.ts`; calls: —", lines)

    def test_a_guess_is_listed_unless_strict(self):
        store = _graph({"a/one.py": "def load_rows():\n    return 1\n", "b/two.py": "def load_rows():\n    return 2\n",
                        "c/run.py": "load_rows()\n"})
        self.assertEqual([(e["name"], e["path"], e["approximate"]) for e in store.callers_of("load_rows")], [("(top level)", "c/run.py", True)])
        self.assertEqual(store.callers_of("load_rows", strict=True), [])


class TestLabelTests(unittest.TestCase):
    """`test` and `spec` inside a longer word do not make a symbol a test."""

    def test_production_names_containing_spec_or_test_are_not_tests(self):
        from skyhook.scanner import _symbol_kind

        for path, name in (
            ("src/main/kotlin/com/acme/product/ProductSpecService.kt", "ProductSpecService"),
            ("apps/shop_core/lib/shop/inspector.ex", "inspect_order"),
            ("src/main/kotlin/com/acme/TestimonialCard.kt", "TestimonialCard"),
            ("lib/shop/perspective.ex", "latest_contest"),
        ):
            self.assertNotEqual(_symbol_kind(path, name, "other"), "test", f"{path}::{name}")

    def test_real_tests_are_still_tests(self):
        from skyhook.scanner import _symbol_kind

        for path, name in (
            ("src/test/kotlin/com/acme/ProductSpecServiceTest.kt", "returnsSize"),
            ("src/main/kotlin/com/acme/Fixtures.kt", "ProductSpecServiceTest"),
            ("lib/util.py", "test_lookup_size"),
            ("spec/product_spec.rb", "describe_product"),
        ):
            self.assertEqual(_symbol_kind(path, name, "other"), "test", f"{path}::{name}")


if __name__ == "__main__":
    unittest.main()
