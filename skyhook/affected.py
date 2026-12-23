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
picked twice is left: for the change, and for the difference from that tree. A test the change
doesn't reach is as good as it is on the default branch, and one the difference doesn't reach
would run on what it already passed on. That holds only if the tree was tested against a commit
of the same default branch: one tested against another branch says nothing about that branch's
own changes.
"""
from __future__ import annotations

import posixpath
import re
import shlex
import sqlite3
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from .astextract import extract_file
from .impact import _readers, diff_hunks
from .runners import CODE, Project, find_projects
from .scanner import SOURCE_EXTENSIONS, is_test_path

_FILES_AWAY = 3
_SHOWN = 12
_CI = re.compile(r"^\.github/(?:workflows|actions)/|^\.gitlab-ci\.yml$|^\.circleci/")
_DOC = re.compile(r"\.(?:mdx?|rst|adoc|pdf)$|^docs/|(?:^|/)(?:LICENSE|CODEOWNERS|NOTICE)(?:\.\w+)?$", re.I)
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
_TYPES = re.compile(r"^[ \t]*(?:@?[a-z]+(?:\([^)\n]*\))?[ \t]+)*(?:class|object|interface|struct|actor|protocol|record|enum|trait|typealias)[ \t]+([A-Z]\w+)", re.M)
_MODULES = re.compile(r"^[ \t]*(?:defmodule|defprotocol)[ \t]+(?:[A-Z]\w*\.)*([A-Z]\w*)", re.M)
#: ``--run``'s exit code when it found tests it can't run.
CANNOT_RUN = 3


def _is_doc(path: str) -> bool:
    return bool(_DOC.search(path)) and not _USED.search(path)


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


def _both(project: Project, need: Need, since: Need) -> Need:
    """What of ``need`` is left when only ``since`` differs from what passed."""
    def touched(test: str) -> bool:
        return since.builds and (since.modules is None or project.module(test) in since.modules)

    tests: Dict[str, str] = {}
    for test, why in need.tests.items():
        if test in since.tests:
            tests[test] = since.tests[test] if need.everything else why
        elif test in need.in_doubt and touched(test):  # it may reach both, for all the map shows
            tests[test] = why
    everything = need.everything if len(tests) == len(need.tests) else ""
    whole = everything or any(t in need.in_doubt for t in tests) or since.everything or since.reason
    modules = since.modules if need.modules is None else need.modules if since.modules is None else need.modules & since.modules
    return Need(tests, everything, (need.reason or need.everything) if whole and (need.reason or need.everything) else "", need.in_doubt,
                need.builds and since.builds and (modules is None or bool(modules)), modules,
                sorted({*need.files, *since.files}))  # of either: a build checks the two together


def affected(root: Path, store: Any, base: str, changes: Mapping[str, Sequence[int]], every: str = "",
             tested: str = "", since: Mapping[str, Sequence[int]] = {}) -> Dict[str, Any]:
    """``projects``: for each one the change concerns, what to build, which tests, why, and the commands.
    ``untested``: changed code that none of them stands for. ``unknown``: the part of it whose
    tests, if any, no known build tool runs. ``store`` is None when there is no map, and then every
    project whose code changed runs in full. ``every`` is a reason to do everything, whatever changed.
    ``tested`` is a tree whose tests passed, and ``since`` what changed from it."""
    files = [p for p in _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0") if p]
    projects = find_projects(root, [p for p in files if (root / p).is_file()])
    if tested and not since:  # the very tree that passed
        return {"projects": [], "untested": [], "unknown": []}
    needs, untested = _needs(root, projects, store, base, changes, every)
    if tested:
        again, _ = _needs(root, projects, store, tested, since, "", strict=True)
        needs = [_both(project, need, other) for project, need, other in zip(projects, needs, again)]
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
    picks = Picks()
    read: Set[str] = set()  # changed data files that some code names
    placed: Set[str] = set()  # and those whose path it gives
    using: List[Tuple[str, str, int]] = []
    if changes:
        for path in changes:
            if path in tests:
                picks.add(path, "changed")
            snapshot = re.sub(r"__snapshots__/(.+)\.snap$", r"\1", path)
            if snapshot != path and snapshot in tests:
                picks.add(snapshot, "its snapshot changed", [path])
        if store is not None:
            starts = _starts(root, changes, tests, placed)
            read.update(cause for cause, _, _, reads in starts if reads)
            if strict:  # all of each file
                starts = [(cause, path, range(1, 1 + max((s["endLine"] or 0 for s in store.symbols_in_file(path)), default=0)) if CODE.search(path) else lines, reads)
                          for cause, path, lines, reads in starts]
            using = _users(root, store, base, changes, strict)
            _reaching(store, root, starts + [("", place, [number], f", which uses {name}") for name, place, number in using if place not in tests], tests, picks)
        _naming_or_scanning(root, base, changes, projects, picks)
        for name, place, _ in using:
            if place in tests:
                picks.add(place, f"it uses {name}, which changed")
    whole: Set[str] = set()  # changed files in a module that runs whole
    needs = [_need(root, project, changes, picks, store is not None, whole, read, placed, every, strict) for project in projects]
    return needs, [p for p in changes if (_is_code(p, projects) or p in read) and p not in tests | picks.covered | whole]


def _is_code(path: str, projects: Sequence[Project]) -> bool:
    return bool(CODE.search(path) or _OTHER_CODE.search(path)) and not any(p.is_setup(path) or p.is_bundling(path) for p in projects)


_OTHER_CODE = re.compile(r"\.(?:go|rs|rb|php|cs|c|cc|cpp|dart|clj|lua|zig|sh)$|(?:^|/)Dockerfile[^/]*$")


def _need(root: Path, project: Project, changes: Mapping[str, Sequence[int]], picks: Picks, mapped: bool,
          whole: Set[str], read: Set[str], placed: Set[str], every: str, strict: bool) -> Need:
    prefix = project.root + "/" if project.root else ""
    mine = [p for p in changes if p.startswith(prefix)]
    code = [p for p in mine if project.sources.search(p) and p not in project.tests and not project.is_setup(p) and not project.is_bundling(p)]
    inputs = [p for p in mine if project.inputs.search(project.inner(p)) and not CODE.search(p) and not _is_doc(p) and not _CI.search(p)]
    data = [p for p in inputs if not _LOOKS.search(p) and not p.endswith(".snap") and p not in picks.covered]
    own = [p for p in mine if project.sets_up_module(p)]
    chosen = {t: picks.why[t] for t in project.tests if t in picks.why}
    setup = next((p for p in changes if (project.is_setup(p) and p not in own) or (_CI.search(p) and project.called.search(project.text(p)))), None)
    # Changed code that led to no test: each one's module, the modules whose tests stand in, and those tests.
    # A data file whose path some code gives stands with that code. Any test may read another one.
    by_module: Dict[str, List[str]] = {}
    for path in [*code, *(p for p in data if p in placed)]:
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
                everything = f"{path} changed"
                break
            reason = reason or f"{path} changed"
            for module in [project.module(path), *using]:
                chosen.update({t: chosen.get(t, f"{path} changed") for t in project.in_module(module)})
                whole.update(p for p in code + data if project.in_module(module) and project.module(p) == module)
        for module, using in stand_in.items():
            path = alone[module]
            more = [t for m in using or () for t in project.in_module(m)]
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
    built = {project.module(p) for p in [*code, *inputs, *own, *(p for p in mine if p in project.tests)]}
    modules: Optional[Set[str]] = set(built)
    for module in built:
        using = project.users(module)
        modules = None if using is None or modules is None else modules | set(using)
    again = [p for p in changes if (project.is_setup(p) and p not in own) or project.is_bundling(p)]
    return Need({t: everything for t in project.tests} if everything else chosen, everything, reason, in_doubt, bool(built or again or every),
                None if again or every else modules, project.files if every else [*mine, *again])


def _plan(project: Project, need: Need) -> Optional[Dict[str, Any]]:
    test = project.command(None if need.everything else set(need.tests)) if need.tests else []
    build = project.build(need.modules, need.files, test) if need.builds else []
    if not need.tests and not build and (project.known or not need.builds):
        return None
    scope = "none" if not need.tests else "all" if need.everything else "module" if need.reason else "tests"
    return {
        "tool": project.tool, "root": project.root, "scope": scope, "reason": need.everything or need.reason, "total": len(project.tests),
        "tests": [{"path": t, "why": why} for t, why in sorted(need.tests.items())],
        "build_commands": build, "test_commands": test,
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


def _starts(root: Path, changes: Mapping[str, Sequence[int]], tests: Set[str], placed: Set[str]) -> List[Start]:
    """The changed code, and the code that reads a changed data file. Adds the files whose path it gives to ``placed``."""
    out: List[Start] = [(path, path, lines, "") for path, lines in changes.items()]
    names: Dict[str, str] = {}
    for path in changes:
        if not CODE.search(path) and not _LOOKS.search(path) and not _CI.search(path) and not _is_doc(path) and len(PurePosixPath(path).name) > 4:
            names.setdefault(PurePosixPath(path).name, path)
    if not names or len(names) > 200:
        return out
    wanted = [part for name in names for part in ("-e", name)]
    shown = _git(root, "grep", "-n", "-I", "-z", "--untracked", "--no-color", "-F", *wanted, "--", check=False)
    exact = _any(r"(?<![\w-])", names, r"(?![\w-])")
    for line in shown.split("\n"):
        place, _, rest = line.partition("\0")
        number, _, text = rest.partition("\0")
        if number.isdigit() and CODE.search(place) and place not in tests and exact:
            for match in exact.finditer(text):
                out.append((names[match.group("name")], place, [int(number)], f", which reads {match.group('name')}"))
                if _gives(root, place, text, match, names[match.group("name")]):
                    placed.add(names[match.group("name")])
    return out


_CONSTANT = re.compile(r"^(?:(?:export|const|let|var|val|private|internal|public|static|final)[ \t]+)*([A-Za-z_]\w*)[ \t]*(?::[^=\n]+)?=(?!=)", re.M)


def _defined(path: str, text: str) -> Set[Tuple[str, str]]:
    """``(what it is in, name)`` for all a file defines. What is at the top is in ``""``."""
    found = extract_file(path, SOURCE_EXTENSIONS.get(PurePosixPath(path).suffix.lower(), ""), text.encode("utf-8", "replace"))
    return {(d.scope or "", d.name) for d in found.defs} | {("", name) for name in _CONSTANT.findall(text)}


_IMPORTS = re.compile(r"\b(?:import|from|require|use|alias|export)\b")


def _users(root: Path, store: Any, base: str, changes: Mapping[str, Sequence[int]], strict: bool) -> List[Tuple[str, str, int]]:
    """``(name, file, line)`` wherever code still uses a name the change took away: no call in the
    map leads there. Leaves out a name that something else has too.

    ``strict`` is for leaving tests out, where the map as it is now is not enough: what a caller
    reached before may have been another function of the same name, or come through an import. So it
    gives the users of anything the changed files define, or did, and whatever imports them."""
    gone: Set[str] = set()
    modules: Set[str] = set()
    for path in changes:
        if not CODE.search(path):
            continue
        before = _defined(path, _git(root, "show", f"{base}:{path}", check=False))
        try:
            after = _defined(path, (root / path).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            after = set()
        gone |= {name for _, name in before - after}
        if strict:
            gone |= {name for scope, name in before | after if not scope}
            stem = PurePosixPath(path).name.partition(".")[0]
            modules.add(PurePosixPath(path).parent.name if stem in ("index", "__init__") else stem)
    names = {n for n in gone if len(n) > 2 and re.fullmatch(r"\w+[?!]?", n) and (strict or not store.find_symbol(n, 1))}
    wanted = sorted(names | (modules - {""}))
    out: List[Tuple[str, str, int]] = []
    for i in range(0, len(wanted), 200):
        part = wanted[i:i + 200]
        word = _any(r"(?<!\w)", part, r"(?!\w)")
        shown = _git(root, "grep", "-n", "-I", "-z", "--untracked", "--no-color", "-F", *(a for n in part for a in ("-e", n)), "--", check=False)
        for line in shown.split("\n"):
            place, _, rest = line.partition("\0")
            number, _, text = rest.partition("\0")
            if word and number.isdigit() and CODE.search(place):
                found = next((m.group("name") for m in word.finditer(text) if m.group("name") in names or _IMPORTS.search(text)), None)
                if found:
                    out.append((found, place, int(number)))
    return out


def _reaching(store: Any, root: Path, starts: Sequence[Start], tests: Set[str], picks: Picks) -> None:
    """Test files that call into a changed symbol, directly or through up to three other files."""
    from .route import _CONTAINERS

    label: Dict[int, str] = {}
    causes: Dict[int, Set[str]] = {}
    types: Set[int] = set()
    for cause, path, lines, reads in starts:
        if not store.file_exists(path):
            continue
        symbols = store.symbols_at(path, lines, callable_first=True)
        try:
            symbols = symbols + _readers(store, root, path, lines, symbols, _CONTAINERS)[0]
        except (OSError, re.error, sqlite3.Error):
            pass
        leaves = [s for s in symbols if (s["structuralKind"] or "") not in _CONTAINERS]
        if reads and not leaves:  # an import at the top of the file: anything below may use it
            symbols = store.symbols_at(path, range(1, 1 + max((s["endLine"] or 0 for s in store.symbols_in_file(path)), default=0)), callable_first=True)
            leaves = [s for s in symbols if (s["structuralKind"] or "") not in _CONTAINERS]
        for symbol in leaves or symbols:
            label.setdefault(symbol["id"], symbol["name"] + reads)
            causes.setdefault(symbol["id"], set()).add(cause)
        if not leaves:  # a change to a type itself: only what uses the type directly
            types.update(s["id"] for s in symbols)
    frontier = set(label)
    first = set(label)
    where = {id: row["path"] for id, row in store.symbol_rows(label).items()}
    renamed = _renamed(root) if label else {}
    for _ in range(_FILES_AWAY + 1):
        further: Set[int] = set()
        while frontier:  # callers in the same file are no further away
            beside: Set[int] = set()
            for edge in [*store.callers_of_ids(sorted(frontier)), *_renaming(root, store, frontier, renamed)]:
                target, caller, path = edge["target"], edge["callerId"], edge["path"]
                if path in tests:
                    picks.add(path, f"{'calls' if target in first else 'reaches'} {label[target]}", causes[target])
                if not caller or target in types:
                    continue
                label.setdefault(caller, label[target])
                where.setdefault(caller, path)
                if not causes[target] <= causes.setdefault(caller, set()):
                    causes[caller] |= causes[target]
                    (beside if path == where.get(target) else further).add(caller)
            frontier = beside
        frontier = further


_RENAMED = re.compile(r"\b([A-Za-z_]\w*)[ \t]+as[ \t]+([A-Za-z_]\w*)")


def _renamed(root: Path) -> Dict[str, Dict[str, Set[str]]]:
    """What the code imports under another name: ``{name: {file: its names there}}``. The map keeps
    a call by the name it is made with, so it has no edge from these to what they call."""
    shown = _git(root, "grep", "-I", "-z", "--untracked", "--no-color", "-E", "[A-Za-z0-9_][ \t]+as[ \t]+[A-Za-z_]", "--",
                 *(f"*.{ending}" for ending in ("py", "ts", "tsx", "mts", "js", "jsx", "mjs", "vue", "svelte", "kt", "kts", "swift")), check=False)
    out: Dict[str, Dict[str, Set[str]]] = {}
    for line in shown.split("\n"):
        place, _, text = line.partition("\0")
        for name, other in _RENAMED.findall(text):
            if name != other:
                out.setdefault(name, {}).setdefault(place, set()).add(other)
    return out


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
            if path.suffix not in (".kt", ".kts", ".swift") and not re.search(rf"\b{re.escape(stem)}\b", text):
                continue
            lines = [n for n, line in enumerate(text.split("\n"), 1) if re.search(using, line)]
            if lines:
                callers = [s["id"] for s in store.symbols_at(place, lines, callable_first=True)] if store.file_exists(place) else []
                out += [{"target": id, "callerId": caller, "path": place} for caller in callers or [None]]
    return out


def _either(names: Iterable[str]) -> str:
    return "|".join(map(re.escape, sorted(names)))


def _naming_or_scanning(root: Path, base: str, changes: Mapping[str, Sequence[int]], projects: Sequence[Project], picks: Picks) -> None:
    types: Dict[str, Set[str]] = {}
    modules: Dict[str, Set[str]] = {}
    packages: Dict[str, Set[str]] = {}  # Python modules in a package, never imported by their bare name
    names: Dict[str, Set[str]] = {}
    tests = {test for project in projects for test in project.tests}
    for path in changes:
        name = PurePosixPath(path).name
        if not CODE.search(path):
            names.setdefault(name, set()).add(path)
            continue
        # The old version too: a type that was renamed or deleted still has tests that name it.
        text = _git(root, "show", f"{base}:{path}", check=False)
        try:
            text += "\n" + (root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        if path.endswith((".ex", ".exs")):
            found = _MODULES.findall(text)
        elif re.search(r"\.(?:kt|java|groovy|scala|swift)$", path):
            found = [*_TYPES.findall(text), name.partition(".")[0]]
        else:
            # `cart.test` for a test, so that changing it doesn't stand for changing `cart`.
            stem = name.rpartition(".")[0] if path in tests else name.partition(".")[0]
            stem = PurePosixPath(path).parent.name if stem in ("index", "__init__") else stem
            packaged = path.endswith(".py") and (root / path).parent.joinpath("__init__.py").exists()
            (packages if packaged else modules).setdefault(stem, set()).add(path)
            continue
        for each in found:
            types.setdefault(each, set()).add(path)
    modules.pop("", None)
    patterns = [
        (_any(r"\b", types, r"\b"), types),
        (_any(r"/", modules, r"(?:\.\w+)?[\"']"), modules),
        (_any(r"^[ \t]*(?:(?:from|import)[ \t][^\n#]*\.|from[ \t][^\n#]*[ \t]import[ \t](?:[^\n#]*\W)?)", packages, r"\b"), packages),
        (_any(r"^[ \t]*(?:from|import)[ \t][^\n#]*\b", modules, r"\b"), modules),
        (_any(r"(?<![\w-])", names, r"(?![\w-])"), names),
    ]
    only_docs = all(_is_doc(p) or _LOOKS.search(p) for p in changes)
    for project in projects:
        for test in project.tests:
            text = project.text(test)
            for pattern, sources in patterns:
                for match in pattern.finditer(text) if pattern else ():
                    causes = sources[match.group("name")] - {test}
                    if causes:
                        picks.add(test, "it names " + match.group("name"), causes)
            if _SCANS.search(text) and (not only_docs or re.search(r"\.mdx?\b|\bdocs\b", text)):
                picks.add(test, "it reads the source tree")


def _any(before: str, names: Iterable[str], after: str) -> Optional[re.Pattern]:
    listed = sorted(names, key=lambda n: (-len(n), n))
    return re.compile(f"{before}(?P<name>{'|'.join(map(re.escape, listed))}){after}", re.M) if listed else None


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
            lines += [f"  {t['path']}  ({t['why']})" for t in project["tests"][:_SHOWN]]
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


def run(root: Path, result: Mapping[str, Any], through: Sequence[str] = ()) -> int:
    """Run every command, even after one fails. Returns the first failure's exit code, or
    ``CANNOT_RUN`` when some tests have no command: silence would read as a pass."""
    worst = 0
    for project in result["projects"]:
        for command in [*project["build_commands"], *project["test_commands"]]:
            argv = [*through, *command]
            print(f"$ {shlex.join(argv)}", flush=True)
            try:
                code = subprocess.run(argv, cwd=str(root / project["root"])).returncode
            except OSError as error:
                print(f"skyhook: {error}", flush=True)
                code = 127
            worst = worst or (code if code >= 0 else 128 - code)
    unrun = result["unknown"] or any(not project["known"] for project in result["projects"])
    return worst or (CANNOT_RUN if unrun else 0)
