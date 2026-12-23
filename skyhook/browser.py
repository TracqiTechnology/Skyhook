"""Which Playwright specs a change to a web app reaches.

No call leads from a spec to the page it opens, so this goes by the addresses in it. The app and
its specs are read as one graph of top-level declarations: a spec leads to the helpers it uses, the
addresses in those to the pages of a Next.js app, with the layouts around them, and a page to
all that it imports, name by name. A spec is picked when what changed is somewhere in there.
"""
from __future__ import annotations

import json
import posixpath
import re
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from . import edits, grammars

_CODE = re.compile(r"\.[cm]?[jt]sx?$")
_ENDINGS = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".css", ".json",
            "/index.ts", "/index.tsx", "/index.js", "/index.jsx", "/index.mjs")
#: What Next.js puts around a page, from every folder above it.
_AROUND = re.compile(r"/(?:layout|template|loading|error|not-found|default|global-error|forbidden|unauthorized)\.[jt]sx?$")
_ROUTE = re.compile(r"^(?P<folder>(?:.*/)?)(?P<kind>page|route)\.[jt]sx?$")
#: And what runs in front of every page.
_ALWAYS = re.compile(r"^(?:src/)?(?:proxy|middleware|instrumentation|instrumentation-client)\.[jt]s$")
#: How the app is built and served.
_CONFIG = re.compile(r"^(?:next|postcss|tailwind|playwright)\.config\.\w+$|^tsconfig\.json$|^\.env(?:\.\w+)?$|^\.npmrc$|^\.nvmrc$")
#: Used without anything importing them.
_EVERYWHERE = frozenset(("next", "react", "react-dom", "typescript"))
ALL = "*"

Node = Tuple[str, str]  # a file, and the name of a top-level declaration in it: "" for what runs on import, ALL for any


class Declaration(NamedTuple):
    words: FrozenSet[str]
    strings: FrozenSet[str]
    tokens: Tuple[bytes, ...]
    erased: bool  # a type: nothing of it is left at run time


class Module(NamedTuple):
    names: Dict[str, Declaration]
    imports: Dict[str, Tuple[str, str]]  # local name -> (what it is imported from, its name there)
    passed_on: Dict[str, Tuple[str, str]]  # `export { a as b } from`
    stars: Tuple[str, ...]  # `export * from`


_NOTHING = Module({}, {}, {}, ())


def _text(node: Any) -> str:
    return node.text.decode("utf-8", "replace")


def _within(nodes: Iterable[Any]) -> Tuple[Set[str], Set[str], List[bytes]]:
    """The names, the strings and all tokens but comments below these syntax nodes. What is filled into a string is ``\\0``."""
    words: Set[str] = set()
    strings: Set[str] = set()
    tokens: List[bytes] = []
    waiting = list(nodes)[::-1]
    while waiting:
        node = waiting.pop()
        if node.type == "comment":
            continue
        if node.type in ("string", "template_string", "regex", "jsx_text"):
            text = "".join("\0" if part.type == "template_substitution" else _text(part) for part in node.children if part.type not in ("'", '"', "`", "/", "regex_flags")) if node.children else _text(node)
            strings.add(text if node.type != "regex" else "\1" + text)
        if node.children:
            waiting += node.children[::-1]
            if node.type == "template_string":
                tokens.append(node.text)
            continue
        tokens.append(node.text)
        if node.type in ("identifier", "type_identifier", "shorthand_property_identifier"):
            words.add(_text(node))
    return words, strings, tokens


def _names(node: Any) -> List[str]:
    """The names that a declaration gives, a destructured one too."""
    out = []
    for part in [node] if node.type != "lexical_declaration" and node.type != "variable_declaration" else [c for c in node.children if c.type == "variable_declarator"]:
        name = part.child_by_field_name("name")
        waiting = [name] if name else []
        while waiting:
            each = waiting.pop()
            if each.type in ("identifier", "type_identifier", "shorthand_property_identifier_pattern"):
                out.append(_text(each))
            waiting += each.children
    return out


def parse(path: str, text: str) -> Module:
    parser = grammars.get_parser("TypeScript" if re.search(r"\.[cm]?tsx?$", path) else "JavaScript", PurePosixPath(path).suffix.lower())
    if parser is None:
        return _NOTHING
    given: Dict[str, List[Any]] = {}
    erased: Set[str] = set()
    imports: Dict[str, Tuple[str, str]] = {}
    passed_on: Dict[str, Tuple[str, str]] = {}
    stars: List[str] = []
    for node in parser.parse(text.encode("utf-8", "replace")).root_node.children:
        source = node.child_by_field_name("source")
        origin = _text(source)[1:-1] if source else ""
        inner = node.child_by_field_name("declaration") or node.child_by_field_name("value") or node
        if node.type == "comment":
            continue
        if node.type == "import_statement" and origin:
            clause = next((c for c in node.children if c.type == "import_clause"), None)
            if clause is None:
                given.setdefault("", []).append(node)
            for part in clause.children if clause else ():
                if part.type == "identifier":
                    imports[_text(part)] = (origin, "default")
                elif part.type == "namespace_import":
                    imports[_text(part.children[-1])] = (origin, ALL)
                for each in part.children if part.type == "named_imports" else ():
                    if each.type == "import_specifier":
                        name, alias = each.child_by_field_name("name"), each.child_by_field_name("alias")
                        imports[_text(alias or name)] = (origin, _text(name))
        elif node.type == "export_statement" and inner is node:
            clause = next((c for c in node.children if c.type == "export_clause"), None)
            for each in clause.children if clause else ():
                if each.type == "export_specifier":
                    name, alias = each.child_by_field_name("name"), each.child_by_field_name("alias")
                    if origin:
                        passed_on[_text(alias or name)] = (origin, _text(name))
                    elif alias:
                        given.setdefault(_text(alias), []).append(each)
            if origin and not clause:
                inside = next((c for c in node.children if c.type == "namespace_export"), None)
                if inside:
                    passed_on[_text(inside.children[-1])] = (origin, ALL)
                else:
                    stars.append(origin)
        else:
            names = _names(inner) if inner.type.endswith("_declaration") else []
            standard = node.type == "export_statement" and any(c.type == "default" for c in node.children)
            for name in names or ([] if standard else [""]):
                given.setdefault(name, []).append(node)
                if inner.type in ("interface_declaration", "type_alias_declaration"):
                    erased.add(name)
            if standard:
                given.setdefault("default", []).append(node)
    names = {}
    for name, nodes in given.items():
        words, strings, tokens = _within(nodes)
        names[name] = Declaration(frozenset(words), frozenset(strings), tuple(tokens), name in erased)
    return Module(names, imports, passed_on, tuple(stars))


class Site:
    """A web app and the specs that drive it."""

    def __init__(self, root: str, files: Iterable[str], top: Path, folder: str) -> None:
        self.root, self.top, self.folder = root, top, folder
        self.files = set(files)
        self._parsed: Dict[str, Module] = {}
        self._led: Dict[Tuple[Node, bool], FrozenSet[Node]] = {}

    def path(self, inner: str) -> str:
        return f"{self.root}/{inner}".lstrip("/") if self.root else inner

    def inner(self, path: str) -> str:
        return path[len(self.root) + 1:] if self.root else path

    def text(self, path: str) -> str:
        try:
            return (self.top / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def module(self, path: str) -> Module:
        if path not in self._parsed:
            self._parsed[path] = parse(path, self.text(path)) if _CODE.search(path) else _NOTHING
        return self._parsed[path]

    @cached_property
    def _aliases(self) -> List[Tuple[str, str]]:
        """``paths`` in tsconfig.json, as ``(the start of a name, the folder it stands for)``."""
        text = "\n".join(edits.plain("tsconfig.js", self.text(self.path("tsconfig.json"))))
        try:
            options = json.loads(re.sub(r",(\s*[}\]])", r"\1", text)).get("compilerOptions") or {}
        except (ValueError, AttributeError):
            return []
        base = options.get("baseUrl") or "."
        return sorted(((name.rstrip("*"), posixpath.join(base, to.rstrip("*"))) for name, places in (options.get("paths") or {}).items() for to in places), key=lambda a: -len(a[0]))

    def find(self, origin: str, place: str) -> str:
        """The file that an import in the one at ``place`` means, or "" for a package."""
        tried = [posixpath.join(posixpath.dirname(place), origin)] if origin.startswith(".") else [
            self.path(posixpath.join(to, origin[len(name):])) for name, to in self._aliases if name and origin.startswith(name)]
        for each in tried:
            plain = posixpath.normpath(each)
            for ending in _ENDINGS:
                if plain + ending in self.files:
                    return plain + ending
            bare = re.sub(r"\.[cm]?js$", "", plain)
            found = next((bare + e for e in (".ts", ".tsx", ".mts") if bare != plain and bare + e in self.files), "")
            if found:
                return found
        return ""

    # -- the pages ---------------------------------------------------------------------------------

    @cached_property
    def app(self) -> str:
        """The folder of the app's pages, or "" when it isn't a Next.js app with one."""
        return next((folder for folder in ("src/app/", "app/") if any(p.startswith(self.path(folder)) and _ROUTE.search(p) for p in self.files)), "")

    @cached_property
    def pages(self) -> List[Tuple[Tuple[str, ...], str]]:
        """``(the parts of the address, the file)``. A part that is filled in is ``[x]``, and several are ``[...x]``."""
        start = self.path(self.app)
        out = []
        for path in sorted(self.files) if self.app else ():
            found = _ROUTE.search(path[len(start):]) if path.startswith(start) else None
            if found:
                parts = [p for p in found.group("folder").split("/") if p and not re.match(r"\((?!\.)[^)]*\)$|@", p)]
                out.append((tuple(re.sub(r"^\(\.+\)", "", p) for p in parts), path))
        return out

    def around(self, page: str) -> List[str]:
        """The layouts and the like around a page."""
        folders = [str(p) for p in PurePosixPath(page).parents]
        slots = [str(PurePosixPath(p).parent) for p in self._special]
        return [path for path, folder in zip(self._special, slots) if folder in folders or (PurePosixPath(folder).name.startswith("@") and str(PurePosixPath(folder).parent) in folders)]

    @cached_property
    def _special(self) -> List[str]:
        return sorted(p for p in self.files if self.app and p.startswith(self.path(self.app)) and (_AROUND.search("/" + p) or "/@" in p and _ROUTE.search(p)))

    def opened(self, text: str) -> List[str]:
        """The pages and handlers that an address in the code may mean. ``\\0`` in it stands for anything."""
        pattern = text.startswith("\1")
        if pattern:  # a regular expression
            text = re.sub(r"\\([/.?+-])", r"\1", text[1:])
            text = re.sub(r"\[\^?[^\]]*\][*+]?|\\[dws][*+]?|\([^()]*\)[?*+]?|\.[*+]", "\0", text).replace("^", "").replace("$", "")
            text = text[text.index("/"):] if "/" in text else ""
        text = re.sub(r"^(?:https?://(?:localhost|127\.0\.0\.1|\0)(?::[\d\0]+)?|\*\*|\0)(?=/)", "", text)
        address = re.split(r"[?#]", text, maxsplit=1)[0]
        if not address.startswith("/") or address.startswith("//") or re.search(r"\s", address):
            return []
        unfinished = address.endswith("/") and address != "/"  # `"/clients/" + id`
        parts = [p for p in address.split("/") if p] + (["\0"] if unfinished else [])
        if parts and not any(p.strip("\0") for p in parts):
            return []
        fits = [(score, page) for page_parts, page in self.pages for score in [_fits(page_parts, parts)] if score is not None]
        if unfinished:
            fits += [(score, page) for page_parts, page in self.pages for score in [_fits(page_parts, parts[:-1])] if score is not None]
            return [page for _, page in fits]
        best = max((score for score, _ in fits), default=None)
        return [page for score, page in fits if score == best or "\0" in address]

    # -- the graph ---------------------------------------------------------------------------------

    def _next(self, node: Node, addresses: bool = True) -> Set[Node]:
        path, name = node
        if path.endswith(".css"):
            text = self.text(path)
            named = re.findall(r"@import\s+(?:url\()?[\"']([^\"']+)", text)
            return {(f, ALL) for each in named for f in [self.find(each if each.startswith((".", "@", "~")) else "./" + each, path)] if f} | {
                (self.path("public" + each), ALL) for each in re.findall(r"url\([\"']?(/[^\"')?#]+)", text) if self.path("public" + each) in self.files}
        module = self.module(path)
        out: Set[Node] = {(path, "")} if name else set()
        if name == ALL:
            return out | {(path, each) for each in module.names} | {n for each in module.passed_on for n in self._passed(path, each)} | {
                (found, ALL) for origin in module.stars for found in [self.find(origin, path)] if found}
        given = module.names.get(name)
        if given is None:
            return out | self._passed(path, name)
        for word in given.words:
            if word in module.names and word != name:
                out.add((path, word))
            elif word in module.imports:
                origin, theirs = module.imports[word]
                found = self.find(origin, path)
                if found:
                    out.add((found, theirs if _CODE.search(found) else ALL))
        ours = path.startswith(self.path(self.folder))
        for text in given.strings:
            if text.startswith((".", "@", "~")) or "/" in text and not text.startswith(("/", "\1")):
                found = self.find(text, path) or (self.path(posixpath.normpath(text)) if self.path(posixpath.normpath(text)) in self.files else "")
                if found and found != path:
                    out.add((found, ALL))
                    continue
            if text.startswith("/") and self.path("public" + text) in self.files:
                out.add((self.path("public" + text), ALL))
            elif not addresses:
                continue
            elif not ours and "/" in text:  # the app calls its own handlers; which of its links a spec follows, the spec says
                out.update((page, ALL) for page in self.opened(text) if "/route." in page)
            elif ours:
                for page in self.opened(text):
                    out.add((page, ALL))
                    out.update((each, ALL) for each in self.around(page))
        return out

    def _passed(self, path: str, name: str) -> Set[Node]:
        module = self.module(path)
        if name in module.passed_on:
            origin, theirs = module.passed_on[name]
            found = self.find(origin, path)
            return {(found, theirs)} if found else set()
        return {(found, name) for origin in module.stars for found in [self.find(origin, path)] if found}

    def reach(self, starts: Iterable[Node], addresses: bool = True) -> Dict[str, Set[str]]:
        """``{file: the names in it}`` for all that these lead to, through ``addresses`` too or only by import."""
        seen: Set[Node] = set()
        waiting = list(starts)
        while waiting:
            node = waiting.pop()
            if node in seen:
                continue
            seen.add(node)
            if (node, addresses) not in self._led:
                self._led[node, addresses] = frozenset(self._next(node, addresses))
            waiting += self._led[node, addresses] - seen
        out: Dict[str, Set[str]] = {}
        for path, name in seen:
            out.setdefault(path, set()).add(name)
        return out

    def changed(self, path: str, before: str, after: str) -> Set[str]:
        """The names in a file that are not what they were."""
        if not _CODE.search(path) or not after:
            return {ALL}
        old, new = parse(path, before), parse(path, after)

        def shape(module: Module, name: str) -> Any:
            given = module.names.get(name)
            return given and (given.tokens, sorted((w, module.imports[w]) for w in given.words if w in module.imports))

        out = {name for name in {*old.names, *new.names} if shape(old, name) != shape(new, name)}
        out = {name for name in out if not all(m.names[name].erased for m in (old, new) if name in m.names)}
        out |= {name for name in {*old.passed_on, *new.passed_on} if old.passed_on.get(name) != new.passed_on.get(name)}
        return out | ({ALL} if old.stars != new.stars else set())


    # -- what a change comes to --------------------------------------------------------------------

    @cached_property
    def _set_up(self) -> Set[str]:
        """The files that say how the app and the browser are started, with all that these name."""
        starts = [p for p in self.files if _CONFIG.search(self.inner(p))]
        found = set(self.reach(((p, ALL) for p in starts), False))
        for path in list(found):
            for name in self.module(path).names.values():
                words = {word for text in name.strings for word in text.split()}  # `"node e2e/server.mjs --port 1"`
                found |= {p for word in words for p in [self.path(posixpath.normpath(word))] if "/" in word and p in self.files and not p.startswith(self.path(self.app or "\0"))}
        return found | set(self.reach(((p, ALL) for p in found if _CODE.search(p)), False))

    def need(self, specs: Sequence[str], texts: Mapping[str, Tuple[str, str]]) -> Tuple[Dict[str, str], str]:
        """``({spec: why}, the reason to run them all)`` for files with these texts before and after."""
        changed: Dict[str, Set[str]] = {}
        for path, (before, after) in texts.items():
            inner = self.inner(path)
            if inner == "package.json" or PurePosixPath(inner).name in _LOCKS:
                packages = _packages(before, after) if inner in ("package.json", "package-lock.json") else None
                using = self._using(packages) if packages is not None else None
                if using is None:
                    return {}, f"{path} changed"
                for place, names in using.items():
                    changed.setdefault(place, set()).update(names)
            elif path in self._set_up or _CONFIG.search(inner):
                return {}, f"{path} changed"
            else:
                changed.setdefault(path, set()).update(self.changed(path, before, after))
        if not self.app and any(_CODE.search(p) and not p.startswith(self.path(self.folder)) for p in changed):
            return {}, "nothing says which pages there are"
        first = self._hit(self.reach([(p, ALL) for p in self.files if _ALWAYS.search(self.inner(p))], False), changed)
        if first:
            return {}, f"{first} runs in front of every page"
        found = ((spec, self._hit(self.reach([(spec, ALL)]), changed)) for spec in specs)
        return {spec: "changed" if spec in changed else f"opens a page that {path} is part of" for spec, path in found if path}, ""

    @staticmethod
    def _hit(reached: Mapping[str, Set[str]], changed: Mapping[str, Set[str]]) -> str:
        """The first changed file that is reached, where it changed."""
        return next((p for p, names in sorted(changed.items()) if p in reached and (ALL in names or ALL in reached[p] or names & reached[p])), "")

    def _using(self, packages: Set[str]) -> Optional[Dict[str, Set[str]]]:
        """The code that uses these packages. None when one is used without saying so."""
        dev = edits.from_json(self.text(self.path("package.json"))).get("devDependencies") or {}
        config = "\n".join(self.text(p) for p in self._set_up if _CODE.search(p))
        out: Dict[str, Set[str]] = {}
        for package in packages:
            if package in _EVERYWHERE or re.search(rf"[\"']{re.escape(package)}[\"'/]", config):
                return None
            users = {}
            for path in self.files:
                if _CODE.search(path):
                    ours = {word for word, (origin, _) in self.module(path).imports.items() if origin == package or origin.startswith(package + "/")}
                    names = {name for name, given in self.module(path).names.items() if ours & given.words or any(t == package or t.startswith(package + "/") for t in given.strings)}
                    names |= {name for name, (origin, _) in self.module(path).passed_on.items() if origin == package or origin.startswith(package + "/")}
                    users.update({path: names} if names else {})
            if not users and package not in dev and not package.startswith("@types/"):
                return None
            for path, names in users.items():
                out.setdefault(path, set()).update(names)
        return out


_LOCKS = frozenset(("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb"))


def _packages(before: str, after: str) -> Optional[Set[str]]:
    """The packages that code imports by name which an edit to package.json or its lockfile moves.
    None when it does something else too."""
    old, new = edits.from_json(before), edits.from_json(after)
    if not isinstance(old, dict) or not isinstance(new, dict):
        return None
    if "lockfileVersion" not in new:
        same = lambda key: old.get(key) == new.get(key)  # noqa: E731
        if not all(same(key) for key in ("overrides", "resolutions", "type", "workspaces", "browserslist", "engines")):
            return None
        started = re.compile(r"\b(?:next|playwright)\b")
        scripts = [{k: v for k, v in (each.get("scripts") or {}).items() if started.search(str(v))} for each in (old, new)]
        if scripts[0] != scripts[1]:
            return None
        return {name for key in ("dependencies", "devDependencies", "optionalDependencies") for a, b in [(old.get(key) or {}, new.get(key) or {})]
                for name in {*a, *b} if a.get(name) != b.get(name)}
    out: Set[str] = set()
    for packages, other in ((old, new), (new, old)):
        here, there = packages.get("packages") or {}, other.get("packages") or {}
        moved = {path for path in here if path and _version(here[path]) != _version(there.get(path) or {})}
        needs: Dict[str, Set[str]] = {}  # an installed package -> those that need it
        for path, entry in here.items():
            for name in {**(entry.get("dependencies") or {}), **(entry.get("optionalDependencies") or {}), **(entry.get("devDependencies") or {} if not path else {})}:
                needs.setdefault(_installed(here, path, name), set()).add(path or f"\0{name}")
        waiting = list(moved)
        while waiting:
            more = needs.get(waiting.pop(), set()) - moved
            moved |= more
            waiting += more
        out |= {each[1:] for each in moved if each.startswith("\0")}
    return out


def _version(entry: Mapping[str, Any]) -> Tuple[Any, Any]:
    return entry.get("version"), entry.get("resolved")


def _installed(packages: Mapping[str, Any], path: str, name: str) -> str:
    """Where in a lockfile the package is that one at ``path`` gets by this name: its own, or the nearest above it."""
    while path:
        if f"{path}/node_modules/{name}" in packages:
            return f"{path}/node_modules/{name}"
        path = path.rpartition("node_modules/")[0].rstrip("/")
    return f"node_modules/{name}"


def _fits(page: Sequence[str], parts: Sequence[str]) -> Optional[Tuple[int, ...]]:
    """How well an address fits a page's: at each part, by name before any other. None when it doesn't."""
    score: List[int] = []
    for i, part in enumerate(page):
        if part.startswith("[[..."):
            return tuple(score + [0])
        if part.startswith("[..."):
            return tuple(score + [0]) if len(parts) > i else None
        if i >= len(parts):
            return None
        filled = part.startswith("[")
        if not filled and part != parts[i] and "\0" not in parts[i]:
            return None
        if not filled and "\0" in parts[i] and not re.fullmatch(".*".join(map(re.escape, parts[i].split("\0"))), part):
            return None
        score.append(1 if filled else 2)
    return tuple(score) if len(parts) == len(page) else None
