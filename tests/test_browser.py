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
           "devDependencies": {"@playwright/test": "1", "vitest": "1", "eslint": "9", "postcss-nested": "1", "motion-css": "1", "babel-plugin-fast": "1"}, "scripts": {"dev": "next dev"}}
LOCK = {"lockfileVersion": 3, "packages": {
    "": PACKAGE,
    "node_modules/next": {"version": "16.0.0", "dependencies": {"semver": "7"}},
    "node_modules/react": {"version": "19.0.0"},
    "node_modules/sharp": {"version": "1.0.0"},
    "node_modules/charts": {"version": "1.0.0", "dependencies": {"scales": "1"}, "peerDependencies": {"shapes": "1"}},
    "node_modules/shapes": {"version": "1.0.0"},
    "node_modules/motion-css": {"version": "1.0.0"},
    "node_modules/babel-plugin-fast": {"version": "1.0.0"},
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
    "src/app/globals.css": '@import "motion-css";\nbody { color: red }\n',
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
            ("wanted by one that is, not brought", lock("node_modules/shapes", "1.1.0"), {"clients.spec.ts"}),
            ("named by a style", lock("node_modules/motion-css", "1.1.0"), SPECS),
            ("that the build uses unasked", lock("node_modules/babel-plugin-fast", "1.1.0"), "all"),
            ("in package.json", ("package.json", '"charts": "1"', '"charts": "2"'), {"clients.spec.ts"}),
            ("a script for something else", ("package.json", '"dev"', '"lint": "eslint",\n    "dev"'), set()),
            ("how the app starts", ("package.json", "next dev", "next dev --turbo"), "all"),
        ):
            with self.subTest(name):
                self.assertEqual(self.after(edit), specs)

    def test_a_package_of_a_workspace(self):
        app = {f"apps/web/{k}": v for k, v in APP.items() if k not in ("package-lock.json", ".gitignore")}
        inside = {k if k else "apps/web": v for k, v in LOCK["packages"].items()}
        app.update({".gitignore": ".skyhook/\n", "package.json": '{ "workspaces": ["apps/*"] }',
                    "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": {"": {"workspaces": ["apps/*"]}, **inside}}, indent=2)})
        old = '"node_modules/scales": {\n      "version": "1.0.0"'
        self.assertEqual(self.after(("package-lock.json", old, old.replace("1.0.0", "1.1.0")), app=app), {"clients.spec.ts"})

    def test_a_workflow_that_calls_the_browser_another_way(self):
        workflow = "on:\n  merge_group:\njobs:\n  smoke:\n    runs-on: ubuntu-latest\n    steps:\n      - run: npx playwright test --project=smoke\n  live:\n    runs-on: ubuntu-latest\n    steps:\n      - run: npx playwright test --config live.config.ts\n  unit:\n    runs-on: ubuntu-latest\n    steps:\n      - run: npx vitest run\n"
        app = {**APP, ".github/workflows/ci.yml": workflow}
        file = ".github/workflows/ci.yml"
        self.assertEqual(self.after((file, "--project=smoke", "--project=chromium"), app=app), "all")
        self.assertEqual(self.after((file, "live.config.ts", "live.config.ts --headed"), app=app), set())
        self.assertEqual(self.after((file, "vitest run", "vitest run --coverage"), app=app), set())

    def test_a_suite_with_a_configuration_of_its_own(self):
        """`--tool playwright:NAME` asks for it, and nothing else brings it along."""
        app = {**APP, "playwright.live.config.ts": 'import { USERS } from "./live/users";\n\n// not playwright.config.ts\nexport default { testDir: "./live", workers: USERS };\n',
               "live/users.ts": "export const USERS = 2;\n", "live/clients.spec.ts": spec('await page.goto("/shop/clients");'),
               "tools/live.mjs": 'import { hold } from "./lock.mjs";\n\nhold();\nspawn("npx", ["playwright", "test", "--config", "playwright.live.config.ts"]);\n',
               "tools/lock.mjs": "export const hold = () => 1;\n", "tools/browser.mjs": 'spawn("node", ["tools/live.mjs"]);\n',
               "tools/count.mjs": 'spawn("npx", ["playwright", "test", "--list", "--config", "playwright.live.config.ts"]);\n',
               "tools/live.test.mjs": 'import { it } from "node:test";\nit("x", () => run("tools/live.mjs"));\n',
               "tools/about.mjs": "// see playwright.live.config.ts\nexport const a = 1;\n",
               ".github/workflows/ci.yml": "on: push\njobs:\n  smoke:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: a/b/affected@v0\n        with:\n          tools: playwright\n      - run: npx playwright test\n"
                                           "  live:\n    runs-on: macos-latest\n    steps:\n      - uses: a/b/affected@v0\n        with:\n          tools: playwright:playwright.live.config.ts\n      - run: node tools/browser.mjs run a\n"
                                           "  unit:\n    runs-on: windows-latest\n    steps:\n      - uses: a/b/affected@v0\n"}
        for path, old, new, smoke, live in (
            ("src/features/list.tsx", "<ul />", "<ol />", {"bills.spec.ts"}, {"bills.spec.ts"}),
            ("src/features/chart.tsx", "<Pie />", "<Pie a />", {"clients.spec.ts"}, {"clients.spec.ts"}),
            ("src/features/card.tsx", "<p>", "<p id='a'>", {"bill.spec.ts"}, set()),
            ("src/app/globals.css", "red", "blue", "all", "all"),
            ("live/bills.spec.ts", "/shop/bills", "/shop/clients", set(), {"bills.spec.ts"}),
            ("playwright.live.config.ts", "./live", "live", set(), "all"),
            ("live/users.ts", "2", "3", set(), "all"),
            ("playwright.config.ts", "--port 1", "--port 2", "all", set()),
            ("tools/live.mjs", "npx", "pnpx", set(), "all"),  # it runs the suite
            ("tools/lock.mjs", "=> 1", "=> 2", set(), "all"),  # so does what that needs
            ("tools/browser.mjs", '"node"', '"bun"', set(), "all"),  # and what runs that
            ("tools/count.mjs", "npx", "pnpx", set(), set()),  # it only lists the specs
            ("tools/live.test.mjs", '"x"', '"y"', set(), set()),
            ("tools/about.mjs", "= 1", "= 2", set(), set()),  # a comment runs nothing
            (".github/workflows/ci.yml", "browser.mjs run a", "browser.mjs run b", set(), "all"),
            (".github/workflows/ci.yml", "macos-latest", "macos-26", set(), "all"),
            (".github/workflows/ci.yml", "run: npx playwright test", "run: npx playwright test -x", "all", set()),
            (".github/workflows/ci.yml", "windows-latest", "windows-2025", set(), set()),  # without `tools` it runs no specs
        ):
            with self.subTest(path, new=new):
                root = self.repo(app)
                self.edit(root, path, old, new)
                for tool, specs in (("playwright", smoke), ("playwright:playwright.live.config.ts", live)):
                    found = self.report(root, "--tool", tool)["projects"]
                    self.assertLessEqual({p["tool"] for p in found}, {tool})
                    total = {t["path"].rpartition("/")[2] for p in found for t in p["tests"]}
                    self.assertEqual("all" if found and len(total) == found[0]["total"] else total, specs, tool)
        root = self.repo(app)
        self.edit(root, "src/features/list.tsx", "<ul />", "<ol />")
        [project] = self.report(root, "--tool", "playwright:playwright.live.config.ts")["projects"]
        self.assertEqual(project["test_commands"], [["npx", "playwright", "test", "--config", "playwright.live.config.ts", "live/bills.spec.ts"]])
        self.assertEqual([p["test_commands"] for p in self.report(root, "--all", "--tool", "playwright:playwright.live.config.ts")["projects"]],
                         [[["npx", "playwright", "test", "--config", "playwright.live.config.ts"]]])
        both = self.report(root, "--tool", "playwright", "--tool", "playwright:playwright.live.config.ts")["projects"]
        self.assertEqual([p["tool"] for p in both], ["playwright", "playwright:playwright.live.config.ts"])

    def test_the_ways_a_suite_is_started(self):
        """Any that is missed would let another way to run it pass as nothing to run."""
        call = "npx playwright test --config live.config.ts"
        def ci(run):
            return f"on: push\njobs:\n  live:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo 1\n      - run: {run}\n"
        file, step = ".github/workflows/ci.yml", (".github/workflows/ci.yml", "echo 1", "echo 2")
        def package(**scripts):
            return {"package.json": json.dumps({**PACKAGE, "scripts": scripts}, indent=2)}
        for name, files, edit, specs in (
            ("by CI", {file: ci(call)}, step, "all"),
            ("in two lines", {file: ci("|\n          npx playwright test \\\n            --config=live.config.ts")}, step, "all"),
            ("another suite", {file: ci("npx playwright test")}, step, set()),
            ("a script of the package", {**package(live=call), file: ci("npm run live -- --headed")}, step, "all"),
            ("that calls another", {**package(live=call, ci="yarn live"), file: ci("pnpm ci")}, step, "all"),
            ("one with a like name", {**package(live=call, **{"live:check": "eslint live"}), file: ci("npm run live:check")}, step, set()),
            ("a script of the package that calls a file", {**package(live="node bin/live.mjs"), "bin/live.mjs": f'exec("{call}");\n', file: ci("npm run live")}, step, "all"),
            ("a shell script", {"bin/live.sh": f"# starts it\n{call}\n", file: ci("./bin/live.sh")}, step, "all"),
            ("which itself changes", {"bin/live.sh": f"X=1 {call}\n"}, ("bin/live.sh", "X=1", "X=2"), "all"),
            ("or what it calls", {"bin/live.sh": f"bin/lock.sh\n{call}\n", "bin/lock.sh": "echo 1\n"}, ("bin/lock.sh", "1", "2"), "all"),
            ("a shell script that only says so", {"bin/live.sh": f"# not {call}\necho 1\n"}, ("bin/live.sh", "echo 1", "echo 2"), set()),
            ("one that lists, then runs", {"bin/live.mjs": 'const args = ["playwright", "test", "--config", "live.config.ts"];\nspawn("npx", [...args, "--list"]);\nspawn("npx", args, { X: 1 });\n'},
             ("bin/live.mjs", "X: 1", "X: 2"), "all"),
        ):
            with self.subTest(name):
                root = self.repo({**APP, "live.config.ts": 'export default { testDir: "./live" };\n', "live/home.spec.ts": spec('await page.goto("/");'), **files})
                self.edit(root, *edit)
                found = self.report(root, "--tool", "playwright:live.config.ts")["projects"]
                self.assertEqual("all" if found and found[0]["scope"] == "all" else {t["path"] for p in found for t in p["tests"]}, specs)

    def test_a_configuration_that_is_not_there(self):
        """Nothing to run would read as nothing to test."""
        root = self.repo(APP)
        for tool in ("playwright:playwright.gone.config.ts", "playwright:", "selenium", "node:vitest.config.ts"):
            with self.subTest(tool), self.assertRaises((SystemExit, AssertionError, ValueError)):
                self.report(root, "--tool", tool)

    def test_the_ways_an_import_is_written(self):
        """Each time ``/x`` shows ``part``, and only ``x.spec.ts`` opens it."""
        part = "export function Part() {\n  return <p>1</p>;\n}\n"
        uses = page("X", 'import { Part } from "@/part";', body="<Part />")
        for name, files, path in (
            ("an index that imports first", {"src/part.ts": 'import { Part } from "./in/part";\nexport { Part };\n', "src/in/part.tsx": part}, "src/in/part.tsx"),
            ("and by default", {"src/part.ts": 'import { Part } from "./in/part";\nexport default Part;\n', "src/in/part.tsx": part,
                                "src/app/x/page.tsx": page("X", 'import Part from "@/part";', body="<Part />")}, "src/in/part.tsx"),
            ("paths of a base", {"src/part.tsx": part, "tsconfig.json": '{ "extends": "./tsconfig.base.json" }',
                                 "tsconfig.base.json": '{ "compilerOptions": { "baseUrl": ".", "paths": { "@/*": ["src/*"] } } }'}, "src/part.tsx"),
            ("jsconfig", {"src/part.jsx": part, "tsconfig.json": None, "jsconfig.json": '{ "compilerOptions": { "paths": { "@/*": ["./src/*"] } } }'}, "src/part.jsx"),
            ("baseUrl alone", {"src/parts/part.tsx": part, "tsconfig.json": '{ "compilerOptions": { "baseUrl": "src" } }',
                               "src/app/x/page.tsx": page("X", 'import { Part } from "parts/part";', body="<Part />")}, "src/parts/part.tsx"),
            ("a package beside it", {"packages/ui/package.json": '{ "name": "@shop/ui" }', "packages/ui/index.tsx": part,
                                     "src/app/x/page.tsx": page("X", 'import { Part } from "@shop/ui";', body="<Part />")}, "packages/ui/index.tsx"),
            ("a file chosen as it runs", {"src/say/en.json": '{ "a": 1 }\n', "src/app/x/page.tsx": "export default async function X({ l }) {\n  return (await import(`../../say/${l}.json`)).default.a;\n}\n"}, "src/say/en.json"),
            ("a style's part", {"src/app/x/x.module.scss": '@use "./sizes";\n', "src/app/x/_sizes.scss": "$a: 1px;\n",
                                "src/app/x/page.tsx": page("X", 'import s from "./x.module.scss";', body="<p className={s.a} />")}, "src/app/x/_sizes.scss"),
            ("a style beside it", {"src/app/x/x.module.css": '.a { composes: b from "./base.css" }\n', "src/app/x/base.css": ".b { color: red } /* 1 */\n",
                                   "src/app/x/page.tsx": page("X", 'import s from "./x.module.css";', body="<p className={s.a} />")}, "src/app/x/base.css"),
            ("a page in Markdown", {"src/part.tsx": part, "src/app/x/page.tsx": None, "src/app/x/page.mdx": 'import { Part } from "@/part";\n\n<Part />\n'}, "src/part.tsx"),
            ("the older folder", {"src/app/x/page.tsx": None, "src/pages/x.tsx": uses, "src/part.tsx": part}, "src/part.tsx"),
            ("a language in front", {"src/app/x/page.tsx": None, "src/app/[locale]/x/page.tsx": uses, "src/part.tsx": part}, "src/part.tsx"),
            ("a page object beside the specs", {"src/part.tsx": part, "playwright.config.ts": 'export default { testDir: "./e2e/specs" };\n', "e2e/pages/x.ts": 'export const open = (page) => page.goto("/x");\n',
                                                "e2e/specs/x.spec.ts": spec("await open(page);", imports='import { test } from "@playwright/test";\nimport { open } from "../pages/x";'),
                                                "e2e/specs/home.spec.ts": spec('await page.goto("/");')}, "src/part.tsx"),
            ("a second folder of specs", {"src/part.tsx": part, "playwright.config.ts": 'export default { projects: [{ testDir: "./e2e" }, { testDir: "./more" }] };\n',
                                          "e2e/x.spec.ts": None, "more/x.spec.ts": spec('await page.goto("/x");')}, "src/part.tsx"),
            ("specs by another name", {"src/part.tsx": part, "playwright.config.ts": 'export default { testDir: "./more", testMatch: "**/*.e2e.ts" };\n', "more/home.e2e.ts": spec('await page.goto("/");'),
                                       "more/x.e2e.ts": spec('await page.goto("/x");')}, "src/part.tsx"),
            ("a package with names of its own", {"packages/ui/package.json": '{ "name": "@shop/ui" }', "packages/ui/index.tsx": 'export { Part } from "@/part";\n',
                                                 "packages/ui/tsconfig.json": '{ "compilerOptions": { "paths": { "@/*": ["./in/*"] } } }', "packages/ui/in/part.tsx": part, "src/part.tsx": part,
                                                 "src/app/x/page.tsx": page("X", 'import { Part } from "@shop/ui";', body="<Part />")}, "packages/ui/in/part.tsx"),
            ("text that is a page", {"src/app/x/page.tsx": None, "src/app/x/page.mdx": "# Shop 1\n"}, "src/app/x/page.mdx"),
            ("text in a page", {"src/app/x/page.tsx": page("X", 'import Text from "./text.mdx";', body="<Text />"), "src/app/x/text.mdx": "# Shop 1\n"}, "src/app/x/text.mdx"),
            ("a page in a slot", {"src/app/x/layout.tsx": page("Around"), "src/app/x/@side/page.tsx": uses, "src/app/x/page.tsx": page("X"), "src/part.tsx": part}, "src/part.tsx"),
            ("the start of the address by name", {"src/part.tsx": part, "src/app/x/page.tsx": None, "src/app/shop/x/page.tsx": uses,
                                                  "e2e/x.spec.ts": 'const AT = "/shop";\n' + spec("await page.goto(`${AT}/x`);")}, "src/part.tsx"),
        ):
            with self.subTest(name):
                app = {**APP, "src/part.tsx": None, "src/app/x/page.tsx": uses, "e2e/x.spec.ts": spec('await page.goto("/x");'), **files}
                root = self.repo({k: v for k, v in app.items() if v is not None})
                self.edit(root, path, "1" if "1" in app[path] else "red", "2" if "1" in app[path] else "blue")
                self.assertEqual(self.scope(root), {"x.e2e.ts" if "more/x.e2e.ts" in files else "x.spec.ts"})

    def test_what_runs_before_the_specs(self):
        for name, files in (("a project of its own", {"e2e/login.setup.ts": spec('await page.goto("/shop/bills/new");')}),
                            ("globalSetup", {"start/login.ts": spec('await page.goto("/shop/bills/new");'), "playwright.config.ts": 'export default { testDir: "./e2e", globalSetup: "./start/login" };\n'})):
            with self.subTest(name):
                self.assertEqual(self.after(("src/app/(shop)/shop/bills/new/page.tsx", "<main>", "<main id='a'>"), app={**APP, **files}), "all")

    def test_a_file_that_only_its_name_leads_to(self):
        reads = 'import fs from "fs";\n\nexport default function X() {\n  return fs.readFileSync(path.join(process.cwd(), "content", "a.json"));\n}\n'
        lists = 'import fs from "fs";\n\nexport default function Y() {\n  return fs.readdirSync(path.join(process.cwd(), "data/goods"));\n}\n'
        app = {**APP, "src/app/x/page.tsx": reads, "content/a.json": '{ "a": 1 }\n', "other/b.json": '{ "a": 1 }\n', "src/app/y/page.tsx": lists, "data/goods/c.yaml": "a: 1\n"}
        self.assertEqual(self.after(("content/a.json", "1", "2"), app=app), "all")
        self.assertEqual(self.after(("data/goods/c.yaml", "1", "2"), app=app), "all")
        self.assertEqual(self.after(("other/b.json", "1", "2"), app=app), set())

    def test_a_suite_in_a_folder_of_its_own(self):
        """It drives the app above it, or the only one, and what is around that app is its own."""
        for suite in ("shots", "apps/shots"):
            with self.subTest(suite):
                app = {k: v for k, v in APP.items() if not k.startswith(("e2e/", "live/", "playwright"))} if suite == "shots" else {
                    f"apps/web/{k}": v for k, v in APP.items() if not k.startswith(("e2e/", "live/", "playwright"))}
                home = "" if suite == "shots" else "apps/web/"
                app.update({f"{suite}/playwright.config.ts": 'export default { testDir: "." };\n', f"{suite}/bills.spec.ts": spec('await page.goto("/shop/bills");'),
                            f"{suite}/home.spec.ts": spec('await page.goto("/");')})
                self.assertEqual(self.after((home + "src/features/list.tsx", "<ul />", "<ol />"), app=app), {"bills.spec.ts"})
                self.assertEqual(self.after((home + "next.config.ts", "false", "true"), app=app), "all")
                self.assertEqual(self.after((home + "package.json", "next dev", "next dev --turbo"), app=app), "all")

    def test_a_suite_above_the_app(self):
        app = {f"apps/web/{k}": v for k, v in APP.items() if not k.startswith(("e2e/", "live/", "playwright", ".gitignore"))}
        app.update({".gitignore": ".skyhook/\n", "playwright.config.ts": 'export default { testDir: "./e2e" };\n', "tsconfig.json": '{ "compilerOptions": { "paths": { "@e2e/*": ["./e2e/*"] } } }',
                    "e2e/go.ts": 'export const bills = (page) => page.goto("/shop/bills");\n', "e2e/home.spec.ts": spec('await page.goto("/");'),
                    "e2e/bills.spec.ts": spec("await bills(page);", imports='import { test } from "@playwright/test";\nimport { bills } from "@e2e/go";')})
        self.assertEqual(self.after(("apps/web/src/features/list.tsx", "<ul />", "<ol />"), app=app), {"bills.spec.ts"})
        # With a second app nothing says which one the suite drives.
        app.update({"apps/admin/next.config.js": "", "apps/admin/app/page.tsx": page("Admin")})
        for path, old, new in (("apps/web/src/features/list.tsx", "<ul />", "<ol />"), ("apps/web/public/logo.svg", "<svg/>", "<svg></svg>")):
            self.assertEqual(self.after((path, old, new), app=app), "all")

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
        site = Site("", list(APP), root)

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
