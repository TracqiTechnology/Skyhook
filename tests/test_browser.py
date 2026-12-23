"""`skyhook affected --tool playwright`: the browser specs that open what a change is part of."""
import json
import re

from skyhook.browser import Site
from tests.test_affected import git
from tests.test_affected_edits import Edits


def page(name, *imports, body=""):
    return "\n".join(imports) + f"\n\nexport default function {name}() {{\n  return <main>{body}</main>;\n}}\n"


def spec(*lines, imports='import { test } from "@playwright/test";'):
    return f"{imports}\n\ntest('x', async ({{ page }}) => {{\n" + "".join(f"  {line}\n" for line in lines) + "});\n"


PACKAGE = {"name": "shop", "dependencies": {"next": "16", "react": "19", "charts": "1", "sharp": "1"},
           "devDependencies": {"@playwright/test": "1", "vitest": "1", "eslint": "9", "postcss-nested": "1"}, "scripts": {"dev": "next dev"}}
LOCK = {"lockfileVersion": 3, "packages": {
    "": PACKAGE,
    "node_modules/next": {"version": "16.0.0", "dependencies": {"semver": "7"}},
    "node_modules/react": {"version": "19.0.0"},
    "node_modules/sharp": {"version": "1.0.0"},
    "node_modules/charts": {"version": "1.0.0", "dependencies": {"scales": "1"}},
    "node_modules/scales": {"version": "1.0.0"},
    "node_modules/semver": {"version": "7.0.0"},
    "node_modules/@playwright/test": {"version": "1.0.0"},
    "node_modules/postcss-nested": {"version": "1.0.0"},
    "node_modules/vitest": {"version": "1.0.0"},
    "node_modules/eslint": {"version": "9.0.0", "dependencies": {"semver": "6"}},
    "node_modules/eslint/node_modules/semver": {"version": "6.0.0"}}}
APP = {
    ".gitignore": ".skyhook/\n",
    "package.json": json.dumps(PACKAGE, indent=2),
    "package-lock.json": json.dumps(LOCK, indent=2),
    "tsconfig.json": '{\n  // the app\n  "compilerOptions": { "paths": { "@/*": ["./src/*"], } },\n}\n',
    "next.config.ts": "export default { poweredByHeader: false };\n",
    "postcss.config.mjs": 'export default { plugins: ["postcss-nested"] };\n',
    "playwright.config.ts": 'import { defineConfig } from "@playwright/test";\nexport default defineConfig({\n  testDir: "./e2e",\n'
                            '  webServer: [{ command: "node e2e/server/stub.mjs --port 1" }],\n});\n',
    "e2e/server/stub.mjs": 'import { rows } from "./rows.mjs";\nconsole.log(rows);\n',
    "e2e/server/rows.mjs": "export const rows = [1];\n",
    "src/proxy.ts": 'import { allowed } from "@/lib/gate";\nconst OPEN = ["/api/weather"];\nexport function proxy(req) {\n  return allowed(req, OPEN);\n}\n',
    "src/lib/gate.ts": "export function allowed(req, open) {\n  return open.includes(req.path);\n}\n",
    "src/lib/format.ts": "export type Money = number;\n\nexport function money(n: Money) {\n  return round(n);\n}\n\nfunction round(n) {\n  return n;\n}\n\n"
                         "export function day(d) {\n  return d;\n}\n",
    "src/lib/unused.ts": "export const x = 1;\n",
    "src/lib/weather.ts": "export const weather = () => 1;\n",
    "src/lib/prices.ts": "export const prices = () => [1];\n",
    "src/features/index.ts": 'export * from "./card";\nexport { List as BillList } from "./list";\n',
    "src/features/card.tsx": 'import { money } from "@/lib/format";\n\nexport function Card() {\n  return <p>{money(1)}</p>;\n}\n',
    "src/features/list.tsx": "export function List() {\n  return <ul />;\n}\n",
    "src/features/chart.tsx": 'import { Pie } from "charts/pie";\n\nexport const Chart = () => <Pie />;\n',
    "src/app/layout.tsx": 'import "./globals.css";\n\nexport default function Root({ children }) {\n  return <html>{children}</html>;\n}\n',
    "src/app/globals.css": "body { color: red }\n",
    "src/app/(site)/page.tsx": page("Home", 'import { day } from "@/lib/format";', body='{day(1)}<img src="/logo.svg" /><a href="/shop/clients" />'),
    "src/app/(shop)/shop/layout.tsx": 'import "./shop.css";\n\nexport default function Shop({ children }) {\n  return children;\n}\n',
    "src/app/(shop)/shop/shop.css": "nav { color: red }\n",
    "src/app/(shop)/shop/bills/page.tsx": page("Bills", 'import { BillList } from "@/features";', body="<BillList />"),
    "src/app/(shop)/shop/bills/new/page.tsx": page("NewBill"),
    "src/app/(shop)/shop/bills/[id]/page.tsx": page("Bill", 'import { Card } from "@/features";', body="<Card />"),
    "src/app/(shop)/shop/clients/page.tsx": page("Clients", 'import { load } from "./load";', 'import { Chart } from "@/features/chart";', body="{load()}<Chart />"),
    "src/app/(shop)/shop/clients/load.ts": "export const load = () => fetch(`/api/prices?x=${1}`);\n",
    "src/app/(shop)/shop/clients/[id]/reports/page.tsx": page("Reports"),
    "src/app/api/prices/route.ts": 'import { prices } from "@/lib/prices";\n\nexport const GET = () => prices();\n',
    "src/app/api/weather/route.ts": 'import { weather } from "@/lib/weather";\n\nexport const GET = () => weather();\n',
    "public/logo.svg": "<svg/>\n",
    "e2e/shop.ts": 'import { test as base } from "@playwright/test";\n\nexport const test = base.extend({});\nexport const BILL = "/shop/bills/7";\n\n'
                   'export async function openClients(page) {\n  await page.goto("/shop/clients");\n}\n',
    "e2e/home.spec.ts": spec('await page.goto("/");', 'await page.route("https://other.dev/shop/clients", stub);'),
    "e2e/bills.spec.ts": spec('await page.goto("/shop/bills?tab=all");'),
    "e2e/bill.spec.ts": spec("await page.goto(`${BILL}?x=1`);", imports='import { BILL, test } from "./shop";'),
    "e2e/clients.spec.ts": spec("await openClients(page);", imports='import { openClients, test } from "./shop";'),
    "live/bills.spec.ts": spec('await page.goto("/shop/bills");'),
    "src/lib/format.test.ts": "import { money } from './format';\nimport { it } from 'vitest';\nit('x', () => { money(1) });\n",
}
SPECS = {"home.spec.ts", "bills.spec.ts", "bill.spec.ts", "clients.spec.ts"}


class Browser(Edits):
    def scope(self, root, *args):
        found = [p for p in self.report(root, "--tool", "playwright", *args)["projects"]]
        return "all" if any(p["scope"] == "all" for p in found) else {t["path"].rpartition("/")[2] for p in found for t in p["tests"]}

    def after(self, *edits, app=APP):
        root = self.repo(app)
        for path, old, new in edits:
            self.edit(root, path, old, new)
        return self.scope(root)

    def test_only_when_asked_for(self):
        root = self.repo(APP)
        self.edit(root, "src/features/list.tsx", "<ul />", "<ol />")
        self.assertNotIn("playwright", [p["tool"] for p in self.report(root)["projects"]])
        project, = self.report(root, "--tool", "playwright")["projects"]
        self.assertEqual(project["test_commands"], [["npx", "playwright", "test", "e2e/bills.spec.ts"]])
        self.assertEqual((project["scope"], project["total"], project["build_commands"]), ("tests", 4, []))
        self.assertIn("src/features/list.tsx", project["tests"][0]["why"])

    def test_a_change_is_followed_to_the_pages_by_name(self):
        for path, old, new, specs in (
            ("src/features/list.tsx", "<ul />", "<ol />", {"bills.spec.ts"}),  # under another name, from an index
            ("src/features/card.tsx", "<p>", "<p id='a'>", {"bill.spec.ts"}),
            ("src/lib/format.ts", "return n;", "return n + 1;", {"bill.spec.ts"}),  # used by what is exported
            ("src/lib/format.ts", "return d;", "return d + 1;", {"home.spec.ts"}),  # beside it
            ("src/app/(shop)/shop/bills/new/page.tsx", "<main>", "<main id='a'>", set()),  # no spec opens it
            ("src/lib/unused.ts", "1", "2", set()),
            ("src/lib/format.ts", "type Money = number", "type Money = string", set()),  # gone at run time
            ("src/lib/format.ts", "export type", "// money\nexport type", set()),
            ("src/lib/format.test.ts", "money(1)", "money(2)", set()),
            ("src/app/(shop)/shop/shop.css", "red", "blue", SPECS - {"home.spec.ts"}),
            ("src/app/globals.css", "red", "blue", SPECS),
            ("public/logo.svg", "<svg/>", "<svg></svg>", {"home.spec.ts"}),
            ("src/lib/prices.ts", "[1]", "[2]", {"clients.spec.ts"}),  # through the app's own API
        ):
            with self.subTest(path, new=new):
                self.assertEqual(self.after((path, old, new)), specs)

    def test_what_changed_in_the_specs_themselves(self):
        self.assertEqual(self.after(("e2e/bills.spec.ts", "tab=all", "tab=mine")), {"bills.spec.ts"})
        self.assertEqual(self.after(("e2e/shop.ts", "bills/7", "bills/8")), {"bill.spec.ts"})
        self.assertEqual(self.after(("e2e/shop.ts", "extend({})", "extend({ a: 1 })")), {"bill.spec.ts", "clients.spec.ts"})
        self.assertEqual(self.after(("live/bills.spec.ts", "/shop/bills", "/shop/clients")), set(), "of another configuration")

    def test_what_is_behind_every_page_runs_them_all(self):
        for path, old, new in (
            ("src/lib/gate.ts", "includes", "has"), ("next.config.ts", "false", "true"), ("playwright.config.ts", "--port 1", "--port 2"),
            ("e2e/server/stub.mjs", "rows)", "rows, 1)"), ("e2e/server/rows.mjs", "[1]", "[2]"), ("tsconfig.json", "./src/*", "./source/*"),
        ):
            with self.subTest(path):
                self.assertEqual(self.after((path, old, new)), "all")
        self.assertEqual(self.after(("src/lib/weather.ts", "1", "2")), set(), "an address that it lets through")

    def test_a_page_that_goes_or_comes(self):
        root = self.repo(APP)
        (root / "src/app/(shop)/shop/bills/page.tsx").unlink()
        self.assertEqual(self.scope(root), {"bills.spec.ts"})
        root = self.repo(APP)
        self.write(root, {"src/app/(shop)/shop/bills/7/page.tsx": page("Seven")})
        self.assertEqual(self.scope(root), {"bill.spec.ts"}, "it answers before [id]")

    def test_a_package_concerns_the_code_that_imports_it(self):
        def lock(path, version):
            old = f'"{path}": {{\n      "version": "{LOCK["packages"][path]["version"]}"'
            return "package-lock.json", old, old.replace(LOCK["packages"][path]["version"], version)

        for name, edit, specs in (
            ("imported by a component", lock("node_modules/charts", "1.1.0"), {"clients.spec.ts"}),
            ("needed by one that is", lock("node_modules/scales", "1.1.0"), {"clients.spec.ts"}),
            ("runs the app", lock("node_modules/next", "16.1.0"), "all"),
            ("named by a configuration", lock("node_modules/postcss-nested", "1.1.0"), "all"),
            ("used without being imported", lock("node_modules/sharp", "1.1.0"), "all"),
            ("the browser's own", lock("node_modules/@playwright/test", "1.1.0"), "all"),
            ("needed to run the app", lock("node_modules/semver", "7.1.0"), "all"),
            ("another copy, for a tool", lock("node_modules/eslint/node_modules/semver", "6.1.0"), set()),
            ("a tool", lock("node_modules/vitest", "1.1.0"), set()),
            ("in package.json", ("package.json", '"charts": "1"', '"charts": "2"'), {"clients.spec.ts"}),
            ("a script for something else", ("package.json", '"dev"', '"lint": "eslint",\n    "dev"'), set()),
            ("how the app starts", ("package.json", "next dev", "next dev --turbo"), "all"),
        ):
            with self.subTest(name):
                self.assertEqual(self.after(edit), specs)

    def test_a_workflow_that_calls_the_browser_another_way(self):
        workflow = "on:\n  merge_group:\njobs:\n  smoke:\n    runs-on: ubuntu-latest\n    steps:\n      - run: npx playwright test --project=smoke\n  live:\n    runs-on: ubuntu-latest\n    steps:\n      - run: npx playwright test --config live.config.ts\n  unit:\n    runs-on: ubuntu-latest\n    steps:\n      - run: npx vitest run\n"
        app = {**APP, ".github/workflows/ci.yml": workflow}
        file = ".github/workflows/ci.yml"
        self.assertEqual(self.after((file, "--project=smoke", "--project=chromium"), app=app), "all")
        self.assertEqual(self.after((file, "live.config.ts", "live.config.ts --headed"), app=app), set())
        self.assertEqual(self.after((file, "vitest run", "vitest run --coverage"), app=app), set())

    def test_an_app_whose_pages_nothing_names(self):
        app = {k: v for k, v in APP.items() if not k.startswith("src/app/")}
        self.assertEqual(self.after(("src/lib/prices.ts", "[1]", "[2]"), app=app), "all")
        self.assertEqual(self.after(("e2e/bills.spec.ts", "tab=all", "tab=mine"), app=app), {"bills.spec.ts"})

    def test_what_passed_is_left_out(self):
        root = self.repo(APP)
        self.edit(root, "src/features/list.tsx", "<ul />", "<ol />")
        git(root, "commit", "-qam", "list")
        passed = git(root, "rev-parse", "HEAD").strip()
        self.assertEqual(self.scope(root), {"bills.spec.ts"})
        self.edit(root, "src/features/card.tsx", "<p>", "<p id='a'>")
        self.assertEqual(self.scope(root), {"bills.spec.ts", "bill.spec.ts"})
        self.assertEqual(self.scope(root, "--tested", passed), {"bill.spec.ts"})


class Addresses(Edits):
    def test_the_pages_an_address_means(self):
        root = self.repo(APP)
        site = Site("", list(APP), root, "e2e/")

        def opened(text):
            return sorted(re.sub(r"^src/app/|\(\w+\)/|/?(?:page|route)\.tsx?$", "", p) or "/" for p in site.opened(text))

        for text, pages in {
            "/": ["/"], "/shop/bills": ["shop/bills"], "/shop/bills/": ["shop/bills", "shop/bills/[id]", "shop/bills/new"], "/shop/bills/new": ["shop/bills/new"],
            "/shop/bills/HB%201?x=/shop/clients": ["shop/bills/[id]"], "/shop/clients/3/reports#top": ["shop/clients/[id]/reports"],
            "/shop/clients/\0/reports": ["shop/clients/[id]/reports"], "/shop/bills/\0": ["shop/bills/[id]", "shop/bills/new"],
            "\0/shop/bills": ["shop/bills"], "http://127.0.0.1:3000/shop/bills": ["shop/bills"], "**/api/prices": ["api/prices"],
            "\1\\/shop\\/bills\\/\\d+$": ["shop/bills/[id]", "shop/bills/new"], "\1^\\/shop\\/clients(\\?.*)?$": ["shop/clients"],
            "https://other.dev/shop/bills": [], "/\0": [], "/nowhere": [], "/shop/bills is a page": [], "shop/bills": [], "//shop/bills": [],
        }.items():
            with self.subTest(text):
                self.assertEqual(opened(text), pages)
