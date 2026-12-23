"""The test files a repository's build tools can run, and the commands that build and test some of it.

A *project* is a folder one build tool owns: a Gradle build, a package with Vitest or Jest,
a package that is only built, a Mix project, a Python package, a Swift one. :func:`find_projects` reads them from the
repository's own files, so nothing has to be configured.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

#: Above this share of a project's tests, run them all: hardly slower, and a command one can read.
_WHOLE = 0.5
_JVM_TEST = re.compile(r"@(?:Test|ParameterizedTest|RepeatedTest|TestFactory|TestTemplate|ArchTest|Property|RunWith)\b"
                       r"|:\s*(?:String|Fun|Should|Describe|Behavior|Free|Word|Feature|Expect|Annotation)Spec\b")
_JVM_TYPE = re.compile(r"^((?:@[\w.]+(?:\([^)\n]*\))?[ \t]+|(?:public|internal|open|final|sealed|abstract)[ \t]+)*)class[ \t]+([A-Za-z_]\w*)", re.M)
_PACKAGE = re.compile(r"^\s*package\s+([\w.`]+)", re.M)


@dataclass
class Project:
    """One build tool's folder. ``root`` is ``""`` at the top of the repository."""

    root: str
    files: Sequence[str]  # every tracked or new file under root, as repository paths
    top: Path
    tool = ""
    #: Files that change how everything here is built or run.
    setup = re.compile(r"(?!)")
    #: The code this build tool compiles or runs.
    sources = re.compile(r"(?!)")
    #: Other files that end up in the build or in front of a test: resources, schemas, fixtures.
    inputs = re.compile(r"(?!)")
    #: How a CI workflow calls this tool.
    called = re.compile(r"(?!)")
    #: Whether a folder above ``root`` can hold setup files too, as a workspace's lockfile.
    inherits = True
    #: Files that change only what gets bundled, not what a test sees.
    bundled = re.compile(r"(?!)")
    #: False when the repository has to say how it is built and tested.
    known = True

    def text(self, path: str) -> str:
        try:
            return (self.top / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def inner(self, path: str) -> str:
        return path[len(self.root) + 1 :] if self.root else path

    def is_test(self, path: str) -> bool:
        raise NotImplementedError

    @cached_property
    def tests(self) -> List[str]:
        return [path for path in self.files if self.is_test(path)]

    def is_setup(self, path: str) -> bool:
        if not self.root or path.startswith(self.root + "/"):
            return bool(self.setup.search(self.inner(path)))
        folder, _, name = path.rpartition("/")
        above = not folder or self.root.startswith(folder + "/")
        return self.inherits and above and bool(self.setup.search(name))

    def module(self, path: str) -> str:
        """The smallest part of the project with its own test command that has ``path``."""
        return self.root

    def is_bundling(self, path: str) -> bool:
        return (not self.root or path.startswith(self.root + "/")) and bool(self.bundled.search(self.inner(path)))

    def sets_up_module(self, path: str) -> bool:
        """Whether a setup file concerns only the module it is in."""
        return False

    def users(self, module: str) -> Optional[List[str]]:
        """The modules that use ``module``, directly or not. None when nothing says."""
        return None

    @property
    def runs_tests(self) -> bool:
        return True

    def in_module(self, module: str) -> List[str]:
        return [t for t in self.tests if self.module(t) == module]

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        """Run these test files, or the whole suite for None. Relative to ``root``."""
        raise NotImplementedError

    def build(self, modules: Optional[Set[str]], changed: Sequence[str], testing: Sequence[Sequence[str]]) -> List[List[str]]:
        """Compile these modules with their tests, or all of them for None, less what the
        ``testing`` commands compile anyway. ``changed``: this project's part of the change."""
        return []


class Gradle(Project):
    tool = "gradle"
    setup = re.compile(r"(?:^|/)(?:build|settings)\.gradle(?:\.kts)?$|(?:^|/)gradle\.properties$|^gradle/|^buildSrc/|^build-logic/")
    sources = re.compile(r"\.(?:kt|java|groovy|scala)$")
    inputs = re.compile(r"(?:^|/)src/")
    called = re.compile(r"\bgradlew?[ \t](?:[^\n]|\\\n)*?(?:[tT]est|check|build|verify)")
    inherits = False
    #: Source sets that need a device or a simulator. Their tests can't run where they are built.
    _DEVICE = re.compile(r"(?:^|/)src/(?:android(?:Instrumented|Device)?Test|(?:ios|tvos|watchos)\w*Test)\w*/")
    _TESTS = re.compile(r"(?:^|/)src/(\w*[tT]est\w*)/(?:java|kotlin|groovy|scala)/.*\.(?:kt|java|groovy|scala)$")

    @cached_property
    def modules(self) -> List[str]:
        found = {str(PurePosixPath(p).parent) for p in self.files if re.search(r"(?:^|/)build\.gradle(?:\.kts)?$", p)}
        return sorted(({"" if m == "." else m for m in found} | {self.root}), key=len, reverse=True)

    def module(self, path: str) -> str:
        return next((m for m in self.modules if not m or path.startswith(m + "/")), self.root)

    def is_test(self, path: str) -> bool:
        return bool(self._TESTS.search(path)) and not self._DEVICE.search(path) and bool(self._classes(path))

    @cached_property
    def _scripts(self) -> Dict[str, str]:
        return {m: self.text(f"{m}/build.gradle.kts".lstrip("/")) or self.text(f"{m}/build.gradle".lstrip("/")) for m in self.modules}

    def sets_up_module(self, path: str) -> bool:
        return bool(re.search(r"/build\.gradle(?:\.kts)?$", path)) and self.module(path) not in ("", self.root) and self._included(self.module(path))

    def _included(self, module: str) -> bool:
        """Whether the settings file names this module. When it names none, all are taken to be in."""
        settings = self.text(f"{self.root}/settings.gradle.kts".lstrip("/")) or self.text(f"{self.root}/settings.gradle".lstrip("/"))
        named = {n.strip(":").replace(":", "/") for n in re.findall(r"[\"'](:?[\w.-]+(?::[\w.-]+)*)[\"']", settings)}
        inside = {self.inner(m) for m in self.modules if m != self.root}
        return module == self.root or self.inner(module) in named or not inside & named

    def users(self, module: str) -> Optional[List[str]]:
        uses: Dict[str, Set[str]] = {}
        for user, script in self._scripts.items():
            named = {n.strip(":").replace(":", "/") for n in re.findall(r"project\(\s*(?:path\s*[:=]\s*)?[\"'](:[\w:.-]+)[\"']", script)}
            typed = {n.lower() for n in re.findall(r"\bprojects\.([\w.]+)", script)}  # projects.coreData is :core-data
            for other in self.modules:
                inner = self.inner(other) if other != self.root else ""
                if inner and (inner in named or re.sub(r"[-_]", "", inner).replace("/", ".").lower() in typed):
                    uses.setdefault(other, set()).add(user)
        found: List[str] = []
        queue = [module]
        while queue:
            for user in sorted(uses.get(queue.pop(), ())):
                if user not in found and user != module:
                    found.append(user)
                    queue.append(user)
        # One that uses others and that none uses is an app at the top. Otherwise the modules may be
        # joined in a way these scripts don't show.
        return found if found or any(module in users for users in uses.values()) else None

    def _path(self, module: str) -> str:
        return ":" + self.inner(module).replace("/", ":") + ":" if module != self.root else ":"

    def _android(self, module: str) -> bool:
        # Named outright, or in the name of a shared build plugin: `libs.plugins.acme.android.library`.
        return bool(re.search(r"\bandroid(?:Target)?\b", re.sub(r"//.*", "", self._scripts.get(module, "")))
                    or f"{module}/src/main/AndroidManifest.xml".lstrip("/") in self.files)

    def _jvm(self, module: str) -> str:
        """A multiplatform module's name for its JVM target, if it has one."""
        script = self._scripts.get(module, "")
        named = re.search(r"\bjvm\(\s*\"(\w+)\"", script)
        if named:
            return named.group(1)
        folders = {f.group(1) for f in (re.match(r"src/(jvm|desktop)(?:Main|Test)/", p[len(module) :].lstrip("/"))
                                        for p in self.files if p.startswith(module)) if f}
        return min(folders) if folders else "jvm" if re.search(r"\bjvm\s*[({]", script) else ""

    def _task(self, module: str, source_set: str) -> str:
        script = self._scripts.get(module, "")
        android = self._android(module)
        if source_set == "commonTest":  # it runs once per target; the JVM is the quickest to start
            if self._jvm(module):
                return f"{self._jvm(module)}Test"
            return "testDebugUnitTest" if android else "jsTest" if re.search(r"\bjs\s*[({]", script) else "allTests"
        if source_set == "androidHostTest":
            return "testAndroidHostTest"
        if source_set in ("testDebug", "testRelease", "androidUnitTest"):
            return "testReleaseUnitTest" if source_set == "testRelease" else "testDebugUnitTest"
        if source_set != "test":
            return source_set
        return "testDebugUnitTest" if android else "test"

    @property
    def _start(self) -> List[str]:
        return ["./gradlew" if (self.top / self.root / "gradlew").exists() else "gradle"]

    def _compile(self, module: str, changed: Sequence[str]) -> List[str]:
        mine = [p for p in self.files if self.module(p) == module]
        sets = {f.group(1) for f in (re.search(r"(?:^|/)src/(\w+)/", p) for p in mine) if f}
        out: List[str] = []
        shared = any(re.fullmatch(r"(?!main)\w+Main", s) for s in sets)  # multiplatform
        if shared and self._jvm(module):
            out.append(f"{self._jvm(module)}TestClasses")
        if self._android(module):
            out.append("compileDebugUnitTestSources")
            if sets & {"androidTest", "androidInstrumentedTest"}:
                out.append("compileDebugAndroidTestSources")
        elif not shared:
            out.append("testClasses")
        # Slow to compile, so only for a change to code that nothing else compiles.
        if "iosSimulatorArm64" in self._scripts.get(module, "") and any(
                self.module(p) == module and re.search(r"(?:^|/)src/(?:ios|apple|native)\w*/", p) for p in changed):
            out.append("compileKotlinIosSimulatorArm64")
        return out

    def build(self, modules: Optional[Set[str]], changed: Sequence[str], testing: Sequence[Sequence[str]]) -> List[List[str]]:
        tested = {word for argv in testing for word in argv}
        with_code = {self.module(p) for p in self.files if self.sources.search(p)}
        tasks = []
        for module in sorted(with_code if modules is None else with_code & modules):
            for task in self._compile(module, changed) if self._included(module) else ():
                by = {"compileDebugUnitTestSources": "testDebugUnitTest"}.get(task, re.sub(r"Classes$", "", task))
                if self._path(module) + by not in tested:
                    tasks.append(self._path(module) + task)
        return [self._start + tasks + ["--continue"]] if tasks else []

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        start = self._start
        by_task: Dict[str, List[str]] = {}
        for path in sorted(self.tests):
            module = self.module(path)
            task = self._path(module) + self._task(module, self._TESTS.search(path).group(1))
            by_task.setdefault(task, []).append(path)
        argv: List[str] = []
        for task, every in sorted(by_task.items()):
            chosen = every if tests is None else [t for t in every if t in tests]
            if chosen:
                argv.append(task)
            if len(chosen) <= len(every) * _WHOLE:
                for name in dict.fromkeys(n for t in chosen for n in self._classes(t)):
                    argv += ["--tests", name]
        # Gradle runs no more after the first failing module, which would hide the others' failures.
        return [start + argv + ["--continue"]] if argv else []

    def _classes(self, path: str) -> List[str]:
        """The test classes a file declares that can be run. None for a base class or a helper."""
        text = self.text(path)
        package = _PACKAGE.search(text)
        prefix = package.group(1).replace("`", "") + "." if package else ""
        declared = _JVM_TYPE.findall(text)
        concrete = [name for modifiers, name in declared if not re.search(r"\b(?:abstract|sealed)\b", modifiers)]
        if _JVM_TEST.search(text):
            return [prefix + name for name in concrete] or ([] if declared else [prefix + PurePosixPath(path).stem])
        # A class with no test of its own may inherit some.
        inherits = re.search(r"\bclass\s+\w*(?:Test|Tests|Spec|IT)\b[^{\n]*(?::\s*|\bextends\s+)\w*(?:Test|Tests|TestBase|TestCase|Spec|IT)\b", text)
        return [prefix + name for name in concrete] if inherits else []


class Node(Project):
    tool = "node"
    setup = re.compile(r"^(?:package(?:-lock)?\.json|pnpm-lock\.yaml|yarn\.lock|bun\.lockb?|npm-shrinkwrap\.json|\.npmrc|\.nvmrc"
                       r"|(?:vite|vitest|jest|babel)[\w.-]*\.(?:[cm]?[jt]s|json)|tsconfig[\w.]*\.json)$")
    sources = re.compile(r"\.(?:[cm]?[jt]sx?|vue|svelte|astro)$")
    inputs = re.compile(r"^(?!node_modules/|dist/|build/)(?:.*/)?(?:src|app|lib|test|tests|__tests__|__fixtures__|__mocks__|fixtures|pages|components)/")
    called = re.compile(r"\b(?:vitest|jest)\b|\b(?:npm|pnpm|yarn|bun)\b[^\n]*\b(?:test|verify)")
    _TESTS = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")
    _NODES = re.compile(r"^(?:import\s+(?!type\b)[^;\"']*\bfrom\s*|(?:const|let|var)\s[^=\n]*=\s*require\()[\"']node:test[\"']", re.M)
    _BESIDE = re.compile(r"(?:^|/)__tests__/.*\.[cm]?[jt]sx?$")
    bundled = re.compile(r"^(?:next|nuxt|astro|svelte|webpack|rollup|postcss|tailwind)\.config\.\w+$")
    runner = "vitest"  # "" for a package without tests

    @property
    def runs_tests(self) -> bool:
        return bool(self.runner)

    @cached_property
    def _scripts(self) -> Dict[str, str]:
        try:
            return dict(json.loads(self.text(f"{self.root}/package.json".lstrip("/"))).get("scripts") or {})
        except (ValueError, AttributeError, TypeError):
            return {}

    def build(self, modules: Optional[Set[str]], changed: Sequence[str], testing: Sequence[Sequence[str]]) -> List[List[str]]:
        """Check the types, which running the tests doesn't. Bundle too when how that is done changed."""
        out: List[List[str]] = []
        check = next((name for name in ("typecheck", "type-check", "check-types", "check:types", "types", "tsc") if name in self._scripts), "")
        if check:
            out.append(["npm", "run", check])
        elif f"{self.root}/tsconfig.json".lstrip("/") in self.files:
            out.append(["npx", "tsc", "--noEmit"])
        if "build" in self._scripts and any(self.is_setup(p) or self.is_bundling(p) for p in changed):
            out.append(["npm", "run", "build"])
        return out if any(self.sources.search(p) or self.is_setup(p) for p in changed) else []

    def is_test(self, path: str) -> bool:
        if not self.runner:
            return False
        if not self._TESTS.search(path):  # Jest also runs anything in __tests__, where helpers live too
            return self.runner != "vitest" and bool(self._BESIDE.search(path)) and bool(re.search(r"^[ \t]*(?:it|test|describe)\b", self.text(path), re.M))
        # A Playwright or Cypress spec has the same name but needs a browser and a server. Node runs
        # the tests of its own runner.
        text = self.text(path)
        own = self._NODES.search(text) and not re.search(r"[\"'](?:vitest|@jest/globals)[\"']", text)
        return not own and not re.search(r"@playwright/test|\bcy\.visit\(", text)

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        start = {"vitest": ["npx", "vitest", "run"], "react-scripts": ["npx", "react-scripts", "test", "--watchAll=false"]}.get(
            self.runner, ["npx", "jest"])
        if tests is None or len(tests) > len(self.tests) * _WHOLE:
            return [start]
        exact = ["--runTestsByPath"] if self.runner == "jest" else []
        return [start + exact + [self.inner(t) for t in sorted(tests)]] if tests else []


class Mix(Project):
    tool = "mix"
    setup = re.compile(r"^(?:apps/[^/]+/)?(?:mix\.exs|mix\.lock|\.tool-versions|config/.*\.exs|test/test_helper\.exs)$")
    sources = re.compile(r"\.(?:exs?|erl)$")
    inputs = re.compile(r"^(?:apps/[^/]+/)?(?:lib|priv|test)/(?!static/)")
    called = re.compile(r"\bmix\b")

    def is_test(self, path: str) -> bool:
        return path.endswith("_test.exs")

    def module(self, path: str) -> str:
        app = re.match(r"apps/[^/]+(?=/)", self.inner(path))  # an umbrella's
        return f"{self.root}/{app.group()}".lstrip("/") if app else self.root

    def build(self, modules: Optional[Set[str]], changed: Sequence[str], testing: Sequence[Sequence[str]]) -> List[List[str]]:
        return [] if testing else [["mix", "compile"]]

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        if tests is None or len(tests) > len(self.tests) * _WHOLE:
            return [["mix", "test"]]
        return [["mix", "test"] + [self.inner(t) for t in sorted(tests)]] if tests else []


class Python(Project):
    tool = "python"
    setup = re.compile(r"^(?:pyproject\.toml|setup\.(?:py|cfg)|requirements[\w.-]*\.txt|uv\.lock|poetry\.lock|tox\.ini|pytest\.ini|(?:.*/)?conftest\.py)$")
    sources = re.compile(r"\.py$")
    called = re.compile(r"\b(?:pytest|unittest|tox|nox)\b")

    @cached_property
    def inputs(self) -> re.Pattern:
        """Data beside code: anything in a package or a test folder."""
        folders = {self.inner(p).partition("/")[0] for p in self.files if p.endswith(".py") and "/" in self.inner(p)}
        return re.compile(r"^(?:" + "|".join(map(re.escape, sorted(folders - {""}))) + r")/" if folders else r"(?!)")

    def is_test(self, path: str) -> bool:
        name = PurePosixPath(path).name
        return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))

    @cached_property
    def pytest(self) -> bool:
        """Said in a setup file, or needed: unittest finds nothing in plain `def test_x()` functions, and says so quietly."""
        return any(re.search(r"\bpytest\b", self.text(p)) for p in self.files if self.setup.search(self.inner(p))) or any(
            re.search(r"^(?:import pytest|from pytest|(?:async )?def test_)", self.text(t), re.M) for t in self.tests)

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        chosen = self.tests if tests is None or len(tests) > len(self.tests) * _WHOLE else sorted(tests)
        if not chosen:
            return []
        if self.pytest:
            return [["python3", "-m", "pytest"] + ([] if chosen is self.tests else [self.inner(t) for t in chosen])]
        # `discover` puts its start folder on the path, so files in one that is not a package
        # may import each other by bare name. Naming files doesn't, so it is added here.
        folders = {str(PurePosixPath(self.inner(t)).parent) for t in chosen}
        known = set(map(self.inner, self.files))
        loose = sorted(f for f in folders if f != "." and f"{f}/__init__.py" not in known)
        path = ["env", "PYTHONPATH=" + ":".join(loose)] if loose else []
        return [path + ["python3", "-m", "unittest"] + [self.inner(t) for t in chosen]]


class Swift(Project):
    """Builds and tests a package. For an Xcode project it only lists the tests: the scheme and
    the device are the repository's to choose."""

    tool = "swift"
    setup = re.compile(r"(?:^|/)(?:Package\.(?:swift|resolved)|project\.pbxproj|project\.yml|[^/]+\.xc(?:config|scheme|testplan))$")
    sources = re.compile(r"\.(?:swift|mm?|h)$")
    inputs = re.compile(r"\.(?:strings|stringsdict|xcstrings|plist|json|storyboard|xib|graphql)$|\.xcdatamodeld?/")
    called = re.compile(r"\b(?:swift[ \t]+test|xcodebuild|fastlane)\b")

    @property
    def known(self) -> bool:
        return any(self.inner(p) == "Package.swift" for p in self.files)

    def build(self, modules: Optional[Set[str]], changed: Sequence[str], testing: Sequence[Sequence[str]]) -> List[List[str]]:
        return [["swift", "build", "--build-tests"]] if self.known and not testing else []

    def is_test(self, path: str) -> bool:
        return path.endswith(".swift") and bool(re.search(r"\bXCTestCase\b|@Test\b|^[ \t]*import Testing\b", self.text(path), re.M))

    def suites(self, path: str) -> List[str]:
        return re.findall(r"^[ \t]*(?:@\w+(?:\([^)\n]*\))?[ \t]+|(?:public|final|open|internal)[ \t]+)*(?:class|struct|enum|actor)[ \t]+(\w+)", self.text(path), re.M)

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        if not self.known:
            return []
        names = [self.suites(t) for t in sorted(tests or ())]
        # A test outside any type can't be told apart from the rest by a name that is sure to match.
        if tests is None or len(tests) > len(self.tests) * _WHOLE or not all(names):
            return [["swift", "test"]]
        return [["swift", "test", "--filter", r"\b(" + "|".join(dict.fromkeys(n for every in names for n in every)) + r")\b"]] if tests else []


#: Code some project may own.
CODE = re.compile("|".join(kind.sources.pattern for kind in (Gradle, Node, Mix, Python, Swift)))


def find_projects(top: Path, files: Iterable[str]) -> List[Project]:
    """Every project in the repository, innermost first, each with the files it owns."""
    files = sorted(files)
    known = set(files)
    roots: Dict[str, List[Tuple[type, str]]] = {}
    for path in files:
        folder, _, name = path.rpartition("/")
        if name in ("settings.gradle", "settings.gradle.kts"):
            roots.setdefault(folder, []).append((Gradle, ""))
        elif name == "package.json":
            runner = _node_runner(top / path)
            if runner or f"{folder}/tsconfig.json".lstrip("/") in known:
                roots.setdefault(folder, []).append((Node, runner))
        elif name == "mix.exs" and not re.search(r"(?:^|/)apps/[^/]+$", folder):
            roots.setdefault(folder, []).append((Mix, ""))
        elif name in ("pyproject.toml", "setup.py", "requirements.txt") and (Python, "") not in roots.get(folder, []):
            roots.setdefault(folder, []).append((Python, ""))
        elif name == "Package.swift" or path.endswith(".xcodeproj/project.pbxproj"):
            folder = folder if name == "Package.swift" else folder.rpartition("/")[0]
            if (Swift, "") not in roots.get(folder, []):
                roots.setdefault(folder, []).append((Swift, ""))
    for path in files:  # a Gradle build of one module may have no settings file
        folder, _, name = path.rpartition("/")
        if name in ("build.gradle", "build.gradle.kts") and not any(
            kind is Gradle and (not root or folder == root or folder.startswith(root + "/")) for root, kinds in roots.items() for kind, _ in kinds
        ):
            roots.setdefault(folder, []).append((Gradle, ""))
    pythons = [root for root, kinds in roots.items() if any(kind is Python for kind, _ in kinds)]
    for path in files:  # tests written with the standard library need no packaging file
        name = path.rpartition("/")[2]
        if re.fullmatch(r"test_\w+\.py|\w+_test\.py", name) and not any(not r or path.startswith(r + "/") for r in pythons):
            roots.setdefault("", []).append((Python, ""))
            break
    projects: List[Project] = []
    for root in sorted(roots, key=len, reverse=True):
        for kind, runner in roots[root]:
            inside = [f for f in files if not root or f.startswith(root + "/")]
            nested = [r for r, kinds in roots.items() if r != root and (not root or r.startswith(root + "/")) and any(k is kind and (n or k is not Node) for k, n in kinds)]
            project = kind(root, [f for f in inside if not any(f.startswith(n + "/") for n in nested)], top)
            if kind is Node:
                project.runner = runner
            projects.append(project)
    return projects


def _node_runner(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        packages = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
        used = " ".join(map(str, (data.get("scripts") or {}).values()))
    except (OSError, ValueError, AttributeError, TypeError):
        return ""
    return next((r for r in ("vitest", "react-scripts", "jest") if (r in packages and r != "react-scripts") or re.search(rf"\b{r}\b(?!\s+(?:build|start))", used)), "")
