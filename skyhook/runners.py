"""The test files a repository's build tools can run, and the commands that build and test some of it.

A *project* is a folder one build tool owns: a Gradle build, a package with Vitest or Jest,
a package that is only built, a Mix project, a Python package, a Swift one. :func:`find_projects` reads them from the
repository's own files, so nothing has to be configured.
"""
from __future__ import annotations

import json
import posixpath
import re
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import AbstractSet, Any, Dict, Iterable, Iterator, List, Optional, Pattern, Sequence, Set, Tuple

from . import edits

#: Above this share of a project's tests, run them all: hardly slower, and a command one can read.
_WHOLE = 0.5
_JVM_TEST = re.compile(r"@(?:[\w.]+\.)?(?:Test|ParameterizedTest|RepeatedTest|TestFactory|TestTemplate|ArchTest|Property|RunWith)\b"
                       r"|:\s*(?:String|Fun|Should|Describe|Behavior|Free|Word|Feature|Expect|Annotation)Spec\b")
_JVM_TYPE = re.compile(r"^((?:@[\w.]+(?:\([^)\n]*\))?[ \t]+|(?:public|internal|open|final|sealed|abstract)[ \t]+)*)class[ \t]+([A-Za-z_]\w*)", re.M)
_MANY_VALUES = re.compile(r"\b(?:Parameteri[sz]ed(?!Test\b)\w*|Theories|TestParameterInjector|Enclosed|DisplayName|DisplayNameGeneration)\b")
_PACKAGE = re.compile(r"^\s*package\s+([\w.`]+)", re.M)


def _block(text: str, start: int) -> str:
    """What is between a brace that opened before ``start`` and the one that closes it."""
    depth = 1
    for brace in re.compile(r"[{}]").finditer(text, start):
        depth += 1 if brace.group() == "{" else -1
        if not depth:
            return text[start : brace.start()]
    return text[start:]


def _entries(block: str) -> Iterator[Tuple[str, str]]:
    """What a block of a Gradle script names, such as each product flavour, with its body."""
    at = 0
    while True:
        each = re.compile(r"(?:\b(?:create|register|maybeCreate|getByName|named)\(\s*[\"'](\w+)[\"']\s*\)|\b(\w+))\s*\{").search(block, at)
        if not each:
            return
        body = _block(block, each.end())
        at = each.end() + len(body)
        yield each.group(1) or each.group(2), body


def _capital(name: str) -> str:
    return name[:1].upper() + name[1:]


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
    #: False when the tests run where the source tree isn't.
    beside_source = True
    #: The folders below ``root`` that are projects of their own with the same tool.
    nested: Sequence[str] = ()
    #: What it takes from elsewhere, by the name its code imports.
    packages = frozenset()  # type: AbstractSet[str]

    def text(self, path: str) -> str:
        try:
            return (self.top / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def inner(self, path: str) -> str:
        return path[len(self.root) + 1 :] if self.root else path

    def is_test(self, path: str) -> bool:
        raise NotImplementedError

    def nearest(self, path: str, tests: Sequence[str]) -> Optional[List[str]]:
        """The tests in the folder that goes with a file's, or in the closest one that has any:
        the one with the longest run of folder names in common. None when every test is as close."""
        def common(test: str) -> int:
            theirs = PurePosixPath(self.inner(test)).parts[:-1]
            return max((length for i in range(len(mine)) for j in range(len(theirs))
                        for length in [next((n for n, (a, b) in enumerate(zip(mine[i:], theirs[j:])) if a != b), min(len(mine) - i, len(theirs) - j))]), default=0)

        mine = PurePosixPath(self.inner(path)).parts[:-1]
        by_folder = {folder: common(folder + "/x") for folder in {str(PurePosixPath(t).parent) for t in tests}}
        best, least = max(by_folder.values(), default=0), min(by_folder.values(), default=0)
        if best == least:
            return None
        return [t for t in tests if by_folder[str(PurePosixPath(t).parent)] == best]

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

    def is_source(self, path: str) -> bool:
        """Whether this build tool compiles or runs it."""
        return bool(self.sources.search(path))

    def is_input(self, path: str) -> bool:
        return bool(self.inputs.search(self.inner(path)))

    def is_on_device(self, path: str) -> bool:
        """Whether it is a test, or the help of one, that only a device can run."""
        return False

    def only(self, path: str) -> List[str]:
        """What to call a test file's tests by where the repository runs them itself. Empty when nothing says."""
        return []

    def reported(self, path: str) -> Dict[str, List[str]]:
        """What a JUnit report names when a test file has run whole: its classes, each with its tests, or
        with none when they can't be told. Empty when this tool writes no report."""
        return {}

    #: Where a run leaves its reports, in the project's folder.
    reports = re.compile(r"(?!)")

    def tag(self, path: str) -> str:
        """The tag of a test file that this build's own test task leaves out, as a slow suite with a
        task of its own. Empty for any other."""
        return ""

    def sets_up_module(self, path: str) -> bool:
        """Whether a setup file concerns only the module it is in."""
        return False

    def seen(self, path: str, text: str) -> Any:
        """What of a setup file a build or a test can see: not its comments, nor the project's own version."""
        return edits.plain(path, text)

    def amounts_to(self, path: str, before: str, after: str) -> List[str]:
        """The setup files whose change an edit to one comes down to. As a rule that is the file
        itself, or none when nothing that a build or a test can see is different."""
        return [] if before and after and self.seen(path, before) == self.seen(path, after) else [path]

    def concerns(self, path: str, before: str, after: str) -> Optional[Set[str]]:
        """The tests an edit to a setup file can reach, where the file says so itself. None is all of them."""
        return None

    def supplies(self, path: str, before: str, after: str) -> Optional[Set[str]]:
        """The modules code imports that an edit to a setup file changes. None when nothing says."""
        return None

    def importing(self, modules: Iterable[str]) -> Pattern[str]:
        """The import of one of these modules."""
        raise NotImplementedError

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
        if not self._TESTS.search(path) or self._DEVICE.search(path):
            return False
        return bool(self._classes(path)) and not self._is_left_out(path)

    def _is_left_out(self, path: str) -> bool:
        excluded = self._left_out.get(self.module(path))
        names = self._classes(path) if excluded and self._TESTS.search(path) else []
        return bool(names) and all(excluded.fullmatch(name.replace(".", "/") + ".class") for name in names)

    #: The block of a build script that sets up the tests, and one that is about other files.
    _TEST_BLOCK = re.compile(r"\bunitTests\b|<Test>|\(\s*Test\b|\btasks\.test\b|\bnamed\(\s*[\"']test|^\s*test\s*$")
    _FILE_BLOCK = re.compile(r"\b(?:fileTree|matching|copy|sync|zipTree|classDirectories|sourceSets)\b")
    _WHEN = re.compile(r"\b(?:if|when|switch|else|case)\b")
    _UNLESS = re.compile(r"\bif\s*\((?:\s*!\s*[\w(]|.*(?:==\s*null|isNullOr\w+\(\))\s*\)\s*$)")

    @cached_property
    def _left_out(self) -> Dict[str, re.Pattern]:
        """The classes that each module's build excludes from its tests: a run of just those fails.
        Not one that it excludes only when asked to."""
        out: Dict[str, re.Pattern] = {}
        for module, script in self._scripts.items():
            script = re.sub(r"(?m)^\s*//.*$", "", script)
            given: List[str] = []
            for call in re.finditer(r"\bexclude\b\s*\(?([^)\n]*)", script):
                blocks, at = [], 0  # what stands before each brace that is still open here
                for brace in re.finditer(r"[{}]", script[: call.start()]):
                    if brace.group() == "{":
                        blocks.append(re.split(r"[\n{};]", script[at : brace.start()])[-1])
                    elif blocks:
                        blocks.pop()
                    at = brace.end()
                here = re.split(r"[\n{};]", script[at : call.start()])[-1]
                around = [*blocks, re.sub(r"^.*->|[\w.]+$", "", here).strip()]
                asked = [b for b in around if self._WHEN.search(b) and not self._UNLESS.search(b)]
                if any(self._TEST_BLOCK.search(b) for b in blocks) and not asked and not any(self._FILE_BLOCK.search(b) for b in around):
                    given += [each for each in re.findall(r"[\"']([^\"'$]*[*/][^\"'$]*)[\"']", call.group(1))]
            if given:
                out[module] = re.compile("|".join(re.sub(r"\*\*/|\*\*|\*|[^*]+", lambda m: {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}.get(m.group(), re.escape(m.group())), each) for each in given))
        return out

    @cached_property
    def _scripts(self) -> Dict[str, str]:
        return {m: self.text(f"{m}/build.gradle.kts".lstrip("/")) or self.text(f"{m}/build.gradle".lstrip("/")) for m in self.modules}

    def sets_up_module(self, path: str) -> bool:
        return bool(re.search(r"/build\.gradle(?:\.kts)?$", path)) and self.module(path) not in ("", self.root) and self._included(self.module(path))

    def is_source(self, path: str) -> bool:
        """In a source set, or a folder that a build script names as one."""
        return super().is_source(path) and ("/src/" in "/" + path or any(not f or path.startswith(f + "/") for f in self._named))

    @cached_property
    def _named(self) -> Set[str]:
        out: Set[str] = set()
        for module, script in self._scripts.items():
            for given in re.findall(r"\b(?:srcDirs?|setSrcDirs)\b(.*(?:\n[^\n)]*)*?)(?:\)|$)", re.sub(r"//.*", "", script), re.M):
                paths = re.findall(r"[\"']([^\"']+)[\"']", given)
                # One that is worked out can be anywhere in the module.
                out.update(posixpath.normpath(posixpath.join(module, path)) if "$" not in path else module for path in paths or [""])
        return {"" if folder == "." else folder.rstrip("/") for folder in out}

    def is_on_device(self, path: str) -> bool:
        """Or a test that the build excludes: here either can only be compiled."""
        return bool(self._DEVICE.search(path)) and self.sources.search(path) is not None or self._is_left_out(path)

    def amounts_to(self, path: str, before: str, after: str) -> List[str]:
        name = PurePosixPath(path).name
        if not before or not after:
            before, after = before or "", after or ""
        elif re.search(r"\.gradle(?:\.kts)?$", name) and not name.startswith("settings."):
            if not edits.script_alters(before, after):
                return []
        elif name.startswith("settings.gradle"):
            added = edits.modules_added(before, after)
            if added is not None:
                inside = {self.inner(m): m for m in self.modules}
                return [f for m in added if m in inside for f in self.files if re.fullmatch(re.escape(inside[m]) + r"/build\.gradle(?:\.kts)?", f)]
        elif name.endswith(".properties"):
            old, new = edits.properties(before), edits.properties(after)
            if all(self._own_version(key) for key in old.keys() | new.keys() if old.get(key) != new.get(key)):
                return []
        elif self.seen(path, before) == self.seen(path, after):
            return []
        scripts = [f for f in self.files if f != path and re.search(r"\.gradle(?:\.kts)?$|^(?:buildSrc|build-logic)/.*\.(?:kts?|groovy|java)$", self.inner(f))]
        if name.endswith(".versions.toml"):
            using, known = edits.catalog_uses(name.partition(".")[0], before, after)
            out: List[str] = []
            applied: List[str] = []
            for script in scripts if using else ():
                for line in edits.plain(script, self.text(script)):
                    # One that is made available here is applied by the modules that name it, or, if it isn't new, its id.
                    if using.search(line) and not (line.endswith("apply false") and not (known and known.search(line))):
                        (applied if self._APPLIED.search(self.inner(script)) else out).append(script)
                        break
            return list(dict.fromkeys([*out, *(f for script in applied for f in scripts if PurePosixPath(script).name in self.text(f))]))
        if self._APPLIED.search(self.inner(path)):
            return [f for f in scripts if name in self.text(f)]
        return [path]

    #: A script that others apply.
    _APPLIED = re.compile(r"^gradle/[^/]+\.gradle(?:\.kts)?$")

    def _own_version(self, key: str) -> bool:
        return bool(re.fullmatch(r"version|VERSION_(?:NAME|CODE)|version(?:Name|Code)", key)) or any(
            re.search(rf"\bversion(?:Name|Code)?\s*(?:=|\()[^\n]*[\"']{re.escape(key)}[\"']", text) for text in self._scripts.values())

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
        if re.search(r"`kotlin-dsl`|\bjava-gradle-plugin\b", self._scripts.get(module, "")):  # it makes plugins, and names them
            return False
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

    def _flavours(self, module: str) -> List[List[str]]:
        """An Android module's product flavours, for each dimension, the one Android Studio would
        pick first."""
        script = re.sub(r"(?m)^[ \t]*//.*", "", self._scripts.get(module, ""))
        start = re.search(r"\bproductFlavors\s*\{", script)
        if not start:
            return []
        dimensions = re.findall(r"[\"'](\w+)[\"']", "".join(re.findall(r"\bflavorDimensions?\b([^\n]*)", script)))
        found: Dict[str, List[Tuple[bool, str]]] = {d: [] for d in dimensions}
        for name, body in _entries(_block(script, start.end())):
            given = re.search(r"\bdimension\b\W*?[\"'](\w+)[\"']", body)
            dimension = given.group(1) if given else dimensions[0] if dimensions else ""
            found.setdefault(dimension, []).append((not re.search(r"\bisDefault\b[\s=]*true", body), name))
        return [[name for _, name in sorted(names)] for names in found.values() if names]

    def _variant(self, module: str, source_set: str = "", build_type: str = "Debug") -> str:
        """The debug variant, as the names of its tasks have it. For a source set of one flavour, that one's."""
        return "".join(_capital(next((n for n in names if _capital(n) in source_set), names[0])) for names in self._flavours(module)) + build_type

    def _only_device_tests(self, module: str) -> bool:
        """A `com.android.test` module, such as one of benchmarks: its own code is the tests, and it has no unit tests."""
        return bool(re.search(r"[\"']com\.android\.test[\"']|\bplugins\.(?:\w+\.)*android\.?[tT]est\b(?!\.)", re.sub(r"//.*", "", self._scripts.get(module, ""))))

    def _build_type(self, module: str) -> str:
        """One that the module adds, since it can leave out the debug one then."""
        script = re.sub(r"(?m)^[ \t]*//.*", "", self._scripts.get(module, ""))
        start = re.search(r"\bbuildTypes\s*\{", script)
        added = [name for name, _ in _entries(_block(script, start.end())) if name not in ("debug", "release")] if start else []
        return _capital(added[0]) if added else "Debug"

    def _task(self, module: str, source_set: str) -> str:
        script = self._scripts.get(module, "")
        android = self._android(module)
        unit = f"test{self._variant(module, source_set)}UnitTest"
        if source_set == "commonTest":  # it runs once per target; the JVM is the quickest to start
            if self._jvm(module):
                return f"{self._jvm(module)}Test"
            return unit if android else "jsTest" if re.search(r"\bjs\s*[({]", script) else "allTests"
        if source_set == "androidHostTest":
            return "testAndroidHostTest"
        if android and source_set.endswith("Release"):
            return unit.replace("DebugUnitTest", "ReleaseUnitTest")
        if source_set in ("testDebug", "androidUnitTest") or any(_capital(n) in source_set for names in self._flavours(module) for n in names):
            return unit
        if source_set != "test":
            return source_set
        return unit if android else "test"

    @property
    def _start(self) -> List[str]:
        folders = [PurePosixPath(self.root), *PurePosixPath(self.root).parents]  # one build may be inside another
        up = next((i for i, folder in enumerate(folders) if (self.top / folder / "gradlew").exists()), None)
        return ["gradle" if up is None else "../" * up + "gradlew" if up else "./gradlew"]

    def _bare(self, module: str) -> bool:
        """Whether this is the folder around the modules, with no plugin of its own: Gradle then has no
        task for the code that lies there. `apply false` only offers a plugin to the modules."""
        script = re.sub(r"//.*", "", self._scripts.get(module, ""))
        script = re.sub(r"(?m)^.*\bapply\b[\s(]*false\b.*$", "", script)
        return module == self.root and len(self.modules) > 1 and not re.search(r"\bplugins\s*\{\s*[^}\s]|\bapply\b", script)

    def _compile(self, module: str, changed: Sequence[str]) -> List[str]:
        if self._bare(module):
            return []
        mine = [p for p in self.files if self.module(p) == module]
        sets = {f.group(1) for f in (re.search(r"(?:^|/)src/(\w+)/", p) for p in mine) if f}
        out: List[str] = []
        shared = any(re.fullmatch(r"(?!main)\w+Main", s) for s in sets)  # multiplatform
        if shared and self._jvm(module):
            out.append(f"{self._jvm(module)}TestClasses")
        if self._only_device_tests(module):
            out.append(f"compile{self._variant(module, build_type=self._build_type(module))}Sources")
        elif self._android(module):
            out.append(f"compile{self._variant(module)}UnitTestSources")
            if sets & {"androidTest", "androidInstrumentedTest"}:
                out.append(f"compile{self._variant(module)}AndroidTestSources")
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
                by = re.sub(r"^compile(\w+UnitTest)Sources$", r"test\1", re.sub(r"Classes$", "", task))
                if self._path(module) + by not in tested:
                    tasks.append(self._path(module) + task)
        return [self._start + tasks + ["--continue"]] if tasks else []

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        start = self._start
        by_task: Dict[str, List[str]] = {}
        for path in sorted(p for p in self.tests if not self.tag(p)):
            module = self.module(path)
            task = self._path(module) + self._task(module, self._TESTS.search(path).group(1))
            by_task.setdefault(task, []).append(path)
        argv: List[str] = []
        for task, every in sorted(by_task.items()):
            chosen = every if tests is None else [t for t in every if t in tests]
            if chosen:
                argv.append(task)
            # The release task has the tests of `src/test` too, which may need what only a debug build has.
            if len(chosen) <= len(every) * _WHOLE or task.endswith("ReleaseUnitTest"):
                for name in dict.fromkeys(n for t in chosen for n in self._classes(t)):
                    argv += ["--tests", name]
        # Gradle runs no more after the first failing module, which would hide the others' failures.
        return [start + argv + ["--continue"]] if argv else []

    def only(self, path: str) -> List[str]:
        return self._classes(path)

    reports = re.compile(r"(?:^|/)build/test-results/")

    def reported(self, path: str) -> Dict[str, List[str]]:
        """The classes with tests of their own or from above. One that only helps is in no report."""
        here = self._tests_in(path)
        out: Dict[str, List[str]] = {}
        for name in self._classes(path):
            tests = self._with_inherited(*here.get(name.rpartition(".")[2], (None, "")))
            if tests != []:
                out[name] = [] if tests is None or name in self._shared else tests
        return out or {name: [] for name in self._classes(path)}

    def _tests_in(self, path: str) -> Dict[str, Tuple[Optional[List[str]], str]]:
        """For each class, the names of its tests, and the class it extends. None when the names in the
        code are not all of those in a report, as when one test runs for many values."""
        text = "\n".join(edits.plain(path, self.text(path)))
        types = list(_JVM_TYPE.finditer(text))
        out: Dict[str, Tuple[Optional[List[str]], str]] = {}
        for match, end in zip(types, [match.start() for match in types[1:]] + [len(text)]):
            head, body = text[match.end() : end].partition("{")[::2]
            above = re.sub(r"^\s*(?:<[^>]*>)?\s*(?:(?:\w+\s+)*constructor\s*)?\((?:[^()]|\([^()]*\))*\)", "", head)  # not its own constructor's types
            base = re.search(r"(?::|,)\s*(?:\w+\.)*(\w+)\s*(?:<[^()]*>)?\s*\(|\bextends\s+(?:\w+\.)*(\w+)", above)
            marks = list(re.finditer(r"@(?:[\w.]+\.)?(Test|ParameterizedTest|RepeatedTest|TestFactory|TestTemplate|ArchTest|Property)\b", body))
            named = [re.compile(r"\bfun\s+(?:`([^`]+)`|(\w+))\s*\(|\bvoid\s+(\w+)\s*\(").search(body, mark.end()) for mark in marks]
            tests = [next(filter(None, found.groups())) for found in named if found]
            told = len(set(tests)) == len(marks) and all(mark.group(1) == "Test" for mark in marks) and not (
                _MANY_VALUES.search(text) or re.search(r"\w+Spec\b", above) or self._contracts & set(re.findall(r"\w+", above)))
            out[match.group(2)] = tests if told else None, next(filter(None, base.groups())) if base else ""
        return out

    @cached_property
    def _contracts(self) -> Set[str]:
        """The interfaces of the test code that may bring tests along."""
        return {name for path in self.files if self._TESTS.search(path) for text in [self.text(path)] if _JVM_TEST.search(text)
                for name in re.findall(r"\binterface\s+(\w+)", text)}

    @cached_property
    def _shared(self) -> Set[str]:
        """The class names that more than one test file has, in different modules. A report doesn't say whose it is."""
        seen: Set[str] = set()
        return {name for path in self.tests for name in set(self._classes(path)) if name in seen or seen.add(name)}

    @cached_property
    def _inheritable(self) -> Dict[str, List[Tuple[Optional[List[str]], str]]]:
        """The classes of the test code, by name."""
        out: Dict[str, List[Tuple[Optional[List[str]], str]]] = {}
        for path in self.files:
            if self._TESTS.search(path):
                for name, declared in self._tests_in(path).items():
                    out.setdefault(name, []).append(declared)
        return out

    def _with_inherited(self, tests: Optional[List[str]], base: str) -> Optional[List[str]]:
        """A class's tests with those of the ones above. None when some can't be told."""
        seen: Set[str] = set()
        while tests is not None and base:
            above = self._inheritable.get(base, [])
            if base in seen or len(above) != 1 or above[0][0] is None:
                return None
            seen.add(base)
            tests, base = tests + above[0][0], above[0][1]
        return tests

    def tag(self, path: str) -> str:
        left_out = {tag for given in re.findall(r"\bexcludeTags\s*\(?([^)\n]*(?:\n[^)\n]*)*?)(?:\)|$)", self._scripts.get(self.module(path), ""), re.M)
                    for tag in re.findall(r"[\"']([^\"']+)[\"']", given)}
        found = [next((tag for tag in self._tags(name.rpartition(".")[2]) if tag in left_out), "") for name in self._classes(path)] if left_out else []
        return found[0] if found and all(found) else ""

    @cached_property
    def _tagged(self) -> Dict[str, Tuple[List[str], str]]:
        """The tags on each class of the test code, and the class it extends."""
        out: Dict[str, Tuple[List[str], str]] = {}
        for path in self.files:
            if self._TESTS.search(path):
                text, at = self.text(path), 0
                for match in _JVM_TYPE.finditer(text):
                    own = re.findall(r"^@(?:[\w.]+\.)?Tag\(\s*\"([^\"]+)\"\s*\)", text[at : match.end()], re.M)
                    head = re.match(r"[^{]*", text[match.end():]).group()
                    base = re.search(r"(?::|,|\bextends)\s*(?:\w+\.)*([A-Z]\w*)", re.sub(r"\([^()]*\)", "()", re.sub(r"^\s*\((?:[^()]|\([^()]*\))*\)", "", head)))
                    out[match.group(2)] = own, base.group(1) if base else ""
                    at = match.end()
        return out

    def _tags(self, name: str) -> List[str]:
        """A class's tags, with the ones JUnit has it inherit."""
        out: List[str] = []
        seen: Set[str] = set()
        while name in self._tagged and name not in seen:
            seen.add(name)
            own, name_of_base = self._tagged[name]
            out += own
            name = name_of_base
        return out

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


class Device(Gradle):
    """The Android tests of a Gradle build that run on a device or an emulator."""

    tool = "android"
    called = re.compile(r"\bconnected\w*Test\b|\bam[ \t]+instrument\b")
    beside_source = False
    reports = re.compile(r"(?:^|/)build/outputs/androidTest-results/")
    _ON_ANDROID = re.compile(r"(?:^|/)src/(android(?:Instrumented|Device)?Test)\w*/")

    def is_test(self, path: str) -> bool:
        return bool(self._ON_ANDROID.search(path) and self._TESTS.search(path) and self._classes(path))

    def is_on_device(self, path: str) -> bool:
        return False

    def build(self, modules: Optional[Set[str]], changed: Sequence[str], testing: Sequence[Sequence[str]]) -> List[List[str]]:
        return []  # running the tests compiles them, and Gradle's own part compiles the rest

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        """One for each module: the classes to run are given to every module that a command names."""
        out: List[List[str]] = []
        for module in sorted({self.module(t) for t in self.tests}):
            every = self.in_module(module)
            chosen = every if tests is None else [t for t in every if t in tests]
            kinds = sorted({self._ON_ANDROID.search(t).group(1) for t in chosen})
            for task in dict.fromkeys("connectedAndroidDeviceTest" if kind == "androidDeviceTest" else f"connected{self._variant(module)}AndroidTest" for kind in kinds):
                names = [] if len(chosen) > len(every) * _WHOLE else list(dict.fromkeys(n for t in chosen for n in self._classes(t)))
                which = ["-Pandroid.testInstrumentationRunnerArguments.class=" + ",".join(names)] if names else []
                out.append(self._start + [self._path(module) + task, *which, "--continue"])
        return out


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
    def _package(self) -> Dict[str, Any]:
        data = edits.from_json(self.text(f"{self.root}/package.json".lstrip("/")))
        return data if isinstance(data, dict) else {}

    @cached_property
    def _scripts(self) -> Dict[str, str]:
        found = self._package.get("scripts")
        return dict(found) if isinstance(found, dict) else {}

    @cached_property
    def packages(self) -> AbstractSet[str]:  # type: ignore[override]
        return {name for key in ("dependencies", "devDependencies") if isinstance(self._package.get(key), dict) for name in self._package[key]}

    def seen(self, path: str, text: str) -> Any:
        data = edits.from_json(text) if path.endswith(".json") else None
        if not isinstance(data, dict):
            return super().seen(path, text)
        name = PurePosixPath(path).name
        if name == "package.json":
            scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
            used = {k: str(v) for k, v in scripts.items() if self._FOR_TESTS.search(k) or self._RUNNER.search(str(v))}
            waiting = list(used.values())
            while waiting:  # and those that they run
                line = waiting.pop()
                found = {k: str(v) for k, v in scripts.items() if k not in used and re.search(rf"(?:npm|yarn|pnpm|bun|run-s|run-p|npm-run-all)\b[^&|;]*(?<![\w:-]){re.escape(k)}(?![\w:-])", line)}
                used.update(found)
                waiting += found.values()
            data["scripts"] = used
            return {k: v for k, v in data.items() if k == "name" or k not in self._ABOUT}
        if name in ("package-lock.json", "npm-shrinkwrap.json") and isinstance(data.get("packages"), dict):
            # What isn't in node_modules is this package or one beside it.
            data["packages"] = {k: v if "node_modules/" in k or not isinstance(v, dict) else {n: x for n, x in v.items() if n not in self._ABOUT}
                                for k, v in data["packages"].items()}
            return {k: v for k, v in data.items() if k not in ("name", "version")}
        return data

    #: What a package says about itself, for whoever installs it.
    _ABOUT = frozenset(("name", "version", "description", "keywords", "homepage", "bugs", "license", "author", "contributors", "funding", "files", "repository", "private", "bin"))
    _FOR_TESTS = re.compile(r"^(?:pre|post)?(?:install|prepare|test)$")
    _RUNNER = re.compile(r"\b(?:vitest|jest|react-scripts)\b")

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
        return not own and not self.drives_a_browser(path)

    def drives_a_browser(self, path: str) -> bool:
        text = self.text(path)
        return bool(self._BROWSER.search(text)) or any(
            self._BROWSER.search(self.text(near)) for given in self._TAKES_TEST.findall(text) for near in self._beside(path, given))

    _BROWSER = re.compile(r"@playwright/test|\bcy\.visit\(")
    #: `test` from another file of the repository: a browser suite's own fixtures.
    _TAKES_TEST = re.compile(r"^import\s*\{[^}]*\btest\b[^}]*\}\s*from\s*[\"'](\.[^\"']+)[\"']", re.M)

    def _beside(self, path: str, given: str) -> List[str]:
        target = re.sub(r"\.[cm]?js$", "", posixpath.normpath(posixpath.join(posixpath.dirname(path), given)))
        return [target + ending for ending in ("", ".ts", ".tsx", ".js", ".mjs", "/index.ts", "/index.js")]

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        start = {"vitest": ["npx", "vitest", "run"], "react-scripts": ["npx", "react-scripts", "test", "--watchAll=false"]}.get(
            self.runner, ["npx", "jest"])
        if tests is None or len(tests) > len(self.tests) * _WHOLE:
            return [start]
        exact = ["--runTestsByPath"] if self.runner == "jest" else []
        return [start + exact + [self.inner(t) for t in sorted(tests)]] if tests else []


_PLAYWRIGHT = re.compile(r"playwright\.config\.\w+")


class Playwright(Project):
    """The browser suite beside a web app: the specs in the folder that its configuration names. See `browser`."""

    tool = "playwright"
    sources = re.compile(r"\.[cm]?[jt]sx?$")
    #: Not a suite with a configuration of its own.
    called = re.compile(r"\bplaywright[ \t]+test\b(?!.*[ \t](?:--config|-c)\b)")

    #: Every file of the repository: an app may use packages beside it.
    all_files: Sequence[str] = ()
    #: The name of the configuration, when Playwright has to be given it.
    config = ""

    @cached_property
    def tests(self) -> List[str]:
        config = self.text(next((p for p in self.files if (self.inner(p) == self.config if self.config else _PLAYWRIGHT.fullmatch(self.inner(p)))), ""))
        folders = {posixpath.normpath(found) for found in re.findall(r"\btestDir\s*:\s*[\"'`]([^\"'`]*)", config)} or {"."}
        # `testMatch: "**/*.e2e.ts"`. Any other pattern only narrows what the names below say.
        endings = tuple(e for each in re.findall(r"\btestMatch\s*:\s*(\[[^\]]*\]|[\"'`][^\"'`]*)", config) for e in re.findall(r"\*(\.[\w.]+\.[cm]?[jt]sx?)\b", each))
        node = Node(self.root, self.files, self.top)
        return [p for p in self.files if any(f == "." or self.inner(p).startswith(f + "/") for f in folders)
                and (Node._TESTS.search(p) or (endings and p.endswith(endings))) and node.drives_a_browser(p)]

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        given = ["--config", self.config] if self.config else []
        return [["npx", "playwright", "test", *given] + ([] if tests is None else [self.inner(t) for t in sorted(tests)])]


class Mix(Project):
    tool = "mix"
    setup = re.compile(r"^(?:apps/[^/]+/)?(?:mix\.exs|mix\.lock|\.tool-versions|config/.*\.exs|test/test_helper\.exs)$")
    sources = re.compile(r"\.(?:exs?|erl)$")
    inputs = re.compile(r"^(?:apps/[^/]+/)?(?:lib|priv|test)/(?!static/)")
    called = re.compile(r"\bmix\b")

    def seen(self, path: str, text: str) -> Any:
        own = re.compile(r"^\s*(?:@version\s+|version:\s*)\"[^\"#]*\",?$")
        return [line for line in edits.plain(path, text) if not (path.endswith("mix.exs") and own.match(line))]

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
    #: What a package says about itself, and the tools that only read its code.
    _ABOUT = frozenset(("version", "description", "readme", "license", "license-files", "authors", "maintainers", "keywords", "classifiers", "urls"))
    _READERS = frozenset(("ruff", "black", "isort", "flake8", "pylint", "mypy", "pyright", "bandit", "vulture", "codespell"))

    def seen(self, path: str, text: str) -> Any:
        data = edits.from_toml(text) if path.endswith((".toml", ".lock")) else None
        if data is None:
            return super().seen(path, text)
        for table, drop in (("project", self._ABOUT), ("tool", self._READERS)):
            if isinstance(data.get(table), dict):
                data[table] = {k: v for k, v in data[table].items() if k not in drop}
        for package in data.get("package", ()) if isinstance(data.get("package"), list) else ():
            if isinstance(package.get("source"), dict) and {"editable", "virtual"} & set(package["source"]):
                package.pop("version", None)
        return data

    def concerns(self, path: str, before: str, after: str) -> Optional[Set[str]]:
        folder, _, name = path.rpartition("/")
        return {t for t in self.tests if t.startswith(folder + "/")} if name == "conftest.py" and folder else None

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

    def reported(self, path: str) -> Dict[str, List[str]]:
        setups = [self.text(p) for p in self.files if self.setup.search(self.inner(p))]
        if not self.pytest or any(re.search(r"(?:^|[\s\"'])(?:-x|--exitfirst|--maxfail)\b", text) for text in setups):
            return {}  # one that ends at the first failure leaves others half done
        text = self.text(path)
        names = re.findall(r"^[ \t]*(?:async[ \t]+)?def[ \t]+(test\w*)", text, re.M)
        many = any(re.search(r"\bparametrize\b|\bparams\s*=|\bpytest_generate_tests\b", t) for t in [text, *setups])
        return {re.sub(r"\.py$", "", self.inner(path)).replace("/", "."): [] if many or len(set(names)) < len(names) else names}

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        chosen = self.tests if tests is None or len(tests) > len(self.tests) * _WHOLE else sorted(tests)
        if not chosen:
            return []
        if self.pytest:
            return [["python3", "-m", "pytest"] + ([f"--ignore={inner}" for inner in self.nested] if chosen is self.tests else [self.inner(t) for t in chosen])]
        # `discover` puts its start folder on the path, so files in one that is not a package
        # may import each other by bare name. Naming files doesn't, so it is added here.
        folders: Dict[str, List[str]] = {}
        for test in map(self.inner, chosen):
            folders.setdefault(str(PurePosixPath(test).parent), []).append(test)
        known = set(map(self.inner, self.files))
        loose = sorted(f for f in folders if f != "." and f"{f}/__init__.py" not in known)
        # No module's name can hold a dot, so what is in `.github/scripts` is named from there.
        apart = [f for f in loose if "." in f]
        near = [f for f in loose if f not in apart]
        named = [test for folder, tests in folders.items() if folder not in apart for test in tests]
        path = ["env", "PYTHONPATH=" + ":".join(near)] if near else []
        return ([path + ["python3", "-m", "unittest"] + named] if named else []) + [
            ["env", f"PYTHONPATH={folder}", "python3", "-m", "unittest"] + [PurePosixPath(test).stem for test in folders[folder]] for folder in apart]


class Swift(Project):
    """Builds and tests a package. For an Xcode project it only lists the tests: the scheme and
    the device are the repository's to choose."""

    tool = "swift"
    setup = re.compile(r"(?:^|/)(?:Package\.(?:swift|resolved)|project\.pbxproj|project\.yml|[^/]+\.xc(?:config|scheme|testplan))$")
    sources = re.compile(r"\.(?:swift|mm?|h)$")
    inputs = re.compile(r"\.(?:strings|stringsdict|xcstrings|plist|json|storyboard|xib|graphql)$|\.xcdatamodeld?/")
    called = re.compile(r"\b(?:swift[ \t]+test|xcodebuild)\b|\bfastlane[ \t]+\w")

    @property
    def known(self) -> bool:
        return any(self.inner(p) == "Package.swift" for p in self.files)

    def is_input(self, path: str) -> bool:
        """An app's resources are in the folders of its code."""
        return super().is_input(path) and (self.known or self.inner(path).partition("/")[0] in self._folders)

    @cached_property
    def _folders(self) -> Set[str]:
        return {self.inner(p).partition("/")[0] for p in self.files if self.sources.search(p)}

    def seen(self, path: str, text: str) -> Any:
        own = re.compile(r"^\s*\"?(?:\w+_)?(?:MARKETING_VERSION|CURRENT_PROJECT_VERSION)\"?\s*[=:][^{}]*$")
        return [line for line in edits.plain(path, text) if not own.match(line)]

    def amounts_to(self, path: str, before: str, after: str) -> List[str]:
        # Nothing used a scheme or a test plan that wasn't there.
        return [] if not before and path.endswith((".xcscheme", ".xctestplan")) else super().amounts_to(path, before, after)

    def concerns(self, path: str, before: str, after: str) -> Optional[Set[str]]:
        modules = self.supplies(path, before, after)
        if modules is not None:
            using = self.importing(modules)
            return {t for t in self.tests if using.search(self.text(t))}
        named = edits.plan_tests(before, after) if path.endswith(".xctestplan") else None
        return None if named is None else {t for t in self.tests if named & set(self.suites(t))}

    def supplies(self, path: str, before: str, after: str) -> Optional[Set[str]]:
        if self.known:
            return None
        if path.endswith("/Package.swift"):
            return self._with_users(path.rpartition("/")[0])
        moved = edits.pins(before, after) if path.endswith("/Package.resolved") else None
        if moved is None:
            return None
        found = [str(p.relative_to(self.top)) for pattern in ("*/Package.swift", "*/*/Package.swift") for p in (self.top / self.root).glob(pattern)]
        manifests = {p: self.text(p) for p in found}
        project = "".join(self.text(p) for p in self.files if p.endswith((".pbxproj", "project.yml")))
        out: Set[str] = set()
        for name in moved:
            named = re.compile(rf"/{re.escape(name)}(?:\.git)?[\"/]", re.I)
            folders = [p.rpartition("/")[0] for p, text in manifests.items() if named.search(text)]
            if named.search(project) or not folders:
                return None
            out.update(m for folder in folders for m in self._with_users(folder))
        return out

    def importing(self, modules: Iterable[str]) -> Pattern[str]:
        return re.compile(r"^\s*(?:@\w+(?:\([^)\n]*\))?\s+)*(?:(?:public|internal|package|private|fileprivate)\s+)?import\s+(?:\w+\s+)?(?:" + "|".join(map(re.escape, sorted(modules) or ["$^"])) + r")\b", re.M)

    def _with_users(self, folder: str) -> Set[str]:
        """The modules of a package, and of the packages beside it that use it."""
        manifests = {str(PurePosixPath(folder).parent / p.parent.name): self.text(str(PurePosixPath(folder).parent / p.parent.name / "Package.swift"))
                     for p in (self.top / folder).parent.glob("*/Package.swift")}
        found, waiting = {folder}, [folder]
        while waiting:
            used = re.compile(rf"path:\s*\"[^\"]*/{re.escape(PurePosixPath(waiting.pop()).name)}/?\"")
            for user, text in manifests.items():
                if user not in found and used.search(text):
                    found.add(user)
                    waiting.append(user)
        return {name for each in found for name in [PurePosixPath(each).name, *re.findall(r"target\(\s*name:\s*\"(\w+)\"", manifests.get(each, ""))]}

    def build(self, modules: Optional[Set[str]], changed: Sequence[str], testing: Sequence[Sequence[str]]) -> List[List[str]]:
        return [["swift", "build", "--build-tests"]] if self.known and not testing else []

    def is_test(self, path: str) -> bool:
        """One that has tests. What else is in a test target helps them: a base class, a fake."""
        text = self.text(path) if path.endswith(".swift") else ""
        return bool(self._TESTS.search(text)) and ("@Test" in text or "import XCTest" in text or "XCTestCase" in text)

    _TESTS = re.compile(r"@Test\b|^[ \t]*(?:@\w+(?:\([^)\n]*\))?[ \t]+)*(?:(?:override|public|open|final|nonisolated|internal)[ \t]+)*func test\w*\(\s*\)"
                        r"|\bclass\s+\w+Tests?\s*:\s*\w|\bclass\s+\w+\s*:\s*\w+Tests\b", re.M)

    def suites(self, path: str) -> List[str]:
        return re.findall(r"^[ \t]*(?:@\w+(?:\([^)\n]*\))?[ \t]+|(?:public|final|open|internal)[ \t]+)*(?:class|struct|enum|actor)[ \t]+(\w+)", self.text(path), re.M)

    @cached_property
    def _targets(self) -> List[Tuple[str, Set[str], Set[str]]]:
        """An Xcode project's test targets: each one's name, its folders, and the files it lists one by one."""
        out: List[Tuple[str, Set[str], Set[str]]] = []
        for path in self.files:
            if not path.endswith(".xcodeproj/project.pbxproj"):
                continue
            objects = {key: body for key, body in re.findall(r"^\t\t(\w+)(?: /\*[^\n]*?\*/)? = \{\n(.*?)^\t\t\};", self.text(path), re.M | re.S)}
            for body in objects.values():
                if "isa = PBXNativeTarget;" not in body or not re.search(r"product-type\.bundle\.\w+-test", body):
                    continue
                name = re.search(r"^\s*name = \"?([^\";]+)\"?;", body, re.M)
                parts = [objects.get(key, "") for listed in re.findall(r"(?:fileSystemSynchronizedGroups|buildPhases) = \((.*?)\);", body, re.S)
                         for key in re.findall(r"^\s*(\w+)", listed, re.M)]
                folders = {found.group(1) for part in parts if "SynchronizedRootGroup" in part for found in [re.search(r"^\s*path = \"?([^\";]+)\"?;", part, re.M)] if found}
                listed_files = {file for part in parts if "PBXSourcesBuildPhase" in part for file in re.findall(r"/\* (.+?) in Sources \*/", part)}
                if name:
                    out.append((name.group(1), folders, listed_files))
        return out

    def only(self, path: str) -> List[str]:
        """As `xcodebuild -only-testing:` takes them: `Target/Suite`, or the target when a test is in no suite."""
        target = next((name for name, folders, files in self._targets
                       if PurePosixPath(path).name in files or any(f"/{folder}/" in f"/{self.inner(path)}" for folder in folders)), "")
        if self.known or not target:
            return []
        text = self.text(path)
        starts = list(re.finditer(r"^(?:@\w+(?:\([^)\n]*\))?\s+|(?:public|final|open|internal|private|fileprivate|nonisolated)[ \t]+)*(class|struct|enum|actor|extension|func)[ \t]+(\w+)", text, re.M))
        names: List[str] = []
        for i, start in enumerate(starts):
            body = text[start.start(): starts[i + 1].start() if i + 1 < len(starts) else len(text)]
            if start.group(1) == "func":
                if "@Test" in start.group():
                    return [target]
            elif self._TESTS.search(body):
                names.append(f"{target}/{start.group(2)}")
        return list(dict.fromkeys(names)) or [target]

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        if not self.known:
            return []
        names = [self.suites(t) for t in sorted(tests or ())]
        # A test outside any type can't be told apart from the rest by a name that is sure to match.
        if tests is None or len(tests) > len(self.tests) * _WHOLE or not all(names):
            return [["swift", "test"]]
        return [["swift", "test", "--filter", r"\b(" + "|".join(dict.fromkeys(n for every in names for n in every)) + r")\b"]] if tests else []


class Go(Project):
    """A Go module. What runs is a package, which is a folder, with all of its tests."""

    tool = "go"
    setup = re.compile(r"^go\.(?:mod|sum|work|work\.sum)$")
    sources = re.compile(r"\.go$")
    called = re.compile(r"\bgo[ \t]+(?:test|vet|build)\b")

    def is_test(self, path: str) -> bool:
        return path.endswith("_test.go") and bool(re.search(r"^func (?:Test|Benchmark|Fuzz|Example)", self.text(path), re.M))

    @cached_property
    def _packages(self) -> Dict[str, str]:
        """Each package's folder, with the text of its files."""
        out: Dict[str, str] = {}
        for path in self.files:
            if path.endswith(".go"):
                folder = path.rpartition("/")[0]
                out[folder] = out.get(folder, "") + self.text(path)
        return out

    def module(self, path: str) -> str:
        return next((str(f) if str(f) != "." else "" for f in PurePosixPath(path).parents if (str(f) if str(f) != "." else "") in self._packages), self.root)

    def is_input(self, path: str) -> bool:
        """In a `testdata` folder, which is what tests read, or beside code that embeds files."""
        return "/testdata/" in "/" + path or "//go:embed" in self._packages.get(self.module(path), "")

    @cached_property
    def _users(self) -> Dict[str, Set[str]]:
        named = re.search(r"^module[ \t]+(\S+)", self.text(f"{self.root}/go.mod".lstrip("/")), re.M)
        out: Dict[str, Set[str]] = {}
        for folder in self._packages if named else ():
            path = re.escape("/".join(part for part in (named.group(1).strip('"'), self.inner(folder) if folder != self.root else "") if part))
            out[folder] = {other for other, text in self._packages.items() if other != folder and re.search(rf'^\s*(?:import\s+)?(?:[\w.]+\s+)?"{path}"', text, re.M)}
        return out

    def users(self, module: str) -> Optional[List[str]]:
        found: List[str] = []
        waiting = [module]
        while waiting:
            for user in sorted(self._users.get(waiting.pop(), ())):
                if user not in found and user != module:
                    found.append(user)
                    waiting.append(user)
        return found

    def _folders(self, modules: Iterable[str]) -> List[str]:
        return ["./" + self.inner(m) if m != self.root else "." for m in sorted(modules)]

    def build(self, modules: Optional[Set[str]], changed: Sequence[str], testing: Sequence[Sequence[str]]) -> List[List[str]]:
        """Compile the packages and their tests. `go build` would leave out the tests, and write a program here."""
        tested = {word for argv in testing for word in argv}
        left = [f for f in self._folders(m for m in modules if m in self._packages) if f not in tested] if modules is not None else ["./..."]
        return [["go", "vet", *left]] if left and "./..." not in tested else []

    def command(self, tests: Optional[Set[str]]) -> List[List[str]]:
        if tests is None:
            return [["go", "test", "./..."]]
        return [["go", "test", *self._folders({self.module(t) for t in tests})]] if tests else []


#: Code some project may own.
CODE = re.compile("|".join(kind.sources.pattern for kind in (Gradle, Node, Mix, Python, Swift, Go)))
#: The names of the build tools. `playwright:live.config.ts` is Playwright with that configuration.
TOOLS = ("gradle", "android", "node", "playwright", "mix", "python", "swift", "go")


def find_projects(top: Path, files: Iterable[str], device: bool = False, browser: Iterable[str] = ()) -> List[Project]:
    """Every project in the repository, innermost first, each with the files it owns. The tests
    of an Android app that need a ``device`` are a project of their own, for who has one, and so are
    the Playwright specs that need a ``browser``: the names of the configurations to find, ``""`` for
    the one that Playwright takes by itself."""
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
        elif name == "go.mod" and "/testdata/" not in "/" + path:
            roots.setdefault(folder, []).append((Go, ""))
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
            project.nested = sorted(map(project.inner, nested))
            if kind is Node:
                project.runner = runner
            projects.append(project)
            if device and kind is Gradle and Device(root, project.files, top).tests:
                projects.append(Device(root, project.files, top))
    for config in sorted(set(browser)):
        for path in files:
            folder, _, name = path.rpartition("/")
            if name == config if config else _PLAYWRIGHT.fullmatch(name):
                suite = Playwright(folder, [f for f in files if not folder or f.startswith(folder + "/")], top)
                suite.all_files, suite.config = files, config
                suite.tool += f":{config}" if config else ""
                projects.append(suite)
    return projects


def _node_runner(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        packages = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
        used = " ".join(map(str, (data.get("scripts") or {}).values()))
    except (OSError, ValueError, AttributeError, TypeError):
        return ""
    return next((r for r in ("vitest", "react-scripts", "jest") if (r in packages and r != "react-scripts") or re.search(rf"\b{r}\b(?!\s+(?:build|start))", used)), "")
