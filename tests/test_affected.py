"""`skyhook affected`: which tests a change needs, and the commands that run them."""
import importlib.util
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from skyhook import grammars
from skyhook.affected import NoBase, change_set, find_base
from skyhook.cli import main
from skyhook.config import default_config
from skyhook.impact import diff_hunks
from skyhook.runners import find_projects
from skyhook.workspace import seed_graph

try:
    import mcp  # noqa: F401

    _HAS_MCP = True
except Exception:
    _HAS_MCP = False

GRADLE = {
    ".gitignore": ".skyhook/\n",
    "gradlew": "",
    "settings.gradle.kts": 'include(":core", ":app")\n',
    "core/build.gradle.kts": 'plugins { kotlin("jvm") }\n',
    "app/build.gradle.kts": 'plugins { id("com.android.application") }\n',
    "core/src/main/kotlin/shop/Money.kt": "package shop\n\nclass Money {\n    fun rounded(): Int {\n        return 1\n    }\n}\n",
    "core/src/main/kotlin/shop/Tax.kt": "package shop\n\nobject Tax {\n    fun of(m: Money): Int {\n        return m.rounded()\n    }\n}\n",
    "core/src/main/kotlin/shop/Cart.kt": "package shop\n\nobject Cart {\n    fun total(): Int {\n        return Tax.of(Money())\n    }\n}\n",
    "core/src/main/kotlin/shop/Bill.kt": "package shop\n\nobject Bill {\n    fun due(): Int {\n        return Cart.total()\n    }\n}\n",
    "core/src/main/kotlin/shop/Clock.kt": "package shop\n\nobject Clock {\n    fun now(): Int {\n        return 5\n    }\n}\n",
    "core/src/main/resources/db/V1__a.sql": "select 1;\n",
    "core/src/test/kotlin/shop/BillTest.kt": "package shop\n\nclass BillTest {\n    @Test\n    fun `adds tax`() {\n        Bill.due()\n    }\n}\n",
    "core/src/test/kotlin/shop/ClockTest.kt": "package shop\n\nclass ClockTest {\n    @Test\n    fun ticks() {\n        Clock.now()\n    }\n}\n",
    "core/src/test/kotlin/shop/OtherTest.kt": "package shop\n\nclass OtherTest {\n    @Test\n    fun x() {}\n}\n",
    "core/src/test/kotlin/shop/MoreTest.kt": "package shop\n\nclass MoreTest {\n    @Test\n    fun x() {}\n}\n",
    "core/src/test/kotlin/shop/Fixtures.kt": "package shop\n\nobject Fixtures {\n    fun cart() = 1\n}\n",
    "app/src/main/kotlin/ui/Screen.kt": "package ui\n\nclass Screen\n",
    "app/src/test/kotlin/ui/ScreenTest.kt": "package ui\n\nclass ScreenTest {\n    @Test\n    fun x() {}\n}\n",
    "app/src/androidTest/kotlin/ui/TapTest.kt": "package ui\n\nclass TapTest {\n    @Test\n    fun x() { Screen() }\n}\n",
}
WEB = {
    ".gitignore": ".skyhook/\n",
    "package.json": json.dumps({"scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "1"}}),
    "Dockerfile": "FROM node\n",
    ".github/workflows/ci.yml": "run: npm test\n",
    "src/price.ts": "export function price(n: number) {\n  return n\n}\n",
    "src/menu.ts": "export function menu() {\n  return 1\n}\n",
    "src/price.test.ts": "import { price } from './price'\nit('x', () => { price(1) })\n",
    "src/menu.test.ts": "import { menu } from './menu'\nit('x', () => { menu() })\n",
    "src/docker.test.ts": "it('x', () => { read('Dockerfile') })\n",
    "src/tree.test.ts": "it('x', () => { readdirSync('src') })\n",
    "src/plain.test.ts": "it('x', () => {})\n",
    "e2e/shop.spec.ts": "import { test } from '@playwright/test'\nimport { price } from '../src/price'\n",
}


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout


class Case(unittest.TestCase):
    def repo(self, files):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve() / "repo"
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        git(root, "config", "user.email", "t@example.com")
        git(root, "config", "user.name", "t")
        self.write(root, files)
        git(root, "add", "-A")
        git(root, "commit", "-qm", "init")
        git(root, "switch", "-qc", "work")
        return root

    def write(self, root, files):
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8")

    def edit(self, root, path, old, new):
        text = (root / path).read_text(encoding="utf-8")
        self.assertIn(old, text)
        (root / path).write_text(text.replace(old, new), encoding="utf-8")

    def report(self, root, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["affected", "--repo", str(root), "--json", *args]), 0, err.getvalue())
        return json.loads(out.getvalue())

    def text(self, root):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            main(["affected", "--repo", str(root)])
        return out.getvalue()

    def run_it(self, root, *args):
        return subprocess.run([sys.executable, "-m", "skyhook", "affected", "--repo", str(root), "--run", *args],
                              capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)})

    def affected(self, root, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["affected", "--repo", str(root), "--json", *args])
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())["projects"]

    def picked(self, root, *args):
        return {Path(t["path"]).name.partition(".")[0]: t["why"] for p in self.affected(root, *args) for t in p["tests"]}


@unittest.skipUnless(grammars.get_language("Kotlin", ""), "needs the Kotlin grammar")
class GradleChanges(Case):
    def test_callers_are_followed_three_files_away(self):
        root = self.repo(GRADLE)
        self.edit(root, "core/src/main/kotlin/shop/Money.kt", "return 1", "return 2")
        [project] = self.affected(root)
        self.assertEqual([t["path"].rpartition("/")[2] for t in project["tests"]], ["BillTest.kt"])
        self.assertEqual(project["test_commands"], [["./gradlew", ":core:test", "--tests", "shop.BillTest", "--continue"]])

    def test_committed_and_uncommitted_work_count_alike(self):
        root = self.repo(GRADLE)
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        before = self.picked(root)
        git(root, "commit", "-qam", "work")
        self.assertEqual(self.picked(root), before)
        self.assertEqual(before, {"ClockTest": "calls now"})

    def test_a_new_file_and_a_deleted_one(self):
        root = self.repo(GRADLE)
        (root / "core/src/main/kotlin/shop/Clock.kt").unlink()
        self.assertEqual(self.picked(root), {"ClockTest": "it names Clock"})
        git(root, "checkout", "-q", ".")
        self.write(root, {"core/src/test/kotlin/shop/NewTest.kt": "package shop\n\nclass NewTest {\n    @Test\n    fun x() {}\n}\n"})
        self.assertEqual(self.picked(root), {"NewTest": "changed"})

    def test_code_no_test_reaches_runs_its_module(self):
        root = self.repo(GRADLE)
        self.edit(root, "app/src/main/kotlin/ui/Screen.kt", "class Screen", "class Page")
        self.write(root, {"app/src/test/kotlin/ui/ScreenTest.kt": GRADLE["app/src/test/kotlin/ui/ScreenTest.kt"].replace("Screen", "Any")})
        git(root, "commit", "-qam", "base")
        git(root, "branch", "-f", "main")
        self.edit(root, "app/src/main/kotlin/ui/Screen.kt", "class Page", "open class Page")
        [project] = self.affected(root)
        self.assertEqual((project["scope"], project["test_commands"]), ("module", [["./gradlew", ":app:testDebugUnitTest", "--continue"]]))

    def test_a_migration_no_test_names_runs_its_module(self):
        root = self.repo(GRADLE)
        self.write(root, {"core/src/main/resources/db/V2__b.sql": "select 2;\n"})
        [project] = self.affected(root)
        self.assertEqual((project["scope"], project["test_commands"]), ("module", [["./gradlew", ":core:test", "--continue"]]))
        self.assertIn("V2__b.sql", project["reason"])

    def test_a_build_file_runs_everything(self):
        root = self.repo(GRADLE)
        self.edit(root, "core/build.gradle.kts", "jvm", "jvm ")
        [project] = self.affected(root)
        self.assertEqual((project["scope"], len(project["tests"])), ("all", 5))
        self.assertEqual(project["test_commands"], [["./gradlew", ":app:testDebugUnitTest", ":core:test", "--continue"]])

    def test_a_module_without_tests_runs_the_modules_that_use_it(self):
        files = {k: v for k, v in GRADLE.items() if not k.startswith("core/src/test/")}
        files["app/build.gradle.kts"] += 'dependencies { implementation(project(":core")) }\n'
        files["settings.gradle.kts"] = 'include(":core", ":app", ":tools")\n'
        files["tools/build.gradle.kts"] = 'plugins { kotlin("jvm") }\n'
        files["tools/src/test/kotlin/t/ToolTest.kt"] = "package t\n\nclass ToolTest {\n    @Test\n    fun x() {}\n}\n"
        root = self.repo(files)
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        [project] = self.affected(root)
        self.assertEqual((project["scope"], project["test_commands"]), ("module", [["./gradlew", ":app:testDebugUnitTest", "--continue"]]))
        self.edit(root, "app/build.gradle.kts", 'dependencies { implementation(project(":core")) }\n', "")
        git(root, "commit", "-qam", "base")
        git(root, "branch", "-f", "main")
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 6", "return 7")
        [project] = self.affected(root)
        self.assertEqual((project["scope"], len(project["tests"])), ("all", 2), "nobody says who uses it")

    LAYERS = {**GRADLE, "settings.gradle.kts": 'include(":core", ":app", ":cli")\n',
              "app/build.gradle.kts": 'plugins { id("com.android.application") }\ndependencies { implementation(project(":core")) }\n',
              "cli/build.gradle.kts": 'plugins { kotlin("jvm") }\ndependencies { implementation(projects.core) }\n',
              "cli/src/main/kotlin/c/Main.kt": "package c\n\nfun main() {\n    println(1)\n}\n"}

    def test_the_build_is_the_changed_module_and_its_users(self):
        root = self.repo(self.LAYERS)
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        [project] = self.affected(root)
        self.assertEqual(project["test_commands"], [["./gradlew", ":core:test", "--tests", "shop.ClockTest", "--continue"]])
        self.assertEqual(project["build_commands"], [["./gradlew", ":app:compileDebugUnitTestSources", ":app:compileDebugAndroidTestSources",
                                                      ":cli:testClasses", "--continue"]], "the tests already compile :core")

    def test_a_module_nobody_uses_is_built_and_reported_when_it_has_no_tests(self):
        root = self.repo(self.LAYERS)
        self.edit(root, "cli/src/main/kotlin/c/Main.kt", "1", "2")
        report = self.report(root)
        [project] = report["projects"]
        self.assertEqual((project["scope"], project["test_commands"]), ("none", []))
        self.assertEqual(project["build_commands"], [["./gradlew", ":cli:testClasses", "--continue"]])
        self.assertEqual(report["untested"], ["cli/src/main/kotlin/c/Main.kt"])
        self.assertIn("Build: ./gradlew :cli:testClasses", self.text(root))

    def test_a_module_build_file_concerns_that_module_and_its_users(self):
        root = self.repo(self.LAYERS)
        self.edit(root, "app/build.gradle.kts", "dependencies {", "dependencies {\n    implementation(\"a:b:1\")\n")
        [project] = self.affected(root)
        self.assertEqual((project["scope"], project["test_commands"]), ("module", [["./gradlew", ":app:testDebugUnitTest", "--continue"]]))
        self.assertEqual(project["reason"], "app/build.gradle.kts changed")
        self.assertEqual(project["build_commands"], [["./gradlew", ":app:compileDebugAndroidTestSources", "--continue"]])
        self.edit(root, "core/build.gradle.kts", "jvm", "jvm ")
        self.assertEqual(self.affected(root)[0]["scope"], "all")

    def test_everything_can_be_asked_for_without_a_base(self):
        root = self.repo(self.LAYERS)
        git(root, "branch", "-m", "main", "trunk")
        [project] = self.affected(root, "--all")
        self.assertEqual((project["scope"], project["reason"]), ("all", "--all was given"))
        self.assertEqual(project["test_commands"], [["./gradlew", ":app:testDebugUnitTest", ":core:test", "--continue"]])
        self.assertEqual(project["build_commands"], [["./gradlew", ":app:compileDebugAndroidTestSources", ":cli:testClasses", "--continue"]])

    def test_loose_code_beside_the_modules_has_no_task(self):
        loose = {"theme/Color.kt": "package theme\n\nval ink = 1\n"}
        offered = "plugins {\n    alias(libs.plugins.android.application) apply false\n    kotlin(\"jvm\") version \"2\" apply false // for :core\n}\n"
        for script in (offered, None, "// kotlin(\"jvm\")\n"):
            root = self.repo({**self.LAYERS, **loose, **({"build.gradle.kts": script} if script else {})})
            self.assertEqual(self.affected(root, "--all")[0]["build_commands"],
                             [["./gradlew", ":app:compileDebugAndroidTestSources", ":cli:testClasses", "--continue"]], script)
        for script in ('plugins { kotlin("jvm") }\n', "apply plugin: 'java'\n", "allprojects { apply(plugin = \"java\") }\n"):
            root = self.repo({**self.LAYERS, **loose, "build.gradle.kts": script})
            self.assertIn(":testClasses", self.affected(root, "--all")[0]["build_commands"][0], script)

    def test_a_job_can_ask_for_one_build_tool(self):
        root = self.repo({**self.LAYERS, "requirements.txt": "", "tests/test_a.py": "import os\nimport unittest\n\n\nclass A(unittest.TestCase):\n    def test_a(self):\n        os.walk('.')\n",
                          "tools/run_test.go": "package tools\n", "tools/run.go": "package tools\n"})
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        self.write(root, {"tools/run.go": "package tools\n\n"})
        self.assertEqual([p["tool"] for p in self.affected(root)], ["gradle", "python"])
        self.assertEqual([p["tool"] for p in self.affected(root, "--tool", "gradle")], ["gradle"])
        self.assertEqual([p["tool"] for p in self.affected(root, "--tool", "python", "--tool", "gradle")], ["gradle", "python"])
        self.assertEqual(self.run_it(root, "--tool", "python").returncode, 0, "the Go tests are another job's")
        self.assertEqual(self.run_it(root, "--tool", "mix").returncode, 0)

    def test_a_device_test_is_compiled(self):
        root = self.repo(self.LAYERS)
        self.edit(root, "app/src/androidTest/kotlin/ui/TapTest.kt", "Screen()", "Screen(); Screen()")
        self.assertIn(":app:compileDebugAndroidTestSources", self.affected(root)[0]["build_commands"][0])

    @unittest.skipUnless(_HAS_MCP, "mcp extra not installed")
    def test_an_agent_can_ask(self):
        import asyncio

        from skyhook.cli import _ensure_graph
        from skyhook.mcp_server import LazyGraphStore, build_server

        root = self.repo(self.LAYERS)

        store = LazyGraphStore(lambda: _ensure_graph(root, default_config(), root / ".skyhook"), refresh_interval=3600)
        self.addCleanup(store.close)
        server = build_server(store, repo_root=root)

        def ask(**arguments):
            result = asyncio.run(server.call_tool("affected", arguments))
            return json.loads((result[0] if isinstance(result, tuple) else result)[0].text)

        self.assertEqual(ask()["projects"], [])
        self.assertNotIn("run", ask())
        # Lines added above the edit: a map from before it would point at the wrong function.
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "    fun now", "    fun a() = 1\n\n    fun b() = 2\n\n    fun now")
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        answer = ask()
        self.assertEqual((answer["changed"], answer["run"]), (1, "skyhook affected --run"))
        [project] = answer["projects"]
        self.assertEqual(project["test"], ["./gradlew :core:test --tests shop.ClockTest --continue"])
        self.assertEqual(project["build"], ["./gradlew :app:compileDebugUnitTestSources :app:compileDebugAndroidTestSources :cli:testClasses --continue"])
        self.assertEqual((project["testFiles"], len(project["tests"])), ("1 of 5", 1))
        self.assertIn("no such commit", ask(base="nope")["error"])
        with patch.object(store, "refresh", side_effect=RuntimeError("disk full")):
            answer = ask()
        self.assertEqual((answer["projects"][0]["reason"], answer["warning"]), ("there is no map of the code", "disk full"))

    def test_no_map_runs_everything(self):
        root = self.repo(GRADLE)
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        with patch("skyhook.cli._ensure_graph", side_effect=sqlite3.OperationalError("disk I/O error")):
            [project] = self.affected(root)
        self.assertEqual((project["scope"], project["reason"]), ("all", "there is no map of the code"))

    def test_a_test_picked_in_one_module_does_not_excuse_another(self):
        root = self.repo({**GRADLE, "app/src/main/kotlin/ui/Fmt.kt": "package ui\n\nobject Fmt {\n    fun sep() = 1\n}\n"})
        self.edit(root, "app/src/main/kotlin/ui/Fmt.kt", "= 1", "= 2")
        self.edit(root, "core/src/test/kotlin/shop/MoreTest.kt", "fun x", "fun y")
        [project] = self.affected(root)
        self.assertEqual(project["test_commands"], [["./gradlew", ":app:testDebugUnitTest", ":core:test", "--tests", "shop.MoreTest", "--continue"]])

    def test_code_without_a_test_is_reported_when_its_module_is_not_run_whole(self):
        root = self.repo(GRADLE)
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        self.write(root, {"core/src/main/kotlin/shop/Lonely.kt": "package shop\n\nobject Lonely {\n    fun x() = 1\n}\n"})
        report = self.report(root)
        self.assertEqual([t["path"].rpartition("/")[2] for t in report["projects"][0]["tests"]], ["ClockTest.kt"])
        self.assertEqual(report["untested"], ["core/src/main/kotlin/shop/Lonely.kt"])

    def test_calls_inside_a_file_do_not_count_as_distance(self):
        chain = "".join(f"    fun s{n}(): Int {{\n        return s{n + 1}()\n    }}\n" for n in range(6))
        root = self.repo({**GRADLE, "core/src/main/kotlin/shop/Deep.kt": f"package shop\n\nobject Deep {{\n{chain}    fun s6(): Int {{\n        return 1\n    }}\n}}\n",
                          "core/src/main/kotlin/shop/Api.kt": "package shop\n\nobject Api {\n    fun get(): Int {\n        return Deep.s0()\n    }\n}\n",
                          "core/src/test/kotlin/shop/ApiTest.kt": "package shop\n\nclass ApiTest {\n    @Test\n    fun x() {\n        Api.get()\n    }\n}\n"})
        self.edit(root, "core/src/main/kotlin/shop/Deep.kt", "return 1", "return 2")
        self.assertEqual(self.picked(root), {"ApiTest": "reaches s6"})

    def test_a_readme_beside_code_is_documentation(self):
        root = self.repo({**GRADLE, "core/src/main/kotlin/shop/README.md": "a\n"})
        self.write(root, {"core/src/main/kotlin/shop/README.md": "b\n"})
        self.assertEqual(self.affected(root), [])

    def test_an_edited_base_test_picks_the_tests_that_extend_it(self):
        root = self.repo({**GRADLE, "core/src/test/kotlin/shop/BaseRepoTest.kt": "package shop\n\nabstract class BaseRepoTest {\n    @Test\n    fun x() {}\n}\n",
                          "core/src/test/kotlin/shop/SqlRepoTest.kt": "package shop\n\nclass SqlRepoTest : BaseRepoTest()\n",
                          "core/src/test/kotlin/shop/MemRepoTest.kt": "package shop\n\nclass MemRepoTest : BaseRepoTest() {\n    @Test\n    fun y() {}\n}\n"})
        self.edit(root, "core/src/test/kotlin/shop/BaseRepoTest.kt", "fun x", "fun z")
        [project] = self.affected(root)
        self.assertEqual(project["test_commands"], [["./gradlew", ":core:test", "--tests", "shop.MemRepoTest", "--tests", "shop.SqlRepoTest", "--continue"]])

    def test_a_resource_picks_the_tests_of_the_code_that_reads_it(self):
        root = self.repo({**GRADLE, "core/src/main/resources/hours.json": "{}\n", "core/src/main/kotlin/shop/Clock.kt":
                          GRADLE["core/src/main/kotlin/shop/Clock.kt"].replace("return 5", 'return read("/hours.json")')})
        self.write(root, {"core/src/main/resources/hours.json": '{"open": 9}\n'})
        self.assertEqual(self.picked(root), {"ClockTest": "calls now, which reads hours.json"})

    def test_other_inputs_in_a_source_folder_run_the_module(self):
        for path in ("core/src/main/sqldelight/shop/User.sq", "core/src/main/proto/a.proto", "app/src/main/res/values/strings.xml",
                     "app/src/main/AndroidManifest.xml", "core/src/main/resources/prompts/intro.md"):
            root = self.repo({**GRADLE, path: "one\n"})
            self.write(root, {path: "two\n"})
            [project] = self.affected(root)
            self.assertEqual((project["scope"], project["reason"]), ("module", f"no test was found for {path}"), path)

    def test_a_workflow_that_does_not_run_this_tool_leaves_it_alone(self):
        root = self.repo({**GRADLE, ".github/workflows/deploy.yml": "run: ./deploy.sh\n", ".github/workflows/test.yml": "run: ./gradlew test\n"})
        self.write(root, {".github/workflows/deploy.yml": "run: ./deploy.sh now\n"})
        self.assertEqual(self.affected(root), [])
        self.write(root, {".github/workflows/test.yml": "run: ./gradlew test -i\n"})
        self.assertEqual(self.affected(root)[0]["scope"], "all")

    def test_a_shared_test_helper_picks_its_users(self):
        root = self.repo({**GRADLE, "core/src/test/kotlin/shop/OtherTest.kt":
                          "package shop\n\nclass OtherTest {\n    @Test\n    fun x() { Fixtures.cart() }\n}\n"})
        self.edit(root, "core/src/test/kotlin/shop/Fixtures.kt", "= 1", "= 2")
        self.assertEqual(list(self.picked(root)), ["OtherTest"])


@unittest.skipUnless(grammars.get_language("TypeScript", ""), "needs the TypeScript grammar")
class WebChanges(Case):
    def test_code_picks_its_tests_and_the_ones_that_read_the_tree(self):
        root = self.repo(WEB)
        self.edit(root, "src/price.ts", "return n", "return n + 1")
        [project] = self.affected(root)
        self.assertEqual({t["path"]: t["why"] for t in project["tests"]},
                         {"src/price.test.ts": "calls price", "src/tree.test.ts": "it reads the source tree"})
        self.assertEqual(project["test_commands"], [["npx", "vitest", "run", "src/price.test.ts", "src/tree.test.ts"]])

    def test_a_file_that_is_not_code_picks_the_tests_that_name_it(self):
        root = self.repo(WEB)
        self.edit(root, "Dockerfile", "node", "node:26")
        self.assertEqual(self.picked(root)["docker"], "it names Dockerfile")
        self.assertNotIn("price", self.picked(root))

    def test_documentation_needs_no_tests(self):
        root = self.repo(WEB)
        self.write(root, {"README.md": "# Shop\n"})
        self.assertEqual(self.affected(root), [])

    def test_nothing_changed(self):
        self.assertEqual(self.affected(self.repo(WEB)), [])

    def test_a_workflow_or_lockfile_runs_everything(self):
        for path in (".github/workflows/ci.yml", "package-lock.json", "vitest.config.ts", "tsconfig.json"):
            root = self.repo(WEB)
            self.write(root, {path: "changed: npm test\n"})
            [project] = self.affected(root)
            self.assertEqual((project["scope"], project["test_commands"]), ("all", [["npx", "vitest", "run"]]), path)

    def test_a_change_the_checkout_leaves_out_still_counts(self):
        root = self.repo({"README.md": "# Shop\n", ".github/workflows/ci.yml": "run: npm test\n",
                          **{f"web/{name}": text for name, text in WEB.items()}})
        git(root, "rm", "-q", "README.md")
        self.write(root, {".github/workflows/ci.yml": "run: npm test -- --bail\n"})
        git(root, "commit", "-qam", "ci")
        git(root, "sparse-checkout", "set", "web")
        self.assertFalse((root / ".github").exists())
        [project] = self.affected(root)
        self.assertEqual((project["root"], project["scope"]), ("web", "all"))

    def test_a_workflow_that_is_gone_is_not_one_that_changed(self):
        root = self.repo({**WEB, ".github/workflows/ci.yml": "run: npm test\n"})
        (root / ".github/workflows/ci.yml").unlink()
        self.assertEqual(list(self.picked(root)), ["tree"])

    def test_a_workspace_lockfile_above_the_package_runs_it(self):
        for path in ("pnpm-lock.yaml", "tsconfig.base.json", ".npmrc", "package.json"):
            root = self.repo({"package.json": '{"workspaces": ["p/*"]}', **{f"p/a/{name}": text for name, text in WEB.items()}})
            self.write(root, {path: '{"workspaces": ["p/*"], "x": 1}\n'})
            [project] = self.affected(root)
            self.assertEqual((project["root"], project["scope"]), ("p/a", "all"), path)

    def test_a_helper_beside_the_tests_picks_the_ones_that_import_it(self):
        for runner in ("vitest", "jest"):
            root = self.repo({**WEB, "package.json": json.dumps({"devDependencies": {runner: "1"}}),
                              "src/__tests__/helpers.ts": "export const make = () => 1\n",
                              "src/__tests__/a.test.ts": "import { make } from './helpers'\nit('x', () => { make() })\n"})
            self.edit(root, "src/__tests__/helpers.ts", "1", "2")
            self.assertEqual(sorted(self.picked(root)), ["a", "tree"], runner)

    def test_a_changed_test_does_not_pull_in_the_tests_of_its_subject(self):
        root = self.repo({**WEB, "src/cart.test.ts": "import { price } from './price'\nit('x', () => { price(2) })\n"})
        self.edit(root, "src/price.test.ts", "price(1)", "price(3)")
        self.assertNotIn("cart", self.picked(root))

    def test_data_that_only_untested_code_reads_follows_the_rule_for_code(self):
        # A ledger that a script checks, changed along with the feature it lists.
        root = self.repo({**WEB, "tests/journeys.json": "[1]\n", "tools/check.mjs": "export const ledger = 'tests/journeys.json'\n"})
        self.write(root, {"tests/journeys.json": "[1, 2]\n"})
        self.assertIn("plain", self.picked(root), "on its own, nothing says which test it needs")
        self.edit(root, "src/menu.ts", "return 1", "return 2")
        self.assertIn("menu", self.picked(root))
        self.assertNotIn("plain", self.picked(root))
        self.assertEqual(self.report(root)["untested"], ["tests/journeys.json"])
        self.write(root, {"tests/table.json": "[]\n"})  # named nowhere, so any test may read it
        self.assertIn("plain", self.picked(root))

    def test_a_test_of_nodes_own_runner_is_not_for_vitest(self):
        # Vitest fails when all it is given are files it doesn't run.
        root = self.repo({**WEB, "scripts/lock.mjs": "export function lock() {\n  return 1\n}\n",
                          "scripts/lock.test.mjs": "import { test } from 'node:test'\nimport { lock } from './lock.mjs'\ntest('x', () => { lock() })\n",
                          "scripts/old.test.cjs": "const test = require(\"node:test\")\ntest('x', () => {})\n"})
        self.edit(root, "scripts/lock.mjs", "return 1", "return 2")
        shown = str(self.report(root)["projects"])
        self.assertNotIn("lock.test.mjs", shown)
        self.assertNotIn("old.test.cjs", shown)

    def test_a_vitest_test_that_only_mentions_nodes_runner_is_still_one(self):
        for text in ("const source = \"import { test } from 'node:test'\"", "// ported from \"node:test\"",
                     "import type { TestContext } from 'node:test'", "const source = `\nimport { test } from 'node:test'\n`"):
            with self.subTest(text):
                root = self.repo({**WEB, "src/conv.test.ts": f"import {{ it }} from 'vitest'\nimport {{ menu }} from './menu'\n{text}\nit('x', () => {{ menu() }})\n"})
                self.edit(root, "src/menu.ts", "return 1", "return 2")
                self.assertIn("conv", self.picked(root))

    def test_only_the_path_of_a_data_file_says_who_reads_it(self):
        for text, whole in (("load('data.json')", True), ("load('other/data.json')", True), ("load('../src/data.json')", False),
                            ("load('src/data.json')", False), ("1 // see src/data.json", True), ("1 // see `src/data.json`", True),
                            ("load('./data.json')", True)):
            with self.subTest(text):
                root = self.repo({**WEB, "src/data.json": "[1]\n", "tools/load.mjs": f"export const table = {text}\n"})
                self.write(root, {"src/data.json": "[2]\n"})
                self.edit(root, "src/menu.ts", "return 1", "return 2")
                self.assertEqual("plain" in self.picked(root), whole)

    def test_a_partial_path_is_the_nearest_file_that_has_it(self):
        for near, whole in ((False, False), (True, True)):
            with self.subTest(near):
                root = self.repo({**WEB, "src/data/x.json": "[1]\n", "src/other/load.mjs": "export const table = load('data/x.json')\n",
                                  **({"src/other/data/x.json": "[1]\n"} if near else {})})
                self.write(root, {"src/data/x.json": "[2]\n"})
                self.edit(root, "src/menu.ts", "return 1", "return 2")
                self.assertEqual("plain" in self.picked(root), whole)

    def test_the_same_path_inside_another_module_is_another_file(self):
        root = self.repo({"mix.exs": "", **{f"apps/{app}/{name}": text for app in "ab" for name, text in {
            "mix.exs": "", "priv/rates.json": "1\n", "test/plain_test.exs": f"defmodule {app.upper()}.PlainTest do\nend\n",
            "lib/x.ex": f"defmodule {app.upper()}.X do\n  def x, do: 1\nend\n",
            "test/x_test.exs": f"defmodule {app.upper()}.XTest do\n  test \"x\" do\n    {app.upper()}.X.x()\n  end\nend\n"}.items()},
            "apps/b/lib/load.ex": 'defmodule B.Load do\n  def load, do: File.read!("priv/rates.json")\nend\n'})
        self.write(root, {"apps/a/priv/rates.json": "2\n"})
        self.edit(root, "apps/a/lib/x.ex", "do: 1", "do: 2")
        self.assertIn("apps/a/test/plain_test.exs", str(self.report(root)["projects"]))

    def test_imported_data_and_snapshots(self):
        root = self.repo({**WEB, "src/prices.json": "[1]\n", "src/price.ts": "import table from './prices.json'\n" + WEB["src/price.ts"],
                          "src/__snapshots__/menu.test.ts.snap": "a\n"})
        self.write(root, {"src/prices.json": "[2]\n"})
        self.assertIn("price", self.picked(root))
        self.assertNotIn("menu", self.picked(root))
        git(root, "checkout", "-q", ".")
        self.write(root, {"src/__snapshots__/menu.test.ts.snap": "b\n"})
        self.assertIn("menu", self.picked(root))

    def test_a_word_that_is_also_a_file_name_is_not_a_mention(self):
        root = self.repo({**WEB, "src/ui/button.tsx": "export const Button = () => 1\n",
                          "src/nav.test.ts": "it('x', () => { screen.getByRole('button') })\n"})
        self.edit(root, "src/ui/button.tsx", "1", "2")
        report = self.report(root)
        self.assertEqual((report["projects"][0]["scope"], report["projects"][0]["reason"]), ("all", "no test was found for src/ui/button.tsx"))

    def test_a_workflow_that_only_uses_npm_leaves_the_tests_alone(self):
        root = self.repo(WEB)
        self.write(root, {".github/workflows/image.yml": "run: npm ci && npm run app-version:check\n"})
        self.assertEqual(list(self.picked(root)), ["tree"])

    def test_types_are_checked(self):
        for scripts, build in (({}, ["npx", "tsc", "--noEmit"]), ({"typecheck": "tsc -b"}, ["npm", "run", "typecheck"])):
            root = self.repo({**WEB, "tsconfig.json": "{}", "package.json": json.dumps(
                {"scripts": {"test": "vitest run", "build": "vite build", **scripts}, "devDependencies": {"vitest": "1", "typescript": "5"}})})
            self.edit(root, "src/price.ts", "return n", "return n + 1")
            self.assertEqual(self.affected(root)[0]["build_commands"], [build])
            self.write(root, {"package-lock.json": "{}"})
            self.assertEqual(self.affected(root)[0]["build_commands"], [build, ["npm", "run", "build"]])

    def test_what_only_the_bundler_reads_is_built_and_not_tested(self):
        root = self.repo({**WEB, "next.config.mjs": "export default {}\n", "package.json": json.dumps(
            {"scripts": {"test": "vitest run", "build": "next build"}, "devDependencies": {"vitest": "1"}})})
        (root / "src/tree.test.ts").unlink()
        git(root, "commit", "-qam", "x")
        git(root, "branch", "-f", "main")
        self.write(root, {"next.config.mjs": "export default { a: 1 }\n"})
        [project] = self.affected(root)
        self.assertEqual((project["scope"], project["build_commands"]), ("none", [["npm", "run", "build"]]))

    def test_a_package_without_tests_is_still_built(self):
        root = self.repo({"web/package.json": json.dumps({"scripts": {"build": "vite build"}, "devDependencies": {"typescript": "5"}}),
                          "web/pnpm-lock.yaml": "", "web/tsconfig.json": "{}", "web/src/a.ts": "export const a = 1\n"})
        self.edit(root, "web/src/a.ts", "1", "2")
        report = self.report(root)
        self.assertEqual([(p["root"], p["build_commands"], p["test_commands"]) for p in report["projects"]],
                         [("web", [["npx", "tsc", "--noEmit"]], [])])
        self.assertEqual(report["untested"], ["web/src/a.ts"])

    def test_create_react_app(self):
        root = self.repo({**WEB, "package.json": json.dumps({"scripts": {"test": "react-scripts test"}})})
        self.edit(root, "src/menu.ts", "return 1", "return 2")
        self.assertEqual(self.affected(root)[0]["test_commands"],
                         [["npx", "react-scripts", "test", "--watchAll=false", "src/menu.test.ts", "src/tree.test.ts"]])

    def test_a_package_inside_the_repository_runs_in_its_folder(self):
        root = self.repo({f"web/{name}": text for name, text in WEB.items()})
        self.edit(root, "web/src/menu.ts", "return 1", "return 2")
        [project] = self.affected(root)
        self.assertEqual((project["root"], project["test_commands"]), ("web", [["npx", "vitest", "run", "src/menu.test.ts", "src/tree.test.ts"]]))

    def test_the_base_can_be_named_and_a_bad_one_is_an_error(self):
        root = self.repo(WEB)
        self.edit(root, "src/price.ts", "return n", "return n + 1")
        git(root, "commit", "-qam", "one")
        self.assertEqual(self.affected(root, "--base", "HEAD"), [])
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["affected", "--repo", str(root), "--base", "nope"]), 2)
        self.assertIn("nope", err.getvalue())

    def test_a_shallow_checkout_says_so_instead_of_picking_nothing(self):
        root = self.repo(WEB)
        git(root, "commit", "-q", "--allow-empty", "-m", "two")
        shallow = root.parent / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", "work", f"file://{root}", str(shallow)], check=True, capture_output=True)
        git(shallow, "fetch", "-q", "--depth", "1", "origin", "main:refs/remotes/origin/main")
        with self.assertRaisesRegex(NoBase, "full history"):
            find_base(shallow, "origin/main")


class Renamed(Case):
    """What a file imports under another name is still what it uses."""

    def check(self, files, change, expected):
        root = self.repo(files)
        self.edit(root, *change)
        self.assertEqual(sorted(self.picked(root)), expected)

    def test_a_python_test_or_module_that_renames_an_import(self):
        self.check({".gitignore": ".skyhook/\n", "pyproject.toml": "[tool.pytest.ini_options]\n", "shop/__init__.py": "",
                    "shop/rates.py": "def rate():\n    return 1\n", "shop/cart.py": "from shop.rates import rate\n\n\ndef total():\n    return rate()\n",
                    "shop/other.py": "def total():\n    return 5\n",
                    "shop/bill.py": "from shop.cart import (\n    total as cart_total,\n)\n\n\ndef bill():\n    return cart_total()\n",
                    "tests/test_cart.py": "from shop.cart import total as subject\n\n\ndef test_it():\n    assert subject() == 1\n",
                    "tests/test_bill.py": "from shop.bill import bill\n\n\ndef test_it():\n    assert bill() == 1\n",
                    "tests/test_module.py": "from shop import cart as c\n\n\ndef test_it():\n    assert c.total() == 1\n",
                    "tests/test_rates.py": "from shop.rates import rate\n\n\ndef test_it():\n    assert rate() == 1\n",
                    "tests/test_other.py": "from shop.other import total as subject\n\n\ndef test_it():\n    assert subject() == 5\n"},
                   ("shop/rates.py", "return 1", "return 2"), ["test_bill", "test_cart", "test_module", "test_rates"])

    def test_a_typescript_test_that_renames_an_import(self):
        self.check({**{k: v for k, v in WEB.items() if not k.startswith("src/")},
                    "src/rates.ts": "export function rate() {\n  return 1;\n}\n",
                    "src/cart.ts": "import { rate } from './rates';\nexport function total() {\n  return rate();\n}\n",
                    "src/other.ts": "export function total() {\n  return 5;\n}\n",
                    "src/rates.test.ts": "import { rate } from './rates';\nit('r', () => { expect(rate()).toBe(1); });\n",
                    "src/a.test.ts": "import { total as subject } from './cart';\nit('a', () => { expect(subject()).toBe(1); });\n",
                    "src/b.test.ts": "import { total as subject } from './other';\nit('b', () => { expect(subject()).toBe(5); });\n"},
                   ("src/rates.ts", "return 1", "return 2"), ["a", "rates"])


class FunctionsPassedOn(Case):
    """`rows` hands `price` on without calling it, and a test calls only `rows`."""

    PROJECTS = {
        "Elixir": {"mix.exs": "", "lib/shop.ex": "defmodule Shop do\n  def rows(xs), do: Enum.map(xs, &price/1)\n  def price(x), do: x + 1\nend\n",
                   "test/rows_test.exs": "defmodule RowsTest do\n  test \"x\" do\n    Shop.rows([1])\n  end\nend\n", "test/other_test.exs": "defmodule OtherTest do\nend\n"},
        "Kotlin": {**{k: v for k, v in GRADLE.items() if "/src/" not in k},
                   "core/src/main/kotlin/shop/Shop.kt": "package shop\n\nfun price(x: Int) = x + 1\n\nfun rows(xs: List<Int>) = xs.map(::price)\n",
                   "core/src/test/kotlin/shop/RowsTest.kt": "package shop\n\nclass RowsTest {\n    @Test fun x() { rows(listOf(1)) }\n}\n",
                   "core/src/test/kotlin/shop/OtherTest.kt": "package shop\n\nclass OtherTest {\n    @Test fun x() {}\n}\n"},
        "Python": {"pyproject.toml": "[tool.pytest.ini_options]\n", "shop.py": "def price(x):\n    return x + 1\n\n\ndef rows(xs):\n    return sorted(xs, key=price)\n",
                   "tests/test_rows.py": "from shop import rows\n\n\ndef test_x():\n    rows([1])\n", "tests/test_other.py": "def test_x():\n    pass\n"},
        "TypeScript": {"package.json": WEB["package.json"], "src/price.ts": "export function price(x: number) {\n  return x + 1\n}\n",
                       "src/shop.ts": "import { price } from './price'\nexport function rows(xs: number[]) {\n  return xs.map(price)\n}\n",
                       "src/rows.test.ts": "import { rows } from './shop'\nit('x', () => { rows([1]) })\n", "src/other.test.ts": "it('x', () => {})\n"},
        "Swift": {"Package.swift": "", "Sources/Shop/Shop.swift": "public func price(_ x: Int) -> Int {\n    x + 1\n}\npublic func rows(_ xs: [Int]) -> [Int] {\n    xs.map(price)\n}\n",
                  "Tests/ShopTests/RowsTests.swift": "import XCTest\nclass RowsTests: XCTestCase {\n    func testX() { rows([1]) }\n}\n",
                  "Tests/ShopTests/OtherTests.swift": "import XCTest\nclass OtherTests: XCTestCase {\n    func testX() {}\n}\n"},
    }

    def test_a_change_to_the_function_picks_the_test(self):
        for language, files in self.PROJECTS.items():
            if not grammars.get_language(language, ""):
                continue
            with self.subTest(language):
                root = self.repo({".gitignore": ".skyhook/\n", **files})
                self.edit(root, next(path for path, text in files.items() if "x + 1" in text), "x + 1", "x + 2")
                self.assertEqual(list(self.picked(root)), [Path(path).name.partition(".")[0] for path in files if "rows" in path.lower()])


class NamesakesOfAMethod(Case):
    """`Foo` and `Bar` both have a `save`, `Checkout` uses the first, and one is changed."""

    @staticmethod
    def projects():
        def both(path, text):
            return {path.format(name): text.replace("NAME", name) for name in ("Foo", "Bar")}

        gradle = {k: v for k, v in GRADLE.items() if "/src/" not in k}
        yield "Swift", {"Package.swift": "", **both("Sources/S/{}.swift", "public class NAME {\n    public func save(_ x: Int) -> Int {\n        x + 1\n    }\n}\n"),
                        "Sources/S/Checkout.swift": "public class Checkout {\n    let store: Foo = Foo()\n    public func pay() -> Int {\n        store.save(1)\n    }\n}\n",
                        "Tests/STests/CheckoutTests.swift": "import XCTest\nclass CheckoutTests: XCTestCase {\n    func testX() { Checkout().pay() }\n}\n",
                        **both("Tests/STests/{}Tests.swift", "import XCTest\nclass NAMETests: XCTestCase {\n    func testX() { NAME().save(1) }\n}\n")}
        yield "Swift", {"Package.swift": "", **both("Sources/S/{}.swift", "public class NAME {}\n"), **both("Sources/S/{}+Save.swift", "extension NAME {\n    func save(_ x: Int) -> Int {\n        x + 1\n    }\n}\n"),
                        "Sources/S/Foo+Pay.swift": "extension Foo {\n    public func pay() -> Int {\n        save(1)\n    }\n}\n",
                        "Tests/STests/PayTests.swift": "import XCTest\nclass PayTests: XCTestCase {\n    func testX() { made().pay() }\n}\n",
                        "Tests/STests/BarTests.swift": "import XCTest\nclass BarTests: XCTestCase {\n    func testX() { Bar().save(1) }\n}\n"}
        yield "Elixir", {"mix.exs": "", **both("lib/{}.ex", "defmodule NAME do\n  def save(x) when x > 9, do: x\n\n  def save(x), do: x + 1\nend\n"),
                         "lib/checkout.ex": "defmodule Checkout do\n  def pay, do: Foo.save(1)\nend\n", "test/checkout_test.exs": "defmodule CheckoutTest do\n  test \"x\", do: Checkout.pay()\nend\n",
                         **both("test/{}_test.exs", "defmodule NAMETest do\n  test \"x\", do: NAME.save(1)\nend\n")}
        yield "Kotlin", {**gradle, **both("core/src/main/kotlin/shop/{}.kt", "package shop\n\nclass NAME {\n    fun save(x: String) = 0\n\n    fun one() = 1\n\n    fun save(x: Int) = x + 1\n}\n"),
                         "core/src/main/kotlin/shop/Checkout.kt": "package shop\n\nclass Checkout(private val store: Foo = Foo()) {\n    fun pay() = store.save(1)\n}\n",
                         "core/src/test/kotlin/shop/CheckoutTest.kt": "package shop\n\nclass CheckoutTest {\n    @Test fun x() { Checkout().pay() }\n}\n",
                         **both("core/src/test/kotlin/shop/{}Test.kt", "package shop\n\nclass NAMETest {\n    @Test fun x() { NAME().save(1) }\n}\n")}
        yield "Java", {**gradle, **both("core/src/main/java/shop/{}.java", "package shop;\n\nclass NAME {\n    int save(int x) {\n        return x + 1;\n    }\n}\n"),
                       "core/src/main/java/shop/Checkout.java": "package shop;\n\nclass Checkout {\n    private final Foo store = new Foo();\n\n    int pay() {\n        return store.save(1);\n    }\n}\n",
                       "core/src/test/java/shop/CheckoutTest.java": "package shop;\n\nclass CheckoutTest {\n    @Test void x() { new Checkout().pay(); }\n}\n",
                       **both("core/src/test/java/shop/{}Test.java", "package shop;\n\nclass NAMETest {\n    @Test void x() { new NAME().save(1); }\n}\n")}
        yield "TypeScript", {"package.json": WEB["package.json"], **both("src/{}.ts", "export class NAME {\n  save(x: number) {\n    return x + 1\n  }\n}\n"),
                             "src/stores.ts": "export { Foo } from './Foo'\n",
                             "src/checkout.ts": "import { Foo } from './stores'\nexport class Checkout {\n  store = new Foo()\n  pay() {\n    return this.store.save(1)\n  }\n}\n",
                             "src/checkout.test.ts": "import { Checkout } from './checkout'\nit('x', () => { new Checkout().pay() })\n",
                             **both("src/{}.test.ts", "import { NAME } from './NAME'\nit('x', () => { new NAME().save(1) })\n")}

    def test_only_what_can_mean_the_changed_one_is_picked(self):
        for language, files in self.projects():
            if not grammars.get_language(language, ""):
                continue
            with self.subTest(language, files=len(files)):
                root = self.repo({".gitignore": ".skyhook/\n", **files})
                self.edit(root, next(path for path, text in files.items() if "Foo" in path and "x + 1" in text), "x + 1", "x + 2")
                picked = {name.lower() for name in self.picked(root)}
                self.assertTrue({name for name in picked if "checkout" in name or "pay" in name}, picked)
                self.assertFalse({name for name in picked if "bar" in name}, picked)


class HowFar(Case):
    """A test three files from the change is picked, by whichever way that is seen first."""

    def test_the_shortest_way_counts(self):
        # `main` gets to the change through `beside` in its own file, and through `two` in another, a file further.
        for two, main in (("b", "c"), ("c", "b")):
            with self.subTest(two=two, main=main):
                root = self.repo({".gitignore": ".skyhook/\n", "pyproject.toml": "[tool.pytest.ini_options]\n", "shop/__init__.py": "",
                                  "shop/zero.py": "def zero():\n    return 1\n", "shop/a.py": "from shop.zero import zero\n\n\ndef one():\n    return zero()\n",
                                  f"shop/{two}.py": "from shop.a import one\n\n\ndef two():\n    return one()\n",
                                  f"shop/{main}.py": f"from shop.a import one\nfrom shop.{two} import two\n\n\ndef beside():\n    return one()\n\n\ndef main():\n    return two() + beside()\n",
                                  "shop/last.py": f"from shop.{main} import main\n\n\ndef last():\n    return main()\n",
                                  "tests/test_last.py": "from shop.last import last\n\n\ndef test_it():\n    assert last()\n", "tests/test_zero.py": "from shop.zero import zero\n\n\ndef test_it():\n    assert zero()\n"})
                self.edit(root, "shop/zero.py", "return 1", "return 2")
                self.assertEqual(set(self.picked(root)), {"test_last", "test_zero"})


class PassedToANamesake(Case):
    """`Checkout.save` hands the work to `Foo.save`, which is changed. `BarTest` uses neither."""

    @staticmethod
    def projects():
        gradle = {k: v for k, v in GRADLE.items() if "/src/" not in k}
        swift = "import XCTest\nclass NAMETests: XCTestCase {\n    func testX() { NAME().save(1) }\n}\n"
        kotlin = "package shop\n\nclass NAMETest {\n    @Test fun x() { NAME().save(1) }\n}\n"
        java = "package shop;\n\nclass NAMETest {\n    @Test void x() { new NAME().save(1); }\n}\n"
        python = "from shop.low import NAME\n\n\ndef test_x():\n    assert NAME().save(1)\n"
        web = "import { NAME } from './low'\nit('x', () => { new NAME().save(1) })\n"
        go = "package shop\n\nimport \"testing\"\n\nfunc TestNAME(t *testing.T) { (&NAME{}).Save(1) }\n"
        elixir = "defmodule NAMETest do\n  test \"x\", do: NAME.save(1)\nend\n"

        def tests(path, text, **changed):
            return {path.format(changed.get(name, name)): text.replace("NAME", name).replace("low", name.lower()) for name in ("Foo", "Bar", "Checkout")}

        foo = "{} Foo {{\n    {}save({}) {} x + 1 }}\n}}\n"
        for how in ("store.save(x)", "Foo.save(x)"):
            static = "static " if how.startswith("Foo") else ""
            yield "Swift", {"Package.swift": "", "S/Foo.swift": foo.format("class", static + "func ", "_ x: Int", "-> Int {"), "S/Bar.swift": "class Bar {\n    func save(_ x: Int) -> Int { x }\n}\n",
                            "S/Checkout.swift": "class Checkout {\n    let store: Foo = Foo()\n    func save(_ x: Int) -> Int {\n        " + how + "\n    }\n}\n", **tests("Tests/{}Tests.swift", swift)}
            yield "Java", {**gradle, "core/src/main/java/shop/Foo.java": "package shop;\n\n" + foo.format("class", static + "int ", "int x", "{ return").replace("1 }", "1; }"), "core/src/main/java/shop/Bar.java": "package shop;\n\nclass Bar {\n    int save(int x) { return x; }\n}\n",
                           "core/src/main/java/shop/Checkout.java": "package shop;\n\nclass Checkout {\n    private final Foo store = new Foo();\n    int save(int x) { return " + how + "; }\n}\n", **tests("core/src/test/java/shop/{}Test.java", java)}
        yield "Kotlin", {**gradle, "core/src/main/kotlin/shop/Foo.kt": "package shop\n\nclass Foo {\n    fun save(x: Int) = x + 1\n}\n", "core/src/main/kotlin/shop/Bar.kt": "package shop\n\nclass Bar {\n    fun save(x: Int) = x\n}\n",
                         "core/src/main/kotlin/shop/Checkout.kt": "package shop\n\nclass Checkout(maker: Maker) {\n    private val store = maker.make<Foo>()\n    fun save(x: Int) = store.save(x)\n}\n", **tests("core/src/test/kotlin/shop/{}Test.kt", kotlin)}
        yield "Python", {"pyproject.toml": "[tool.pytest.ini_options]\n", "shop/__init__.py": "", "shop/foo.py": "class Foo:\n    def save(self, x):\n        return x + 1\n", "shop/bar.py": "class Bar:\n    def save(self, x):\n        return x\n",
                         "shop/checkout.py": "from shop.foo import Foo\n\n\nclass Checkout:\n    def __init__(self):\n        self.store = Foo()\n\n    def save(self, x):\n        return self.store.save(x)\n", **tests("tests/test_{}.py", python, Foo="foo", Bar="bar", Checkout="checkout")}
        yield "TypeScript", {"package.json": WEB["package.json"], "src/foo.ts": "export class Foo {\n  save(x: number) { return x + 1 }\n}\n", "src/bar.ts": "export class Bar {\n  save(x: number) { return x }\n}\n",
                             "src/checkout.ts": "import { Foo } from './foo'\nexport class Checkout {\n  store = new Foo()\n  save(x: number) { return this.store.save(x) }\n}\n", **tests("src/{}.test.ts", web)}
        yield "Go", {"go.mod": "module shop\n", "foo/foo.go": "package foo\n\ntype Foo struct{}\n\nfunc (f *Foo) Save(x int) int { return x + 1 }\n", "bar/bar.go": "package bar\n\ntype Bar struct{}\n\nfunc (b *Bar) Save(x int) int { return x }\n",
                     "checkout/checkout.go": "package checkout\n\nimport \"shop/foo\"\n\ntype Checkout struct{ store *foo.Foo }\n\nfunc (c *Checkout) Save(x int) int { return c.store.Save(x) }\n",
                     **{f"{name.lower()}/{name.lower()}_test.go": go.replace("package shop", "package " + name.lower()).replace("NAME", name) for name in ("Foo", "Bar", "Checkout")}}
        yield "Elixir", {"mix.exs": "", "lib/foo.ex": "defmodule Foo do\n  def save(x), do: x + 1\nend\n", "lib/bar.ex": "defmodule Bar do\n  def save(x), do: x\nend\n",
                         "lib/checkout.ex": "defmodule Checkout do\n  def save(x), do: Foo.save(x)\nend\n", **tests("test/{}_test.exs", elixir)}

    def test_every_way_to_hand_it_on(self):
        ways = {
            "Swift": ("class Checkout {\n    func save(_ x: Int) -> Int { Foo().save(x) }\n}\n", "class Checkout: Foo {\n    override func save(_ x: Int) -> Int { super.save(x) }\n}\n",
                      "class Checkout {\n    var all: [Foo] = []\n    func save(_ x: Int) -> Int { all[0].save(x) }\n}\n", "class Checkout {\n    func save(_ x: Int, in store: Foo) -> Int { store.save(x) }\n}\n"),
            "Java": ("package shop;\n\nclass Checkout {\n    int save(int x) { return new Foo().save(x); }\n}\n", "package shop;\n\nclass Checkout extends Foo {\n    int save(int x) { return super.save(x); }\n}\n"),
            "Kotlin": ("package shop\n\nclass Checkout {\n    fun save(x: Int) = Foo().save(x)\n}\n", "package shop\n\nclass Checkout : Foo() {\n    override fun save(x: Int) = super.save(x)\n}\n"),
            "Python": ("from shop.foo import Foo\n\n\nclass Checkout:\n    def save(self, x):\n        return Foo().save(x)\n", "from shop.foo import Foo\n\n\nclass Checkout(Foo):\n    def save(self, x):\n        return super().save(x)\n",
                       "from shop import foo\n\n\nclass Checkout:\n    def __init__(self, store: foo.Foo):\n        self.store = store\n\n    def save(self, x):\n        return self.store.save(x)\n",
                       "from shop import foo\n\n\nclass Checkout:\n    def save(self, x):\n        return foo.made().save(x)\n"),
            "TypeScript": ("import { Foo } from './foo'\nexport class Checkout {\n  save(x: number) { return new Foo().save(x) }\n}\n", "import { Foo } from './foo'\nexport class Checkout extends Foo {\n  save(x: number) { return super.save(x) }\n}\n",
                           "import { Foo as Store } from './foo'\nexport class Checkout {\n  constructor(private store: Store) {}\n  save(x: number) { return this.store.save(x) }\n}\n"),
            "Elixir": ("defmodule Checkout do\n  alias Foo, as: Store\n  def save(x), do: Store.save(x)\nend\n", "defmodule Checkout do\n  def save(x), do: Enum.map([x], &Foo.save/1)\nend\n"),
        }
        seen = set()
        for language, files in self.projects():
            if language in seen or language not in ways or not grammars.get_language(language, ""):
                continue
            seen.add(language)
            changed, checkout = (next(path for path, text in files.items() if mark in text) for mark in ("x + 1", "store" if language != "Elixir" else "Foo.save(x)"))
            for way in ways[language]:
                with self.subTest(language, way=way):
                    root = self.repo({".gitignore": ".skyhook/\n", **files, checkout: way})
                    self.edit(root, changed, "x + 1", "x + 2")
                    picked = {re.sub(r"(?i)^test_|[._]?tests?$", "", name).lower() for name in self.picked(root)}
                    self.assertEqual(picked, {"foo", "checkout"})

    def test_the_tests_of_the_one_that_hands_it_on_are_picked(self):
        for language, files in self.projects():
            if not grammars.get_language(language, ""):
                continue
            changed = next(path for path, text in files.items() if "x + 1" in text)
            with self.subTest(language, changed=files[changed]):
                root = self.repo({".gitignore": ".skyhook/\n", **files})
                self.edit(root, changed, "x + 1", "x + 2")
                picked = {re.sub(r"(?i)^test_|[._]?tests?$", "", name).lower() for name in self.picked(root)}
                self.assertEqual(picked, {"foo", "checkout"})


class AlreadyTested(Case):
    """`--tested`: a commit whose tests passed. Only what both the change and the difference from it reach is left."""

    def passed(self, root, message="passed"):
        git(root, "add", "-A")
        git(root, "commit", "-qm", message)
        return git(root, "rev-parse", "HEAD").strip()

    def land(self, root, change):
        """Something else lands on main, and the work is brought up to date with it."""
        git(root, "switch", "-q", "main")
        change()
        self.passed(root, "landed")
        git(root, "switch", "-q", "work")
        git(root, "merge", "-q", "--no-edit", "main")

    def price(self, root, new="n + 1"):
        self.edit(root, "src/price.ts", "return n", f"return {new}")

    def test_what_landed_beside_the_change_repeats_nothing(self):
        root = self.repo(WEB)
        (root / "src/tree.test.ts").unlink()
        self.passed(root)
        git(root, "branch", "-f", "main")
        self.price(root)
        tested = self.passed(root)
        self.land(root, lambda: self.edit(root, "src/menu.ts", "return 1", "return 2"))
        self.assertEqual(list(self.picked(root)), ["price"])
        self.assertEqual(self.picked(root, "--tested", tested), {})

    def test_a_test_that_both_reach_runs_again(self):
        root = self.repo(WEB)
        self.price(root)
        tested = self.passed(root)
        self.land(root, lambda: self.edit(root, "src/menu.ts", "return 1", "return 2"))
        self.assertEqual(self.picked(root, "--tested", tested), {"tree": "it reads the source tree"})

    def test_a_second_push_runs_what_it_changed(self):
        root = self.repo(WEB)
        self.price(root)
        tested = self.passed(root)
        self.edit(root, "src/menu.ts", "return 1", "return 2")
        self.assertEqual(sorted(self.picked(root)), ["menu", "price", "tree"])
        self.assertEqual(sorted(self.picked(root, "--tested", tested)), ["menu", "tree"])

    def test_the_same_tree_needs_nothing(self):
        root = self.repo({**WEB, "tsconfig.json": "{}", "tools/run_test.go": "package tools\n", "tools/run.go": "package tools\n"})
        self.price(root)
        self.write(root, {"package-lock.json": "{}", "tools/run.go": "package tools\n\n"})
        tested = self.passed(root)
        git(root, "commit", "-q", "--allow-empty", "-m", "the same files")
        report = self.report(root, "--tested", tested)
        self.assertEqual((report["projects"], report["untested"], report["unknown"]), ([], [], []))
        self.assertEqual(self.report(root, "--tested", tested + "^{tree}")["projects"], [], "a tree will do")

    def test_one_side_that_needs_everything_leaves_what_the_other_reaches(self):
        for change, landed in (("lock", "menu"), ("menu", "lock")):
            root = self.repo(WEB)
            edits = {"lock": lambda: self.write(root, {"package-lock.json": "{}"}), "menu": lambda: self.edit(root, "src/menu.ts", "return 1", "return 2")}
            edits[change]()
            tested = self.passed(root)
            self.land(root, edits[landed])
            [project] = self.affected(root, "--tested", tested)
            self.assertEqual((project["scope"], project["test_commands"]),
                             ("tests", [["npx", "vitest", "run", "src/menu.test.ts", "src/tree.test.ts"]]), change)

    def test_both_needing_everything_is_everything(self):
        root = self.repo(WEB)
        self.write(root, {"package-lock.json": "{}"})
        tested = self.passed(root)
        self.land(root, lambda: self.write(root, {"Dockerfile": "FROM node:22\n", ".github/workflows/ci.yml": "run: npm test -- x\n"}))
        [project] = self.affected(root, "--tested", tested)
        self.assertEqual((project["scope"], project["test_commands"]), ("all", [["npx", "vitest", "run"]]))

    def test_types_are_checked_again_only_when_both_changed_code(self):
        for landed, build in (({"README.md": "x"}, None), ({"src/other.ts": "export const o = 1\n"}, [["npx", "tsc", "--noEmit"]])):
            root = self.repo({**WEB, "tsconfig.json": "{}"})
            self.price(root)
            tested = self.passed(root)
            self.land(root, lambda: self.write(root, landed))
            self.assertEqual([p["build_commands"] for p in self.affected(root, "--tested", tested) if p["build_commands"]], [build] if build else [])

    def test_a_commit_it_cannot_find_is_an_error(self):
        root = self.repo(WEB)
        self.price(root)
        for args, said in ((["--tested", "nope"], "nope"), (["--tested", "HEAD", "--all"], "--all")):
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(main(["affected", "--repo", str(root), *args]), 2)
            self.assertIn(said, err.getvalue())

    def test_a_deleted_file_still_picks_the_tests_that_name_it(self):
        root = self.repo(WEB)
        self.write(root, {"src/docker.test.ts": "it('x', () => { read('Dockerfile'); read('compose.yml') })\n"})
        (root / "Dockerfile").unlink()
        tested = self.passed(root)
        self.write(root, {"compose.yml": "services: {}\n"})
        self.assertIn("docker", self.picked(root, "--tested", tested))

    def test_one_that_failed_there_runs_again_and_the_others_do_not(self):
        root = self.repo(WEB)
        self.price(root)
        tested = self.passed(root)
        self.write(root.parent, {"failed": "src/price.test.ts\nsrc/gone.test.ts\n"})
        given = ("--tested", tested, "--failed", str(root.parent / "failed"))
        self.assertEqual(self.picked(root, *given), {"price": "it has not passed yet"}, "the very same tree")
        self.edit(root, "src/menu.ts", "return 1", "return 2")
        self.assertEqual(sorted(self.picked(root, *given)), ["menu", "price", "tree"])

    @unittest.skipUnless(grammars.get_language("Kotlin", ""), "needs the Kotlin grammar")
    def test_a_test_with_private_helpers_picks_only_itself(self):
        page = "package shop\n\nprivate fun count(tag: String) = 1\n\nclass {0}Test {{\n    @Test fun rows() {{\n        check(listOf(1).count {{ it > 0 }} == {1})\n    }}\n}}\n"
        tests = {f"core/src/test/kotlin/shop/{name}Test.kt": page.format(name, 1) for name in ("Page", "Menu", "Till")}
        root = self.repo({**GradleChanges.LAYERS, **tests})
        for path in tests:
            self.edit(root, path, "== 1", "== 2")
        tested = self.passed(root)
        self.assertEqual(sorted(self.picked(root)), ["MenuTest", "PageTest", "TillTest"])
        self.edit(root, "core/src/test/kotlin/shop/PageTest.kt", "== 2", "== 3")
        self.assertEqual(self.picked(root, "--tested", tested), {"PageTest": "changed"})

    @unittest.skipUnless(grammars.get_language("Kotlin", ""), "needs the Kotlin grammar")
    def test_what_used_a_private_name_that_is_gone_means_another_now(self):
        for gone in ("private fun rate(x: Int) = 2\n\n", "private const val LIMIT = 5\n\n"):
            root = self.repo({**{k: v for k, v in GRADLE.items() if "/src/" not in k},
                              "core/src/main/kotlin/shop/Shop.kt": f"package shop\n\nfun rows() = rate(1) + LIMIT\n\nfun one() = 1\n\n{gone}fun two() = 2\n",
                              "core/src/main/kotlin/shop/Rates.kt": "package shop\n\nfun rate(x: Int) = 3\nconst val LIMIT = 6\n",
                              "core/src/test/kotlin/shop/RowsTest.kt": "package shop\n\nclass RowsTest {\n    @Test fun x() { rows() }\n}\n",
                              "core/src/test/kotlin/shop/TwoTest.kt": "package shop\n\nclass TwoTest {\n    @Test fun x() { two() }\n}\n"})
            self.edit(root, "core/src/main/kotlin/shop/Shop.kt", gone, "")
            self.assertIn("RowsTest", self.picked(root), gone)

    def test_one_that_failed_is_left_out_when_the_change_no_longer_needs_it(self):
        root = self.repo(WEB)
        self.price(root)
        tested = self.passed(root)
        self.edit(root, "src/price.ts", "return n + 1", "return n")
        self.edit(root, "src/menu.ts", "return 1", "return 2")
        self.write(root.parent, {"failed": "src/price.test.ts\n"})
        self.assertEqual(sorted(self.picked(root, "--tested", tested, "--failed", str(root.parent / "failed"))), ["menu", "tree"])

    @unittest.skipUnless(grammars.get_language("Kotlin", ""), "needs the Kotlin grammar")
    def test_what_a_failed_run_was_to_build_is_built_again(self):
        root = self.repo(GradleChanges.LAYERS)
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        self.edit(root, "cli/src/main/kotlin/c/Main.kt", "1", "2")
        tested = self.passed(root)
        self.write(root.parent, {"failed": "core/src/test/kotlin/shop/ClockTest.kt\n"})
        self.edit(root, "core/src/test/kotlin/shop/ClockTest.kt", "Clock.now()", "Clock.now(); Clock.now()")
        [project] = self.affected(root, "--tested", tested, "--failed", str(root.parent / "failed"))
        self.assertIn(":cli:testClasses", project["build_commands"][0], "it may have been what failed")

    def test_after_a_change_that_needs_everything_only_the_failed_one_is_left(self):
        root = self.repo(WEB)
        self.write(root, {"package-lock.json": "{}"})
        tested = self.passed(root)
        self.write(root.parent, {"failed": "src/menu.test.ts\n"})
        [project] = self.affected(root, "--tested", tested, "--failed", str(root.parent / "failed"))
        self.assertEqual((project["scope"], project["test_commands"]), ("tests", [["npx", "vitest", "run", "src/menu.test.ts"]]))

    @unittest.skipUnless(grammars.get_language("Kotlin", ""), "needs the Kotlin grammar")
    def test_only_the_modules_both_reach_are_built(self):
        root = self.repo(GradleChanges.LAYERS)
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        tested = self.passed(root)
        self.land(root, lambda: self.edit(root, "cli/src/main/kotlin/c/Main.kt", "1", "2"))
        [project] = self.affected(root, "--tested", tested)
        self.assertEqual((project["scope"], project["test_commands"]), ("none", []))
        self.assertEqual(project["build_commands"], [["./gradlew", ":cli:testClasses", "--continue"]])

    PYTHON = {".gitignore": ".skyhook/\n__pycache__/\n", "pyproject.toml": "[tool.pytest.ini_options]\n",
              "shop/__init__.py": "", "shop/util.py": "def tidy(n):\n    return n\n",
              "shop/rates.py": "def rate():\n    return 1\n\n\ndef main():\n    print(rate())\n",
              "shop/fmt.py": "def fmt(n):\n    return str(n)\n", "shop/b.py": "def use(n):\n    return n\n",
              "tests/test_use.py": "from shop.b import use\n\n\ndef test_use():\n    assert use(1) == 1\n",
              "tests/test_fmt.py": "from shop.fmt import fmt\nfrom shop.util import tidy\n\n\ndef test_fmt():\n    assert fmt(tidy(1)) == '1'\n",
              "tests/test_cli.py": "import subprocess, sys\n\n\ndef test_cli():\n    subprocess.run([sys.executable, '-m', 'shop.' + 'rat' + 'es'], check=True)\n",
              "tests/test_plain.py": "def test_plain():\n    assert True\n"}

    def test_undoing_what_the_change_still_calls_runs_the_callers_test(self):
        """The map has no edge to a function that is gone, so its name has to lead to who still calls it."""
        root = self.repo(self.PYTHON)
        self.edit(root, "shop/util.py", "def tidy", "def helper(n):\n    return n\n\n\ndef tidy")
        self.edit(root, "shop/b.py", "def use(n):\n    return n", "from shop.util import helper\n\n\ndef use(n):\n    return helper(n)")
        tested = self.passed(root)
        self.edit(root, "shop/util.py", "def helper(n):\n    return n\n\n\n", "")
        self.assertIn("test_use", self.picked(root, "--tested", tested))
        self.assertIn("test_use", self.picked(root, "--base", "HEAD"), "whatever it is compared with")

    def test_code_no_test_is_known_to_reach_is_in_doubt_on_either_side(self):
        """`test_cli` runs `rates` in another process, which the map doesn't show."""
        root = self.repo(self.PYTHON)
        self.edit(root, "shop/rates.py", "print(rate())", "print(rate() + 1)")
        self.assertEqual(len(self.picked(root)), 4)
        tested = self.passed(root)
        both = lambda: (self.edit(root, "shop/rates.py", "return 1", "return None"), self.edit(root, "shop/fmt.py", "str(n)", "f'{n}'"))
        self.land(root, both)
        self.assertEqual(len(self.picked(root, "--tested", tested)), 4)

        root = self.repo(self.PYTHON)
        self.edit(root, "shop/fmt.py", "str(n)", "f'{n}'")
        tested = self.passed(root)
        self.land(root, lambda: (self.edit(root, "shop/rates.py", "return 1", "return 2"), self.edit(root, "shop/b.py", "return n", "return n + 0")))
        self.assertEqual(list(self.picked(root, "--tested", tested)), ["test_fmt"])

    def test_without_a_parser_only_the_very_same_code_is_left_out(self):
        """The map made without one lacks edges, which is no ground to leave out a test."""
        root = self.repo(self.PYTHON)
        self.edit(root, "shop/fmt.py", "str(n)", "str(n + 0)")
        tested = self.passed(root)
        self.assertEqual(self.picked(root, "--tested", tested), {})
        self.edit(root, "shop/b.py", "return n", "return n + 0")
        self.assertEqual(sorted(self.picked(root, "--tested", tested)), ["test_use"])
        with patch("skyhook.grammars._ts", None):
            self.assertEqual(self.picked(root, "--tested", tested), self.picked(root))

        root = self.repo({**self.PYTHON, "shop/rates.py": "RATE = 1\n\n\ndef clean(n):\n    return n\n\n\ndef main():\n    print(RATE + 1)\n",
                          "shop/api.py": "from shop.rates import clean\n\n\ndef wrap(n):\n    return clean(n)\n",
                          "tests/test_wrap.py": "from shop.api import wrap\n\n\ndef test_wrap():\n    assert wrap(1) == 1\n"})
        self.edit(root, "shop/rates.py", "RATE + 1", "RATE + 2")
        self.edit(root, "pyproject.toml", "ini_options]", "ini_options]\naddopts = '-q'")
        tested = self.passed(root)
        self.land(root, lambda: self.edit(root, "shop/rates.py", "RATE = 1\n\n\ndef clean(n):\n    return n", "RATE = None\n\n\ndef clean(n):\n    return n + 0"))
        picked = self.picked(root, "--tested", tested)
        self.assertIn("test_wrap", picked)
        self.assertIn("test_cli", picked)

    def test_a_method_or_an_import_that_is_gone_runs_the_callers_test(self):
        """The name is still there, on something else or somewhere else, so only the file says it changed."""
        two = "class A:\n    def load(self):\n        return 1\n\n\nclass B:\n    def dump(self):\n        return 1\n"
        for before, after, call in (
                (two, two + "\n    def load(self):\n        return 2\n", "from shop.util import B\n\n\ndef use(n):\n    return B().load()"),
                (two, "from shop.fmt import fmt\n\n\n" + two, "from shop import util\n\n\ndef use(n):\n    return util.fmt(n)")):
            root = self.repo({**self.PYTHON, "shop/util.py": before, "shop/b.py": "def use(n):\n    return n\n",
                              "tests/test_fmt.py": "from shop.util import A\nfrom shop.fmt import fmt\n\n\ndef test_fmt():\n    assert A().load() and fmt(1)\n"})
            self.write(root, {"shop/util.py": after})
            self.edit(root, "shop/b.py", "def use(n):\n    return n", call)
            tested = self.passed(root)
            self.write(root, {"shop/util.py": before})
            self.assertIn("test_use", self.picked(root, "--tested", tested))

    def test_a_doubt_ends_at_the_modules_the_other_side_does_not_touch(self):
        root = self.repo({**GradleChanges.LAYERS, "cli/src/test/kotlin/c/MainTest.kt": "package c\n\nclass MainTest {\n    @Test\n    fun x() {}\n}\n"})
        self.write(root, {"cli/src/main/resources/names.txt": "a\n"})
        self.assertEqual(self.affected(root)[0]["scope"], "module")
        tested = self.passed(root)
        self.land(root, lambda: self.edit(root, "app/src/main/kotlin/ui/Screen.kt", "class Screen", "open class Screen"))
        self.assertEqual(self.picked(root, "--tested", tested), {})
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        self.assertIn("MainTest", self.picked(root, "--tested", tested), "cli uses core")

    def test_nothing_left_is_a_pass_and_says_so(self):
        root = self.repo(WEB)
        self.price(root)
        tested = self.passed(root)
        done = self.run_it(root, "--tested", tested)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Nothing to build or test", done.stdout)


class Running(Case):
    def test_every_command_runs_and_the_first_failure_is_the_result(self):
        root = self.repo({"a/pyproject.toml": "", "a/test_a.py": "import unittest\nclass T(unittest.TestCase):\n    def test(self): self.fail()\n",
                          "b/pyproject.toml": "", "b/test_b.py": "import unittest\nclass T(unittest.TestCase):\n    def test(self): open('ran', 'w').close()\n"})
        self.write(root, {"a/pyproject.toml": "# x\n", "b/pyproject.toml": "# x\n"})
        done = self.run_it(root, "--through", "env X=1")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertTrue((root / "b/ran").exists())
        self.assertIn("$ env X=1 python3 -m unittest test_a.py", done.stdout)


    #: Leaves a report as Gradle does: `ClockTest` fails, and the rest pass.
    GRADLEW = """#!/bin/sh
case "$*" in *:core:test*) ;; *) echo built > built; exit "${BUILD:-0}" ;; esac
mkdir -p core/build/test-results/test
one() { echo "<testsuite><testcase classname='shop.$1' name='$2'>$3</testcase></testsuite>" > core/build/test-results/test/TEST-$1.xml; }
one BillTest "adds tax()"
one OtherTest x
[ -n "$CRASH" ] || one ClockTest ticks "<failure/>"
exit 1
"""

    def not_passed(self, root, *args, **env):
        file = root.parent / "not-passed"
        file.unlink(missing_ok=True)
        with patch.dict(os.environ, env):
            done = self.run_it(root, "--not-passed", str(file), *args)
        return done.returncode, file.read_text(encoding="utf-8").split() if file.exists() else None

    @unittest.skipUnless(grammars.get_language("Kotlin", ""), "needs the Kotlin grammar")
    def test_a_failure_names_only_the_tests_that_did_not_pass(self):
        root = self.repo({**GRADLE, "gradlew": self.GRADLEW, ".gitignore": ".skyhook/\nbuild/\nbuilt\n"})
        (root / "gradlew").chmod(0o755)
        for name in ("Money", "Clock"):
            self.edit(root, f"core/src/main/kotlin/shop/{name}.kt", "return", "return 0 +")
        tests = "core/src/test/kotlin/shop/"
        self.assertEqual(sorted(self.picked(root)), ["BillTest", "ClockTest"])
        self.assertEqual(self.not_passed(root), (1, [tests + "ClockTest.kt"]))
        (root / "core/build/test-results/test/TEST-ClockTest.xml").unlink()
        self.assertEqual(self.not_passed(root, CRASH="1"), (1, [tests + "ClockTest.kt"]), "it left no report")

    @unittest.skipUnless(grammars.get_language("Kotlin", ""), "needs the Kotlin grammar")
    def test_a_build_that_failed_says_nothing_of_the_tests(self):
        root = self.repo({**GradleChanges.LAYERS, "gradlew": self.GRADLEW, ".gitignore": ".skyhook/\nbuild/\nbuilt\n"})
        (root / "gradlew").chmod(0o755)
        self.edit(root, "core/src/main/kotlin/shop/Clock.kt", "return 5", "return 6")
        self.assertEqual(self.not_passed(root, BUILD="7"), (7, None))
        self.assertTrue((root / "built").exists())

    def test_without_reports_a_failed_command_leaves_out_none_of_its_tests(self):
        case = "import unittest\nclass T(unittest.TestCase):\n    def test(self): self.assertTrue({})\n"
        root = self.repo({"a/setup.py": "", "a/test_a.py": case.format(0), "a/test_b.py": case.format(1), "b/setup.py": "", "b/test_c.py": case.format(1)})
        for name in ("a/test_a.py", "a/test_b.py", "b/test_c.py"):
            self.edit(root, name, "import unittest\n", "import unittest\nx = 1\n")
        self.assertEqual(self.not_passed(root), (1, ["a/test_a.py", "a/test_b.py"]), "and those of another project's passed")
        self.edit(root, "a/test_a.py", "(0)", "(True)")
        self.assertEqual(self.not_passed(root), (0, None))

    @unittest.skipUnless(importlib.util.find_spec("pytest"), "needs pytest")
    def test_pytest_is_asked_for_a_report(self):
        root = self.repo({"pytest.ini": "[pytest]\n", "tests/test_a.py": "def test_a(): assert 0\n", "tests/test_b.py": "def test_b(): pass\n",
                          "tests/test_c.py": "import nowhere\ndef test_c(): pass\n"})
        for name in "abc":
            self.edit(root, f"tests/test_{name}.py", "def ", "x = 1\ndef ")
        with patch.dict(os.environ, {"PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}):
            code, failed = self.not_passed(root, PYTEST_ADDOPTS="-q --continue-on-collection-errors")
        self.assertEqual((code, failed), (1, ["tests/test_a.py", "tests/test_c.py"]))

    def test_commands_run_with_the_repository_s_python(self):
        from skyhook.affected import _without_own
        own = "/home/x/.cache/uv/archive-v0/abc"
        given = {"PATH": f"{own}/bin:/opt/python/bin:/usr/bin", "VIRTUAL_ENV": own, "A": "1"}
        self.assertEqual(_without_own(given, own), {"PATH": "/opt/python/bin:/usr/bin", "A": "1"})
        # Installed beside the repository's packages, its environment is theirs.
        given = {"PATH": "/repo/.venv/bin:/usr/bin", "VIRTUAL_ENV": "/repo/.venv"}
        self.assertEqual(_without_own(given, "/repo/.venv"), given)

    def test_unittest_files_that_import_each_other_as_neighbours(self):
        root = self.repo({"setup.py": "", "tests/test_base.py": "import unittest\nclass Base(unittest.TestCase):\n    pass\n",
                          "tests/test_x.py": "from test_base import Base\nclass T(Base):\n    def test(self): open('ran', 'w').close()\n",
                          "tests/test_y.py": "", "tests/test_z.py": ""})
        self.edit(root, "tests/test_x.py", "'w').close()", "'w').close()\n    edited = 1")
        done = self.run_it(root)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue((root / "ran").exists())

    def test_unittest_files_in_a_folder_that_starts_with_a_dot(self):
        """No module's name can say where they are."""
        ran = "import unittest\nclass T(unittest.TestCase):\n    def test(self): open('ran-{0}', 'w').close()\n"
        root = self.repo({"setup.py": "", ".github/scripts/helper.py": "", ".github/scripts/test_a.py": "import helper\n" + ran.format("a"), "tests/test_b.py": ran.format("b")})
        for path in (".github/scripts/test_a.py", "tests/test_b.py"):
            self.edit(root, path, "'w').close()", "'w').close()\n    edited = 1")
        done = self.run_it(root)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(sorted(p.name for p in root.glob("ran-*")), ["ran-a", "ran-b"])

    def test_tests_it_cannot_run_are_not_a_pass(self):
        root = self.repo({"App.xcodeproj/project.pbxproj": "", "App/A.swift": "class A {}\n",
                          "AppTests/ATests.swift": "import XCTest\nclass ATests: XCTestCase { let a = A() }\n"})
        self.write(root, {"App/A.swift": "class A { let x = 1 }\n"})
        done = self.run_it(root)
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertIn("ATests", done.stdout)
        self.assertIn("scheme", done.stdout)

    def test_a_language_it_does_not_know_is_not_a_pass(self):
        root = self.repo({"Gemfile": "", "a.rb": "\n", "test/a_test.rb": "\n"})
        self.write(root, {"a.rb": "def a; end\n"})
        done = self.run_it(root)
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertIn("a.rb", done.stdout)
        self.assertNotIn("No tests needed", done.stdout)

    def test_python_without_any_packaging_file(self):
        root = self.repo({"m.py": "def a():\n    return 1\n", "test_m.py":
                          "import unittest\nfrom m import a\nclass T(unittest.TestCase):\n    def test(self): self.assertEqual(a(), 1)\n"})
        self.write(root, {"m.py": "def a():\n    return 2\n"})
        self.assertEqual(self.run_it(root).returncode, 1)

    def test_a_standard_module_of_the_same_name_is_not_a_mention(self):
        root = self.repo({"pyproject.toml": "", "app/__init__.py": "", "app/json.py": "x = 1\n", "tests/test_a.py": "import json\n",
                          "tests/test_b.py": "from app import json\n", "tests/test_c.py": "from app.json import x\n", "tests/test_d.py": "",
                          "tests/test_e.py": "", "tests/test_f.py": ""})
        self.write(root, {"app/json.py": "x = 2\n"})
        self.assertEqual(sorted(self.picked(root)), ["test_b", "test_c"])

    def test_data_that_only_untested_code_reads_is_reported(self):
        root = self.repo({"pyproject.toml": "", "app/__init__.py": "", "app/load.py": "def load():\n    return open('config/limits.json')\n",
                          "config/limits.json": "1\n", "tests/test_a.py": ""})
        self.write(root, {"config/limits.json": "2\n"})
        self.assertEqual(self.report(root)["untested"], ["config/limits.json"])

    def test_a_workflow_is_not_data_of_the_scripts_beside_it(self):
        root = self.repo({"requirements.txt": "", ".github/scripts/a.py": "x = 1\n", ".github/workflows/deploy.yml": "a\n",
                          "tests/test_a.py": "import unittest\n"})
        self.write(root, {".github/workflows/deploy.yml": "b\n"})
        self.assertEqual(self.affected(root), [])

    def test_a_dockerfile_no_test_reads_is_reported(self):
        root = self.repo({"requirements.txt": "", "Dockerfile": "FROM a\n", "tests/test_a.py": "import unittest\n"})
        self.write(root, {"Dockerfile": "FROM b\n"})
        self.assertEqual(self.report(root)["untested"], ["Dockerfile"])

    def test_plain_test_functions_need_pytest(self):
        files = {"requirements.txt": "", "tests/test_a.py": "def test_a():\n    pass\n"}
        root = self.repo(files)
        self.assertEqual([p.command(None) for p in find_projects(root, files)], [[["python3", "-m", "pytest"]]])

    def test_package_data(self):
        root = self.repo({"pyproject.toml": "", "pkg/__init__.py": "", "pkg/templates/mail.txt": "a\n", "tests/test_x.py": "", "tests/test_y.py": ""})
        self.write(root, {"pkg/templates/mail.txt": "b\n"})
        [project] = self.affected(root)
        self.assertEqual((project["scope"], len(project["tests"])), ("all", 2))


@unittest.skipUnless(grammars.get_language("Elixir", ""), "needs the Elixir grammar")
class MixChanges(Case):
    def test_a_template_picks_the_tests_of_the_code_that_shows_it(self):
        root = self.repo({"mix.exs": "", "lib/page.ex": "defmodule Page do\n  def show, do: render(\"cart.html.heex\")\nend\n",
                          "lib/cart.html.heex": "<p>\n", "test/page_test.exs": "defmodule PageTest do\n  test \"x\", do: Page.show()\nend\n",
                          "test/b_test.exs": "", "test/c_test.exs": ""})
        self.write(root, {"lib/cart.html.heex": "<b>\n"})
        [project] = self.affected(root)
        self.assertEqual(project["test_commands"], [["mix", "test", "test/page_test.exs"]])


class ChangeSet(Case):
    def test_paths_git_would_quote_and_personal_diff_settings(self):
        root = self.repo({"src/é.py": "x = 1\n", "src/plain.py": "x = 1\n"})
        git(root, "config", "diff.mnemonicPrefix", "true")
        self.write(root, {"src/é.py": "x = 2\n", "src/plain.py": "x = 2\n", "src/ny ø.py": "a\nb\n"})
        self.assertEqual(diff_hunks(root), {"src/plain.py": [1], "src/é.py": [1]})
        self.assertEqual(change_set(root, "HEAD"), {"src/ny ø.py": [1, 2], "src/plain.py": [1], "src/é.py": [1]})

    def test_a_committed_map_is_not_part_of_the_change(self):
        root = self.repo({".skyhook/map.json": "{}", "a.py": "x = 1\n"})
        self.write(root, {".skyhook/map.json": "{ }", ".skyhook/new.md": "", "a.py": "x = 2\n"})
        self.assertEqual(change_set(root, find_base(root)[0]), {"a.py": [1]})

    def test_a_file_that_is_not_utf8(self):
        root = self.repo({"a.py": "x = 1\n"})
        (root / "a.py").write_bytes(b"x = '\xe9'\n")
        self.assertEqual(diff_hunks(root), {"a.py": [1]})

    def test_a_worktree_starts_from_another_ones_graph(self):
        root = self.repo({"src/a.py": "def a():\n    return 1\n", ".gitignore": ".skyhook/\n"})
        with redirect_stdout(io.StringIO()):
            main(["graph", "build", "--repo", str(root)])
        other = root.parent / "other"
        git(root, "worktree", "add", "-q", str(other))
        self.assertTrue(seed_graph(other, other / ".skyhook"))
        self.assertTrue((other / ".skyhook/graph.db").exists())
        self.assertEqual(git(other, "status", "--porcelain"), "")
        self.assertFalse(seed_graph(other, other / ".skyhook"), "it has one now")


class Projects(Case):
    def commands(self, files, tests=None):
        root = self.repo(files)
        return {p.root: p.command(tests) for p in find_projects(root, files)}

    def test_source_sets_and_module_kinds(self):
        test = "package a\n\nclass XTest {\n    @Test\n    fun x() {}\n}\n"
        files = {"settings.gradle.kts": "", "gradlew": "",
                 "kmp/build.gradle.kts": 'kotlin { jvm("desktop") }', "kmp/src/commonTest/kotlin/a/XTest.kt": test,
                 "srv/build.gradle.kts": 'kotlin("jvm")', "srv/src/integrationTest/kotlin/a/XTest.kt": test, "srv/src/test/java/a/YTest.java": test,
                 "srv/build.gradle.kts": 'kotlin("jvm")\nval integrationTest by tasks.registering(Test::class)',
                 "mob/build.gradle.kts": "alias(libs.plugins.nia.android.library)", "mob/src/androidUnitTest/kotlin/a/XTest.kt": test,
                 "mob/src/iosTest/kotlin/a/XTest.kt": test, "ui/build.gradle.kts": "alias(libs.plugins.nia.android.application)",
                 "ui/src/test/kotlin/a/XTest.kt": test}
        self.assertEqual(self.commands(files), {"": [["./gradlew", ":kmp:desktopTest", ":mob:testDebugUnitTest", ":srv:integrationTest",
                                                       ":srv:test", ":ui:testDebugUnitTest", "--continue"]]})

    def test_two_source_sets_with_one_task_share_its_filter(self):
        text = "package a\n\nclass %s {\n    @Test\n    fun x() {}\n}\n"
        files = {"settings.gradle.kts": "", "m/build.gradle.kts": "kotlin { jvm() }", "m/src/commonTest/kotlin/ATest.kt": text % "ATest",
                 **{f"m/src/jvmTest/kotlin/{n}Test.kt": text % f"{n}Test" for n in "BCDE"}}
        chosen = {"m/src/commonTest/kotlin/ATest.kt", "m/src/jvmTest/kotlin/BTest.kt"}
        self.assertEqual(self.commands(files, chosen), {"": [["gradle", ":m:jvmTest", "--tests", "a.ATest", "--tests", "a.BTest", "--continue"]]})

    def test_multiplatform_modules_compile_for_each_target_that_can_run_here(self):
        files = {"settings.gradle.kts": 'include(":m")', "m/build.gradle.kts": 'kotlin { androidTarget(); jvm("desktop"); iosSimulatorArm64() }',
                 "m/src/commonMain/kotlin/A.kt": "", "m/src/iosMain/kotlin/B.kt": "", "old/build.gradle.kts": "", "old/src/main/kotlin/C.kt": ""}
        [project] = find_projects(self.repo(files), files)
        both = [":m:desktopTestClasses", ":m:compileDebugUnitTestSources"]
        self.assertEqual(project.build(None, ["m/src/commonMain/kotlin/A.kt"], []), [["gradle", *both, "--continue"]], "old isn't in the build")
        self.assertEqual(project.build({"m"}, ["m/src/iosMain/kotlin/B.kt"], []), [["gradle", *both, ":m:compileKotlinIosSimulatorArm64", "--continue"]])

    def test_a_module_of_device_tests_compiles_its_own_code(self):
        # `com.android.test` has no unit tests, so none of their tasks: Gradle refused the whole build over one.
        applied = 'plugins { %s }\n'
        for script, task in (
            (applied % "alias(libs.plugins.android.test)", "compileDebugSources"),
            (applied % 'id("com.android.test")', "compileDebugSources"),
            ("apply plugin: 'com.android.test'\n", "compileDebugSources"),
            (applied % "alias(libs.plugins.acme.androidTest)", "compileDebugSources"),
            (applied % "alias(libs.plugins.android.test)" + 'android {\n    buildTypes {\n        create("benchmark") { isDebuggable = true }\n        create("profile") { }\n    }\n}\n', "compileBenchmarkSources"),
            (applied % "id 'com.android.test'" + "android {\n    buildTypes {\n        debug { }\n        release { }\n        benchmark {\n            debuggable true\n        }\n    }\n}\n", "compileBenchmarkSources"),
            (applied % "alias(libs.plugins.android.test)" + 'android {\n    flavorDimensions += "server"\n    productFlavors { create("live") { dimension = "server" } }\n    buildTypes { create("benchmark") { } }\n}\n', "compileLiveBenchmarkSources"),
            (applied % "alias(libs.plugins.android.library)" + "dependencies { androidTestImplementation(libs.android.test.core) }\n", "compileDebugUnitTestSources"),
            (applied % "alias(libs.plugins.android.library)" + "// not libs.plugins.android.test\n", "compileDebugUnitTestSources"),
        ):
            files = {"settings.gradle.kts": 'include(":m")', "m/build.gradle.kts": script, "m/src/main/kotlin/StartupBenchmark.kt": ""}
            [project] = find_projects(self.repo(files), files)
            self.assertEqual(project.build(None, [], []), [["gradle", f":m:{task}", "--continue"]], script)

    def test_common_tests_run_on_a_target_the_module_has(self):
        text = "package a\n\nclass ATest {\n    @Test\n    fun x() {}\n}\n"
        for script, task in (("kotlin { androidTarget(); iosArm64() }", "testDebugUnitTest"), ("kotlin { jvm() }", "jvmTest"),
                             ("kotlin { js() }", "jsTest"), ("kotlin { iosArm64() }", "allTests")):
            files = {"settings.gradle.kts": "", "m/build.gradle.kts": script, "m/src/commonTest/kotlin/ATest.kt": text}
            self.assertEqual(self.commands(files), {"": [["gradle", f":m:{task}", "--continue"]]}, script)

    def test_a_gradle_build_of_one_module(self):
        files = {"gradlew": "", "build.gradle": "", "src/test/kotlin/XTest.kt": "class XTest {\n    @Test\n    fun x() {}\n}\n",
                 "src/test/kotlin/YTest.kt": "class YTest {\n    @Test\n    fun x() {}\n}\n"}
        self.assertEqual(self.commands(files, {"src/test/kotlin/XTest.kt"}), {"": [["./gradlew", ":test", "--tests", "XTest", "--continue"]]})

    def test_what_a_report_has_to_name(self):
        def kotlin(text):
            return "package shop\n\nimport org.junit.Test\n\n" + text

        files = {"build.gradle.kts": "", "src/test/kotlin/BillTest.kt": kotlin("""class FakeStore : Store {
    fun x() {}
}

@RunWith(AndroidJUnit4::class)
class BillTest {
    // @Test fun gone() {}
    @Test fun `adds tax`() {}
    @Test(expected = Bad::class)
    internal fun b() {}
}

class Totals : MoneyTestBase() {
    @Test fun sums() {}
}

class Alone : GoneTestBase() {
    @Test fun a() {}
}

class Rounding { @ParameterizedTest fun c(n: Int) {} }

class Store(private val at: Clock) : MoneyContract() { @org.junit.Test fun keeps() {} }

class Shop : MoneyTestBase(), Deals { @Test fun opens() {} }

class Nest {
    @Nested inner class A { @Test fun empty() {} }
    @Nested inner class B { @Test fun empty() {} }
}

class FakeClock : MoneyClock()
"""), "src/test/kotlin/MoneyTestBase.kt": kotlin("abstract class MoneyTestBase {\n    @Test fun pays() {}\n}\n"),
                 "src/test/kotlin/MoneyContract.kt": kotlin("abstract class MoneyContract {\n    @Test fun saves() {}\n}\n\nopen class MoneyClock {\n}\n"),
                 "src/test/kotlin/Deals.kt": kotlin("interface Deals {\n    @Test fun deals() {}\n}\n"),
                 "src/test/kotlin/ManyTest.kt": kotlin("@RunWith(Parameterized::class)\nclass ManyTest(val n: Int) {\n    @Test fun a() {}\n}\n"),
                 "src/test/java/OldTest.java": "package shop;\npublic class OldTest {\n    @Test public void works() {}\n}\n",
                 "tests/test_a.py": "import pytest\n\ndef test_a(): pass\nclass TestB:\n    async def test_b(self): pass\n", "setup.py": ""}
        root = self.repo(files)
        gradle, python = sorted(find_projects(root, list(files)), key=lambda p: p.tool)
        self.assertEqual(gradle.reported("src/test/kotlin/BillTest.kt"),
                         {"shop.BillTest": ["adds tax", "b"], "shop.Totals": ["sums", "pays"], "shop.Alone": [], "shop.Rounding": [],
                          "shop.Store": ["keeps", "saves"], "shop.Shop": [], "shop.Nest": []})
        self.assertEqual(gradle.reported("src/test/kotlin/ManyTest.kt"), {"shop.ManyTest": []})
        self.assertEqual(gradle.reported("src/test/java/OldTest.java"), {"shop.OldTest": ["works"]})
        self.assertEqual(python.reported("tests/test_a.py"), {"tests.test_a": ["test_a", "test_b"]})
        for text in ("import pytest\n@pytest.mark.parametrize('n', [1, 2])\ndef test_a(n): pass\n",
                     "import pytest\nclass TestA:\n    def test(self): pass\nclass TestB:\n    def test(self): pass\n"):
            root = self.repo({**files, "tests/test_a.py": text})
            self.assertEqual([p.reported("tests/test_a.py") for p in find_projects(root, list(files)) if p.tool == "python"], [{"tests.test_a": []}], text)
        same = {**files, "settings.gradle": "include 'a'\n", "a/build.gradle": "", "a/src/test/java/OldTest.java": files["src/test/java/OldTest.java"]}
        root = self.repo(same)
        [gradle] = [p for p in find_projects(root, list(same)) if p.tool == "gradle"]
        self.assertEqual(gradle.reported("src/test/java/OldTest.java"), {"shop.OldTest": []}, "another module has one of that name")
        files["setup.cfg"] = "[tool:pytest]\naddopts = -q -x\n"
        root = self.repo(files)
        self.assertEqual([p.reported("tests/test_a.py") for p in find_projects(root, list(files)) if p.tool == "python"], [{}], "it stops half way")

    def test_swift_suites_go_by_their_declared_names(self):
        files = {"Package.swift": "", "Tests/L/Spec.swift": "import Testing\n@Suite struct CartTotals {\n    @Test func a() {}\n}\n",
                 "Tests/L/Foo+BarTests.swift": "import XCTest\nfinal class FooBarTests: XCTestCase {}\n",
                 **{f"Tests/L/{n}Tests.swift": f"import XCTest\nclass {n}Tests: XCTestCase {{}}\n" for n in "ABC"}}
        self.assertEqual(self.commands(files, {"Tests/L/Spec.swift", "Tests/L/Foo+BarTests.swift"}),
                         {"": [["swift", "test", "--filter", r"\b(FooBarTests|CartTotals)\b"]]})

    def test_mix_jest_pytest_and_swift(self):
        tests = {"test/a_test.exs", "a/x.test.js", "py/test_a.py", "ios/Tests/ATests.swift"}
        more = {f"test/{n}_test.exs": "" for n in "bc"} | {f"a/{n}.test.js": "" for n in "yz"} | {f"py/test_{n}.py": "" for n in "bc"} \
            | {f"ios/Tests/{n}Tests.swift": f"import XCTest\nclass X{n}: XCTestCase {{\n    func testIt() {{}}\n}}\n" for n in "BC"}
        files = {"mix.exs": "", "test/a_test.exs": "", "a/package.json": '{"devDependencies": {"jest": "1"}}', "a/x.test.js": "",
                 "py/pyproject.toml": "[tool.pytest.ini_options]\n", "py/test_a.py": "", "ios/Package.swift": "",
                 "ios/Tests/ATests.swift": "import XCTest\nclass ATests: XCTestCase {}\n", **more}
        root = self.repo(files)
        found = {p.root: p.command({t for t in tests if t in p.tests}) for p in find_projects(root, files)}
        self.assertEqual(found, {"": [["mix", "test", "test/a_test.exs"]], "a": [["npx", "jest", "--runTestsByPath", "x.test.js"]],
                                 "py": [["python3", "-m", "pytest", "test_a.py"]], "ios": [["swift", "test", "--filter", r"\b(ATests)\b"]]})


if __name__ == "__main__":
    unittest.main()
