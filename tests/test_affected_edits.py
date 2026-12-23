"""`skyhook affected` on a setup file: what changed in it decides, not its name."""
import io
import json
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout

from skyhook import edits
from skyhook.cli import main
from tests.test_affected import GRADLE, WEB, Case, git

#: Without the test that reads the source tree, which any change runs.
SITE = {k: v for k, v in WEB.items() if k != "src/tree.test.ts"}
WORKFLOW = textwrap.dedent("""\
    name: CI
    on:
      pull_request:
    env:
      TZ: UTC
    jobs:
      lint:
        runs-on: ubuntu-latest
        steps:
          - uses: actions/checkout@v4
          - run: ./lint.sh
      test:
        name: Tests
        runs-on: ubuntu-latest
        timeout-minutes: 10
        steps:
          # The whole history.
          - uses: actions/checkout@v4
            with:
              fetch-depth: 0
          - uses: actions/setup-node@v4 # the runtime
            with:
              node-version: 22
          - name: Test
            run: |
              # quietly
              npm test
          - uses: actions/upload-artifact@v4
            with: { name: report }
    """)
LOCK = {"name": "shop", "version": "1.0.0", "lockfileVersion": 3, "packages": {
    "": {"name": "shop", "version": "1.0.0", "devDependencies": {"vitest": "1"}},
    "node_modules/vitest": {"version": "1.2.0"}}}
MIX = {
    ".gitignore": ".skyhook/\n",
    "mix.exs": 'defmodule Shop.MixProject do\n  use Mix.Project\n\n  def project do\n    [\n      app: :shop,\n      version: "0.1.0",\n'
               '      deps: [{:jason, "~> 1.0"}]\n    ]\n  end\nend\n',
    "lib/a.ex": "defmodule Shop.A do\n  def a, do: 1\nend\n",
    "test/a_test.exs": "defmodule Shop.ATest do\n  use ExUnit.Case\n  test \"x\", do: Shop.A.a()\nend\n",
    "test/b_test.exs": "defmodule Shop.BTest do\n  use ExUnit.Case\n  test \"x\", do: 1\nend\n",
}
PYTHON = {
    ".gitignore": ".skyhook/\n",
    "pyproject.toml": '[project]\nname = "shop"\nversion = "2.2.1"\ndependencies = ["pytest>=8"]\n\n[tool.ruff]\nline-length = 100\n',
    "uv.lock": 'version = 1\n\n[[package]]\nname = "shop"\nversion = "2.2.1"\nsource = { editable = "." }\n\n'
               '[[package]]\nname = "pytest"\nversion = "8.0.0"\nsource = { registry = "https://pypi.org/simple" }\n',
    "shop/__init__.py": "",
    "shop/a.py": "def a():\n    return 1\n",
    "tests/conftest.py": "import pytest\n",
    "tests/test_a.py": "from shop.a import a\n\n\ndef test_a():\n    a()\n",
    "tests/api/conftest.py": "import pytest\n",
    "tests/api/test_api.py": "def test_api():\n    pass\n",
    "tests/api/test_more.py": "def test_more():\n    pass\n",
}
XCODE = {
    ".gitignore": ".skyhook/\n",
    "Versions.xcconfig": "// Bump for a release.\nSHOP_MARKETING_VERSION = 1.0.22\nCURRENT_PROJECT_VERSION = 7\nSWIFT_VERSION = 6.0\n",
    "Shop.xcodeproj/project.pbxproj": "// !$*UTF8*$!\n{\n\t\tMARKETING_VERSION = 1.0;\n\t\tSWIFT_STRICT_CONCURRENCY = minimal;\n}\n",
    "Smoke.xctestplan": json.dumps({"defaultOptions": {"defaultTestExecutionTimeAllowance": 120}, "testTargets": [
        {"skippedTests": ["TapTests/testSlow()"], "target": {"name": "ShopTests"}}]}, indent=2) + "\n",
    "Shop/Cart.swift": "struct Cart {\n    func total() -> Int { 1 }\n}\n",
    "ShopTests/CartTests.swift": "import XCTest\nfinal class CartTests: XCTestCase {\n    func testTotal() { _ = Cart().total() }\n}\n",
    "ShopTests/TapTests.swift": "import XCTest\nfinal class TapTests: XCTestCase {\n    func testSlow() {}\n}\n",
    "ShopTests/ListTests.swift": "import XCTest\nfinal class ListTests: XCTestCase {\n    func testList() {}\n}\n",
    "ShopTests/PlanTests.swift": "import XCTest\nfinal class PlanTests: XCTestCase {\n    func testPlan() {}\n}\n",
}


class Edits(Case):
    def scope(self, root, tool=None):
        """``all`` when everything runs, else the names of the test files picked."""
        found = [p for p in self.report(root)["projects"] if tool in (None, p["tool"])]
        if any(p["scope"] == "all" for p in found):
            return "all"
        return {t["path"].rpartition("/")[2] for p in found for t in p["tests"]}

    def builds(self, root):
        return [c for p in self.report(root)["projects"] for c in p["build_commands"]]


class Workflows(Edits):
    def after(self, old, new):
        root = self.repo({**SITE, ".github/workflows/ci.yml": WORKFLOW})
        self.edit(root, ".github/workflows/ci.yml", old, new)
        return self.scope(root)

    def test_what_no_test_can_see_runs_nothing(self):
        for old, new in {
            "actions/checkout@v4": "actions/checkout@v5",
            "setup-node@v4 # the runtime": "setup-node@0123456789012345678901234567890123456789 # v6",
            "# The whole history.": "# All of it.",
            "# quietly": "# without noise",
            "./lint.sh": "./lint.sh --fix",
            "  pull_request:\n": "  pull_request:\n  merge_group:\n",
            "name: Tests": "name: Unit tests",
            "timeout-minutes: 10": "timeout-minutes: 20",
            "with: { name: report }": "with: { name: results }",
            "fetch-depth: 0": "fetch-depth: 1",
        }.items():
            with self.subTest(new):
                self.assertEqual(self.after(old, new), set())

    def test_what_tests_run_on_runs_them_all(self):
        for old, new in {
            "node-version: 22": "node-version: 26",
            "npm test\n": "npm test -- --pool forks\n",
            "TZ: UTC": "TZ: Asia/Tokyo",
            "name: Tests\n    runs-on: ubuntu-latest": "name: Tests\n    runs-on: macos-latest",
            "      - name: Test\n": "      - run: ./prepare.sh\n      - name: Test\n",
            "        run: |\n          # quietly\n": "        env:\n          LANG: C\n        run: |\n          # quietly\n",
        }.items():
            with self.subTest(new):
                self.assertEqual(self.after(old, new), "all")

    def test_values_that_start_on_the_next_line(self):
        """As Prettier writes them."""
        long = WORKFLOW.replace("    timeout-minutes: 10\n", "    needs:\n      [\n        lint,\n        other,\n      ]\n    if:\n      github.event_name == 'push' ||\n      github.ref == 'x'\n    timeout-minutes: 10\n")
        self.assertNotEqual(long, WORKFLOW)
        for old, new, scope in (("timeout-minutes: 10", "timeout-minutes: 20", set()), ("        other,\n", "", set()), ("node-version: 22", "node-version: 26", "all")):
            with self.subTest(new):
                root = self.repo({**SITE, ".github/workflows/ci.yml": long})
                self.edit(root, ".github/workflows/ci.yml", old, new)
                self.assertEqual(self.scope(root), scope)

    def test_a_job_that_starts_to_test_runs_them_all(self):
        self.assertEqual(self.after("./lint.sh", "npm test"), "all")

    def test_going_over_to_this_tool_runs_them_all_once(self):
        action = "      - uses: acme/ci-actions/affected@v1\n        with: { tools: node }\n"
        old = "      - name: Test\n        run: |\n          # quietly\n          npm test\n"
        root = self.repo({**SITE, ".github/workflows/ci.yml": WORKFLOW})
        self.edit(root, ".github/workflows/ci.yml", old, action)
        self.assertEqual(self.scope(root), "all")
        git(root, "commit", "-qam", "adopt")
        git(root, "branch", "-f", "main")
        self.edit(root, ".github/workflows/ci.yml", "affected@v1", "affected@v2")
        self.assertEqual(self.scope(root), set())
        self.edit(root, ".github/workflows/ci.yml", "node-version: 22", "node-version: 26")
        self.assertEqual(self.scope(root), "all")

    def test_a_test_that_names_the_workflow_still_runs(self):
        root = self.repo({**SITE, ".github/workflows/ci.yml": WORKFLOW, "src/wiring.test.ts": "it('x', () => { read('.github/workflows/ci.yml') })\n"})
        self.edit(root, ".github/workflows/ci.yml", "timeout-minutes: 10", "timeout-minutes: 20")
        self.assertEqual(self.scope(root), {"wiring.test.ts"})

    def test_one_that_cannot_be_read_runs_them_all(self):
        root = self.repo({**SITE, ".github/workflows/ci.yml": "jobs: { test: { steps: [ { run: npm test } ] } }\n"})
        self.write(root, {".github/workflows/ci.yml": "jobs: { test: { steps: [ { run: npm test -- x } ] } }\n"})
        self.assertEqual(self.scope(root), "all")


class OwnVersion(Edits):
    def test_a_release_number_runs_nothing_and_builds_nothing(self):
        lock = json.dumps(LOCK, indent=2)
        cases = [
            (SITE, {"package.json": ('{"scripts"', '{"version": "1.0.1", "scripts"')}),
            ({**SITE, "package-lock.json": lock}, {"package-lock.json": ('"version": "1.0.0"', '"version": "1.0.1"')}),
            (MIX, {"mix.exs": ('version: "0.1.0"', 'version: "0.2.0"')}),
            (PYTHON, {"pyproject.toml": ('version = "2.2.1"', 'version = "2.2.2"'), "uv.lock": ('version = "2.2.1"', 'version = "2.2.2"')}),
            (XCODE, {"Versions.xcconfig": ("VERSION = 1.0.22", "VERSION = 1.0.23")}),
            (XCODE, {"Versions.xcconfig": ("PROJECT_VERSION = 7", "PROJECT_VERSION = 8")}),
            (XCODE, {"Shop.xcodeproj/project.pbxproj": ("MARKETING_VERSION = 1.0;", "MARKETING_VERSION = 1.1;")}),
            ({**GRADLE, "build.gradle.kts": 'allprojects {\n    version = "1.0"\n}\n'}, {"build.gradle.kts": ('version = "1.0"', 'version = "1.1"')}),
            ({**GRADLE, "gradle.properties": "shopVersion=1.0\n", "build.gradle.kts": 'version = findProperty("shopVersion") ?: "0"\n'},
             {"gradle.properties": ("=1.0", "=1.1")}),
            ({**GRADLE, "app/build.gradle.kts": 'plugins { id("com.android.application") }\nandroid {\n    defaultConfig {\n        versionCode = 7\n        versionName = "1.0"\n    }\n}\n'},
             {"app/build.gradle.kts": ("versionCode = 7", "versionCode = 8")}),
        ]
        for files, edits in cases:
            with self.subTest(edits):
                root = self.repo(files)
                for path, (old, new) in edits.items():
                    self.edit(root, path, old, new)
                self.assertEqual(self.scope(root), set())
                self.assertEqual(self.builds(root), [])

    def test_the_version_of_anything_else_runs_everything(self):
        lock = json.dumps(LOCK, indent=2)
        cases = [
            ({**SITE, "package-lock.json": lock}, "package-lock.json", '"version": "1.2.0"', '"version": "1.3.0"'),
            (SITE, "package.json", '{"vitest": "1"}', '{"vitest": "2"}'),
            (MIX, "mix.exs", '"~> 1.0"', '"~> 1.4"'),
            (PYTHON, "pyproject.toml", "pytest>=8", "pytest>=9"),
            (PYTHON, "uv.lock", 'version = "8.0.0"', 'version = "8.1.0"'),
            (XCODE, "Versions.xcconfig", "SWIFT_VERSION = 6.0", "SWIFT_VERSION = 5.0"),
            (XCODE, "Shop.xcodeproj/project.pbxproj", "minimal", "complete"),
            ({**GRADLE, "gradle.properties": "kotlinVersion=1.0\n"}, "gradle.properties", "=1.0", "=1.1"),
            ({**GRADLE, "build.gradle.kts": 'plugins {\n    id("shop.tests") version "1.0" apply false\n}\n'}, "build.gradle.kts", '"1.0"', '"1.1"'),
            ({**GRADLE, "build.gradle.kts": 'subprojects {\n    cmake {\n        version = "3.1"\n    }\n}\n'}, "build.gradle.kts", '"3.1"', '"3.2"'),
        ]
        for files, path, old, new in cases:
            with self.subTest(f"{path}: {new}"):
                root = self.repo(files)
                self.edit(root, path, old, new)
                self.assertEqual(self.scope(root), "all")


class SetupFiles(Edits):
    def test_a_comment_runs_nothing(self):
        cases = [
            ({**GRADLE, "build.gradle.kts": '// See docs/a.md:10.\n/*\n * More.\n */\ngroup = "shop"\n'}, "build.gradle.kts", "a.md:10", "a.md:20"),
            ({**GRADLE, "gradle.properties": "# Fast.\nkotlin.code.style=official\n"}, "gradle.properties", "Fast", "Faster"),
            ({**SITE, "vitest.config.ts": "// Workers.\nexport default {}\n"}, "vitest.config.ts", "Workers", "Forks"),
            (PYTHON, "tests/conftest.py", "import pytest\n", "import pytest\n# Shared.\n"),
            (MIX, "mix.exs", "  use Mix.Project\n", "  use Mix.Project\n  # The shop.\n"),
            (XCODE, "Versions.xcconfig", "Bump for a release", "Bump for each release"),
        ]
        for files, path, old, new in cases:
            with self.subTest(path):
                root = self.repo(files)
                self.edit(root, path, old, new)
                self.assertEqual(self.scope(root), set())

    def test_a_comment_in_code_runs_only_what_reads_the_tree(self):
        root = self.repo({**WEB, "src/price.ts": "// Net.\n" + WEB["src/price.ts"]})
        self.edit(root, "src/price.ts", "Net.", "Gross.")
        self.assertEqual(self.scope(root), {"tree.test.ts"})
        self.edit(root, "src/price.ts", "return n", "return n + 0")
        self.assertEqual(self.scope(root), {"tree.test.ts", "price.test.ts"})

    def test_a_comment_that_is_an_instruction_counts(self):
        root = self.repo(SITE)
        self.edit(root, "src/price.ts", "  return n", "  // @ts-ignore\n  return n")
        self.assertIn("price.test.ts", self.scope(root))

    def test_what_a_package_says_about_itself_runs_nothing(self):
        root = self.repo(SITE)
        self.edit(root, "package.json", '{"scripts": {', '{"license": "MIT", "scripts": {"docs": "typedoc", ')
        self.assertEqual(self.scope(root), set())
        self.edit(root, "package.json", '"vitest run"', '"vitest run --pool forks"')
        self.assertEqual(self.scope(root), "all")

    def test_a_linter_s_settings_run_nothing(self):
        root = self.repo(PYTHON)
        self.edit(root, "pyproject.toml", "line-length = 100", "line-length = 120")
        self.assertEqual(self.scope(root), set())

    def test_a_nested_conftest_runs_the_tests_below_it(self):
        root = self.repo(PYTHON)
        self.edit(root, "tests/api/conftest.py", "import pytest\n", "import pytest\nX = 1\n")
        self.assertEqual(self.scope(root), {"test_api.py", "test_more.py"})
        self.edit(root, "tests/conftest.py", "import pytest\n", "import pytest\nX = 1\n")
        self.assertEqual(self.scope(root), "all")

    def test_everything_of_a_project_leaves_out_the_one_inside_it(self):
        """pytest goes into any folder, and the tests of the inner one import what only its own setup finds."""
        robot = {"tools/robot/pyproject.toml": "[project]\nname = \"robot\"\n", "tools/robot/robot.py": "X = 1\n",
                 "tools/robot/tests/test_robot.py": "import pytest\nfrom robot import X\n\n\ndef test_x():\n    assert X\n"}
        root = self.repo({**PYTHON, **robot})
        self.edit(root, "tests/conftest.py", "import pytest\n", "import pytest\nX = 1\n")
        self.edit(root, "tools/robot/pyproject.toml", "\"robot\"\n", "\"robot\"\ndependencies = [\"rich\"]\n")
        run = {p["root"]: p["test_commands"] for p in self.report(root)["projects"]}
        self.assertEqual(run, {"": [["python3", "-m", "pytest", "--ignore=tools/robot"]], "tools/robot": [["python3", "-m", "pytest"]]})

    def test_a_test_plan_runs_the_tests_it_adds_or_drops(self):
        root = self.repo(XCODE)
        self.edit(root, "Smoke.xctestplan", '"defaultTestExecutionTimeAllowance": 120', '"defaultTestExecutionTimeAllowance": 240')
        self.assertEqual(self.scope(root), set())
        self.edit(root, "Smoke.xctestplan", '"TapTests/testSlow()"', '"ListTests"')
        self.assertEqual(self.scope(root), {"TapTests.swift", "ListTests.swift"})
        self.edit(root, "Smoke.xctestplan", '"defaultOptions": {', '"defaultOptions": {"environmentVariableEntries": [{"key": "A", "value": "1"}], ')
        self.assertEqual(self.scope(root), "all")

    def test_how_much_memory_the_build_gets_runs_nothing(self):
        root = self.repo({**GRADLE, "gradle.properties": "org.gradle.jvmargs=-Xmx2g\n"})
        self.edit(root, "gradle.properties", "-Xmx2g", "-Xmx4g\norg.gradle.caching=true")
        self.assertEqual(self.scope(root), set())


class GradleScripts(Edits):
    CATALOG = ('[versions]\nktor = "3.0"\nkotlin = "2.0"\n\n[libraries]\nktor-core = { module = "io.ktor:core", version.ref = "ktor" }\n'
               'ktor-json = { module = "io.ktor:json", version.ref = "ktor" }\n\n[bundles]\nweb = [\n  "ktor-json",\n]\n\n'
               '[plugins]\nkotlin-jvm = { id = "org.jetbrains.kotlin.jvm", version.ref = "kotlin" }\n')

    def shop(self, **more):
        return self.repo({**GRADLE, "gradle/libs.versions.toml": self.CATALOG,
                          "build.gradle.kts": "plugins {\n    alias(libs.plugins.kotlin.jvm) apply false\n}\n",
                          "app/build.gradle.kts": 'plugins { id("com.android.application") }\ndependencies {\n    implementation(libs.bundles.web)\n    implementation(project(":core"))\n}\n', **more})

    def test_a_dependency_runs_the_modules_that_use_it(self):
        root = self.shop()
        self.edit(root, "gradle/libs.versions.toml", 'ktor = "3.0"', 'ktor = "3.1"')
        self.assertEqual(self.scope(root), {"ScreenTest.kt"})
        self.assertEqual(self.report(root)["projects"][0]["reason"], "gradle/libs.versions.toml changed")

    def test_a_plugin_every_module_gets_runs_everything(self):
        root = self.shop()
        self.edit(root, "gradle/libs.versions.toml", 'kotlin = "2.0"', 'kotlin = "2.1"')
        self.assertEqual(self.scope(root), "all")

    def test_an_entry_nothing_uses_runs_nothing(self):
        root = self.shop()
        self.edit(root, "gradle/libs.versions.toml", "[plugins]\n", '[plugins]\npitest = "info.solidsoft.pitest:1.19.0"\n')
        self.edit(root, "build.gradle.kts", "apply false\n", "apply false\n    alias(libs.plugins.pitest) apply false\n")
        self.assertEqual(self.scope(root), set())

    def test_a_task_no_test_depends_on_runs_nothing(self):
        before = ('import java.io.File\n\nval checkBoundaries by tasks.registering {\n    doLast {\n        println("a.md:10")\n    }\n}\n\n'
                  'subprojects {\n    tasks.matching { it.name == "check" }.configureEach { dependsOn(rootProject.tasks.named("checkBoundaries")) }\n}\n')
        root = self.repo({**GRADLE, "build.gradle.kts": before})
        self.edit(root, "build.gradle.kts", "a.md:10", "a.md:20")
        self.assertEqual(self.scope(root), set())
        self.edit(root, "build.gradle.kts", 'it.name == "check"', 'it.name == "test"')
        self.assertEqual(self.scope(root), "all")

    def test_a_task_a_test_depends_on_runs_everything(self):
        before = ('val fixtures by tasks.registering {\n    doLast {\n        println("a")\n    }\n}\n\n'
                  'subprojects {\n    tasks.withType<Test>().configureEach { dependsOn(rootProject.tasks.named("fixtures")) }\n}\n')
        root = self.repo({**GRADLE, "build.gradle.kts": before})
        self.edit(root, "build.gradle.kts", 'println("a")', 'println("b")')
        self.assertEqual(self.scope(root), "all")

    def test_a_value_the_modules_get_runs_everything(self):
        root = self.repo({**GRADLE, "build.gradle.kts": 'val target = "17"\n\nsubprojects {\n    jvm(target)\n}\n'})
        self.edit(root, "build.gradle.kts", '"17"', '"21"')
        self.assertEqual(self.scope(root), "all")

    def test_a_new_module_runs_its_own_tests(self):
        root = self.repo(GRADLE)
        self.edit(root, "settings.gradle.kts", '":app")', '":app", ":api")')
        self.write(root, {"api/build.gradle.kts": 'plugins { kotlin("jvm") }\ndependencies { implementation(project(":core")) }\n', "api/src/main/kotlin/api/Api.kt": "package api\n\nclass Api\n",
                          "api/src/test/kotlin/api/ApiTest.kt": "package api\n\nclass ApiTest {\n    @Test\n    fun x() { Api() }\n}\n"})
        self.assertEqual(self.scope(root), {"ApiTest.kt"})
        self.edit(root, "settings.gradle.kts", "include(", 'enableFeaturePreview("X")\ninclude(')
        self.assertEqual(self.scope(root), "all")


class Unreachable(Edits):
    """Code and data that nothing uses: no test can come by them, so running them all proves nothing."""

    def test_a_script_nothing_imports_runs_nothing(self):
        root = self.repo(SITE)
        self.write(root, {"scripts/prepare-history.ts": "export function prepare() {\n  return 1\n}\n"})
        self.assertNotEqual(self.scope(root), "all")
        self.assertNotIn("plain.test.ts", self.scope(root))
        self.assertIn("scripts/prepare-history.ts", self.report(root)["untested"])

    def test_code_something_imports_still_runs_its_module(self):
        root = self.repo({**SITE, "src/odd.ts": "export const odd = 1\n", "src/use.vue": "<script>\nimport { odd } from './odd'\n</script>\n"})
        self.edit(root, "src/odd.ts", "odd = 1", "odd = 3")
        self.assertEqual(self.scope(root), "all")

    def test_code_a_framework_finds_still_runs_its_module(self):
        path = "core/src/main/kotlin/shop/Endpoint.kt"
        root = self.repo({**GRADLE, path: "package shop\n\n@RestController\nclass Endpoint {\n    fun get() = 1\n}\n"})
        self.edit(root, path, "get() = 1", "get() = 2")
        self.assertIn("OtherTest.kt", self.scope(root))

    def test_kotlin_outside_every_source_set_runs_nothing(self):
        path = ".evidence/probe/BoundaryA.kt"
        root = self.repo({**GRADLE, path: "class BoundaryA\n"})
        self.write(root, {path: "class BoundaryA { val x = 1 }\n"})
        self.assertEqual(self.scope(root), set())

    def test_data_outside_an_app_s_folders_is_not_in_it(self):
        root = self.repo({**XCODE, "tools/brand/catalog.sha256.json": "{}\n", "Shop/vehicles.json": "[]\n"})
        self.write(root, {"tools/brand/catalog.sha256.json": '{"a": 1}\n'})
        self.assertEqual(self.scope(root), set())
        self.write(root, {"Shop/vehicles.json": "[1]\n"})
        self.assertEqual(self.scope(root), "all")

    def test_a_licence_runs_nothing(self):
        for name in ("OFL-inter.txt", "LICENSE-APACHE", "COPYING"):
            with self.subTest(name):
                root = self.repo({**SITE, f"src/fonts/{name}": "a\n"})
                self.write(root, {f"src/fonts/{name}": "b\n"})
                self.assertEqual(self.scope(root), set())


class Casts(Edits):
    """`x as Y` renames only in an import. Elsewhere it is a cast, and says nothing about who calls `x`."""

    def test_a_cast_is_not_another_name(self):
        swift = {**XCODE, "Shop/Tally.swift": "struct Tally {\n    func count() -> Int { 1 }\n}\n",
                 "Shop/Codec.swift": "struct Codec {\n    let n = value.count as Int\n    func read() -> Int { 2 }\n}\n",
                 "ShopTests/TallyTests.swift": "import XCTest\nfinal class TallyTests: XCTestCase {\n    func testIt() { _ = Tally().count() }\n}\n",
                 "ShopTests/CodecTests.swift": "import XCTest\nfinal class CodecTests: XCTestCase {\n    func testIt() { _ = Codec().read() }\n}\n"}
        root = self.repo(swift)
        self.edit(root, "Shop/Tally.swift", "{ 1 }", "{ 2 }")
        self.assertEqual(self.scope(root), {"TallyTests.swift"})
        kotlin = {**GRADLE, "core/src/main/kotlin/shop/Codec.kt": "package shop\n\nobject Codec {\n    val n = Clock.now() as Any\n    fun now(): Any = rounded as Any\n    fun read(): Any = 2\n}\n",
                  "core/src/test/kotlin/shop/CodecTest.kt": "package shop\n\nclass CodecTest {\n    @Test\n    fun reads() {\n        Codec.read()\n    }\n}\n"}
        root = self.repo(kotlin)
        self.edit(root, "core/src/main/kotlin/shop/Money.kt", "return 1", "return 2")
        self.assertEqual(self.scope(root), {"BillTest.kt"})
        web = {**SITE, "src/codec.ts": "const total = price as unknown\nexport function read(): unknown {\n  return total\n}\n",
               "src/codec.test.ts": "import { read } from './codec'\nit('x', () => { read() })\n"}
        root = self.repo(web)
        self.edit(root, "src/price.ts", "return n", "return n + 0")
        self.assertEqual(self.scope(root), {"price.test.ts"})


class Names(Edits):
    """A name counts where it can mean the changed code, and not where it can only be another's."""

    def test_a_package_s_module_is_not_the_file_of_that_name(self):
        root = self.repo({**SITE, "package.json": json.dumps({"scripts": {"test": "vitest run"}, "dependencies": {"next": "16"}, "devDependencies": {"vitest": "1"}}),
                          "src/lib/navigation.ts": "export const x = 1\n", "src/lib/index.ts": "export * from './navigation'\n",
                          "src/pkg.test.ts": "vi.mock('next/navigation')\nit('x', () => {})\n",
                          "src/other/navigation.ts": "export const y = 1\n", "src/other/near.test.ts": "import { y } from './navigation'\nit('x', () => {})\n",
                          "src/alias.test.ts": "import { x } from '@/lib/navigation'\nit('x', () => {})\n",
                          "src/other/far.test.ts": "vi.mock('../lib/navigation.js')\nit('x', () => {})\n",
                          "src/space.test.ts": "vi.mock('@acme/web/navigation')\nit('x', () => {})\n",
                          "src/base.test.ts": "vi.mock('src/lib/navigation')\nit('x', () => {})\n"})
        self.edit(root, "src/lib/navigation.ts", "x = 1", "x = 2")
        self.assertEqual(self.scope(root), {"alias.test.ts", "far.test.ts", "space.test.ts", "base.test.ts"})

    def test_a_nested_type_counts_with_the_one_it_is_in(self):
        test = "import XCTest\nfinal class {0}: XCTestCase {{\n    func testIt() {{ _ = {1} }}\n}}\n"
        root = self.repo({**XCODE, "Shop/Order.swift": "struct Order {\n    let id = 1\n\n    enum CodingKeys: String {\n        case id\n    }\n}\n",
                          "ShopTests/OwnTests.swift": test.format("OwnTests", "CodingKeys.other"),
                          "ShopTests/OrderTests.swift": test.format("OrderTests", "Order.CodingKeys.id")})
        self.edit(root, "Shop/Order.swift", "case id", "case id = \"ID\"")
        self.assertEqual(self.scope(root), {"OrderTests.swift"})

    def test_a_type_counts_where_its_package_does(self):
        test = "package {0}\n\n{1}\n\nclass {2} {{\n    @Test\n    fun x() {{ Pair(1, 2) }}\n}}\n"
        root = self.repo({**GRADLE, "core/src/main/kotlin/shop/Pair.kt": "package shop.model\n\nclass Pair(val a: Int, val b: Int) {\n    val sum = a\n}\n",
                          "core/src/test/kotlin/shop/StdTest.kt": test.format("shop.other", "", "StdTest"),
                          "core/src/test/kotlin/shop/ImportTest.kt": test.format("shop.other", "import shop.model.Pair", "ImportTest"),
                          "core/src/test/kotlin/shop/StarTest.kt": test.format("shop.other", "import shop.model.*", "StarTest"),
                          "core/src/test/kotlin/shop/BesideTest.kt": test.format("shop.model", "", "BesideTest")})
        self.edit(root, "core/src/main/kotlin/shop/Pair.kt", "val sum = a", "val sum = a + b")
        self.assertEqual(self.scope(root), {"ImportTest.kt", "StarTest.kt", "BesideTest.kt"})

    def test_a_function_of_a_script_is_called_only_where_it_is_imported(self):
        root = self.repo({**SITE, "e2e/fixtures.ts": "export const test = base.extend({ a: 1 })\n",
                          "src/global.test.ts": "test('x', () => {})\n", "src/uses.test.ts": "import { test } from '../e2e/fixtures'\ntest('x', () => {})\n"})
        self.edit(root, "e2e/fixtures.ts", "a: 1", "a: 2")
        self.assertEqual(self.scope(root), {"uses.test.ts"})


PBX = """\
// !$*UTF8*$!
{
\tobjects = {
\t\tAA01 /* Exceptions for "ShopTests" folder */ = {
\t\t\tisa = PBXFileSystemSynchronizedBuildFileExceptionSet;
\t\t\tmembershipExceptions = (
\t\t\t\tInfo.plist,
\t\t\t);
\t\t};
\t\tAA10 /* ShopTests */ = {
\t\t\tisa = PBXFileSystemSynchronizedRootGroup;
\t\t\texceptions = (
\t\t\t\tAA01 /* Exceptions for "ShopTests" folder */,
\t\t\t);
\t\t\tpath = ShopTests;
\t\t\tsourceTree = "<group>";
\t\t};
\t\tAA20 /* ShopUITests */ = {
\t\t\tisa = PBXFileSystemSynchronizedRootGroup;
\t\t\tpath = "Shop UI";
\t\t\tsourceTree = "<group>";
\t\t};
\t\tBB01 /* OldTests.swift in Sources */ = {isa = PBXBuildFile; fileRef = BB02 /* OldTests.swift */; };
\t\tCC10 /* Sources */ = {
\t\t\tisa = PBXSourcesBuildPhase;
\t\t\tfiles = (
\t\t\t\tBB01 /* OldTests.swift in Sources */,
\t\t\t);
\t\t};
\t\tDD10 /* StoreTests */ = {
\t\t\tisa = PBXNativeTarget;
\t\t\tbuildPhases = (
\t\t\t);
\t\t\tfileSystemSynchronizedGroups = (
\t\t\t\tAA10 /* ShopTests */,
\t\t\t);
\t\t\tname = StoreTests;
\t\t\tproductType = "com.apple.product-type.bundle.unit-test";
\t\t};
\t\tDD20 /* StoreUITests */ = {
\t\t\tisa = PBXNativeTarget;
\t\t\tfileSystemSynchronizedGroups = (
\t\t\t\tAA20 /* ShopUITests */,
\t\t\t);
\t\t\tname = "Store UITests";
\t\t\tproductType = "com.apple.product-type.bundle.ui-testing";
\t\t};
\t\tDD30 /* OldTests */ = {
\t\t\tisa = PBXNativeTarget;
\t\t\tbuildPhases = (
\t\t\t\tCC10 /* Sources */,
\t\t\t);
\t\t\tname = OldTests;
\t\t\tproductType = "com.apple.product-type.bundle.unit-test";
\t\t};
\t};
}
"""


class OnADevice(Edits):
    """Tests that Skyhook picks and names, and that only a device can run."""

    def test_an_xcode_test_is_named_as_xcodebuild_wants_it(self):
        call = "import XCTest\nfinal class {0}: XCTestCase {{\n    func testIt() {{ _ = Cart().total() }}\n}}\n"
        root = self.repo({**XCODE, "Shop.xcodeproj/project.pbxproj": PBX, "Shop UI/Taps/BuyUITests.swift": call.format("BuyUITests"),
                          "Old/OldTests.swift": call.format("OldTests"), "Loose/LooseTests.swift": call.format("LooseTests"),
                          "ShopTests/PairTests.swift": "import Testing\n@Suite struct PairTests {\n    @Test func a() { _ = Cart().total() }\n}\nstruct Helper {}\n"
                                                       "@Suite struct MoreTests {\n    @Test func a() {}\n}\n",
                          "ShopTests/FreeTests.swift": "import Testing\n@Test func free() { _ = Cart().total() }\n"})
        self.edit(root, "Shop/Cart.swift", "{ 1 }", "{ 2 }")
        [project] = self.report(root)["projects"]
        self.assertEqual({t["path"].rpartition("/")[2]: t.get("only") for t in project["tests"]}, {
            "BuyUITests.swift": ["Store UITests/BuyUITests"], "OldTests.swift": ["OldTests/OldTests"], "LooseTests.swift": [],
            "CartTests.swift": ["StoreTests/CartTests"], "PairTests.swift": ["StoreTests/PairTests", "StoreTests/MoreTests"], "FreeTests.swift": ["StoreTests"]})

    def test_device_tests_are_picked_when_asked_for(self):
        test = "package ui\n\n@RunWith(AndroidJUnit4::class)\nclass {0} {{\n    @Test\n    fun x() {{\n        {1}\n    }}\n}}\n"
        root = self.repo({**GRADLE, "app/src/main/kotlin/ui/Fmt.kt": "package ui\n\nobject Fmt {\n    fun sep() = 1\n}\n",
                          "app/src/androidTest/kotlin/ui/FmtTest.kt": test.format("FmtTest", "Fmt.sep()"), "app/src/androidTest/kotlin/ui/OtherTest.kt": test.format("OtherTest", "1"),
                          "app/src/androidTest/kotlin/ui/MoreTest.kt": test.format("MoreTest", "1"), "app/src/androidTest/kotlin/ui/LastTest.kt": test.format("LastTest", "1")})
        self.edit(root, "app/src/main/kotlin/ui/Fmt.kt", "= 1", "= 2")
        self.assertEqual({p["tool"] for p in self.report(root)["projects"]}, {"gradle"})
        [project] = self.report(root, "--tool", "android")["projects"]
        self.assertEqual((project["tool"], project["scope"], project["test_commands"]), ("android", "tests", [
            ["./gradlew", ":app:connectedDebugAndroidTest", "-Pandroid.testInstrumentationRunnerArguments.class=ui.FmtTest", "--continue"]]))
        self.assertEqual(project["build_commands"], [], "running them compiles them")
        self.edit(root, "app/build.gradle.kts", "plugins {", "dependencies { implementation(\"a:b:1\") }\nplugins {")
        [project] = self.report(root, "--tool", "android")["projects"]
        self.assertEqual(project["test_commands"], [["./gradlew", ":app:connectedDebugAndroidTest", "--continue"]])

    def test_a_changed_device_test_is_no_untested_code(self):
        root = self.repo({**GRADLE, "app/src/androidTest/kotlin/ui/Robot.kt": "package ui\n\nclass Robot {\n    fun tap() = 1\n}\n"})
        self.edit(root, "app/src/androidTest/kotlin/ui/Robot.kt", "= 1", "= 2")
        self.edit(root, "app/src/androidTest/kotlin/ui/TapTest.kt", "Screen()", "Screen(); Robot().tap()")
        report = self.report(root)
        self.assertEqual((self.scope(root), report["untested"]), (set(), []))
        self.assertIn(":app:compileDebugAndroidTestSources", report["projects"][0]["build_commands"][0])

    def test_a_multiplatform_library_has_its_own_name_for_the_task(self):
        root = self.repo({**GRADLE, "ui/build.gradle.kts": "kotlin {\n    androidLibrary {\n        withDeviceTest {}\n    }\n}\n", "settings.gradle.kts": 'include(":core", ":app", ":ui")\n',
                          "ui/src/androidDeviceTest/kotlin/u/ATest.kt": "package u\n\nclass ATest {\n    @Test\n    fun x() {}\n}\n"})
        self.edit(root, "ui/src/androidDeviceTest/kotlin/u/ATest.kt", "fun x", "fun y")
        [project] = self.report(root, "--tool", "android")["projects"]
        self.assertEqual(project["test_commands"], [["./gradlew", ":ui:connectedAndroidDeviceTest", "--continue"]])


GO = {
    ".gitignore": ".skyhook/\n",
    "go.mod": "module example.com/ranch\n\ngo 1.23\n",
    "main.go": 'package main\n\nimport (\n\t"fmt"\n\n\t"example.com/ranch/internal/pool"\n)\n\nfunc main() {\n\tfmt.Println(pool.Size())\n}\n',
    "main_test.go": "package main\n\nimport \"testing\"\n\nfunc TestMain1(t *testing.T) { main() }\n",
    "internal/pool/pool.go": "package pool\n\n// Size is how many there are.\nfunc Size() int {\n\treturn 1\n}\n",
    "internal/pool/pool_test.go": "package pool\n\nimport \"testing\"\n\nfunc TestSize(t *testing.T) { Size() }\n",
    "internal/ssh/ssh.go": "package ssh\n\nfunc Dial() int {\n\treturn 1\n}\n",
    "internal/ssh/ssh_test.go": "package ssh\n\nimport \"testing\"\n\nfunc TestDial(t *testing.T) { Dial() }\n",
    "internal/ssh/testdata/key.txt": "one\n",
    "internal/web/web.go": "package web\n\nfunc Page() int {\n\treturn 1\n}\n",
}


class Go(Edits):
    def commands(self, root):
        return [c for p in self.report(root)["projects"] for c in p["test_commands"]]

    def test_the_changed_package_and_those_that_import_it(self):
        root = self.repo(GO)
        self.edit(root, "internal/pool/pool.go", "return 1", "return 2")
        self.assertEqual(self.commands(root), [["go", "test", ".", "./internal/pool"]])
        root = self.repo(GO)
        self.edit(root, "internal/ssh/ssh.go", "return 1", "return 2")
        self.assertEqual(self.commands(root), [["go", "test", "./internal/ssh"]])
        self.assertEqual(self.builds(root), [], "the tests compile it")

    def test_data_beside_a_test_is_its_input(self):
        root = self.repo(GO)
        self.write(root, {"internal/ssh/testdata/key.txt": "two\n"})
        self.assertEqual(self.commands(root), [["go", "test", "./internal/ssh"]])

    def test_a_dependency_concerns_everything_and_a_comment_nothing(self):
        root = self.repo(GO)
        self.edit(root, "go.mod", "go 1.23\n", "go 1.23\n\nrequire example.com/x v1.0.0\n")
        self.assertEqual(self.commands(root), [["go", "test", "./..."]])
        root = self.repo(GO)
        self.edit(root, "internal/pool/pool.go", "// Size is how many there are.", "// Size says how many there are.")
        self.assertEqual(self.report(root)["projects"], [])

    def test_a_package_without_tests_is_built_and_reported(self):
        root = self.repo(GO)
        self.edit(root, "internal/web/web.go", "return 1", "return 2")
        self.assertEqual((self.commands(root), self.builds(root), self.report(root)["untested"]), ([], [["go", "vet", "./internal/web"]], ["internal/web/web.go"]))


class Leftovers(Edits):
    def test_a_workflow_that_no_change_starts(self):
        text = WORKFLOW.replace("on:\n  pull_request:\n", "on:\n  workflow_dispatch:\n  schedule:\n    - cron: '0 1 * * *'\n")
        root = self.repo({**SITE, ".github/workflows/calibrate.yml": text})
        self.edit(root, ".github/workflows/calibrate.yml", "node-version: 22", "node-version: 24")
        self.assertEqual(self.scope(root), set())
        for on in ("on: push\n", "on: [push, workflow_dispatch]\n", "on:\n  merge_group:\n", "on:\n  workflow_call:\n", '"on":\n  pull_request:\n'):
            root = self.repo({**SITE, ".github/workflows/ci.yml": WORKFLOW.replace("on:\n  pull_request:\n", on)})
            self.edit(root, ".github/workflows/ci.yml", "node-version: 22", "node-version: 24")
            self.assertEqual(self.scope(root), "all", on)

    def test_a_source_folder_named_by_another_module_is_not_everyone_s(self):
        root = self.repo({**GRADLE, "app/build.gradle.kts": GRADLE["app/build.gradle.kts"] + 'sourceSets { getByName("test") { java.srcDir("../shared/fakes") } }\n',
                          "evidence/Proof.kt": "package proof\n\nfun proof() = 1\n", "shared/fakes/Fake.kt": "package fakes\n\nfun fake() = 1\n"})
        self.edit(root, "evidence/Proof.kt", "= 1", "= 2")
        self.assertEqual(self.scope(root), set())
        self.edit(root, "shared/fakes/Fake.kt", "= 1", "= 2")
        self.assertEqual(self.scope(root), "all")

    def test_a_python_module_s_own_version(self):
        root = self.repo({**PYTHON, "shop/__init__.py": '"""Shop."""\n__version__ = "1.0.0"\n', "shop/b.py": "def b():\n    return 1\n",
                          "tests/test_version.py": "import shop\n\n\ndef test_version():\n    assert shop.__version__\n"})
        self.edit(root, "shop/__init__.py", "1.0.0", "1.1.0")
        self.assertEqual(self.scope(root), {"test_version.py"})
        self.edit(root, "shop/__init__.py", '"""Shop."""\n', '"""Shop."""\nimport os\n')
        self.assertEqual(self.scope(root), "all")

    def test_a_dependency_of_a_shared_script_concerns_the_modules_that_apply_it(self):
        root = self.repo({**GRADLE, "gradle/libs.versions.toml": '[versions]\nkover = "0.9.0"\n\n[libraries]\nkover = { module = "org:kover", version.ref = "kover" }\n',
                          "gradle/coverage.gradle.kts": "dependencies { add(\"kover\", libs.kover) }\n",
                          "app/build.gradle.kts": GRADLE["app/build.gradle.kts"] + 'dependencies { implementation(project(":core")) }\napply(from = "../gradle/coverage.gradle.kts")\n'})
        self.edit(root, "gradle/libs.versions.toml", 'kover = "0.9.0"', 'kover = "0.9.1"')
        report = self.report(root)["projects"][0]
        self.assertEqual({t["path"].split("/")[0] for t in report["tests"]}, {"app"})

    def test_a_folder_called_fastlane_is_not_a_lane(self):
        text = WORKFLOW.replace("npm test", "git diff --name-only | grep -E '^fastlane/' && ./lint.sh")
        root = self.repo({**XCODE, ".github/workflows/ci.yml": text, ".github/workflows/lane.yml": WORKFLOW.replace("npm test", "bundle exec fastlane tests")})
        self.edit(root, ".github/workflows/ci.yml", "./lint.sh\n", "./lint.sh now\n")
        self.assertEqual(self.scope(root), set())
        self.edit(root, ".github/workflows/lane.yml", "fastlane tests", "fastlane test_all")
        self.assertEqual(self.scope(root), "all")


class Holding(Edits):
    def test_what_holds_a_changed_type_changes_with_it(self):
        test = "package shop\n\nclass {0} {{\n    @Test\n    fun x() {{\n        {1}\n    }}\n}}\n"
        root = self.repo({**GRADLE, "core/src/main/kotlin/shop/Model.kt": "package shop\n\nclass Model : Process {\n    override val start = matrix {\n        put(1)\n    }\n}\n",
                          "core/src/main/kotlin/shop/Estimator.kt": "package shop\n\nclass Estimator {\n    private val filter = Filter(Model())\n\n    fun tick(): Int {\n        return filter.next()\n    }\n}\n",
                          "core/src/main/kotlin/shop/Named.kt": "package shop\n\nclass Named {\n    fun of(m: Model): Int {\n        return 1\n    }\n}\n",
                          "core/src/test/kotlin/shop/EstimatorTest.kt": test.format("EstimatorTest", "Estimator().tick()"),
                          "core/src/test/kotlin/shop/NamedTest.kt": test.format("NamedTest", "Named().of(any())")})
        self.edit(root, "core/src/main/kotlin/shop/Model.kt", "put(1)", "put(2)")
        self.assertEqual(self.scope(root), {"EstimatorTest.kt"})


class BeforeTheTests(Edits):
    ACTION = "name: Framework\nruns:\n  using: composite\n  steps:\n    - shell: bash\n      run: git -C vendor checkout \"$(cat framework.ref)\"\n    - uses: actions/cache@v4\n"
    FILES = {**SITE, "framework.ref": "aaa\n", "lint.conf": "a\n", "other/framework.ref": "a\n", ".github/actions/framework/action.yml": ACTION,
             ".github/workflows/ci.yml": WORKFLOW.replace("      - uses: actions/setup-node@v4", "      - uses: ./.github/actions/framework\n      - uses: actions/setup-node@v4")
             .replace("./lint.sh", "./lint.sh lint.conf")}

    def after(self, path, old, new):
        root = self.repo(self.FILES)
        self.edit(root, path, old, new)
        return self.scope(root)

    def test_a_file_that_a_job_reads_before_it_runs_the_tests(self):
        self.assertEqual(self.after("framework.ref", "aaa", "bbb"), "all")
        self.assertEqual(self.after("lint.conf", "a", "b"), set(), "no test comes after it")
        root = self.repo({**self.FILES, ".github/actions/framework/action.yml": self.ACTION.replace("cat framework.ref", "cat ${{ github.workspace }}/framework.ref")})
        self.edit(root, "framework.ref", "aaa", "bbb")
        self.assertEqual(self.scope(root), "all")
        self.assertEqual(self.after("other/framework.ref", "a", "b"), set(), "another file of that name")

    def test_a_local_action_that_comes_before_the_tests(self):
        action = ".github/actions/framework/action.yml"
        self.assertEqual(self.after(action, "checkout", "checkout --force"), "all")
        self.assertEqual(self.after(action, "actions/cache@v4", "actions/cache@v5"), set())
        self.assertEqual(self.after(action, "name: Framework", "name: The framework"), set())

    def test_a_job_that_leaves_the_choice_to_skyhook(self):
        for run in ("- run: skyhook affected --run", "- uses: acme/ci/affected@v1"):
            text = WORKFLOW.replace("      - name: Test\n        run: |\n          # quietly\n          npm test\n", f"      {run}\n")
            self.assertIn(run, text)
            for old, new in (("node-version: 22", "node-version: 24"), ("TZ: UTC", "TZ: CET"), (run, run + " --tool node" if "run:" in run else run + "\n        with:\n          through: nice")):
                root = self.repo({**SITE, ".github/workflows/ci.yml": text})
                self.edit(root, ".github/workflows/ci.yml", old, new)
                self.assertEqual(self.scope(root), "all", new)


class Nearest(Edits):
    KOTLIN = "package {0}\n\n{1} {2} {{\n    {3}\n}}\n"

    def big(self, extra, tests=60):
        """A module with far more tests than the ones near the change."""
        many = {f"core/src/test/kotlin/shop/more/M{n}Test.kt": self.KOTLIN.format("shop.more", "class", f"M{n}Test", "@Test\n    fun x() {}") for n in range(tests)}
        return self.repo({**GRADLE, **many, **extra})

    def test_code_that_no_test_reaches_runs_the_tests_beside_it(self):
        code = "core/src/main/kotlin/shop/billing/plan/Lonely.kt"
        near = {f"core/src/test/kotlin/shop/billing/{where}/{name}.kt": self.KOTLIN.format(f"shop.billing.{where}", "class", name, "@Test\n    fun x() {}")
                for where, name in (("plan", "PlanTest"), ("card", "CardTest"))}
        root = self.big({code: self.KOTLIN.format("shop.billing.plan", "object", "Lonely", "fun x() = 1"), **near})
        self.edit(root, code, "= 1", "= 2")
        report = self.report(root)
        self.assertEqual(self.scope(root), {"PlanTest.kt"})
        self.assertEqual(report["untested"], [code], "it still says so")
        self.assertIn("nearest", report["projects"][0]["tests"][0]["why"])
        root = self.big({code: self.KOTLIN.format("shop.billing.plan", "object", "Lonely", "fun x() = 1"),
                         "core/src/test/kotlin/shop/billing/card/CardTest.kt": near["core/src/test/kotlin/shop/billing/card/CardTest.kt"]})
        self.edit(root, code, "= 1", "= 2")
        self.assertEqual(self.scope(root), {"CardTest.kt"}, "the closest folder that has any")

    def test_code_with_nothing_beside_it_is_built_and_reported(self):
        code = "core/src/main/kotlin/boot/Start.kt"
        root = self.big({code: self.KOTLIN.format("boot", "object", "Start", "fun x() = 1")})
        self.edit(root, code, "= 1", "= 2")
        self.assertEqual((self.scope(root), self.report(root)["untested"]), (set(), [code]))
        self.assertIn(":core:testClasses", self.builds(root)[0])

    def test_a_small_module_runs_whole(self):
        code = "core/src/main/kotlin/boot/Start.kt"
        root = self.big({code: self.KOTLIN.format("boot", "object", "Start", "fun x() = 1")}, tests=5)
        self.edit(root, code, "= 1", "= 2")
        self.assertEqual(len(self.scope(root)), 9)


class Resources(Edits):
    FILES = {**GRADLE, "core/build.gradle.kts": 'plugins { id("com.android.library") }\n',
             "core/src/main/kotlin/shop/Clock.kt": GRADLE["core/src/main/kotlin/shop/Clock.kt"].replace("return 5", "return R.drawable.ic_clock"),
             "core/src/main/kotlin/shop/Money.kt": GRADLE["core/src/main/kotlin/shop/Money.kt"].replace("return 1", "return R.string.price_label"),
             "core/src/main/res/drawable/ic_clock.xml": "<vector>1</vector>\n", "core/src/main/res/drawable-night/ic_other.xml": "<vector>1</vector>\n",
             "core/src/main/res/values/strings.xml": '<resources>\n    <string name="price_label">Price</string>\n    <string name="unused">x</string>\n</resources>\n'}

    def after(self, path, old, new):
        root = self.repo(self.FILES)
        self.edit(root, path, old, new)
        return self.scope(root)

    def test_an_android_resource_picks_the_tests_of_the_code_that_uses_it(self):
        self.assertEqual(self.after("core/src/main/res/drawable/ic_clock.xml", "1", "2"), {"ClockTest.kt"})
        self.assertEqual(self.after("core/src/main/res/values/strings.xml", ">Price<", ">Cost<"), {"BillTest.kt"})
        self.assertEqual(self.after("core/src/main/res/values/strings.xml", ">x<", ">y<"), set())
        self.assertEqual(self.after("core/src/main/res/drawable-night/ic_other.xml", "1", "2"), set())

    def test_a_file_for_git_or_an_editor_is_no_input(self):
        for name in (".gitignore", ".gitattributes", ".editorconfig"):
            root = self.repo({**GRADLE, f"core/src/main/resources/{name}": "a\n"})
            self.write(root, {f"core/src/main/resources/{name}": "b\n"})
            self.assertEqual(self.scope(root), set(), name)

    def test_the_data_of_a_project_inside_another_is_its_own(self):
        root = self.repo({**PYTHON, "web/tool.py": "x = 1\n", "web/package.json": SITE["package.json"], "web/src/page.html": "a\n", "web/src/a.test.ts": "it('x', () => {})\n"})
        self.write(root, {"web/src/page.html": "b\n"})
        self.assertEqual({p["tool"] for p in self.report(root)["projects"] if p["tests"]}, {"node"})


class Packages(Edits):
    def test_a_package_s_manifest_concerns_the_tests_that_import_it(self):
        test = "import XCTest\nimport {0}\nfinal class {1}: XCTestCase {{\n    func testIt() {{}}\n}}\n"
        manifest = '// swift-tools-version: 6.0\nlet package = Package(name: "{0}", dependencies: [{1}], targets: [.target(name: "{0}")])\n'
        root = self.repo({**XCODE, "Packages/Net/Package.swift": manifest.format("Net", '.package(url: "https://x.dev/a", from: "1.0.0")'),
                          "Packages/Net/Sources/Net/Net.swift": "public struct Net {}\n",
                          "Packages/Sync/Package.swift": manifest.format("Sync", '.package(path: "../Net")'), "Packages/Sync/Sources/Sync/Sync.swift": "import Net\n",
                          "Packages/Art/Package.swift": manifest.format("Art", ""), "Packages/Art/Sources/Art/Art.swift": "public struct Art {}\n",
                          "ShopTests/NetTests.swift": test.format("Net", "NetTests"), "ShopTests/SyncTests.swift": test.format("Sync", "SyncTests"),
                          "ShopTests/ArtTests.swift": test.format("Art", "ArtTests")})
        self.edit(root, "Packages/Net/Package.swift", "1.0.0", "1.0.1")
        self.assertEqual(self.scope(root), {"NetTests.swift", "SyncTests.swift"})
        self.write(root, {"Shop/Cart.swift": "import Net\n" + XCODE["Shop/Cart.swift"]})
        git(root, "add", "Shop")
        git(root, "commit", "-qm", "x")
        self.assertEqual(self.scope(root), {"NetTests.swift", "SyncTests.swift", "CartTests.swift"}, "through the app's code that imports it")

    def test_a_dependency_that_moved_concerns_the_packages_that_name_it(self):
        pins = lambda **versions: json.dumps({"originHash": str(versions), "version": 3, "pins": [
            {"identity": name, "location": f"https://x.dev/{name}", "state": {"version": version}} for name, version in versions.items()]}, indent=2)
        resolved = "Shop.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
        root = self.repo({**XCODE, resolved: pins(alpha="1.0.0", beta="1.0.0"),
                          "Packages/Net/Package.swift": 'let package = Package(name: "Net", dependencies: [.package(url: "https://x.dev/alpha.git", from: "1.0.0")], targets: [.target(name: "Net")])\n',
                          "ShopTests/NetTests.swift": "import XCTest\nimport Net\nfinal class NetTests: XCTestCase {\n    func testIt() {}\n}\n"})
        self.write(root, {resolved: pins(alpha="1.0.1", beta="1.0.0")})
        self.assertEqual(self.scope(root), {"NetTests.swift"})
        self.write(root, {resolved: pins(alpha="1.0.0", beta="1.0.1")})
        self.assertEqual(self.scope(root), "all", "nothing says who uses it")


class Browser(Edits):
    def test_a_spec_that_gets_playwright_from_its_fixtures(self):
        root = self.repo({**SITE, "live/fixtures.ts": "import { test as base, expect } from '@playwright/test'\nexport const test = base.extend({})\nexport { expect }\n",
                          "live/tap.spec.ts": "import { expect, test } from './fixtures'\ntest('x', async ({ page }) => {})\n",
                          "src/own.spec.ts": "import { setup } from './setup'\nit('x', () => { setup() })\n", "src/setup.ts": "export function setup() {}\n"})
        self.edit(root, "live/tap.spec.ts", "'x'", "'y'")
        self.edit(root, "src/own.spec.ts", "'x'", "'y'")
        self.assertEqual(self.scope(root), {"own.spec.ts"})


class Tags(Edits):
    def test_a_workflow_for_a_release_tag(self):
        text = WORKFLOW.replace("  pull_request:\n", "  push:\n    tags: ['v*']\n  workflow_dispatch:\n")
        root = self.repo(SITE)
        self.write(root, {".github/workflows/release.yml": text})
        self.assertEqual(self.scope(root), set())
        self.write(root, {".github/workflows/release.yml": text.replace("    tags: ['v*']\n", "    tags: ['v*']\n    branches: [main]\n")})
        self.assertEqual(self.scope(root), "all")


class Routes(Edits):
    def test_a_test_that_calls_the_route_reaches_its_handler(self):
        test = "package shop\n\nclass {0} {{\n    @Test\n    fun x() {{\n        mockMvc.perform({1})\n    }}\n}}\n"
        root = self.repo({**GRADLE, "core/src/main/kotlin/shop/BillController.kt":
                          'package shop\n\n@RestController\n@RequestMapping("/api/bills")\nclass BillController(val x: Any) {\n    @GetMapping("/{id}")\n    fun one(id: Int): Int {\n        return Clock.now()\n    }\n\n'
                          '    @PostMapping("/{id}")\n    fun save(id: Int): Int {\n        return 1\n    }\n}\n',
                          "core/src/test/kotlin/shop/ReadApiTest.kt": test.format("ReadApiTest", 'get("/api/bills/7")'),
                          "core/src/test/kotlin/shop/SaveApiTest.kt": test.format("SaveApiTest", 'post("/api/bills/7")'),
                          "core/src/test/kotlin/shop/ListApiTest.kt": test.format("ListApiTest", 'get("/api/clients/7")')})
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        self.assertEqual(self.scope(root), {"ClockTest.kt", "ReadApiTest.kt"})
        self.assertIn("requests GET /api/bills/7, which reaches now", {t["path"].rpartition("/")[2]: t["why"] for t in self.report(root)["projects"][0]["tests"]}["ReadApiTest.kt"])

    def test_a_phoenix_page_and_controller(self):
        test = 'defmodule ShopWeb.{0} do\n  use ShopWeb.ConnCase\n  test "x", %{{conn: conn}} do\n    {1}\n  end\nend\n'
        root = self.repo({**MIX, "lib/shop_web/router.ex": 'defmodule ShopWeb.Router do\n  use Phoenix.Router\n\n  scope "/", ShopWeb do\n    pipe_through :browser\n    live "/", HomeLive\n    live "/carts/:id", CartLive, :show\n'
                          '    get "/api/bills", BillController, :index\n  end\nend\n',
                          "lib/shop_web/cart_live.ex": 'defmodule ShopWeb.CartLive do\n  use ShopWeb, :live_view\n\n  def render(assigns) do\n    1\n  end\nend\n',
                          "lib/shop_web/bill_controller.ex": 'defmodule ShopWeb.BillController do\n  def index(conn, _) do\n    1\n  end\nend\n',
                          "test/shop_web/cart_page_test.exs": test.format("CartPageTest", '{:ok, _, _} = live(conn, ~p"/carts/#{7}?tab=a")'),
                          "test/shop_web/home_page_test.exs": test.format("HomePageTest", '{:ok, _, _} = live(conn, "/")'),
                          "test/shop_web/bills_test.exs": test.format("BillsTest", 'conn |> get("/api/bills") |> json_response(200)')})
        self.edit(root, "lib/shop_web/cart_live.ex", "    1\n", "    2\n")
        self.assertEqual(self.scope(root), {"cart_page_test.exs"})
        self.write(root, {"lib/shop_web/home_live.ex": 'defmodule ShopWeb.HomeLive do\n  def render(assigns) do\n    1\n  end\nend\n'})
        self.assertEqual(self.scope(root), {"cart_page_test.exs", "home_page_test.exs"})
        git(root, "add", "lib")
        git(root, "commit", "-qm", "home")
        git(root, "branch", "-f", "main")
        self.edit(root, "lib/shop_web/cart_live.ex", "    2\n", "    3\n")
        self.edit(root, "lib/shop_web/bill_controller.ex", "    1\n", "    2\n")
        self.assertEqual(self.scope(root), {"cart_page_test.exs", "bills_test.exs"})


class Tables(Edits):
    def test_a_migration_picks_the_tests_of_the_code_that_uses_its_tables(self):
        entity = 'package shop\n\n@Entity\n@Table(\n    name = "price_rows",\n)\nclass PriceRow {\n    val price = 1\n}\n'
        many = {f"core/src/test/kotlin/shop/more/M{n}Test.kt": f"package shop.more\n\nclass M{n}Test {{\n    @Test\n    fun x() {{}}\n}}\n" for n in range(60)}
        files = {**GRADLE, **many, "core/src/main/kotlin/shop/PriceRow.kt": entity,
                 "core/src/main/kotlin/shop/Clock.kt": GRADLE["core/src/main/kotlin/shop/Clock.kt"].replace("return 5", 'return query("select 1 from open_hours h")'),
                 "core/src/test/kotlin/shop/PriceTest.kt": "package shop\n\nclass PriceTest {\n    @Test\n    fun x() {\n        PriceRow()\n    }\n}\n",
                 "core/src/test/kotlin/shop/SchemaMigrationTest.kt": "package shop\n\nclass SchemaMigrationTest {\n    @Test\n    fun x() {}\n}\n"}
        for sql, picked in {"ALTER TABLE price_rows ADD COLUMN x int;": {"PriceTest.kt"},
                            "create index if not exists i on public.open_hours (day);": {"ClockTest.kt"},
                            "insert into price_rows values (1); delete from open_hours;": {"PriceTest.kt", "ClockTest.kt"}}.items():
            root = self.repo(files)
            self.write(root, {"core/src/main/resources/db/V2__b.sql": f"-- {sql}\n{sql}\n"})
            self.assertEqual(self.scope(root), picked, sql)
        root = self.repo(files)
        self.write(root, {"core/src/main/resources/db/V2__b.sql": "create table nobody_yet (id int);\n"})
        self.assertEqual(self.scope(root), {"SchemaMigrationTest.kt"}, "the tests of the migrations stand for it")


class Screens(Edits):
    """A UI test calls none of the app's code: what it looks for on the screen leads to it."""

    VIEW = "import SwiftUI\n\nstruct {0}: View {{\n    var body: some View {{\n        {1}\n    }}\n}}\n"
    TEST = "import XCTest\n\nfinal class {0}: XCTestCase {{\n    func testIt() {{\n        let app = XCUIApplication()\n        {1}\n    }}\n}}\n"
    APP = {**XCODE, "Shop/PayView.swift": VIEW.format("PayView", 'Button("Pay") { pay() }.accessibilityIdentifier("pay.confirm")'),
           "Shop/Badge.swift": VIEW.format("Badge", "Text(Rates.label())"),
           "Shop/Rates.swift": 'enum Rates {\n    static func label() -> String {\n        return "a"\n    }\n}\n',
           "Shop/HomeView.swift": VIEW.format("HomeView", 'VStack { Badge(); Text("Hello").accessibilityIdentifier("home.title") }'),
           "Shop/RowView.swift": VIEW.format("RowView", 'Text(name).accessibilityIdentifier("history.row.\\(id)")'),
           "Shop/OddView.swift": VIEW.format("OddView", 'Text("x").accessibilityIdentifier("odd.x")'),
           "ShopUITests/Robot.swift": 'import XCTest\n\nfunc confirmPay(_ app: XCUIApplication) {\n    app.buttons["pay.confirm"].tap()\n}\n',
           "ShopUITests/PayUITests.swift": TEST.format("PayUITests", "confirmPay(app)"),
           "ShopUITests/HomeUITests.swift": TEST.format("HomeUITests", 'XCTAssert(app.staticTexts["home.title"].exists)'),
           "ShopUITests/HistoryUITests.swift": TEST.format("HistoryUITests", 'app.cells["history.row.7"].tap()'),
           "ShopUITests/OtherUITests.swift": TEST.format("OtherUITests", 'app.buttons["other"].tap()')}

    def after(self, path, old, new, files=None):
        root = self.repo({**self.APP, **(files or {})})
        self.edit(root, path, old, new)
        return self.scope(root), self.report(root)

    def test_what_a_changed_view_shows(self):
        picked, report = self.after("Shop/PayView.swift", "pay()", "pay(now: true)")
        self.assertEqual(picked, {"PayUITests.swift"}, "through the helper that looks for it")
        self.assertEqual(report["untested"], [])
        picked, report = self.after("Shop/RowView.swift", "Text(name)", "Text(title)")
        self.assertEqual(picked, {"HistoryUITests.swift"})
        self.assertIn("history.row.", report["projects"][0]["tests"][0]["why"])

    def test_the_nearest_screen_that_shows_the_code(self):
        self.assertEqual(self.after("Shop/Rates.swift", '"a"', '"b"')[0], {"HomeUITests.swift"})

    def test_a_nearer_screen_that_is_only_a_guess_does_not_stand_for_it(self):
        guess = {"Shop/Tags.swift": "enum Tags {\n    static func label() -> String {\n        return \"t\"\n    }\n}\n",
                 "Shop/OddView.swift": "import SwiftUI\n\nstruct OddView: View {\n    let rates: Rates.Type\n    var body: some View {\n        Text(rates.label()).accessibilityIdentifier(\"odd.x\")\n    }\n}\n",
                 "ShopUITests/OddUITests.swift": self.TEST.format("OddUITests", 'app.staticTexts["odd.x"].tap()')}
        self.assertEqual(self.after("Shop/Rates.swift", '"a"', '"b"', guess)[0], {"HomeUITests.swift"})
        unsure = {**guess, "Shop/Badge.swift": self.VIEW.format("Badge", 'Text("b")')}
        self.assertEqual(self.after("Shop/Rates.swift", '"a"', '"b"', unsure)[0], {"OddUITests.swift"}, "but it does when no other is known")

    def test_a_screen_no_test_looks_at(self):
        _, report = self.after("Shop/OddView.swift", '"x"', '"y"')
        self.assertTrue(all("no test was found" in t["why"] or "no test was found" in report["projects"][0]["reason"] for t in report["projects"][0]["tests"]))

    def test_a_label_on_every_screen_says_nothing(self):
        same = {f"Shop/V{n}.swift": self.VIEW.format(f"V{n}", 'Text("Continue")') for n in range(5)}
        picked, _ = self.after("Shop/V1.swift", 'Text("Continue")', 'Text("Continue").bold()',
                               {**same, "ShopUITests/OtherUITests.swift": self.TEST.format("OtherUITests", 'app.buttons["Continue"].tap()')})
        self.assertNotEqual(picked, {"OtherUITests.swift"})

    def test_the_tests_of_an_android_app_on_a_device(self):
        test = ("package shop\n\nclass {0} {{\n    @get:Rule val rule = createAndroidComposeRule<MainActivity>()\n\n    @Test\n    fun x() {{\n        rule.onNodeWithTag(\"{1}\").performClick()\n    }}\n}}\n")
        root = self.repo({**GRADLE, "core/build.gradle.kts": 'plugins { id("com.android.application") }\n',
                          "core/src/main/kotlin/shop/PayScreen.kt": 'package shop\n\n@Composable\nfun PayScreen() {\n    Button(Modifier.testTag("pay_confirm")) { Text("a") }\n}\n',
                          "core/src/androidTest/kotlin/shop/PayE2ETest.kt": test.format("PayE2ETest", "pay_confirm"),
                          "core/src/androidTest/kotlin/shop/ListE2ETest.kt": test.format("ListE2ETest", "list_row")})
        self.edit(root, "core/src/main/kotlin/shop/PayScreen.kt", '"a"', '"b"')
        picked = {t["path"].rpartition("/")[2] for p in self.report(root, "--tool", "android")["projects"] for t in p["tests"]}
        self.assertEqual(picked, {"PayE2ETest.kt"})


class Reviewed(Edits):
    """Edits that once were taken for no change."""

    def test_text_beside_an_escape(self):
        for old, new in (('"a\\nfoo"', '"a\\nbar"'), ('"""a\\tfoo\n  x"""', '"""a\\tfoo\n x"""'), ('b"\\x00foo"', 'b"\\x00bar"'), ('f"\\n{y} foo"', 'f"\\n{y} bar"')):
            self.assertFalse(edits.same_code("a.py", f"x = {old}\n", f"x = {new}\n"), old)
        self.assertFalse(edits.same_code("a.kt", 'val x = "a\\nfoo $y b"\n', 'val x = "a\\nfoo $y c"\n'))
        self.assertFalse(edits.same_code("a.ts", "const x = `a\\n${y} foo`\n", "const x = `a\\n${y} bar`\n"))
        self.assertFalse(edits.same_code("a.swift", 'let x = "a\\n\\(y) foo"\n', 'let x = "a\\n\\(y) bar"\n'))
        self.assertFalse(edits.same_code("a.ex", 'x = "a\\n#{y} foo"\n', 'x = "a\\n#{y} bar"\n'))
        self.assertTrue(edits.same_code("a.py", 'x = f(1,\n  "a\\nb")\n', 'x = f(1, "a\\nb")  # c\n'))

    def test_comments_that_a_test_runner_obeys(self):
        self.assertFalse(edits.same_code("a.test.ts", "/**\n * @jest-environment node\n */\nit('x', () => {})\n", "/**\n * @jest-environment jsdom\n */\nit('x', () => {})\n"))
        self.assertFalse(edits.same_code("a.test.ts", "// @vitest-environment node\nit('x', () => {})\n", "// @vitest-environment jsdom\nit('x', () => {})\n"))
        self.assertFalse(edits.same_code("a_test.go", "package a\n\nfunc ExampleX() {\n\tx()\n\t// Output: 1\n}\n", "package a\n\nfunc ExampleX() {\n\tx()\n\t// Output: 2\n}\n"))

    def test_a_test_that_uses_the_resource_itself(self):
        root = self.repo({**Resources.FILES, "core/src/test/kotlin/shop/PriceLabelTest.kt":
                          'package shop\n\nclass PriceLabelTest {\n    @Test\n    fun x() {\n        check(getString(R.string.price_label) == "Price")\n    }\n}\n'})
        self.edit(root, "core/src/main/res/values/strings.xml", ">Price<", ">Cost<")
        self.assertEqual(self.scope(root), {"BillTest.kt", "PriceLabelTest.kt"})

    def test_what_a_build_script_s_own_function_is_for(self):
        script = 'fun v() = "{0}"\ndependencies {{\n    implementation("a:b:${{v()}}")\n}}\n'
        self.assertTrue(edits.script_alters(script.format("1.0"), script.format("2.0")))
        script = 'fun v() = "{0}"\ntasks.named("check") {{\n    dependsOn(v())\n}}\n'
        self.assertFalse(edits.script_alters(script.format("1.0"), script.format("2.0")))
        script = 'tasks.register<Test>("integrationTest") {{\n    systemProperty("u", "{0}")\n}}\n'
        self.assertTrue(edits.script_alters(script.format("1"), script.format("2")))

    def test_a_plugin_no_longer_made_available(self):
        with_it, without = 'plugins {\n    id("com.x") version "1" apply false\n}\n', "plugins {\n}\n"
        self.assertTrue(edits.script_alters(with_it, without))
        self.assertFalse(edits.script_alters(without, with_it))

    def test_a_catalog_entry_in_a_table_of_its_own(self):
        before = '[versions]\nk = "1"\n\n[libraries.okhttp]\nmodule = "a:b"\nversion = "4.0.0"\n\n[libraries.ktor]\nmodule = "a:c"\nversion.ref = "k"\n'
        changed, _ = edits.catalog_uses("libs", before, before.replace("4.0.0", "5.0.0"))
        self.assertTrue(changed.search("implementation(libs.okhttp)"))
        self.assertFalse(changed.search("implementation(libs.ktor)"))
        changed, _ = edits.catalog_uses("libs", before, before.replace('k = "1"', 'k = "2"'))
        self.assertTrue(changed.search("implementation(libs.ktor)"))

    def test_a_test_that_mentions_the_table_does_not_stand_for_the_migration(self):
        test = "package shop\n\nclass {0} {{\n    @Test\n    fun x() {{ {1} }}\n}}\n"
        root = self.repo({**GRADLE, "core/src/test/kotlin/shop/ReportTest.kt": test.format("ReportTest", 'query("select 1 from people p")'),
                          "core/src/test/kotlin/shop/PeopleMigrationTest.kt": test.format("PeopleMigrationTest", "migrate()"),
                          "core/src/main/resources/db/V2__b.sql": "ALTER TABLE people ADD age INTEGER;\n"})
        self.edit(root, "core/src/main/resources/db/V2__b.sql", "INTEGER", "TEXT NOT NULL")
        self.assertEqual(self.scope(root), {"ReportTest.kt", "PeopleMigrationTest.kt"})

    def test_a_script_that_the_test_script_runs(self):
        for run in ("npm run gen", "yarn gen", "pnpm run gen", "npm-run-all gen"):
            package = json.dumps({"scripts": {"test": f"{run} && vitest run", "gen": "node gen.js --a", "docs": "typedoc"}, "devDependencies": {"vitest": "1"}})
            root = self.repo({**SITE, "package.json": package})
            self.edit(root, "package.json", "typedoc", "typedoc --x")
            self.assertEqual(self.scope(root), set(), run)
            self.edit(root, "package.json", "--a", "--b")
            self.assertEqual(self.scope(root), "all", run)

    def test_a_package_that_is_renamed(self):
        root = self.repo({**SITE, "package.json": json.dumps({"name": "@x/util", "scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "1"}})})
        self.edit(root, "package.json", "@x/util", "@x/utils")
        self.assertEqual(self.scope(root), "all")

    def test_a_package_folder_beside_the_project(self):
        pins = lambda version: json.dumps({"pins": [{"identity": "alpha", "state": {"version": version}}], "version": 3})
        root = self.repo({**XCODE, "Shop.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved": pins("1.0.0"),
                          "Kit/Package.swift": 'let package = Package(name: "Kit", dependencies: [.package(url: "https://x.dev/alpha", from: "1.0.0")], targets: [.target(name: "KitUI")])\n',
                          "ShopTests/KitTests.swift": "import XCTest\nimport KitUI\nfinal class KitTests: XCTestCase {\n    func testIt() {}\n}\n"})
        self.write(root, {"Shop.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved": pins("1.0.1")})
        self.assertEqual(self.scope(root), {"KitTests.swift"})

    def test_a_groovy_test_task_and_a_long_example(self):
        self.assertTrue(edits.script_alters("task smoke(type: Test) {\n    systemProperty 'u', '1'\n}\n", "task smoke(type: Test) {\n    systemProperty 'u', '2'\n}\n"))
        self.assertFalse(edits.script_alters("task docs(type: Copy) {\n    from 'a'\n}\n", "task docs(type: Copy) {\n    from 'b'\n}\n"))
        example = "package a\n\nfunc ExampleX() {{\n\tx()\n\t// {0}\n\t// Output:\n\t// {1}\n}}\n"
        self.assertFalse(edits.same_code("a_test.go", example.format("a", "1"), example.format("a", "2")))
        self.assertTrue(edits.same_code("a_test.go", example.format("a", "1"), example.format("b", "1")))

    def test_the_suites_a_test_plan_skips(self):
        plan = lambda *names, **more: json.dumps({"testTargets": [{"skippedTests": {"suites": [{"name": n} for n in names], **more}, "target": {"name": "T"}}]})
        self.assertEqual(edits.plan_tests(plan("A", "C"), plan("B", "C")), {"A", "B"})
        self.assertIsNone(edits.plan_tests(plan("A"), plan("A", testFunctions=["x()"])))


class SwiftTests(Edits):
    CASE = "import XCTest\n\n{0} {{\n    func testIt() {{ {1} }}\n}}\n"

    def test_a_helper_of_the_tests_is_no_test(self):
        root = self.repo({**XCODE, "ShopTests/XCTestCase+Wait.swift": "import XCTest\n\nextension XCTestCase {\n    func waitLong() -> Int { 1 }\n}\n",
                          "ShopTests/Fakes.swift": "import Testing\n@testable import Shop\n\nfinal class FakeRadio {\n    func listen() -> Int { 1 }\n}\n",
                          "ShopTests/BaseCase.swift": "import XCTest\n\nclass BaseCase: XCTestCase {\n    override func setUp() { start() }\n    func start() {}\n}\n",
                          "ShopTests/WaitTests.swift": self.CASE.format("final class WaitTests: XCTestCase", "_ = waitLong()"),
                          "ShopTests/RadioTests.swift": self.CASE.format("final class RadioTests: XCTestCase", "_ = FakeRadio().listen()"),
                          "ShopTests/ChildTests.swift": self.CASE.format("final class ChildTests: BaseCase", "")})
        for path, old, new, picked in (("ShopTests/XCTestCase+Wait.swift", "{ 1 }", "{ 2 }", {"WaitTests.swift"}), ("ShopTests/Fakes.swift", "{ 1 }", "{ 2 }", {"RadioTests.swift"}),
                                       ("ShopTests/ChildTests.swift", "{  }", "{ start() }", {"ChildTests.swift"}), ("ShopTests/BaseCase.swift", "{}", "{ print(1) }", {"ChildTests.swift"})):
            self.edit(root, path, old, new)
            self.assertEqual(self.scope(root), picked, path)
            self.assertEqual([t["path"] for t in self.report(root)["projects"][0]["tests"]], [f"ShopTests/{name}" for name in picked])
            self.edit(root, path, new, old)


class Stems(Edits):
    def test_a_resource_asked_for_without_its_ending(self):
        load = 'import Foundation\n\nenum Stories {{\n    static func load() -> URL? {{\n        return Bundle.main.url(forResource: "{0}", withExtension: "json")\n    }}\n}}\n'
        root = self.repo({**XCODE, "Shop/Stories.swift": load.format("slow-checkout"), "Shop/Scenes/slow-checkout.json": "{}\n", "Shop/Scenes/fast-checkout.json": "{}\n",
                          "ShopTests/StoriesTests.swift": "import XCTest\nfinal class StoriesTests: XCTestCase {\n    func testIt() { _ = Stories.load() }\n}\n",
                          "ShopTests/FastTests.swift": 'import XCTest\nfinal class FastTests: XCTestCase {\n    func testIt() { run("--scene=fast-checkout") }\n}\n'})
        self.write(root, {"Shop/Scenes/slow-checkout.json": "[]\n"})
        self.assertEqual(self.scope(root), {"StoriesTests.swift"})
        self.write(root, {"Shop/Scenes/slow-checkout.json": "{}\n", "Shop/Scenes/fast-checkout.json": "[]\n"})
        self.assertEqual(self.scope(root), {"FastTests.swift"})


class Missed(Edits):
    """Links that past merges showed to be missing."""

    def test_a_type_is_changed_by_its_extension(self):
        store = "import Foundation\n\n{0} {{\n    func {1}() -> Int {{ 1 }}\n}}\n"
        test = "import XCTest\nfinal class {0}: XCTestCase {{\n    func testIt() {{ _ = {1} }}\n}}\n"
        root = self.repo({**XCODE, "Shop/Store.swift": store.format("final class StoreImpl", "load"), "Shop/Store+Add.swift": store.format("extension StoreImpl", "add"),
                          "Shop/StoreProtocol.swift": "protocol Store {\n    func add() -> Int\n}\n", "ShopTests/MockStore.swift": store.format("final class MockStore: Store", "add"),
                          "Shop/String+Trim.swift": store.format("extension String", "trimmed"),
                          "ShopTests/StoreTests.swift": test.format("StoreTests", "StoreImpl().add()"), "ShopTests/WordTests.swift": test.format("WordTests", 'String("a")')})
        self.edit(root, "Shop/Store+Add.swift", "{ 1 }", "{ 2 }")
        self.assertEqual(self.scope(root), {"StoreTests.swift"})
        self.edit(root, "Shop/String+Trim.swift", "{ 1 }", "{ 2 }")
        self.assertNotEqual(self.scope(root), {"StoreTests.swift", "WordTests.swift"}, "a library's type")

    def test_text_on_the_screen_that_a_test_still_looks_for(self):
        views = {f"Shop/V{n}.swift": Screens.VIEW.format(f"V{n}", 'Text("Beta agreement")') for n in range(5)}
        root = self.repo({**Screens.APP, **views, "ShopUITests/TermsUITests.swift": Screens.TEST.format("TermsUITests", 'XCTAssert(app.staticTexts["Beta agreement"].exists)')})
        for path in views:
            self.edit(root, path, "Beta agreement", "Early agreement")
        self.assertEqual(self.scope(root), {"TermsUITests.swift"})

    def test_a_ui_test_whose_base_class_starts_the_app(self):
        root = self.repo({**Screens.APP, "ShopUITests/ShopCase.swift": "import XCTest\nclass ShopCase: XCTestCase {\n    let app = XCUIApplication()\n}\n",
                          "ShopUITests/TitleUITests.swift": "import XCTest\nfinal class TitleUITests: ShopCase {\n    private static let title = \"home.title\"\n    func testTitle() {\n        XCTAssert(app.staticTexts[Self.title].exists)\n    }\n}\n"})
        view = next(path for path, text in Screens.APP.items() if "home.title" in text and "UITests" not in path)
        self.edit(root, view, "home.title", "home.heading")
        self.assertIn("TitleUITests.swift", self.scope(root))

    def test_words_that_a_test_looks_for_as_part_of_a_label(self):
        root = self.repo({**Screens.APP, "Shop/Prices.swift": 'enum Prices {\n    static let year = "$89.99"\n    static let unit = "a"\n}\n',
                          "ShopUITests/PlanUITests.swift": Screens.TEST.format("PlanUITests", 'XCTAssertEqual(app.buttons["plan"].label, "Annual, $49.99 per year, a deal")')})
        self.edit(root, "Shop/Prices.swift", "$89.99", "$49.99")
        self.assertEqual(self.scope(root), {"PlanUITests.swift"})

    def test_what_a_ui_test_starts_the_app_with(self):
        stub = "struct StubPrices {\n    func price() -> String {\n        return \"4.99\"\n    }\n}\n"
        start = "enum Harness {\n    static func prices() -> StubPrices? {\n        let on = ProcessInfo.processInfo.arguments.contains(\"--ui-prices\")\n        return on ? StubPrices() : nil\n    }\n}\n"
        root = self.repo({**Screens.APP, "Shop/StubPrices.swift": stub, "Shop/Harness.swift": start,
                          "Shop/PriceView.swift": Screens.VIEW.format("PriceView", 'Text(StubPrices().price()).accessibilityIdentifier("home.title")'),
                          "ShopUITests/PriceUITests.swift": Screens.TEST.format("PriceUITests", 'app.launchArguments = ["--ui-prices"]')})
        self.edit(root, "Shop/StubPrices.swift", "4.99", "5.99")
        self.assertEqual(self.scope(root), {"PriceUITests.swift", "HomeUITests.swift"})

    def test_a_script_that_a_script_s_test_runs(self):
        root = self.repo({**PYTHON, "ci/plan.sh": "echo 1\n", "ci/tests/check_plan.sh": 'bash "$here/../plan.sh"\n', "ci/tests/other_test.sh": "echo\n",
                          "tests/test_scripts.py": 'import subprocess\n\ndef test_it():\n    subprocess.run(["bash", "ci/tests/check_plan.sh"])\n'})
        self.edit(root, "ci/plan.sh", "1", "2")
        report = self.report(root)
        self.assertEqual((self.scope(root), report["unknown"]), ({"test_scripts.py"}, []))


class Walkers(Edits):
    """Tests that go through files, as an architecture rule does."""

    RULE = "package shop\n\nimport java.io.File\nimport org.junit.Test\n\nclass RuleTest {\n    @Test\n    fun rule() {\n        File(\"src/main\").walkTopDown().filter { %s }.forEach { check(it.exists()) }\n    }\n}\n"
    TEMP = "package shop\n\nimport java.nio.file.Files\nimport org.junit.Test\n\nclass ExportTest {\n    @Test\n    fun export() {\n        val folder = Files.createTempDirectory(\"x\").toFile()\n        check(folder.listFiles()!!.isEmpty())\n    }\n}\n"

    def after(self, files, path, old, new, base=GRADLE):
        root = self.repo({**base, **files})
        self.edit(root, path, old, new)
        return {t["path"].rpartition("/")[2]: t["why"] for p in self.report(root)["projects"] for t in p["tests"]}

    def test_a_folder_that_the_test_made_is_not_the_source_tree(self):
        money = ("core/src/main/kotlin/shop/Money.kt", "return 1", "return 2")
        found = self.after({"core/src/test/kotlin/shop/ExportTest.kt": self.TEMP, "core/src/test/kotlin/shop/RuleTest.kt": self.RULE % "it.isFile"}, *money)
        self.assertNotIn("ExportTest.kt", found)
        self.assertEqual(found.get("RuleTest.kt"), "it reads the source tree")
        both = self.TEMP.replace("check(folder", 'File("src/main").walkTopDown()\n        check(folder')
        self.assertIn("ExportTest.kt", self.after({"core/src/test/kotlin/shop/ExportTest.kt": both}, *money))
        swift = "import XCTest\nfinal class CacheTests: XCTestCase {\n    func testIt() throws {\n        _ = try FileManager.default.contentsOfDirectory(atPath: %s)\n    }\n}\n"
        cart = ("Shop/Cart.swift", "{ 1 }", "{ 2 }")
        self.assertNotIn("CacheTests.swift", self.after({"ShopTests/CacheTests.swift": swift % "NSTemporaryDirectory()"}, *cart, base=XCODE))
        self.assertIn("CacheTests.swift", self.after({"ShopTests/CacheTests.swift": swift % 'URL(fileURLWithPath: #filePath + "/../..").path'}, *cart, base=XCODE))
        self.assertIn("CacheTests.swift", self.after({"ShopTests/CacheTests.swift": swift % "Repository.root"}, *cart, base=XCODE))

    def test_one_that_names_file_endings_reads_no_other_data(self):
        version = ("app/release-version.txt", "1.0", "1.1")
        def rule(which):
            return self.after({"app/release-version.txt": "1.0\n", "core/src/test/kotlin/shop/RuleTest.kt": self.RULE % which}, *version)
        self.assertNotIn("RuleTest.kt", rule('it.extension == "kt"'))
        self.assertNotIn("RuleTest.kt", rule('it.name.endsWith(".kt") || it.name.endsWith(".xml")'))
        self.assertIn("RuleTest.kt", rule('it.extension in setOf("kt", "txt")'))
        self.assertIn("RuleTest.kt", rule("it.isFile"))
        self.assertIn("RuleTest.kt", rule('it.name != "Money.kt"'))
        self.assertNotIn("RuleTest.kt", rule('matches(it, "src/**/*.kt")'))
        # A script is no more than data to a rule about Kotlin.
        def tool(which):
            return self.after({"ci/plan.py": "X = 1\n", "core/src/test/kotlin/shop/RuleTest.kt": self.RULE % which}, "ci/plan.py", "1", "2")
        self.assertNotIn("RuleTest.kt", tool('it.extension == "kt" && !it.name.startsWith("Money")'))
        self.assertIn("RuleTest.kt", tool('it.extension in setOf("kt", "py")'))
        self.assertIn("RuleTest.kt", tool("it.isFile"))
        self.assertIn("RuleTest.kt", tool('Regex(".*\\\\.kt").matches(it.name)'))
        plain = self.RULE.replace("class RuleTest {", 'class RuleTest {\n    private val number = Regex("\\\\d+\\\\.\\\\d+")\n' + "\n" * 9)
        self.assertNotIn("RuleTest.kt", self.after({"ci/plan.py": "X = 1\n", "core/src/test/kotlin/shop/RuleTest.kt": plain % 'it.extension == "kt"'}, "ci/plan.py", "1", "2"))
        # Any code that it can be about may break such a rule.
        self.assertIn("RuleTest.kt", self.after({"core/src/test/kotlin/shop/RuleTest.kt": self.RULE % 'it.extension == "java"'},
                                                "core/src/main/kotlin/shop/Money.kt", "return 1", "return 2"))

    def test_a_device_has_no_source_tree(self):
        test = "package shop\n\nimport androidx.test.ext.junit.runners.AndroidJUnit4\nimport org.junit.Test\n\nclass FilesTest {\n    @Test\n    fun lists() {\n        check(context.dir.listFiles() != null)\n    }\n}\n"
        root = self.repo({**GRADLE, "app/src/androidTest/kotlin/shop/FilesTest.kt": test, "app/release-version.txt": "1.0\n"})
        self.edit(root, "app/release-version.txt", "1.0", "1.1")
        self.assertEqual([p for p in self.affected(root, "--tool", "android")], [])


class SmallerThings(Edits):
    def test_a_readme_beside_the_workflows_is_no_workflow(self):
        root = self.repo({**SITE, ".github/workflows/ci.yml": WORKFLOW, ".github/workflows/README.md": "Runs npm test\n"})
        self.edit(root, ".github/workflows/README.md", "Runs", "It runs")
        self.assertEqual(self.scope(root), set())

    def test_the_build_that_holds_a_gradle_build_s_plugins(self):
        root = self.repo({**GRADLE, "build-logic/settings.gradle.kts": 'include(":convention")\n',
                          "build-logic/convention/build.gradle.kts": 'plugins {\n    `kotlin-dsl`\n}\ngradlePlugin { plugins { register("a") { id = libs.plugins.shop.android.library.get().pluginId } } }\n',
                          "build-logic/convention/src/main/kotlin/Rules.kt": "object Rules {\n    fun all() = 1\n}\n",
                          "build-logic/convention/src/test/kotlin/RulesTest.kt": "import org.junit.Test\n\nclass RulesTest {\n    @Test\n    fun all() {\n        check(Rules.all() == 1)\n    }\n}\n"})
        self.edit(root, "build-logic/convention/src/main/kotlin/Rules.kt", "= 1", "= 2")
        [project] = [p for p in self.report(root)["projects"] if p["root"] == "build-logic"]
        self.assertEqual(project["test_commands"], [["../gradlew", ":convention:test", "--continue"]])


class Flavours(Edits):
    """An Android module with product flavours has a task for each of them, and none for `debug` alone."""

    SCRIPT = ('plugins { id("com.android.application") }\nandroid {\n    flavorDimensions += "server"\n    productFlavors {\n'
              '        create("staging") { dimension = "server"; buildConfigField("String", "URL", "\\"https://x\\"") }\n'
              '        create("live") {\n            dimension = "server"\n%s        }\n    }\n}\n')

    def commands(self, script, more={}, path="app/src/main/kotlin/shop/Screen.kt", old="return 1", new="return 2"):
        root = self.repo({**GRADLE, "app/build.gradle.kts": script, **self.APP, **more})
        self.edit(root, path, old, new)
        found = self.report(root, "--tool", "gradle", "--tool", "android")["projects"]
        return [" ".join(argv) for p in found for argv in [*p["build_commands"], *p["test_commands"]]]

    def words(self, *args, **more):
        return {word for command in self.commands(*args, **more) for word in command.split() if word.startswith(":app:")}

    APP = {
        "app/src/main/kotlin/shop/Screen.kt": "package shop\n\nclass Screen {\n    fun size(): Int {\n        return 1\n    }\n}\n",
        "app/src/test/kotlin/shop/ScreenTest.kt": "package shop\n\nimport org.junit.Test\n\nclass ScreenTest {\n    @Test\n    fun size() {\n        Screen().size()\n    }\n}\n",
        "app/src/androidTest/kotlin/shop/ScreenDeviceTest.kt": "package shop\n\nimport org.junit.Test\n\nclass ScreenDeviceTest {\n    @Test\n    fun size() {\n        Screen().size()\n    }\n}\n",
    }

    def test_the_first_flavour_stands_for_the_others(self):
        words = self.words(self.SCRIPT % "")
        self.assertIn(":app:testLiveDebugUnitTest", words)
        self.assertIn(":app:connectedLiveDebugAndroidTest", words)
        self.assertFalse({w for w in words if "Live" not in w}, words)

    def test_the_one_named_as_the_default(self):
        script = (self.SCRIPT % "").replace('create("staging") {', 'create("staging") { isDefault = true;')
        self.assertIn(":app:testStagingDebugUnitTest", self.words(script))

    def test_tests_of_one_flavour_run_with_it(self):
        more = {"app/src/testStaging/kotlin/shop/StagingTest.kt": "package shop\n\nimport org.junit.Test\n\nclass StagingTest {\n    @Test\n    fun size() {\n        Screen().size()\n    }\n}\n"}
        words = self.words(self.SCRIPT % "", more)
        self.assertLessEqual({":app:testLiveDebugUnitTest", ":app:testStagingDebugUnitTest"}, words)

    def test_each_dimension_gives_one(self):
        script = ("plugins { id 'com.android.application' }\nandroid {\n    flavorDimensions 'tier', 'server'\n    productFlavors {\n        live { dimension 'server' }\n"
                  "        paid {\n            dimension 'tier'\n        }\n        free { dimension 'tier' }\n    }\n}\n")
        more = {"app/src/testPaid/kotlin/shop/PaidTest.kt": "package shop\n\nimport org.junit.Test\n\nclass PaidTest {\n    @Test\n    fun size() {\n        Screen().size()\n    }\n}\n",
                "app/src/testPaidRelease/kotlin/shop/PaidReleaseTest.kt": "package shop\n\nimport org.junit.Test\n\nclass PaidReleaseTest {\n    @Test\n    fun size() {\n        Screen().size()\n    }\n}\n"}
        self.assertLessEqual({":app:testFreeLiveDebugUnitTest", ":app:testPaidLiveDebugUnitTest", ":app:testPaidLiveReleaseUnitTest"}, self.words(script, more))

    def test_a_module_without_them_keeps_its_tasks(self):
        self.assertIn(":app:testDebugUnitTest", self.words('plugins { id("com.android.application") }\n'))

    def test_only_the_build_compiles_a_flavour(self):
        more = {"app/src/androidTest/kotlin/shop/ScreenDeviceTest.kt": "package shop\n\nimport org.junit.Test\n\nclass ScreenDeviceTest {\n    @Test\n    fun size() {\n        check(true)\n    }\n}\n"}
        root = self.repo({**GRADLE, "app/build.gradle.kts": self.SCRIPT % "", **self.APP, **more})
        self.edit(root, "app/src/androidTest/kotlin/shop/ScreenDeviceTest.kt", "check(true)", "check(1 == 1)")
        self.assertEqual([[w for w in c if w.startswith(":app:")] for c in self.builds(root)], [[":app:compileLiveDebugUnitTestSources", ":app:compileLiveDebugAndroidTestSources"]])


class Tagged(Edits):
    """JUnit tags that a build's own `test` task leaves out, as a slow suite with a task of its own."""

    BUILD = 'plugins { kotlin("jvm") }\ntasks.test {\n    useJUnitPlatform {\n        excludeTags("replay", "paid")\n    }\n}\ntasks.register<Test>("replayTest") { useJUnitPlatform { includeTags("replay") } }\n'
    REPLAY = "package shop\n\nimport org.junit.jupiter.api.Tag\nimport org.junit.jupiter.api.Test\n\n@Tag(\"replay\")\nclass ReplayTest {\n    @Test\n    fun replays() {\n        Money().rounded()\n    }\n}\n"

    def plan(self, build=BUILD, replay=REPLAY, *args):
        root = self.repo({**GRADLE, "core/build.gradle.kts": build, "core/src/test/kotlin/shop/ReplayTest.kt": replay})
        self.edit(root, "core/src/main/kotlin/shop/Money.kt", "return 1", "return 2")
        [project] = [p for p in self.report(root, *args)["projects"]]
        return project, self.text(root)

    def test_they_are_named_for_the_job_that_runs_them(self):
        project, shown = self.plan()
        [replay] = [t for t in project["tests"] if t["path"].endswith("/ReplayTest.kt")]
        self.assertEqual((replay["tag"], replay["only"]), ("replay", ["shop.ReplayTest"]))
        self.assertNotIn("tag", next(t for t in project["tests"] if not t["path"].endswith("/ReplayTest.kt")))
        self.assertNotIn("shop.ReplayTest", project["test_commands"][0])
        self.assertIn("shop.BillTest", project["test_commands"][0])
        self.assertIn("replay", shown)

    def test_with_no_other_test_nothing_runs(self):
        root = self.repo({**GRADLE, "core/build.gradle.kts": self.BUILD, "core/src/test/kotlin/shop/ReplayTest.kt": self.REPLAY})
        self.edit(root, "core/src/test/kotlin/shop/ReplayTest.kt", "Money().rounded()", "Money().rounded() + 1")
        [project] = self.report(root)["projects"]
        self.assertEqual([t["tag"] for t in project["tests"]], ["replay"])
        self.assertEqual(project["test_commands"], [])
        self.assertIn(":core:testClasses", project["build_commands"][0])

    def test_a_file_of_several_classes(self):
        more = "\n@Tag(\"{0}\")\nclass MoreTest {{\n    @Test\n    fun more() {{\n        Money().rounded()\n    }}\n}}\n"
        project, _ = self.plan(replay=self.REPLAY + more.format("replay"))
        self.assertEqual([t.get("tag") for t in project["tests"] if t["path"].endswith("/ReplayTest.kt")], ["replay"])
        project, _ = self.plan(replay=self.REPLAY + more.format("quick"))  # the test task has one of them
        self.assertIn("shop.MoreTest", project["test_commands"][0])

    def test_a_tag_that_the_build_runs_is_no_reason(self):
        project, _ = self.plan(self.BUILD.replace('"replay", "paid"', '"paid"'))
        self.assertIn("shop.ReplayTest", project["test_commands"][0])
        # Only some of the class: the build picks among its tests.
        project, _ = self.plan(replay=self.REPLAY.replace('@Tag("replay")\nclass', "class").replace("    @Test", '    @Test @Tag("replay")'))
        self.assertIn("shop.ReplayTest", project["test_commands"][0])


class InheritedTags(Edits):
    def test_a_tag_comes_with_the_base_class(self):
        base = "package shop\n\nimport org.junit.jupiter.api.Tag\n\n@Tag(\"replay\")\nabstract class ReplayBase {\n    val money = Money()\n}\n"
        middle = "package shop\n\nabstract class SlowReplayBase : ReplayBase()\n"
        test = "package shop\n\nimport org.junit.jupiter.api.Test\n\nclass {0}Test : {1}() {{\n    @Test\n    fun replays() {{\n        Money().rounded()\n    }}\n}}\n"
        root = self.repo({**GRADLE, "core/build.gradle.kts": Tagged.BUILD, "core/src/test/kotlin/shop/ReplayBase.kt": base, "core/src/test/kotlin/shop/SlowReplayBase.kt": middle,
                          "core/src/test/kotlin/shop/NearTest.kt": test.format("Near", "ReplayBase"), "core/src/test/kotlin/shop/FarTest.kt": test.format("Far", "SlowReplayBase")})
        self.edit(root, "core/src/main/kotlin/shop/Money.kt", "return 1", "return 2")
        [project] = self.report(root)["projects"]
        self.assertEqual({t["path"].rpartition("/")[2]: t.get("tag") for t in project["tests"]}, {"BillTest.kt": None, "NearTest.kt": "replay", "FarTest.kt": "replay"})


class Views(Edits):
    def test_whatever_makes_a_modifier_reaches_what_its_body_calls(self):
        root = self.repo({**XCODE, "Shop/Badge.swift": "import SwiftUI\n\nstruct Badge: ViewModifier {\n    let cart: Cart\n    func body(content: Content) -> some View {\n        content.badge(cart.total())\n    }\n}\n",
                          "Shop/Host.swift": "import SwiftUI\n\nfinal class Host {\n    func present() -> any View {\n        Text(\"x\").modifier(Badge(cart: Cart()))\n    }\n}\n",
                          "ShopTests/HostTests.swift": "import XCTest\nfinal class HostTests: XCTestCase {\n    func testHost() { _ = Host().present() }\n}\n"})
        self.edit(root, "Shop/Cart.swift", "{ 1 }", "{ 2 }")
        self.assertEqual(self.picked(root).get("HostTests"), "reaches total")


class Sites(Edits):
    def test_one_file_that_reads_changed_data_in_many_places(self):
        """What reads it is each of those lines, not the whole file for each of them."""
        reads = "".join(f"    fun row{n}(): String {{\n        return load(\"prices.json\")\n    }}\n" for n in range(40))
        root = self.repo({**GRADLE, "core/src/main/resources/prices.json": "{}\n",
                          "core/src/main/kotlin/shop/Rows.kt": "package shop\n\nclass Rows {\n" + reads + "    fun other(): Int {\n        return 3\n    }\n}\n",
                          "core/src/test/kotlin/shop/RowTest.kt": "package shop\n\nimport org.junit.Test\n\nclass RowTest {\n    @Test\n    fun row() {\n        rows().row7()\n    }\n}\n",
                          "core/src/test/kotlin/shop/OtherTest.kt": "package shop\n\nimport org.junit.Test\n\nclass OtherTest {\n    @Test\n    fun other() {\n        rows().other()\n    }\n}\n"})
        tested = git(root, "rev-parse", "HEAD").strip()
        (root / "core/src/main/resources/prices.json").write_text('{"a": 1}\n')
        [project] = self.report(root, "--tested", tested)["projects"]
        found = {t["path"].rpartition("/")[2] for t in project["tests"]}
        self.assertIn("RowTest.kt", found)
        self.assertNotIn("OtherTest.kt", found)


class SymbolsAt(unittest.TestCase):
    def test_a_range_finds_what_each_of_its_lines_does(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from skyhook.graphstore import GraphStore
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "a.py").write_text("import os\n\n\nclass A:\n    x = 1\n\n    def one(self):\n        def inner():\n            return 1\n        return inner\n\n    def two(self):\n        return 2\n\n\ndef three():\n    return 3\n")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                main(["graph", "build", "--repo", str(root)])
            store = GraphStore(str(root / ".skyhook" / "graph.db"), read_only=True)
            for outermost in (False, True):
                one_by_one = {s["name"] for n in range(1, 18) for s in store.symbols_at("a.py", [n], callable_first=outermost)}
                self.assertEqual({s["name"] for s in store.symbols_at("a.py", range(1, 18), callable_first=outermost)}, one_by_one)
                self.assertEqual({s["name"] for s in store.symbols_at("a.py", [17, 9, 13], callable_first=outermost)}, {"three", "two", "one" if outermost else "inner"})
            self.assertEqual(store.symbols_at("a.py", []), [])


class OtherLanguages(Edits):
    def test_a_name_that_a_script_lost_is_not_the_apps(self):
        root = self.repo({**XCODE, "Shop/Host.swift": "final class Host {\n    func present(api: Api) -> Int {\n        api.runs + 1\n    }\n}\n",
                          "ShopTests/HostTests.swift": "import XCTest\nfinal class HostTests: XCTestCase {\n    func testHost() { _ = Host().present(api: Api()) }\n}\n",
                          "tools/check.py": "def runs(a):\n    return a\n\n\ndef other():\n    return 1\n",
                          "tools/report.py": "import check\n\n\ndef report(value):\n    return value.runs\n",
                          "tools/test_report.py": "from report import report\n\n\ndef test_report():\n    assert report\n"})
        self.edit(root, "tools/check.py", "def runs(a):\n    return a\n\n\n", "")
        self.assertEqual(set(self.picked(root)), {"test_report"})

    def test_a_type_of_another_language(self):
        test = "package shop\n\nimport org.junit.Test\n\nclass {0}Test {{\n    @Test\n    fun shows() {{\n        {1}\n    }}\n}}\n"
        root = self.repo({**GRADLE, "server/lib/basket.ex": "defmodule Shop.Basket do\n  def rounded, do: 1\nend\n", "core/src/test/kotlin/shop/LabelTest.kt": test.format("Label", 'check("Basket")')})
        self.edit(root, "server/lib/basket.ex", "do: 1", "do: 2")
        self.edit(root, "core/src/main/kotlin/shop/Money.kt", "return 1", "return 2")
        found = self.picked(root)
        self.assertIn("BillTest", found)
        self.assertNotIn("LabelTest", found)


class ManyWords(Edits):
    """`git grep` is slow with many names, so those are looked for in another way. It has to find the same."""

    CODE = {
        "a/Cart.kt": "class CartItemEntity(val id: Int)\n// FROM cart_item\n", "a/Query.kt": "val q = \"select id FROM Cart_Item where id = 1\"\n", "a/Orm.kt": '@Table(name = "cart_item")\nclass X\n',
        "a/Not.kt": "class CartItemEntities\nval cart_item = 1\nval r = \"from cart_items\"\n", "a/Reads.kt": 'val a = load("data/price-list.json")\nval b = load("price-list")\nval c = load("my-price-list.json")\n',
        "a/notes.txt": "FROM cart_item price-list.json\n",
    }

    def test_the_tables_of_a_migration(self):
        from skyhook import affected
        root = self.repo(self.CODE)
        found = []
        for more in (0, 40):
            touched = {"cart_item", *(f"table_{n}" for n in range(more))}
            found.append(sorted(affected._sites(root, affected._table_words(touched), affected._using_tables(touched))))
        self.assertEqual(found[0], [("a/Cart.kt", [1], ", which uses CartItemEntity"), ("a/Orm.kt", [1], ", which uses cart_item"), ("a/Query.kt", [1], ", which uses Cart_Item")])
        self.assertEqual(found[1], found[0])

    def test_the_names_of_data_files(self):
        from skyhook import affected
        found = []
        for more in (0, 40):
            root = self.repo(self.CODE)
            changes = {path: [1] for path in ("a/data/price-list.json", *(f"a/data/number-{n}.json" for n in range(more)))}
            found.append([start for start in affected._starts(root, changes, dict.fromkeys(changes, ("", "{}")), set(), set()) if start[1] not in changes])
        self.assertEqual([(s[1], s[2], s[3]) for s in found[0]], [("a/Reads.kt", [1], ", which reads price-list.json"), ("a/Reads.kt", [2], ", which reads price-list")])
        self.assertEqual(found[1], found[0])


class ItsOwnFolders(unittest.TestCase):
    """A test that lists only folders it made does not read the source tree."""

    def walks(self, text):
        from skyhook.affected import _goes_through
        return _goes_through(textwrap.dedent(text), ["shop/cart.py", "shop/Cart.kt"], "tests/test_it.py")

    def test_a_junit_rule(self):
        rule = "class CacheTest {\n    @get:Rule val folder = TemporaryFolder()\n    @Test fun writes() {\n        assertTrue(File(%s, \"map\").listFiles().isEmpty())\n    }\n}\n"
        self.assertFalse(self.walks(rule % "folder.root"))
        self.assertTrue(self.walks(rule % "projectDir"))

    def test_a_pytest_fixture(self):
        test = """
            @pytest.fixture
            def fake_repo(tmp_path):
                return tmp_path, {}


            def test_run(%s):
                repo, env = %s
                evidence = repo / "evidence"
                assert list(evidence.iterdir())
        """
        self.assertFalse(self.walks(test % ("fake_repo", "fake_repo")))
        self.assertTrue(self.walks(test % ("", "ROOT, {}")))

    def test_a_with_block_and_two_names_at_once(self):
        test = """
            def test_run():
                with tempfile.TemporaryDirectory() as t:
                    out_f, out_p = %s / "f", %s / "p"
                    assert not any(out_f.iterdir())
        """
        self.assertFalse(self.walks(test % ("Path(t)", "Path(t)")))
        self.assertTrue(self.walks(test % ("HERE", "HERE")))


class Started(Edits):
    """Python code that a test starts as a program, which no import leads to."""

    CODE = {
        "pyproject.toml": "[project]\nname = \"shop\"\n",
        "shop/__init__.py": "",
        "shop/engine.py": "def start(plan):\n    return len(plan)\n",
        "shop/cli.py": "from shop.engine import start\n\nLIMIT = 3\n\n\ndef main():\n    print(start([1])[:LIMIT])\n\n\nif __name__ == \"__main__\":\n    main()\n",
        "shop/other.py": "def main():\n    print(1)\n\n\nif __name__ == \"__main__\":\n    main()\n",
        "tests/test_engine.py": "from shop.engine import start\n\n\ndef test_start():\n    assert start([1]) == 1\n",
        "tests/test_other.py": "import subprocess\nimport sys\n\n\ndef test_other():\n    subprocess.run([sys.executable, \"-m\", \"shop.other\"], check=True)\n",
    }

    def after(self, starts, edit=("shop/engine.py", "len(plan)", "len(plan) + 1"), **files):
        test = f"import subprocess\nimport sys\nfrom pathlib import Path\n\n\ndef test_it(tmp_path):\n    subprocess.run([{starts}], check=True)\n"
        root = self.repo({**self.CODE, "tests/test_it.py": test, **files})
        self.edit(root, *edit)
        found = self.picked(root)
        self.assertNotIn("test_other.py", found)
        return found.get("test_it.py")

    def picked(self, root):
        return {t["path"].rpartition("/")[2]: t["why"] for p in self.report(root)["projects"] for t in p["tests"]}

    def test_a_module(self):
        self.assertEqual(self.after('sys.executable, "-m", "shop.cli"'), "reaches start")

    def test_one_argument_to_a_line(self):
        self.assertEqual(self.after('\n        sys.executable,\n        "-m",\n        "shop.cli",\n    '), "reaches start")

    def test_in_one_string(self):
        self.assertEqual(self.after('"sh", "-c", "python3 -m shop.cli --json"'), "reaches start")

    def test_a_package(self):
        self.assertEqual(self.after('sys.executable, "-m", "shop"', **{"shop/__main__.py": "from shop.cli import main\n\nmain()\n"}), "reaches start")

    def test_a_file(self):
        self.assertEqual(self.after('sys.executable, str(Path(__file__).parents[1] / "shop" / "cli.py")'), "reaches start")

    def test_what_the_module_does_outside_its_functions(self):
        self.assertEqual(self.after('sys.executable, "-m", "shop.cli"', ("shop/cli.py", ":\n    main()\n", ":\n    print(LIMIT)\n    main()\n")), "it runs shop.cli")

    def test_a_message_is_no_module(self):
        self.assertIsNone(self.after('"git", "commit", "-m", "shop.client"'))


class Beans(Edits):
    """What a container hands a test by its name."""

    CONFIG = ("package shop\n\nconst val POOL = \"cartPool\"\n\nclass CartConfig {\n    @Bean(POOL)\n    fun pool(sizes: Sizes): Pool = Pool(sizes.core)\n\n"
              "    @Bean\n    fun clock(): Clock = Clock(7)\n}\n\ndata class Sizes(\n    val core: Int = 8,\n)\n")

    def after(self, old, new):
        test = "package shop\n\nimport org.junit.Test\n\nclass %s(\n    @param:Qualifier(%s) private val it: Any,\n) {\n    @Test\n    fun size() {\n        check(it != null)\n    }\n}\n"
        root = self.repo({**GRADLE, "core/src/main/kotlin/shop/CartConfig.kt": self.CONFIG,
                          "core/src/test/kotlin/shop/PoolIT.kt": test % ("PoolIT", "POOL"),
                          "core/src/test/kotlin/shop/ClockIT.kt": test % ("ClockIT", '"clock"'),
                          "core/src/test/kotlin/shop/SizesTest.kt": "package shop\n\nimport org.junit.Test\n\nclass SizesTest {\n    @Test\n    fun core() {\n        check(Sizes().core > 0)\n        check(CartConfig().clock() != null)\n    }\n}\n"})
        self.edit(root, "core/src/main/kotlin/shop/CartConfig.kt", old, new)
        found = {t["path"].rpartition("/")[2]: t["why"] for p in self.report(root)["projects"] for t in p["tests"]}
        return found.get("PoolIT.kt"), found.get("ClockIT.kt")

    def test_the_one_that_makes_it_changed(self):
        self.assertEqual(self.after("Pool(sizes.core)", "Pool(sizes.core + 1)"), ("is given POOL, which pool makes", None))

    def test_what_it_is_made_from_changed(self):
        self.assertEqual(self.after("Int = 8", "Int = 24"), ("is given POOL, which pool makes", None))

    def test_one_named_by_its_function(self):
        self.assertEqual(self.after("Clock(7)", "Clock(8)"), (None, "is given clock, which clock makes"))


class Variants(Edits):
    """Tests of one Android build type, and tests that the build leaves out."""

    def words(self, script="", more=None, edit=("app/build.gradle.kts", "plugins {", "// All.\nplugins {\n    id(\"shop.lint\")")):
        test = "package shop\n\nimport org.junit.Test\n\nclass %s {\n    @Test\n    fun size() {\n        Screen().size()\n    }\n}\n"
        root = self.repo({**GRADLE, "app/build.gradle.kts": GRADLE["app/build.gradle.kts"] + script,
                          "app/src/main/kotlin/shop/Screen.kt": "package shop\n\nclass Screen {\n    fun size() = 1\n}\n",
                          "app/src/test/kotlin/shop/ScreenTest.kt": test % "ScreenTest",
                          "app/src/test/kotlin/shop/ScreenShots.kt": test % "ScreenShots",
                          "app/src/testRelease/kotlin/shop/ReleaseGuardTest.kt": test % "ReleaseGuardTest", **(more or {})})
        self.edit(root, *edit)
        return [w for p in self.report(root)["projects"] for c in p["test_commands"] for w in c if "UnitTest" in w or "shop." in w]

    def test_the_release_task_has_only_the_release_tests(self):
        """It runs the tests of both build types, and the others may need what only a debug build has."""
        found = self.words()
        self.assertIn(":app:testDebugUnitTest", found)
        self.assertEqual(found[found.index(":app:testReleaseUnitTest") + 1:], ["shop.ReleaseGuardTest"])

    def test_a_test_that_the_build_excludes(self):
        left_out = '\nandroid { testOptions { unitTests.all { test -> if (System.getenv("SHOTS") == null) test.exclude("**/ScreenShots*") } } }\n'
        change = ("app/src/main/kotlin/shop/Screen.kt", "= 1", "= 2")
        self.assertEqual(self.words("", None, change), [":app:testDebugUnitTest", ":app:testReleaseUnitTest", "shop.ReleaseGuardTest"])
        self.assertEqual(self.words(left_out, None, change), [":app:testDebugUnitTest", "shop.ScreenTest", ":app:testReleaseUnitTest", "shop.ReleaseGuardTest"])
        own = ("app/src/test/kotlin/shop/ScreenShots.kt", ".size()", ".size() + 1")
        self.assertEqual(self.words("", None, own), [":app:testDebugUnitTest", "shop.ScreenShots"])
        self.assertEqual(self.words(left_out, None, own), [])  # Gradle fails when it finds no test
        for script in ('tasks.withType<Test>().configureEach {\n    if (!project.hasProperty("shots")) {\n        exclude("**/ScreenShots*")\n    }\n}',
                       'tasks.test { exclude("**/other/**", "shop/ScreenShots.class") }', "test {\n    exclude '**/ScreenShots*'\n}"):
            with self.subTest(script):
                self.assertEqual(self.words("\n" + script + "\n", None, own), [])

    def test_an_exclude_that_leaves_no_test_out(self):
        """It is about a coverage report, what is packaged or only some runs."""
        own = ("app/src/test/kotlin/shop/ScreenShots.kt", ".size()", ".size() + 1")
        for script in ('tasks.register<JacocoReport>("cover") {\n    classDirectories.setFrom(fileTree("build") { exclude("**/*Shots*.*", "**/R.class") })\n}',
                       'tasks.withType<Test>().configureEach {\n    doLast { delete(fileTree("build") { exclude("**/*Shots*") }) }\n}',
                       'android { packaging { resources.excludes += "**/*Shots*" } }',
                       'tasks.test { if (project.hasProperty("fast")) exclude("**/ScreenShots*") }',
                       'tasks.test {\n    when (System.getenv("SHARD")) {\n        "2" -> exclude("**/ScreenShots*")\n    }\n}',
                       '// tasks.test { exclude("**/ScreenShots*") }'):
            with self.subTest(script):
                self.assertEqual(self.words("\n" + script + "\n", None, own), [":app:testDebugUnitTest", "shop.ScreenShots"])


class NodeScripts(Edits):
    def after(self, old, new):
        scripts = {"test": "npm run gen && vitest run", "gen": "node gen.js", "test:e2e": "playwright test", "test:ci": "node --test ci/*.mjs", "postinstall": "patch-package"}
        root = self.repo({**SITE, "package.json": json.dumps({"scripts": scripts, "devDependencies": {"vitest": "1"}})})
        self.edit(root, "package.json", old, new)
        return self.scope(root)

    def test_a_script_for_other_tests_runs_none_of_these(self):
        self.assertEqual(self.after("playwright test", "playwright test smoke"), set())
        self.assertEqual(self.after("ci/*.mjs", "ci/*.mjs && npm run test:e2e"), set())

    def test_one_that_these_run_with(self):
        for old, new in (("vitest run", "vitest run --pool forks"), ("gen.js", "gen.js --all"), ("patch-package", "patch-package --reverse")):
            with self.subTest(new):
                self.assertEqual(self.after(old, new), "all")
