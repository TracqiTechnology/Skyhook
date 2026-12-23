"""``skyhook affected``: what to build and which tests to run to verify a change.

The change is the working tree against the merge base with the default branch, so it is the
same for an agent mid-edit and for CI on the pull request. A test file is picked when it

* reaches a changed symbol, following callers up to three files away;
* names a changed file, or a type declared in one. That finds what no call shows: a test that
  reads a workflow, a Dockerfile or a class by its name;
* walks the source tree, as architecture rules and file checks do;
* was itself edited.

A data file counts as the code that reads it. A whole project runs when how it is built or
tested changed, and a whole module when none of its changed code led to a test, or a file in its
sources that no code or test names did not. Changed code that no picked test stands for is
listed. What gets built is every changed module and the modules that use it, tests included, less
what running the picked tests compiles anyway. This is evidence for a fast loop, not proof: the full suite still belongs before a merge.

With ``--tested``, a tree on which the tests this work needed then have passed, only what is
picked twice is left, and what ``--failed`` names of the first: for the change, and for the difference from that tree. A test the change
doesn't reach is as good as it is on the default branch, and one the difference doesn't reach
would run on what it already passed on. That holds only if the tree was tested against a commit
of the same default branch: one tested against another branch says nothing about that branch's
own changes.
"""
from __future__ import annotations

import bisect
import os
import posixpath
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import AbstractSet, Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from . import edits, reports
from .astextract import extract_file
from .browser import Site
from .impact import _readers, diff_hunks
from .runners import CODE, Playwright, Project, find_projects
from .scanner import SOURCE_EXTENSIONS, is_test_path

_FILES_AWAY = 3
_SHOWN = 12
_CI = re.compile(r"^\.github/(?:workflows|actions)/(?!.*\.mdx?$)|^\.gitlab-ci\.yml$|^\.circleci/")
_DOC = re.compile(r"\.(?:mdx?|rst|adoc|pdf)$|^docs/|(?:^|/)(?:CODEOWNERS|(?:LICEN[SC]E|COPYING|NOTICE|OFL)(?:[-_.][\w.-]+)?)$", re.I)
_UNREAD = re.compile(r"(?:^|/)\.(?:gitignore|gitattributes|gitkeep|editorconfig)$")
_LOOKS = re.compile(r"\.(?:png|jpe?g|gif|webp|svg|ico|icns|pdf|ttf|otf|woff2?|mp[34]|wav|css|s[ac]ss|less)$", re.I)
#: Where Markdown is an input to the program, not something written about it.
_USED = re.compile(r"(?:^|/)(?:resources|templates|prompts|priv|fixtures|__fixtures__|testdata)/")
# Tests that look at the source tree rather than call into it.
_SCANS = re.compile(
    r"\.walk(?:TopDown|BottomUp)?\(|Files\.(?:walk|list|find)\(|\.listFiles\(|ClassFileImporter|importPackages|Konsist"  # JVM
    r"|readdirSync|readdir\(|import\.meta\.glob|\bglob(?:Sync)?\(|fast-glob"  # JavaScript
    r"|enumerator\(at|contentsOfDirectory|subpathsOfDirectory"  # Swift
    r"|os\.walk\(|\.rglob\(|\.iterdir\(|os\.listdir\(|os\.scandir\("  # Python
    r"|Path\.wildcard\(|File\.ls!?\("  # Elixir
    r"|git\W+ls-files"
)
#: A folder that a test makes for itself, or is given to write in.
_SCRATCH = r"createTemp\w*|TemporaryFolder|TemporaryDirectory|TempDir|NSTemporaryDirectory|temporaryDirectory|tempfile|mkdtemp\w*|tmp_path\w*|tmp_?dir|cacheDir"
_TYPES = re.compile(r"^[ \t]*(?:@?[a-z]+(?:\([^)\n]*\))?[ \t]+)*(?:class|object|interface|struct|actor|protocol|record|enum|trait|typealias)[ \t]+([A-Z]\w+)", re.M)
_MODULES = re.compile(r"^[ \t]*(?:defmodule|defprotocol)[ \t]+(?:[A-Z]\w*\.)*([A-Z]\w*)", re.M)
#: ``--run``'s exit code when it found tests it can't run.
CANNOT_RUN = 3


def _goes_through(text: str, changed: Sequence[str], test: str) -> bool:
    """Whether a test goes through the source tree and may see these files there. Not one that
    lists only folders it made, nor, when no code changed that its own can call, one that names the
    endings it looks at and none of theirs."""
    lines = text.split("\n")
    ours = set(re.findall(_SCRATCH, text))
    plain = [re.sub(r"@[\w.:]+(?:\([^)\n]*\))?", "", line) for line in lines] if ours else []
    assigned = [(m.group(1), m.group(2)) for line in plain for m in [re.search(r"((?:\b\w+\s*,\s*)*\b\w+)\s*(?::[^=\n]+)?=(?![=>])(.*)", line)] if m]
    # Python: `with TemporaryDirectory() as folder`, and a fixture that is given one.
    assigned += [(m.group(2), m.group(1)) for line in plain for m in [re.match(r"\s*with\b(.*)\bas\s+(\w+)\s*:", line)] if m]
    assigned += [(m.group(1), m.group(2)) for m in re.finditer(r"^[ \t]*@(?:pytest\.)?fixture\b.*\n(?:[ \t]*@.*\n)*[ \t]*def (\w+)\((.*)\)", text, re.M)]
    grown = bool(ours)
    while grown:  # what is worked out from such a folder is in it
        names = re.compile(r"\b(?:" + "|".join(sorted(map(re.escape, ours))) + r")\b")
        more = {name for given, value in assigned if names.search(value) for name in re.findall(r"\w+", given)}
        more |= {m.group(1) for line in lines for m in [re.search(r"\b(\w+)\s*:\s*(?:" + _SCRATCH + r")\b", line)] if m}
        grown = not more <= ours
        ours |= more
    scans, near = 0, ""
    for match in _SCANS.finditer(text):
        first = last = text.count("\n", 0, match.start())
        while first and lines[first].lstrip().startswith("."):
            first -= 1
        if lines[last].rstrip().endswith("(") and last + 1 < len(lines):
            last += 1
        if not (ours and names.search("\n".join(lines[first:last + 1]))):
            scans += 1
            near += "\n".join(lines[first:last + 6]) + "\n"
    if not scans or any(CODE.search(path) and _tongue(path) == _tongue(test) for path in changed):
        return bool(scans)
    named = re.findall(r"[\"'](?:[^\"'\n]*\*)?\.?(\w{1,10}|\{[\w,]+\})[\"']", text)
    endings = [each for each in named if each.strip("{}").split(",")[0] in _ENDINGS]
    if len(endings) < scans or "\\." in near:  # one of them may look at every file, or say which in another way
        return True
    looked = {ending for each in endings for ending in each.strip("{}").split(",")}
    return any(PurePosixPath(path).suffix[1:] in looked for path in changed)


_ENDINGS = frozenset("kt kts java groovy scala swift ts tsx js jsx mjs cjs css scss html vue svelte ex exs heex eex py go rs rb sh sql xml json yaml yml toml "
                     "properties txt md mdx csv png svg webp jpg strings xcstrings plist gradle".split())


def _is_doc(path: str) -> bool:
    return bool(_UNREAD.search(path)) or bool(_DOC.search(path)) and not _USED.search(path) and (path.startswith("docs/") or not CODE.search(path))


class NoBase(Exception):
    """There is nothing to compare the working tree with."""


def _git(root: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run(["git", "-c", "core.quotePath=off", *args], cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if done.returncode and check:
        raise NoBase(done.stderr.decode("utf-8", "replace").strip() or f"git {args[0]} failed")
    return done.stdout.decode("utf-8", "surrogateescape") if done.returncode == 0 else ""


def find_base(root: Path, ref: Optional[str] = None) -> Tuple[str, str]:
    """``(commit, what it is)``: where this work left ``ref``, by default the default branch."""
    refs = [ref] if ref else ["origin/HEAD", "origin/main", "origin/master", "main", "master"]
    for name in refs:
        if _git(root, "rev-parse", "-q", "--verify", f"{name}^{{commit}}", check=False):
            commit = _git(root, "merge-base", "HEAD", name, check=False).strip()
            if commit:
                return commit, f"the merge base with {name}"
            raise NoBase(f"HEAD and {name} have no common commit here. In CI, fetch the full history")
    raise NoBase(f"no such commit: {ref}" if ref else "no default branch found; name one with --base")


def find_tree(root: Path, ref: str) -> str:
    """The tree of a commit, or a tree itself."""
    tree = _git(root, "rev-parse", "-q", "--verify", f"{ref}^{{tree}}", check=False).strip()
    if not tree:
        raise NoBase(f"no such commit or tree: {ref}")
    return tree


def change_set(root: Path, base: str) -> Dict[str, List[int]]:
    """``{path: changed lines}`` for every file that differs from ``base``, new and deleted ones included."""
    out: Dict[str, List[int]] = {}
    for path in _git(root, "diff", "--name-only", "--no-renames", "--no-ext-diff", "-z", base, "--").split("\0"):
        if path:
            out[path] = []
    for path, lines in diff_hunks(root, base).items():
        out[path] = lines
    for path in _git(root, "ls-files", "-z", "--others", "--exclude-standard").split("\0"):
        if path and (root / path).is_file():
            try:
                with open(root / path, "rb") as handle:
                    out[path] = list(range(1, sum(1 for _ in handle) + 1))
            except OSError:
                out[path] = []
    # A repository may commit its map, which every run refreshes.
    return {path: out[path] for path in sorted(out) if not path.startswith(".skyhook/")}


class Picks:
    """The tests picked so far, why, and which changed files led to one."""

    def __init__(self) -> None:
        self.why: Dict[str, str] = {}
        self.covered: Set[str] = set()

    def add(self, test: str, why: str, causes: Iterable[str] = ()) -> None:
        self.why.setdefault(test, why)
        self.covered.update(causes)


class Need(NamedTuple):
    """What one project needs for one set of changes."""

    tests: Dict[str, str]  # and why
    everything: str  # the reason to run them all, if there is one
    reason: str  # the reason to run a module whole, if there is one
    in_doubt: Set[str]  # those picked for changed code that no test is known to reach
    builds: bool
    modules: Optional[Set[str]]  # to build. None is all of them
    files: Sequence[str]  # this project's part of the change


def _both(project: Project, need: Need, since: Need, failed: AbstractSet[str]) -> Need:
    """What of ``need`` is left when only ``since`` differs from what passed, which these ``failed`` did not."""
    def touched(test: str) -> bool:
        return since.builds and (since.modules is None or project.module(test) in since.modules)

    tests: Dict[str, str] = {}
    for test, why in need.tests.items():
        if test in since.tests:
            tests[test] = since.tests[test] if need.everything else why
        elif test in failed:
            tests[test] = "it has not passed yet"
        elif test in need.in_doubt and touched(test):  # it may reach both, for all the map shows
            tests[test] = why
    everything = need.everything if len(tests) == len(need.tests) else ""
    whole = everything or any(t in need.in_doubt for t in tests) or since.everything or since.reason
    reason = (need.reason or need.everything) if whole else ""
    if failed:  # nothing says that what it builds did pass
        return Need(tests, everything, reason, need.in_doubt, need.builds, need.modules, need.files)
    modules = since.modules if need.modules is None else need.modules if since.modules is None else need.modules & since.modules
    return Need(tests, everything, reason, need.in_doubt,
                need.builds and since.builds and (modules is None or bool(modules)), modules,
                sorted({*need.files, *since.files}))  # of either: a build checks the two together


def affected(root: Path, store: Any, base: str, changes: Mapping[str, Sequence[int]], every: str = "",
             tested: str = "", since: Mapping[str, Sequence[int]] = {}, device: bool = False, browser: Sequence[str] = (),
             failed: AbstractSet[str] = frozenset()) -> Dict[str, Any]:
    """``projects``: for each one the change concerns, what to build, which tests, why, and the commands.
    ``untested``: changed code that none of them stands for. ``unknown``: the part of it whose
    tests, if any, no known build tool runs. ``store`` is None when there is no map, and then every
    project whose code changed runs in full. ``every`` is a reason to do everything, whatever changed.
    ``tested`` is a tree whose tests passed, but for the ``failed`` ones, and ``since`` what changed
    from it. ``device`` adds the Android tests that need one, and ``browser`` the Playwright specs of
    these configurations, ``""`` for the usual one."""
    files = [p for p in _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0") if p]
    projects = find_projects(root, [p for p in files if (root / p).is_file()], device, browser)
    for config in browser:  # a plan without specs would read as nothing to run
        if config and not any(isinstance(p, Playwright) and p.config == config and p.tests for p in projects):
            raise ValueError(f"no specs were found for a Playwright configuration called {config}")
    if tested and not since and not failed:  # the very tree that passed
        return {"projects": [], "untested": [], "unknown": []}
    needs, untested = _needs(root, projects, store, base, changes, every)
    if tested:
        again, _ = _needs(root, projects, store, tested, since, "", strict=True)
        needs = [_both(project, need, other, failed) for project, need, other in zip(projects, needs, again)]
    results = [plan for plan in (_plan(project, need) for project, need in zip(projects, needs)) if plan]
    owned = {path for project in projects if project.runs_tests for path in project.files if project.sources.search(path)}
    kinds = {PurePosixPath(p).suffix for p in files if p not in owned and is_test_path(p)}
    unknown = [p for p in untested if p not in owned and PurePosixPath(p).suffix in kinds]
    return {"projects": sorted(results, key=lambda r: (r["root"], r["tool"])), "untested": untested, "unknown": unknown}


def _needs(root: Path, projects: Sequence[Project], store: Any, base: str, changes: Mapping[str, Sequence[int]],
           every: str, strict: bool = False) -> Tuple[List[Need], List[str]]:
    """What each project needs, and the changed code that none of the tests stands for. ``strict``
    is for leaving tests out: there, one covered file doesn't excuse another in its module, and what
    changed in a file is all of it."""
    tests = {test for project in projects for test in project.tests}
    texts = _versions(root, base, changes)
    # Comments and layout say nothing to a compiler or a test. One that reads the source tree may see them.
    seen, changes = changes, {p: lines for p, lines in changes.items() if not CODE.search(p) or not edits.same_code(p, *texts[p])}
    picks = Picks()
    versions = {p for p in changes if CODE.search(p) and edits.same_but_version(p, *texts[p])}
    changes = {p: lines for p, lines in changes.items() if p not in versions}
    for project in projects if versions else ():
        for test in project.tests:
            if "__version__" in project.text(test):
                picks.add(test, "it names __version__")
    read: Set[str] = set()  # changed data files that some code names
    placed: Set[str] = set()  # and those whose path it gives
    using: List[Tuple[str, str, int]] = []
    if seen:
        for path in changes:
            if path in tests:
                picks.add(path, "changed")
            snapshot = re.sub(r"__snapshots__/(.+)\.snap$", r"\1", path)
            if snapshot != path and snapshot in tests:
                picks.add(snapshot, "its snapshot changed", [path])
        if store is not None:
            starts = _starts(root, changes, texts, tests, placed)
            read.update(cause for cause, _, _, reads in starts if reads)
            for cause, place, _, reads in starts:
                if reads and place in tests:
                    # One that touches a table needn't be what a migration of it breaks.
                    picks.add(place, f"it{reads.partition('which')[2]}", [] if cause.endswith(".sql") else [cause])
            if strict:  # all of each file
                starts = [(cause, path, range(1, 1 + max((s["endLine"] or 0 for s in store.symbols_in_file(path)), default=0)) if cause == path and CODE.search(path) else lines, reads)
                          for cause, path, lines, reads in starts]
            using = _users(root, store, texts, changes, strict)
            for project in projects:  # and the code that imports what a changed manifest supplies
                for path in changes:
                    supplied = project.supplies(path, *texts[path]) if project.is_setup(path) and project.amounts_to(path, *texts[path]) else None
                    if supplied:
                        pattern = project.importing(supplied)
                        using += [(found.group().split()[-1], place, project.text(place)[:found.end()].count("\n") + 1)
                                  for place in project.files if project.is_source(place) and place not in tests for found in [pattern.search(project.text(place))] if found]
            _reaching(store, root, starts + [("", place, [number], f", which uses {name}") for name, place, number in using if place not in tests], tests, picks, texts)
        _naming_or_scanning(root, texts, changes, projects, picks, list(seen))
        for name, place, _ in using:
            if place in tests:
                picks.add(place, f"it uses {name}, which changed")
    whole: Set[str] = set()  # changed files in a module that runs whole
    roots = [project.root for project in projects]
    needs = [_need(root, project, changes, texts, picks, store is not None, whole, read, placed, every, strict,
                   [r for r in roots if r != project.root and (not project.root or r.startswith(project.root + "/"))]) for project in projects]
    return needs, [p for p in changes if (_is_code(p, projects) or p in read) and p not in tests | picks.covered | whole]


_SCRIPT = re.compile(r"\.[cm]?[jt]sx?$")


def _unused(root: Path, path: str) -> bool:
    """Whether no code imports or names this JavaScript, so that no test can come by it. Code in
    other languages may be found by a framework, or run in another process, and nothing shows it."""
    if not _SCRIPT.search(path):
        return False
    name = PurePosixPath(path).name.partition(".")[0]
    name = PurePosixPath(path).parent.name if name == "index" else name
    using = _any(r"(?:[/\"'`]|^)", {name}, r"(?:\.\w+)*[\"'`]")
    shown = _git(root, "grep", "-I", "-z", "--untracked", "--no-color", "-F", "-e", name, "--", check=False) if name else ""
    places = (line.partition("\0") for line in shown.split("\n"))
    return bool(name) and not any(CODE.search(place) and place != path and using and using.search(text) for place, _, text in places)


def _is_code(path: str, projects: Sequence[Project]) -> bool:
    return bool(CODE.search(path) or _OTHER_CODE.search(path)) and not any(p.is_setup(path) or p.is_bundling(path) or p.is_on_device(path) for p in projects)


_OTHER_CODE = re.compile(r"\.(?:go|rs|rb|php|cs|c|cc|cpp|dart|clj|lua|zig|sh)$|(?:^|/)Dockerfile[^/]*$")


def _need(root: Path, project: Project, changes: Mapping[str, Sequence[int]], texts: Mapping[str, Tuple[str, str]], picks: Picks, mapped: bool,
          whole: Set[str], read: Set[str], placed: Set[str], every: str, strict: bool, inside: Sequence[str] = ()) -> Need:
    if isinstance(project, Playwright):
        return _in_a_browser(root, project, changes, texts, every)
    prefix = project.root + "/" if project.root else ""
    chosen = {t: picks.why[t] for t in project.tests if t in picks.why}
    setups = [p for p in changes if project.is_setup(p)]
    stands: Dict[str, str] = {}  # the setup files whose change matters, each with the changed file it comes from
    for path in setups:
        few = project.concerns(path, *texts[path])
        if few is not None and len(few) < len(project.tests):
            if project.amounts_to(path, *texts[path]):
                chosen.update({t: chosen.get(t, f"{path} changed") for t in few})
            continue
        for file in project.amounts_to(path, *texts[path]):
            stands.setdefault(file, path)
    idle = set(setups) - set(stands.values())
    mine = [p for p in changes if p.startswith(prefix) and p not in idle]
    code = [p for p in mine if project.is_source(p) and p not in project.tests and not project.is_setup(p) and not project.is_bundling(p) and not project.is_on_device(p)]
    # The data of a project inside this one is that one's.
    inputs = [p for p in mine if project.is_input(p) and not any(p.startswith(r + "/") for r in inside) and not CODE.search(p) and not _is_doc(p) and not _CI.search(p)]
    data = [p for p in inputs if not _LOOKS.search(p) and not p.endswith(".snap") and p not in picks.covered and edits.resources(p, *texts[p]) is None]
    own = [file for file in stands if project.sets_up_module(file)]
    shared = [path for file, path in stands.items() if file not in own]
    setup = next((p for p in changes if p in shared or (_CI.search(p) and edits.workflow_alters(p, *texts[p], project.called, project.tool))), None) or (
        _ahead(root, project, [p for p in changes if p not in setups], texts))
    # Changed code that led to no test: each one's module, the modules whose tests stand in, and those tests.
    # A data file whose path some code gives stands with that code. Any test may read another one.
    by_module: Dict[str, List[str]] = {}
    for path in [*(p for p in code if p in picks.covered or not _unused(root, p)), *(p for p in data if p in placed)]:
        by_module.setdefault(project.module(path), []).append(path)
    alone = {module: next(p for p in paths if p not in picks.covered) for module, paths in by_module.items()
             if not (picks.covered.issuperset(paths) if strict else picks.covered.intersection(paths))}
    for path in data:
        if path not in placed:
            alone.setdefault(project.module(path), path)
    in_doubt: Set[str] = set(project.tests) if code and not mapped else set()
    stand_in: Dict[str, Optional[List[str]]] = {}
    for module in sorted(alone):
        using = [module] if project.in_module(module) else project.users(module)
        stand_in[module] = using
        in_doubt.update(project.tests if using is None else (t for m in using for t in project.in_module(m)))
    everything = ""
    reason = ""
    if every or setup:
        everything = every or f"{setup} changed"
    elif code and not mapped:
        everything = "there is no map of the code"
    elif project.tests:
        for path in own:
            using = project.users(project.module(path))
            if using is None:
                everything = f"{stands[path]} changed"
                break
            reason = reason or f"{stands[path]} changed"
            for module in [project.module(path), *using]:
                chosen.update({t: chosen.get(t, f"{stands[path]} changed") for t in project.in_module(module)})
                whole.update(p for p in code + data if project.in_module(module) and project.module(p) == module)
        for module, using in stand_in.items():
            path = alone[module]
            more = [t for m in using or () for t in project.in_module(m)]
            near = _nearest(project, [p for p in by_module.get(module, ()) if p not in picks.covered], project.tests if using is None else more) if path not in data else (
                {t for t in (project.tests if using is None else more) if "migration" in t.rpartition("/")[2].lower()} or None if path.endswith(".sql") else None)
            if near is not None:
                reason = reason or f"no test was found for {path}" if near else reason
                chosen.update({t: chosen.get(t, f"nearest to {PurePosixPath(path).name}, which no test was found for") for t in near})
                whole.update([path] if near and path in data else [])
                continue
            if using is None:
                everything = everything or f"no test was found for {path}"
                break
            if not more:  # an app at the top, without tests: there is nothing to run for it
                read.update(p for p in data if project.module(p) == module)
                continue
            reason = reason or f"no test was found for {path}"
            chosen.update({t: chosen.get(t, "same module" if using == [module] else f"uses {module}") for t in more})
            whole.update(p for p in code + data if more and project.module(p) == module)
    if everything:
        whole.update(code + data)
    if chosen and len(chosen) == len(project.tests):
        everything = everything or reason
    # What to compile doesn't depend on which tests there are, so it is worked out from the files alone.
    built = {project.module(p) for p in [*code, *inputs, *own, *(p for p in mine if p in project.tests or project.is_on_device(p))]}
    modules: Optional[Set[str]] = set(built)
    for module in built:
        using = project.users(module)
        modules = None if using is None or modules is None else modules | set(using)
    again = [p for p in changes if p in shared or project.is_bundling(p)]
    return Need({t: everything for t in project.tests} if everything else chosen, everything, reason, in_doubt, bool(built or again or every),
                None if again or every else modules, project.files if every else [*mine, *again])


def _in_a_browser(root: Path, project: Playwright, changes: Mapping[str, Sequence[int]], texts: Mapping[str, Tuple[str, str]], every: str) -> Need:
    """The specs that open a page which what changed is part of."""
    mine = {p: texts[p] for p in changes if not _CI.search(p)}
    site = Site.of(project.root, {*project.all_files, *mine}, root, project.config)
    if project.config:
        project.called = site.called
    ci = next((p for p in changes if _CI.search(p) and edits.workflow_alters(p, *texts[p], project.called, project.tool)), "") or _ahead(root, project, list(changes), texts)
    chosen, everything = ({}, every or f"{ci} changed") if every or ci else site.need(project.tests, mine)
    everything = everything if project.tests else ""
    return Need({t: everything for t in project.tests} if everything else chosen, everything, "", set(), False, set(), [])


#: So few test files that running them all is no worse than choosing.
_FEW = 50


def _nearest(project: Project, paths: Sequence[str], tests: Sequence[str]) -> Optional[Set[str]]:
    """The tests to run for code that none of ``tests`` reaches. None for all of them: they are
    few. Otherwise unrelated tests would say nothing, so none run when none are near."""
    if len(tests) <= _FEW:
        return None
    return {t for path in paths for t in project.nearest(path, tests) or ()}


_ACTION = re.compile(r"^(\.github/actions/.+)/action\.ya?ml$")


def _ahead(root: Path, project: Project, paths: Sequence[str], texts: Mapping[str, Tuple[str, str]]) -> str:
    """The first of these files that CI puts in front of this project's tests: a local action, or a
    file that a job names before it runs them, such as the version of something it checks out."""
    paths = [p for p in paths if _ACTION.search(p) or not (CODE.search(p) or _OTHER_CODE.search(p) or _is_doc(p) or _CI.search(p) or _LOOKS.search(p))]
    if not paths or not project.tests:
        return ""
    jobs = [job for file in sorted((root / ".github" / "workflows").glob("*.y*ml"))
            for job in edits.before_tests(file.read_text(encoding="utf-8", errors="replace"), project.called, project.tool)]
    used: Dict[str, str] = {}  # the local actions in those jobs
    waiting = list(jobs)
    while waiting:
        for folder in re.findall(r"^\./(\.github/actions/[\w./-]+?)/?$", waiting.pop(), re.M):
            if folder not in used:
                used[folder] = Project("", (), root).text(f"{folder}/action.yml") or Project("", (), root).text(f"{folder}/action.yaml")
                waiting.append(re.sub(r"^[ \t]*-?[ \t]*uses:[ \t]*", "", used[folder], flags=re.M))
    steps = "\n".join([*jobs, *("\n".join(edits.plain("a.yml", text)) for text in used.values())])
    for path in paths:
        action = _ACTION.search(path)
        if action and action.group(1) in used and edits.action_alters(*texts[path]):
            return path
        # With its folder, if any: another file may have the name.
        if not action and any(_leads_to(match.group(1), path) for match in re.finditer(rf"(?:\$\{{?\w+\}}?/|\$\{{\{{[^}}]*\}}\}}/)?([\w./-]*)(?<![\w-]){re.escape(PurePosixPath(path).name)}(?![\w-])", steps)):
            return path
    return ""


def _leads_to(folder: str, path: str) -> bool:
    folder = re.sub(r"^\.?/", "", folder)
    return path == folder + PurePosixPath(path).name if folder else "/" not in path


def _plan(project: Project, need: Need) -> Optional[Dict[str, Any]]:
    test = project.command(None if need.everything else set(need.tests)) if need.tests else []
    build = project.build(need.modules, need.files, test) if need.builds else []
    if not need.tests and not build and (project.known or not need.builds):
        return None
    scope = "none" if not need.tests else "all" if need.everything else "module" if need.reason else "tests"
    return {
        "tool": project.tool, "root": project.root, "scope": scope, "reason": need.everything or need.reason, "total": len(project.tests),
        # `only`: what to call it by for whoever runs it. See Swift.only. `tag`: the build leaves it to a task of its own.
        "tests": [{"path": t, "why": why, **({"only": project.only(t)} if tag or not project.known else {}), **({"tag": tag} if tag else {})}
                  for t, why in sorted(need.tests.items()) for tag in [project.tag(t)]],
        "build_commands": build, "test_commands": test,
        "project": project,  # for `reported`; no part of the JSON
        "known": project.known,  # False: the repository has to say how it is built and tested
    }


Start = Tuple[str, str, Sequence[int], str]  # the changed file, the code to start from, its lines, how to put it


def _gives(root: Path, place: str, text: str, match: re.Match, path: str) -> bool:
    """Whether a string in the code at ``place`` is the path of this very file. A name alone may be another's."""
    before = re.search(r"([\"'])([^\"'\s]*)$", text[:match.start()])
    if not before or text[match.end():match.end() + 1] != before.group(1):
        return False
    given = before.group(2) + match.group("name")
    folders = [str(folder) for folder in PurePosixPath(place).parents]
    # From the file itself, or from any folder above it: the nearest that has such a file.
    for folder in folders[:1] if given.startswith(".") else folders:
        found = posixpath.normpath(posixpath.join(folder, given.lstrip("/")))
        if (root / found).is_file():
            return found == path
    return False


def _starts(root: Path, changes: Mapping[str, Sequence[int]], texts: Mapping[str, Tuple[str, str]], tests: Set[str], placed: Set[str]) -> List[Start]:
    """The changed code, and the code that reads a changed data file. Adds the files whose path it gives to ``placed``."""
    out: List[Start] = [(path, path, lines, "") for path, lines in changes.items()]
    names: Dict[str, str] = {}
    for path in changes:
        called = edits.resources(path, *texts[path])
        if called is not None:  # code can use it by no other name
            placed.add(path)
            out += [(path, *site) for name in called for site in _sites(root, [name], re.compile(rf"(?<![\w]){re.escape(name)}\b"))]
            continue
        if path.endswith(".sql"):
            touched = edits.tables("\n".join(line for text in texts[path] for line in text.splitlines() if not all(line in t for t in texts[path])))
            sites = _sites(root, _table_words(touched), _using_tables(touched)) if touched else []
            out += [(path, *site) for site in sites]
        if not CODE.search(path) and not _LOOKS.search(path) and not _CI.search(path) and not _is_doc(path) and len(PurePosixPath(path).name) > 4:
            names.setdefault(PurePosixPath(path).name, path)
            if _telling(path):
                names.setdefault(PurePosixPath(path).stem, path)
    if not names or len(names) > 200:
        return out
    exact = _data_names(names)
    for place, number, text in _lines(root, list(names)):
        if place not in tests and exact and not edits.is_comment(place, text):
            for match in exact.finditer(text):
                out.append((names[match.group("name")], place, [number], f", which reads {match.group('name')}"))
                if _gives(root, place, text, match, names[match.group("name")]):
                    placed.add(names[match.group("name")])
    return out


def _telling(path: str) -> bool:
    """Whether a data file's name without its ending is enough to tell it: `Bundle.url(forResource:)` takes that."""
    stem = PurePosixPath(path).stem
    return len(stem) >= 6 and bool(re.search(r"\w[-_]\w|[a-z][A-Z]", stem)) and not _is_doc(path) and not _CI.search(path)


def _data_names(names: Iterable[str]) -> Optional[re.Pattern]:
    """A file's name in code, or one without its ending as a string's last part."""
    whole, stems = [n for n in names if "." in n], [n for n in names if "." not in n]
    either = [rf"(?<![\w-])(?:{_either(whole)})(?![\w-])" if whole else "", rf"(?<=[\"'/=: ])(?:{_either(stems)})(?=[\"'])" if stems else ""]
    return re.compile(rf"(?P<name>{'|'.join(e for e in either if e)})") if whole or stems else None


def _pascal(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_"))


def _table_words(names: Set[str]) -> List[str]:
    """What `_using_tables` looks for, as words."""
    return sorted({*names, *(_pascal(name) + more for name in names for more in ("", "Entity", "Record", "Row"))})


def _using_tables(names: Set[str]) -> re.Pattern:
    """Where code uses a table: in SQL, as the name of what an ORM maps to it, or by an ORM's default for that."""
    listed = "|".join(map(re.escape, sorted(names)))
    classes = "|".join(re.escape(_pascal(name)) for name in sorted(names))
    return re.compile(rf"\b(?i:from|join|into|update|table|schema|references)\b[\s(\"'`=]*(?:name\s*=\s*[\"'])?(?:\w+\.)?(?i:{listed})\b"
                      rf"|\bname\s*=\s*[\"'](?i:{listed})[\"']|\bclass\s+(?:{classes})(?:Entity|Record|Row)?\b") if names else re.compile(r"(?!)")


def _sites(root: Path, words: Sequence[str], exact: re.Pattern) -> List[Tuple[str, List[int], str]]:
    """The lines of code that match: ``(file, [line], how to put it)``."""
    out: List[Tuple[str, List[int], str]] = []
    for place, number, text in _lines(root, words):
        found = exact.search(text)
        if found and not edits.is_comment(place, text):
            name = words[0] if len(words) == 1 else found.group().split()[-1].strip("\"'(")
            out.append((place, [number], f", which uses {name}"))
    return out


_WORD = re.compile(r"\w+")


def _lines(root: Path, wanted: Sequence[str]) -> Iterable[Tuple[str, int, str]]:
    """``(file, line, text)`` for the lines of code that may have one of these, in any case, as a word of
    its own. The caller has to look closer."""
    if len(wanted) <= 8:
        shown = _git(root, "grep", "-n", "-I", "-i", "-z", "--untracked", "--no-color", "-F", *(a for each in wanted for a in ("-e", each)), "--", check=False) if wanted else ""
        for line in shown.split("\n"):
            place, _, rest = line.partition("\0")
            number, _, text = rest.partition("\0")
            if number.isdigit() and CODE.search(place):
                yield place, int(number), text
        return
    # `git grep` takes minutes with hundreds of them. The words of a file say at once which it may have.
    parts = [set(_WORD.findall(each.lower())) for each in wanted]
    single = {word for part in parts if len(part) == 1 for word in part}
    several = [part for part in parts if len(part) > 1]
    for place in sorted(filter(CODE.search, _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0"))):
        try:
            text = (root / place).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        words = set(_WORD.findall(text.lower()))
        if not single.isdisjoint(words) or any(part <= words for part in several):
            yield from ((place, number, line) for number, line in enumerate(text.split("\n"), 1))


_CONSTANT = re.compile(r"^((?:(?:export|const|let|var|val|private|fileprivate|internal|public|static|final)[ \t]+)*)([A-Za-z_]\w*)[ \t]*(?::[^=\n]+)?=(?!=)", re.M)


def _defined(path: str, text: str) -> Tuple[Set[Tuple[str, str]], Set[str]]:
    """``(what it is in, name)`` for all a file defines that another can use, where what is at the top
    is in ``""``. And the names that only it can use."""
    found = extract_file(path, SOURCE_EXTENSIONS.get(PurePosixPath(path).suffix.lower(), ""), text.encode("utf-8", "replace"),
                         fields=False)  # a property is no definition another file names on its own
    constants = [("private" in how, name) for how, name in _CONSTANT.findall(text)]
    return ({("" if d.added else d.scope or "", d.name) for d in found.defs if not d.private} | {("", name) for private, name in constants if not private},
            {d.name for d in found.defs if d.private} | {name for private, name in constants if private})


_IMPORTS = re.compile(r"\b(?:import|from|require|use|alias|export)\b")


def _users(root: Path, store: Any, texts: Mapping[str, Tuple[str, str]], changes: Mapping[str, Sequence[int]], strict: bool) -> List[Tuple[str, str, int]]:
    """``(name, file, line)`` wherever code still uses a name the change took away: no call in the
    map leads there. Leaves out a name that something else has too.

    ``strict`` is for leaving tests out, where the map as it is now is not enough: what a caller
    reached before may have been another function of the same name, or come through an import. So it
    gives the users of anything the changed files define, or did, and whatever imports them."""
    gone: Dict[str, Set[str]] = {}  # by language: a script's names are not the app's
    modules: Dict[str, Set[str]] = {}
    out: List[Tuple[str, str, int]] = []
    for path in changes:
        if not CODE.search(path):
            continue
        (before, own), (after, still) = (_defined(path, text) for text in texts[path])
        lost = _any(r"(?<!\w)", own - still, r"(?!\w)")
        for number, text in enumerate(texts[path][1].split("\n"), 1) if lost else ():  # it means another's now
            if (found := lost.search(text)) and not edits.is_comment(path, text):
                out.append((found.group("name"), path, number))
        gone.setdefault(_tongue(path), set()).update(name for _, name in before - after)
        if strict:
            gone[_tongue(path)].update(name for scope, name in before | after if not scope)
            stem = PurePosixPath(path).name.partition(".")[0]
            modules.setdefault(_tongue(path), set()).add(PurePosixPath(path).parent.name if stem in ("index", "__init__") else stem)
    for tongue, found in gone.items():
        gone[tongue] = {n for n in found if len(n) > 2 and re.fullmatch(r"\w+[?!]?", n) and (strict or not store.find_symbol(n, 1))}
    words = {tongue: _any(r"(?<!\w)", gone[tongue] | modules.get(tongue, set()) - {""}, r"(?!\w)") for tongue in gone}
    for place, number, text in _lines(root, sorted(set().union(*gone.values(), *modules.values()) - {""})):
        tongue = _tongue(place)
        word = words.get(tongue)
        found = next((m.group("name") for m in word.finditer(text) if m.group("name") in gone[tongue] or _IMPORTS.search(text)), None) if word else None
        if found and not edits.is_comment(place, text):
            out.append((found, place, number))
    return out


_TONGUES = {end: tongue for tongue, ends in {
    "jvm": "kt kts java groovy gradle scala", "native": "swift m mm h c cc cpp hpp", "beam": "ex exs eex heex leex", "python": "py pyi",
    "web": "js jsx mjs cjs ts tsx mts cts vue svelte astro html css scss"}.items() for end in ends.split()}


def _tongue(path: str) -> str:
    """The language of a file, as one name for all those whose code can call each other's."""
    end = PurePosixPath(path).suffix.lower().lstrip(".")
    return _TONGUES.get(end, end)


def _reaching(store: Any, root: Path, starts: Sequence[Start], tests: Set[str], picks: Picks, texts: Optional[Mapping[str, Tuple[str, str]]] = None) -> None:
    """Test files that call into a changed symbol, directly or through up to three other files."""
    from .route import _CONTAINERS

    label: Dict[int, str] = {}
    causes: Dict[int, Set[str]] = {}
    types: Set[int] = set()
    known_at: Dict[Tuple[str, Tuple[int, ...], bool], Tuple[List[Dict], List[Dict]]] = {}

    def around(path: str, lines: Sequence[int], anywhere: bool) -> Tuple[List[Dict], List[Dict]]:
        """The symbols at these lines and what reads them, and those of them that are no container."""
        symbols = store.symbols_at(path, lines, callable_first=True)
        try:
            symbols = symbols + _readers(store, root, path, lines, symbols, _CONTAINERS)[0]
        except (OSError, re.error, sqlite3.Error):
            pass
        leaves = [s for s in symbols if (s["structuralKind"] or "") not in _CONTAINERS]
        if anywhere and not leaves:  # an import at the top of the file: anything below may use it
            symbols = store.symbols_at(path, range(1, 1 + max((s["endLine"] or 0 for s in store.symbols_in_file(path)), default=0)), callable_first=True)
            leaves = [s for s in symbols if (s["structuralKind"] or "") not in _CONTAINERS]
        return symbols, leaves

    for cause, path, lines, reads in starts:
        if not store.file_exists(path):
            continue
        key = (path, tuple(lines), bool(reads))
        if key not in known_at:
            known_at[key] = around(*key)
        symbols, leaves = known_at[key]
        for symbol in leaves or symbols:
            label.setdefault(symbol["id"], symbol["name"] + reads)
            causes.setdefault(symbol["id"], set()).add(cause)
        if not leaves:  # a change to a type itself: what makes one, and beyond that only what names it directly
            types.update(s["id"] for s in symbols)
        # A changed field changes its type too.
        for owner in store.field_owners([s["id"] for s in leaves if s["structuralKind"] == "field"]).values():
            label.setdefault(owner["id"], owner["name"] + reads)
            causes.setdefault(owner["id"], set()).add(cause)
            types.add(owner["id"])
    frontier = set(label)
    first = set(label)
    where = {id: row["path"] for id, row in store.symbol_rows(label).items()}
    renamed = _renamed(root) if label else {}
    known: Dict[str, str] = {}
    started: Dict[str, List[Dict[str, Any]]] = {}
    bases: Dict[int, Dict[str, Any]] = {}  # the rows of the methods that callers reach targets through
    away: Dict[int, int] = dict.fromkeys(label, 0)  # how many files from the change
    sure: Dict[int, int] = dict(away)  # the same, by calls that are no guess

    def reached(caller: int, target: int, path: str, far: int, certain: bool) -> bool:
        """Notes that ``caller`` leads to ``target``. Whether that says anything new: a nearer way, a surer one or another cause."""
        label.setdefault(caller, label[target])
        where.setdefault(caller, path)
        new = not causes[target] <= causes.setdefault(caller, set())
        causes[caller] |= causes[target]
        for known_way in (away, sure) if certain and target in sure else (away,):
            if far < known_way.get(caller, far + 1):
                known_way[caller] = far
                new = True
        return new

    for hops in range(_FILES_AWAY + 1):
        further: Set[int] = set()
        while frontier:  # callers in the same file are no further away
            beside: Set[int] = set()
            rows = store.symbol_rows(frontier)
            for view, body in _views(store, rows):  # SwiftUI calls it for whatever makes the view
                if reached(view, body, rows[body]["path"], hops, True):
                    beside.add(view)
            edges = [*store.callers_of_ids(sorted(frontier)), *_renaming(root, store, frontier, renamed)]
            for edge in list(edges):
                if not edge["callerId"] and edge["path"].endswith(".py") and edge["path"] not in tests:
                    if edge["path"] not in started:
                        started[edge["path"]] = _starting(root, store, edge["path"])
                    edges += [{**place, "target": edge["target"]} for place in started[edge["path"]]]
            for edge in edges:
                target, caller, path = edge["target"], edge["callerId"], edge["path"]
                # A call of the method that the target overrides names that method, not the target.
                named = rows[target]
                if edge.get("via") is not None:
                    if edge["via"] not in bases:
                        bases.update(store.symbol_rows([edge["via"]]))
                    named = bases.get(edge["via"], named)
                if edge.get("resolution") == "global" and not _can_reach(root, path, edge, named, known):
                    continue
                if path in tests:
                    picks.add(path, f"{'calls' if target in first else 'reaches'} {label[target]}", causes[target])
                if not caller or (target in types and edge.get("kind") != "call"):
                    continue
                near = path == where.get(target)
                if reached(caller, target, path, hops if near else hops + 1, edge.get("resolution") != "named"):
                    (beside if near else further).add(caller)
            frontier = beside
        frontier = further
    for test, name, maker, made in _given(store, root, tests, label, types):
        picks.add(test, f"is given {name}, which {maker} makes", causes[made])
    for test, call, handler in _requests(store, root, tests, label, types):
        picks.add(test, f"requests {call}, which {'is' if handler in first else 'reaches'} {label[handler]}", causes[handler])
    if texts:
        found = _on_screen(store, root, tests, away, sure, causes, texts)
        for test, _, shown, cause in found:
            if test in tests:
                picks.add(test, f"looks on the screen for {shown}, which {PurePosixPath(cause).name or 'a changed file'} leads to", [cause])
        # A helper of the UI tests looks for it on their behalf.
        _reaching(store, root, [(cause, test, [line], f", which looks on the screen for {shown}") for test, line, shown, cause in found], tests, picks)


def _views(store: Any, rows: Mapping[int, Mapping[str, Any]]) -> List[Tuple[int, int]]:
    """``(the view, its body)`` for each of these symbols that is the body of a SwiftUI view."""
    out = []
    for id, row in rows.items():
        if row["name"] == "body" and row["path"].endswith(".swift") and row["scope"]:
            name = row["scope"].rpartition(".")[2]
            starts = [s["startLine"] for s in store.symbols_in_file(row["path"]) if s["name"] == name and s["structuralKind"] in ("struct", "class")]
            out += [(s["id"], id) for line in starts for s in store.symbols_at(row["path"], [line]) if s["name"] == name]
    return out


#: Tests that drive the app from outside, by what is on its screen. A base class may start it for them.
_DRIVES = (r"XCUI(Application|Element)|waitForExistence\(|[^A-Za-z_]app\.(buttons|staticTexts|otherElements|textFields|switches|cells|images|descendants|navigationBars|tabBars)"
           r"|createAndroidComposeRule<|ActivityScenario|UiDevice")
_QUOTED = re.compile(r"\"((?:[^\"\\\n]|\\.)*)\"|\b(R\.string\.\w+)")
#: Text in more files than this is on too many screens to tell one from another.
_SCREENS = 3


def _quoted(line: str) -> Iterable[Tuple[str, bool]]:
    """The strings in a line of code, each with whether it is only the start of one: ``"row.\\(id)"``."""
    for text, resource in _QUOTED.findall(line):
        start = re.split(r"\\\(|\$\{|\$(?=[A-Za-z_])|%[@ds]", text, maxsplit=1)[0]
        if resource or (start == text and len(text) >= 4):
            yield resource or text, text.endswith((".", "_", "-"))
        elif len(start) >= 4 and start[-1] in "._-":
            yield start, True


def _wording(path: str, text: str) -> Set[str]:
    """What a file of the app may put on the screen, or be started with."""
    if path.endswith(".xml"):
        return {t.strip() for t in re.findall(r">([^<>]{4,})<", text)}
    return {t for line in text.splitlines() if not edits.is_comment(path, line) for t, partial in _quoted(line) if not partial} if path.endswith((".swift", ".kt", ".java", ".strings", ".xcstrings")) else set()


def _on_screen(store: Any, root: Path, tests: Set[str], away: Mapping[int, int], sure: Mapping[int, int], causes: Mapping[int, Set[str]],
               texts: Mapping[str, Tuple[str, str]]) -> List[Tuple[str, int, str, str]]:
    """``(file, line, the string, the changed file)`` for what the UI tests look for in the nearest
    screens these symbols lead to, for words the change took away or brought, and for what a test
    starts the app with to get there. Nothing in such a test calls the app. A screen that only a
    guess leads to is no nearer than one that is ``sure``."""
    listed = _git(root, "grep", "-l", "--untracked", "-E", _DRIVES, "--", "*.swift", "*.kt", "*.java", check=False)
    driving = {path for path in listed.split("\n") if path and (path in tests or re.search(r"(?i)test", path))}
    if not driving:
        return []
    looked: Dict[str, List[Tuple[str, int]]] = {}
    for path in driving:
        for number, line in enumerate(Project("", (), root).text(path).splitlines(), 1):
            if not edits.is_comment(path, line):
                for text, _ in _quoted(line):
                    looked.setdefault(text, []).append((path, number))
    out: Set[Tuple[str, int, str, str]] = set()
    for path, (before, after) in texts.items():
        if path not in tests and path not in driving and before and after:
            for text in _wording(path, before) ^ _wording(path, after):
                out.update((*place, text, path) for place in looked.get(text, ()))
                part = re.compile(rf"(?<!\w){re.escape(text)}(?!\w)")
                labels = [full for full in looked if len(full) > len(text) > 4 and part.search(full)]
                if len({place for full in labels for place, _ in looked[full]}) <= _SCREENS:  # else it is a common word
                    out.update((*place, text, path) for full in labels for place in looked[full])
    # An argument that most of them start the app with tells nothing.
    given = {text for text, places in looked.items() if text.startswith("-") and len({p for p, _ in places}) <= max(4, len(driving) // 4)}
    starts = sorted(looked)
    makers = _makers(store, away, causes)
    away = {id: (id not in sure, sure.get(id, hops)) for id, hops in away.items()}
    away = {**{maker: (False, _FILES_AWAY) for maker in makers}, **away}
    causes = {**makers, **causes}
    shown: Dict[int, Set[Tuple[str, str]]] = {}  # symbol -> (what it shows, what a test looks for)
    lines: Dict[str, List[str]] = {}
    for id, row in store.symbol_rows(away).items():
        path = row["path"]
        if path in tests or path in driving or not path.endswith((".swift", ".kt", ".java")):
            continue
        if path not in lines:
            lines[path] = Project("", (), root).text(path).splitlines()
        for line in lines[path][(row["startLine"] or 1) - 1:row["endLine"] or 0]:
            for text, partial in _quoted(line):
                if text in looked:
                    shown.setdefault(id, set()).add((text, text))
                if partial:
                    for full in starts[bisect.bisect_left(starts, text):]:
                        if not full.startswith(text):
                            break
                        shown.setdefault(id, set()).add((text, full))
    if not shown:
        return sorted(out)
    everywhere: Dict[str, Set[str]] = {}
    words = sorted({text for pairs in shown.values() for text, _ in pairs})
    for i in range(0, len(words), 200):
        for line in _git(root, "grep", "-I", "-o", "-z", "--untracked", "--no-color", "-F", *(a for word in words[i:i + 200] for a in ("-e", word)), "--", "*.swift", "*.kt", "*.java", check=False).split("\n"):
            path, _, text = line.partition("\0")
            if text and path not in tests and path not in driving:
                everywhere.setdefault(text, set()).add(path)
    nearest: Dict[str, Tuple[bool, int]] = {}
    for id in shown:
        shown[id] = {pair for pair in shown[id] if len(everywhere.get(pair[0], ())) <= _SCREENS}
        for cause in causes[id] if any(not full.startswith("-") for _, full in shown[id]) else ():
            nearest[cause] = min(nearest.get(cause, away[id]), away[id])
    for id, pairs in shown.items():
        for _, full in pairs:
            out.update((*place, full, cause) for cause in causes[id] if (full in given if full.startswith("-") else nearest.get(cause) == away[id]) for place in looked[full])
    return sorted(out)


def _makers(store: Any, away: Mapping[int, int], causes: Mapping[int, Set[str]]) -> Dict[int, Set[str]]:
    """Whatever makes the types that changed code is in, each with the changed files."""
    out: Dict[int, Set[str]] = {}
    for id, row in store.symbol_rows([id for id, hops in away.items() if hops == 0]).items():
        name = (row["scope"] or "").rpartition(".")[2]
        types = [r[0] for r in store.conn.execute("SELECT s.id FROM symbols s JOIN files f ON f.id = s.file_id WHERE f.path = ? AND s.name = ?", (row["path"], name))] if name else []
        for edge in store.callers_of_ids(types) if types else ():
            if edge["callerId"] and edge.get("kind") == "call" and edge["callerId"] not in away:
                out.setdefault(edge["callerId"], set()).update(causes[id])
    return out


def _module_names(root: Path, path: str) -> List[str]:
    """What `python -m` can call a file: from the folder that its package is in, or from one further
    up when that is no package."""
    parts = path[:-3].split("/")
    parts = parts[:-1] if parts[-1] == "__main__" else parts
    return [".".join(parts[n:]) for n in range(len(parts)) if not (root / "/".join(parts[:n]) / "__init__.py").is_file() or not n]


_BY_NAME = r"-m[\"']?\s*,?\s*[\"']?"


def _starting(root: Path, store: Any, path: str) -> List[Dict[str, Any]]:
    """The code that starts a Python file as a program, with `-m` or by its path, as `callers_of_ids`
    gives it: the callers of whatever the file does outside its functions."""
    names, file = _module_names(root, path), PurePosixPath(path).name
    only = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "--", file, f"*/{file}", check=False).split() == [path]
    starts = re.compile("|".join([rf"{_BY_NAME}(?:{_either(names)})(?![\w.])"] * bool(names) + [rf"(?<=[\"'/]){re.escape(file)}(?=[\"'\s])"] * only) or "(?!)")
    asked = sorted({name.rpartition(".")[2] for name in names} | {file})
    out: List[Dict[str, Any]] = []
    for place in _git(root, "grep", "-l", "-I", "--untracked", "-F", *(a for each in asked for a in ("-e", each)), check=False).split("\n"):
        if place == path or not CODE.search(place):
            continue
        text = "\n".join(edits.plain(place, Project("", (), root).text(place)))
        lines = sorted({text.count("\n", 0, match.end()) + 1 for match in starts.finditer(text)})
        if lines:
            callers = [s["id"] for s in store.symbols_at(place, lines, callable_first=True)] if store.file_exists(place) else []
            out += [{"callerId": caller, "path": place, "kind": "call"} for caller in callers or [None]]
    return out


_NAMED = r"@(?:\w+:)?(?:%s)\s*(?:\(\s*(?:(?:name|value)\s*=\s*)?[\[{]?\s*(?P<name>\"[^\"\n]+\"|[A-Za-z_][\w.]*)\s*[\]}]?\s*[,)]|(?![\w(]))"


def _given(store: Any, root: Path, tests: Set[str], label: Mapping[int, str], types: Set[int]) -> List[Tuple[str, str, str, int]]:
    """``(test, the name, the function that makes it, what changed)`` for each test that a container
    (Spring, Dagger) gives something by its name, where one of these symbols makes that or it is made
    from one. Such a test needs name neither the function nor its type."""
    asking = {path: "" for path in _git(root, "grep", "-l", "--untracked", "-E", "@([a-z]+:)?(Named|Qualifier)\\(", "--", "*.kt", "*.java", check=False).split("\n") if path in tests}
    if not asking:
        return []
    makers = {id: id for id in label}
    for edge in store.callers_of_ids(sorted(types)) if types else ():
        if edge["callerId"] and edge["path"] not in tests:
            makers.setdefault(edge["callerId"], edge["target"])
    names: Dict[str, Tuple[str, int]] = {}
    lines: Dict[str, List[str]] = {}
    for id, row in store.symbol_rows(makers).items():
        path = row["path"]
        if path in tests or not path.endswith((".kt", ".java")) or (row["structuralKind"] or "") not in ("function", "method"):
            continue
        if path not in lines:
            lines[path] = Project("", (), root).text(path).splitlines()
        head = "\n".join(lines[path][(row["startLine"] or 1) - 1:row["endLine"] or 0])
        head = head[:m.start()] if (m := re.search(rf"\b{re.escape(row['name'])}\s*\(", head)) else ""
        if re.search(r"@(?:Bean|Provides|Binds|Produces)\b", head):
            given = [m.group("name") for m in re.finditer(_NAMED % "Bean|Named|Qualifier", head) if m.group("name")]
            for name in given or ([f'"{row["name"]}"'] if "@Bean" in head else []):
                names.setdefault(name.rpartition(".")[2] if name[0] != '"' else name, (row["name"], makers[id]))
    out: List[Tuple[str, str, str, int]] = []
    for test in asking if names else ():
        text = "\n".join(edits.plain(test, Project("", (), root).text(test)))
        for name in sorted({m.group("name") for m in re.finditer(_NAMED % "Named|Qualifier", text) if m.group("name")}):
            found = names.get(name.rpartition(".")[2] if name[0] != '"' else name)
            if found:
                out.append((test, name.strip('"'), *found))
    return out


#: A request that a Phoenix test makes of its own app.
_ELIXIR_REQUEST = re.compile(r"\b(get|post|put|patch|delete|live)\(\s*(?:[\w.]+(?:\([^()\n]*\))?\s*,\s*)?(?:~p)?\"(/[^\"\n]*)\"")


def _requests(store: Any, root: Path, tests: Set[str], label: Mapping[int, str], types: Set[int]) -> List[Tuple[str, str, int]]:
    """``(test, the request, the handler)`` for each test that asks the repository's own server for a
    route one of these symbols answers. No call leads from the one to the other."""
    from . import grammars
    from .endpoints import normalize_path, pages
    from .wirelink import _methods_agree, _resolve_handlers, _wins_for, match

    served = [dict(e) for e in store.endpoints("served") if e["file"] not in tests]
    _resolve_handlers(store, served)
    routers = [path for path in _git(root, "grep", "-l", "--untracked", "-F", "pipe_through", "--", "*.ex", check=False).split("\n") if path]
    parser = grammars.get_parser("Elixir", ".ex") if routers else None
    for path in routers if parser else ():
        source = (root / path).read_bytes()
        served += [{"role": "served", "method": e.method, "path": e.path, "page": e.handler} for e in pages(parser.parse(source).root_node, source)]
    if not served:
        return []
    rows = store.symbol_rows(label)
    changed_types = {(rows[id]["path"], rows[id]["name"]): id for id in types if id in rows}
    in_modules: Dict[str, int] = {}  # a page is any of its module's functions
    for id, row in rows.items():
        in_modules.setdefault(row["name"] if row["structuralKind"] == "module" else row["scope"] or "", id)
    mine: List[Tuple[Dict[str, Any], int]] = []
    for endpoint in served:
        if "page" in endpoint:
            found = next((id for name, id in in_modules.items() if name and (endpoint["page"] == name or endpoint["page"].startswith(name + "."))), None)
        else:
            found = endpoint.get("symbolId") if endpoint.get("symbolId") in label else None
            handler = store.symbol_rows([endpoint["symbolId"]]).get(endpoint["symbolId"]) if found is None and changed_types and endpoint.get("symbolId") else None
            found = changed_types.get((handler["path"], handler["scope"])) if handler else found  # its class changed
        if found is not None:
            mine.append((endpoint, found))
    if not mine:
        return []
    called = [e for e in store.endpoints("called") if e["file"] in tests]
    for path in tests if routers else ():
        if path.endswith(".exs"):
            for verb, asked in _ELIXIR_REQUEST.findall(Project("", (), root).text(path)):
                normal = normalize_path(re.sub(r"#\{[^}]*\}", "\x00", asked)) or ("/" if asked.partition("?")[0] == "/" else None)
                if normal:
                    called.append({"method": verb.upper(), "path": normal, "file": path})
    out: List[Tuple[str, str, int]] = []
    seen: Set[Tuple[str, str, str]] = set()
    for request in called:
        for endpoint, id in mine:
            key = (request["file"], f"{request['method'] or ''} {request['path']}".strip(), str(id))
            home = request["path"] == endpoint["path"] == "/"
            if key in seen or not _methods_agree(request["method"], endpoint["method"]) or not (home or match(request["path"], endpoint["path"])):
                continue
            if home or _wins_for(request, served, endpoint):
                seen.add(key)
                out.append((request["file"], key[1], id))
    return out


_RENAMED = re.compile(r"\b([A-Za-z_]\w*)[ \t]+as[ \t]+([A-Za-z_]\w*)")


def _renamed(root: Path) -> Dict[str, Dict[str, Set[str]]]:
    """What the code imports under another name: ``{name: {file: its names there}}``. The map keeps
    a call by the name it is made with, so it has no edge from these to what they call. Outside an
    import, `x as Y` is a cast."""
    shown = _git(root, "grep", "-I", "-z", "--untracked", "--no-color", "-E", "[A-Za-z0-9_][ \t]+as[ \t]+[A-Za-z_]", "--",
                 *(f"*.{ending}" for ending in ("py", "ts", "tsx", "mts", "js", "jsx", "mjs", "vue", "svelte", "kt", "kts")), check=False)
    out: Dict[str, Dict[str, Set[str]]] = {}
    listed: Dict[str, str] = {}  # the names in the imports of a file that go over several lines
    for line in shown.split("\n"):
        place, _, text = line.partition("\0")
        found = _RENAMED.findall(text)
        if found and not re.match(r"\s*(?:import|export|from)\b", text):
            if not re.fullmatch(r"\s*(?:type\s+)?\w+\s+as\s+\w+\s*,?\s*(?:#.*|//.*)?", text) or place.endswith((".kt", ".kts")):
                continue
            if place not in listed:
                whole = Project("", (), root).text(place)
                listed[place] = "\n".join(re.findall(r"^\s*(?:import|export)\b[^{};]*\{[^}]*\}|^\s*from\s+\S+\s+import\s*\([^)]*\)", whole, re.M))
            if text.strip() not in listed[place]:
                continue
        for name, other in found:
            if name != other:
                out.setdefault(name, {}).setdefault(place, set()).add(other)
    return out


def _can_reach(root: Path, path: str, edge: Mapping[str, Any], target: Mapping[str, Any], known: Dict[str, str]) -> bool:
    """Whether the code at ``path`` can mean a symbol that is the only one of its name here, and may
    be a library's there: code has to import what another file or package has at its top, and to name
    the type that another type is in."""
    if edge["qualifier"] or target["path"] == path:
        return True
    if path not in known:
        known[path] = "\n".join(edits.plain(path, Project("", (), root).text(path)))
    text, name, scope = known[path], edge["callee"], target["scope"]
    if _SCRIPT.search(path):
        # One that neither imports nor exports shares its names with the page it is loaded in.
        if not is_test_path(path) and not re.search(r"^\s*(?:import|export)\b", text, re.M):
            return True
        return bool(re.search(rf"^\s*(?:import|export)\b[^;\"'`]*\b{re.escape(name)}\b|\{{[^{{}}]*\b{re.escape(name)}\b[^{{}}]*\}}\s*=\s*(?:await\s+import|require)\b", text, re.M))
    if path.endswith((".kt", ".java")) and not scope:
        package = re.search(r"^\s*package\s+([\w.]+)", Project("", (), root).text(target["path"]), re.M)
        return not package or bool(re.search(rf"\b{re.escape(package.group(1))}\b", text))
    if path.endswith(".swift") and scope and (target["structuralKind"] or "") in _NESTED:
        return bool(re.search(rf"\b{re.escape(scope.rpartition('.')[2])}\b", text))
    return True


_NESTED = {"class", "struct", "enum", "protocol", "actor", "type"}


def _renaming(root: Path, store: Any, symbols: Iterable[int], renamed: Mapping[str, Mapping[str, Set[str]]]) -> List[Dict[str, Any]]:
    """The callers of ``symbols`` by another name, as `callers_of_ids` gives them. A symbol or its
    file may have been renamed, and the caller has to name the file (Kotlin names the package)."""
    out: List[Dict[str, Any]] = []
    for id, row in store.symbol_rows(symbols).items() if renamed else ():
        path = PurePosixPath(row["path"])
        stem = path.parent.name if path.name.partition(".")[0] in ("index", "__init__") else path.name.partition(".")[0]
        places = [(place, others, rf"\b(?:{_either(others)})\b") for place, others in renamed.get(row["name"], {}).items()]
        places += [(place, others, rf"\b(?:{_either(others)})\??\.{re.escape(row['name'])}\b") for place, others in renamed.get(stem, {}).items()]
        for place, others, using in places:
            if place == row["path"]:
                continue
            try:
                text = (root / place).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if path.suffix not in (".kt", ".kts") and not re.search(rf"\b{re.escape(stem)}\b", text):
                continue
            lines = [n for n, line in enumerate(text.split("\n"), 1) if re.search(using, line)]
            if lines:
                callers = [s["id"] for s in store.symbols_at(place, lines, callable_first=True)] if store.file_exists(place) else []
                out += [{"target": id, "callerId": caller, "path": place} for caller in callers or [None]]
    return out


def _either(names: Iterable[str]) -> str:
    return "|".join(map(re.escape, sorted(names)))


def _versions(root: Path, base: str, paths: Iterable[str]) -> Dict[str, Tuple[str, str]]:
    """Each file as it was and as it is: empty when there was none, or is none now."""
    out = {path: ("", "") for path in paths}
    paths = [path for path in out if "\n" not in path]
    before = _blobs(root, [f"{base}:{path}" for path in paths])
    # A sparse checkout leaves files out that are there all the same: those are as the index has them.
    absent = {path for path in paths if not (root / path).exists()}
    listed = _git(root, "ls-files", "-z", "-t", "--cached").split("\0") if absent else []
    left_out = [name[2:] for name in listed if name.startswith("S ") and name[2:] in absent]
    now = dict(zip(left_out, _blobs(root, [f":{path}" for path in left_out])))
    for path, old in zip(paths, before):
        try:
            new = now[path] if path in now else (root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            new = ""
        out[path] = old, new
    return out


def _blobs(root: Path, names: Sequence[str]) -> List[str]:
    """What git has under each name, such as ``HEAD:README.md``: empty when it has nothing."""
    asked = "".join(f"{name}\n" for name in names).encode("utf-8", "surrogateescape")
    told = subprocess.run(["git", "cat-file", "--batch"], cwd=str(root), input=asked, capture_output=True).stdout if names else b""
    out, at = [], 0
    for _ in names:
        end = told.find(b"\n", at)
        size = re.search(rb" (?:blob|commit|tree) (\d+)$", told[at:end])
        at = end + 1
        blob = told[at:at + int(size.group(1))] if size else b""
        at += len(blob) + 1 if size else 0
        out.append(blob.decode("utf-8", "replace").replace("\r\n", "\n"))
    return out


def _naming_or_scanning(root: Path, texts: Mapping[str, Tuple[str, str]], changes: Mapping[str, Sequence[int]], projects: Sequence[Project], picks: Picks, seen: Sequence[str]) -> None:
    only_docs = all(_is_doc(p) or _LOOKS.search(p) for p in seen)
    types: Dict[str, Set[str]] = {}
    within: Dict[Tuple[str, str], Tuple[str, str]] = {}  # a type and its file: the package, and the type it is in
    modules: Dict[str, Set[str]] = {}
    packages: Dict[str, Set[str]] = {}  # Python modules in a package, never imported by their bare name
    programs: Dict[str, Set[str]] = {}  # what `python -m` calls them
    names: Dict[str, Set[str]] = {}
    tests = {test for project in projects for test in project.tests}
    extended = _declared(root, {name for path in changes if path.endswith(".swift") for name in _EXTENDS.findall("\n".join(texts[path]))})
    for path in changes:
        name = PurePosixPath(path).name
        if not CODE.search(path):
            names.setdefault(name, set()).add(path)
            for script in _scripts_running(root, path):
                names.setdefault(PurePosixPath(script).name, set()).add(path)
            if _telling(path):
                names.setdefault(PurePosixPath(path).stem, set()).add(path)
            continue
        # The old version too: a type that was renamed or deleted still has tests that name it.
        text = "\n".join(texts[path])
        if path.endswith((".ex", ".exs")):
            found = _MODULES.findall(text)
        elif re.search(r"\.(?:kt|java|groovy|scala|swift)$", path):
            stem = name.partition(".")[0]
            found = [*_TYPES.findall(text), stem, *(extended & set(_EXTENDS.findall(text)) if path.endswith(".swift") else ())]
            package = re.search(r"^\s*package\s+([\w.]+)", text, re.M) if not path.endswith(".swift") else None
            outer = _outer(path, text)
            within.update({(each, path): (package.group(1) if package else "", outer.get(each, "")) for each in found})
        else:
            # `cart.test` for a test, so that changing it doesn't stand for changing `cart`.
            stem = name.rpartition(".")[0] if path in tests else name.partition(".")[0]
            stem = PurePosixPath(path).parent.name if stem in ("index", "__init__") else stem
            packaged = path.endswith(".py") and (root / path).parent.joinpath("__init__.py").exists()
            (packages if packaged else modules).setdefault(stem, set()).add(path)
            for program in _module_names(root, path) if path.endswith(".py") else ():
                programs.setdefault(program, set()).add(path)
            continue
        for each in found:
            types.setdefault(each, set()).add(path)
    modules.pop("", None)
    patterns = [
        (_any(r"\b", types, r"\b"), types),
        (_any(r"/", modules, r"(?:\.\w+)?[\"']"), modules),
        (_any(r"^[ \t]*(?:(?:from|import)[ \t][^\n#]*\.|from[ \t][^\n#]*[ \t]import[ \t](?:[^\n#]*\W)?)", packages, r"\b"), packages),
        (_any(r"^[ \t]*(?:from|import)[ \t][^\n#]*\b", modules, r"\b"), modules),
        (_data_names(names), names),
        (_any(_BY_NAME, programs, r"(?![\w.])"), programs),
    ]
    for project in projects:
        for test in project.tests:
            text = "\n".join(edits.plain(test, project.text(test)))
            for pattern, sources in patterns:
                for match in pattern.finditer(text) if pattern else ():
                    causes = sources[match.group("name")] - {test}
                    if sources is types:
                        causes = {path for path in causes if _tongue(path) == _tongue(test) and _means_type(text, match, *within.get((match.group("name"), path), ("", "")))}
                    elif sources is modules:
                        causes = {path for path in causes if _means_module(root, project, test, text, match, path)}
                    if causes:
                        picks.add(test, ("it runs " if sources is programs else "it names ") + match.group("name"), causes)
            if project.beside_source and (not only_docs or re.search(r"\.mdx?\b|\bdocs\b", text)) and _goes_through(text, seen, test):
                picks.add(test, "it reads the source tree")


_EXTENDS = re.compile(r"^[ \t]*(?:@?[a-z]+(?:\([^)\n]*\))?[ \t]+)*extension[ \t]+([A-Z]\w+)", re.M)


def _declared(root: Path, names: Set[str]) -> Set[str]:
    """Those of these types that the repository declares, and not a library."""
    if not names:
        return set()
    shown = _git(root, "grep", "-h", "-o", "--untracked", "-E", rf"(class|struct|enum|actor) ({'|'.join(sorted(names))})[^A-Za-z0-9_]", "--", "*.swift", check=False)
    return {re.sub(r"\W+$", "", line).rpartition(" ")[2] for line in shown.split("\n") if line}


def _scripts_running(root: Path, path: str) -> List[str]:
    """The shell scripts that run this one, themselves or through another."""
    found: List[str] = []
    waiting = [path] if path.endswith((".sh", ".bash")) else []
    while waiting and len(found) < 50:
        name = PurePosixPath(waiting.pop()).name
        shown = _git(root, "grep", "-l", "-I", "--untracked", "-F", "-e", name, "--", "*.sh", "*.bash", check=False)
        users = [u for u in shown.split("\n") if u and u != path and u not in found and PurePosixPath(u).name != name
                 and re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-])", "\n".join(edits.plain(u, Project("", (), root).text(u))))]
        found += users
        waiting += users
    return found


def _outer(path: str, text: str) -> Dict[str, str]:
    """The types a file declares only inside another one, with that one's name."""
    found = extract_file(path, SOURCE_EXTENSIONS.get(PurePosixPath(path).suffix.lower(), ""), text.encode("utf-8", "replace"),
                         fields=False)
    top = {d.name for d in found.defs if not d.scope or d.added}
    return {d.name: d.scope for d in found.defs if d.scope and d.name not in top and d.scope != d.name}


def _means_type(text: str, match: re.Match, package: str, outer: str) -> bool:
    """Whether a type's name in a test can be this one: another package's has to be imported, and
    one inside another type is written with it. A file's name is always the file's."""
    if re.match(r"\.(?:kt|java|groovy|scala|swift)\b", text[match.end():match.end() + 8]):
        return True
    return (not package or bool(re.search(rf"\b{re.escape(package)}\b", text))) and (not outer or bool(re.search(rf"\b{re.escape(outer)}\b", text)))


def _means_module(root: Path, project: Project, test: str, text: str, match: re.Match, path: str) -> bool:
    """Whether a path in a test can lead to this script: not one from a package, nor from another folder."""
    if not _SCRIPT.search(path):
        return True
    before = re.search(r"[\"']([^\"'\s]*)$", text[max(0, match.start() - 200):match.start()])
    if not before:
        return not re.match(r"\s*(?:from|import)\b", match.group())  # Python's way to name one
    given = before.group(1)
    if given.startswith("."):
        target = re.sub(r"\.\w+$", "", path)
        target = target[: -len("/index")] if target.endswith("/index") else target
        spec = f"{given}/{match.group('name')}" if not given.endswith("/") else given + match.group("name")
        return target in {posixpath.normpath(posixpath.join(folder, spec)) for folder in (str(PurePosixPath(test).parent), project.root)}
    return given.partition("/")[0] not in project.packages


def _any(before: str, names: Iterable[str], after: str) -> Optional[re.Pattern]:
    listed = sorted(names, key=lambda n: (-len(n), n))
    return re.compile(f"{before}(?P<name>{'|'.join(map(re.escape, listed))}){after}", re.M) if listed else None


def as_json(result: Mapping[str, Any]) -> Dict[str, Any]:
    return {**result, "projects": [{k: v for k, v in p.items() if k != "project"} for p in result["projects"]]}


def reported(planned: Mapping[str, Any]) -> Dict[str, Dict[str, List[str]]]:
    """For each test of a project's plan, what a JUnit report has to name when all of it ran."""
    return {test["path"]: planned["project"].reported(test["path"]) for test in planned["tests"]}


def render(described: str, changes: Mapping[str, Any], result: Mapping[str, Any], since: Optional[Mapping[str, Any]] = None) -> str:
    lines = [f"{len(changes)} file{'' if len(changes) == 1 else 's'} changed since {described}."] if described else []
    if since is not None:
        lines.append(f"{len(since)} of the files differ from the tree that passed; tests that none of them reaches are left out.")
    for project in result["projects"]:
        where = f"{project['tool']} ({project['root']})" if project["root"] else project["tool"]
        count = len(project["tests"])
        what = (f"all {count} test files" if project["scope"] == "all" else f"{count} of {project['total']} test files" if project["total"]
                else "no test files")
        lines.append(f"\n{where}: {what}" + (f", because {project['reason']}" if project["reason"] else ""))
        if project["scope"] != "all" or not project["known"]:
            lines += [f"  {t['path']}  ({t['why']})" + (f", tagged {t['tag']}: not part of the test command" if t.get("tag") else "") for t in project["tests"][:_SHOWN]]
            if count > _SHOWN:
                lines.append(f"  and {count - _SHOWN} more")
        cd = f"cd {shlex.quote(project['root'])} && " if project["root"] else ""
        lines += [f"  Build: {cd}{shlex.join(command)}" for command in project["build_commands"]]
        lines += [f"  Test: {cd}{shlex.join(command)}" for command in project["test_commands"]]
        if not project["known"]:
            lines.append("  Build and run these yourself: the scheme and the device are yours to choose.")
    if result["untested"]:
        lines.append("\nNo test was found for:")
        lines += [f"  {path}" for path in result["untested"][:_SHOWN]]
        if len(result["untested"]) > _SHOWN:
            lines.append(f"  and {len(result['untested']) - _SHOWN} more")
    elif not result["projects"]:
        lines.append("Nothing to build or test.")
    return "\n".join(lines)


def _without_own(environ: Mapping[str, str], prefix: str) -> Dict[str, str]:
    """The environment for the repository's own commands. `uvx` puts the one it made for Skyhook
    first on the path, where `python3` would then be a Python without the repository's packages."""
    out = dict(environ)
    if re.search(r"/archive-v\d+/|/uv/tools/", prefix.replace("\\", "/") + "/"):
        out["PATH"] = os.pathsep.join(part for part in out.get("PATH", "").split(os.pathsep) if not part.startswith(prefix))
        if out.get("VIRTUAL_ENV") == prefix:
            del out["VIRTUAL_ENV"]
    return out


def run(root: Path, result: Mapping[str, Any], through: Sequence[str] = (), failed: Optional[List[str]] = None) -> int:
    """Run every command, even after one fails. Returns the first failure's exit code, or
    ``CANNOT_RUN`` when some tests have no command: silence would read as a pass. ``failed`` is given
    the tests that didn't pass, as far as the tools' reports tell them from the others, and stays
    empty after a failure that isn't theirs."""
    worst = 0
    broken = False
    environment = _without_own(os.environ, sys.prefix)
    unproven: List[str] = []
    for project in result["projects"]:
        started = time.time() - 2  # some file systems keep whole seconds only
        codes: List[int] = []
        with tempfile.TemporaryDirectory() as folder:
            own = {"PYTEST_ADDOPTS": f"{environment.get('PYTEST_ADDOPTS', '')} --junitxml={shlex.quote(folder + '/pytest.xml')}".strip()} if (
                failed is not None and project["tool"] == "python" and "junit" not in environment.get("PYTEST_ADDOPTS", "")) else {}
            for command in [*project["build_commands"], *project["test_commands"]]:
                argv = [*through, *command]
                print(f"$ {shlex.join(argv)}", flush=True)
                try:
                    code = subprocess.run(argv, cwd=str(root / project["root"]), env={**environment, **own}).returncode
                except OSError as error:
                    print(f"skyhook: {error}", flush=True)
                    code = 127
                codes.append(code)
                worst = worst or (code if code >= 0 else 128 - code)
            broken = broken or any(codes[: len(project["build_commands"])])
            if failed is not None and any(codes[len(project["build_commands"]) :]):
                found = [path for path in reports.find([str(root / project["root"])], started) if project["project"].reports.search(path.as_posix())]
                wanted = reported(project)
                unproven += reports.not_passed(wanted, [*found, *reports.find([folder])]) or wanted
    unrun = result["unknown"] or any(not project["known"] for project in result["projects"])
    if failed is not None and not broken and not unrun:
        failed += unproven
    return worst or (CANNOT_RUN if unrun else 0)
