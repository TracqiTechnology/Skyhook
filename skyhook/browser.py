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
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, NamedTuple, Optional, Pattern, Sequence, Set, Tuple

from . import edits, grammars

_CODE = re.compile(r"\.[cm]?[jt]sx?$")
_SCRIPT = re.compile(r"\.(?:sh|bash|zsh|py|rb)$")
_STYLE = re.compile(r"\.(?:css|s[ac]ss|less)$")
_ENDINGS = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".css", ".scss", ".sass", ".less", ".json",
            "/index.ts", "/index.tsx", "/index.js", "/index.jsx", "/index.mjs", "/_index.scss")
_TEST = re.compile(r"\.(?:test|spec|stories)\.[cm]?[jt]sx?$|(?:^|/)__(?:tests|mocks)__/")
#: What Next.js puts around a page, from every folder above it.
_AROUND = re.compile(r"(?:^|/)(?:layout|template|loading|error|not-found|default|global-error|forbidden|unauthorized"
                     r"|sitemap|robots|manifest|icon|apple-icon|opengraph-image|twitter-image)\.[jt]sx?$")
_ROUTE = re.compile(r"^(?P<folder>(?:.*/)?)(?P<kind>page|route)\.(?:[jt]sx?|mdx?)$")
#: The older `pages/` folder: what is around every page there, and a page.
_AROUND_OLD = re.compile(r"^_(?:app|document|error)\.[jt]sx?$|^(?:404|500)\.[jt]sx?$")
_ROUTE_OLD = re.compile(r"^(?P<name>(?!_)[^.]+(?:\.\.\.[^.]+)?)\.[jt]sx?$")
#: And what runs in front of every page.
_ALWAYS = re.compile(r"^(?:src/)?(?:proxy|middleware|instrumentation|instrumentation-client)\.[jt]s$")
#: What runs before the specs.
_BEFORE = re.compile(r"\.(?:setup|teardown)\.[cm]?[jt]s$")
#: A first folder that a visitor needn't write.
_LANGUAGE = re.compile(r"^\[(?:locale|lang|language|lng)\]$")
#: How the app is built and served.
_CONFIG = re.compile(r"^(?:next|postcss|tailwind|playwright)\.config\.\w+$|^[jt]sconfig[\w.]*\.json$|^\.env(?:\.\w+)*$|^\.npmrc$|^\.nvmrc$|^\.browserslistrc$")
#: Used without anything importing them.
_EVERYWHERE = frozenset(("next", "react", "react-dom", "typescript"))
_BUILDS = re.compile(r"^(?!.*(?:eslint|prettier|stylelint|@types/)).*(?:postcss|tailwind|babel|sass|less|swc|webpack|loader|lightningcss|autoprefixer)")
#: What a page may show that is no code.
_SHOWN = re.compile(r"(?:^|/)[^./][^/]*\.(?:json|ya?ml|html|svg|png|jpe?g|gif|webp|avif|ico|woff2?|ttf|otf|vue|svelte|astro|mdx|txt|xml)$")
ALL = "*"
#: How a declaration is come by: from a spec, whose addresses are pages it opens; from a page, whose
#: addresses are links, and only its own handlers are called; or by import alone.
SPEC, PAGE, IMPORT = "spec", "page", "import"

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
    """A web app and the specs that drive it. ``root`` is the folder of the app, ``suite`` that of the
    Playwright configuration, ``files`` all of the repository's, and ``config`` the configuration's name
    when Playwright has to be given it."""

    def __init__(self, root: str, files: Iterable[str], top: Path, suite: Optional[str] = None, config: str = "") -> None:
        self.root, self.top, self.config = root, top, config
        self.suite = root if suite is None else suite
        self.files = set(files)
        self._parsed: Dict[str, Module] = {}
        self._led: Dict[Tuple[Node, str], FrozenSet[Tuple[Node, str]]] = {}
        self._aliased: Dict[str, List[Tuple[str, str]]] = {}

    @classmethod
    def of(cls, suite: str, files: Iterable[str], top: Path, config: str = "") -> "Site":
        """The app that a suite drives: the one in its folder, or in the nearest folder above, or the only one there is."""
        files = set(files)
        above = [str(p) for p in PurePosixPath(suite).parents if str(p) != "."] + [""] if suite else []
        apps = {posixpath.dirname(p) for p in files if re.fullmatch(r"next\.config\.\w+", posixpath.basename(p))}
        for root in [suite, *above, *(apps if len(apps) == 1 else ())]:
            site = cls(root, files, top, suite, config)
            if site.pages:
                return site
        return cls(suite, files, top, suite, config)

    def is_config(self, path: str) -> bool:
        """Whether a file says how the app, or this suite, is built and started."""
        folder, _, name = path.rpartition("/")
        return self._is_suites(path) or (bool(_CONFIG.search(name)) and not name.startswith("playwright.") and folder in (self.suite, self.root))

    def _is_suites(self, path: str) -> bool:
        """Whether it is the Playwright configuration."""
        folder, _, name = path.rpartition("/")
        return folder == self.suite and (name == self.config if self.config else bool(re.match(r"playwright\.config\.\w+$", name)))

    def _words(self, path: str) -> Set[str]:
        """What a script may name: the words in its strings or, in a shell script, all but the comments."""
        texts = [text for name in self.module(path).names.values() for text in name.strings] if _CODE.search(path) else (
            edits.plain(path, self.text(path)) if _SCRIPT.search(path) else [])
        return {word for text in texts for word in re.split(r"[\s=\"'`;]+", text)}

    @cached_property
    def starters(self) -> Tuple[List[str], List[str]]:
        """What gives Playwright the ``config``, and what starts that: the files, and the names of the scripts in
        package.json. One that asks only for a ``--list`` starts nothing."""
        files: List[str] = []
        names: List[str] = []
        data = edits.from_json(self.text(posixpath.join(self.suite, "package.json")))
        scripts = {name: text for name, text in ((data.get("scripts") or {}) if isinstance(data, dict) else {}).items() if isinstance(text, str)}

        def starts(named: str, words: Iterable[str], folders: Sequence[str], parts: Sequence[str]) -> bool:
            said = [part for part in parts if posixpath.basename(named) in part]
            return bool(said) and not all(re.search(r"--list(?![\w-])", part) for part in said) and any(
                posixpath.normpath(posixpath.join(folder, word)) == named for word in words for folder in folders)

        waiting = [posixpath.join(self.suite, self.config)] if self.config else []
        while waiting:
            named = waiting.pop()
            for name, text in scripts.items():
                if name not in names and starts(named, text.split(), [self.suite], [text]):
                    names.append(name)
            for path in sorted(self.files):
                text = "" if path in files or _TEST.search(path) or self.is_config(path) or not (_CODE.search(path) or _SCRIPT.search(path)) else self.text(path)
                if posixpath.basename(named) in text and starts(named, self._words(path), [self.suite, posixpath.dirname(path), ""],
                                                                re.split(r"[\[\]()]" if _CODE.search(path) else r"(?<!\\)\n", text)):
                    files.append(path)
                    waiting.append(path)
        for each in names:  # it grows
            names += [name for name, text in scripts.items() if name not in names and _by_name(each).search(text)]
        return files, names

    @property
    def called(self) -> Pattern[str]:
        """How CI runs the suite with its ``config``."""
        files, names = self.starters
        return re.compile("|".join([rf"\bplaywright[ \t]+test\b(?:\\\n|[^\n])*?\s(?:--config|-c)[\s=\\]+\S*{re.escape(self.config)}(?![\w-])",
                                    *(rf"(?<![\w.-]){re.escape(posixpath.basename(path))}(?![\w-])" for path in files), *(_by_name(name).pattern for name in names)]))

    def path(self, inner: str) -> str:
        return f"{self.root}/{inner}".lstrip("/") if self.root else inner

    def inner(self, path: str) -> str:
        return path[len(self.root) + 1:] if self.root else path

    def is_inside(self, path: str) -> bool:
        return not self.root or path.startswith(self.root + "/")

    def text(self, path: str) -> str:
        try:
            return (self.top / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def module(self, path: str) -> Module:
        if path not in self._parsed:
            self._parsed[path] = parse(path, self.text(path)) if _CODE.search(path) else _NOTHING
        return self._parsed[path]

    # -- what an import means ----------------------------------------------------------------------

    def _options(self, path: str, seen: Tuple[str, ...] = ()) -> Tuple[Optional[str], Dict[str, List[str]]]:
        """``baseUrl`` and ``paths`` of a tsconfig.json, or of the one that it extends, as paths of the repository."""
        text = "\n".join(edits.plain("tsconfig.js", self.text(path)))
        try:
            whole = json.loads(re.sub(r",(\s*[}\]])", r"\1", text))
            options = whole.get("compilerOptions") or {}
        except (ValueError, AttributeError):
            return None, {}
        folder = posixpath.dirname(path)
        base: Optional[str] = None
        paths: Dict[str, List[str]] = {}
        above = whole.get("extends")
        for each in above if isinstance(above, list) else [above]:
            found = [p for p in (posixpath.normpath(posixpath.join(folder, str(each) + end)) for end in ("", ".json")) if each and p in self.files and p not in seen]
            if found:
                theirs = self._options(found[0], (*seen, path))
                base, paths = theirs[0] if theirs[0] is not None else base, theirs[1] or paths
        if isinstance(options.get("baseUrl"), str):
            base = posixpath.normpath(posixpath.join(folder, options["baseUrl"]))
        if isinstance(options.get("paths"), dict):
            start = base if base is not None else folder
            paths = {name: [posixpath.join(start, str(to)) for to in places] for name, places in options["paths"].items() if isinstance(places, list)}
        return base, paths

    def _aliases(self, place: str) -> List[Tuple[str, str]]:
        """``(the start of a name, the folder it stands for)`` for the code at ``place``: the nearest configuration's that has any."""
        folder = posixpath.dirname(place)
        if folder not in self._aliased:
            config = next((p for name in ("tsconfig.json", "jsconfig.json") for p in [f"{folder}/{name}".lstrip("/")] if p in self.files), "")
            base, paths = self._options(config) if config else (None, {})
            out = sorted(((name.rstrip("*"), to.rstrip("*")) for name, places in paths.items() for to in places), key=lambda a: -len(a[0]))
            out += [("", base + "/" if base not in ("", ".") else "")] if base is not None else []
            self._aliased[folder] = out or (self._aliases(folder) if folder else [])
        return self._aliased[folder]

    @cached_property
    def _packages_here(self) -> Dict[str, str]:
        """The packages of this repository, by name, each with its folder."""
        out = {}
        for path in self.files:
            if path.endswith("/package.json") and "node_modules/" not in path:
                data = edits.from_json(self.text(path))
                if isinstance(data, dict) and isinstance(data.get("name"), str):
                    out[data["name"]] = posixpath.dirname(path)
        return out

    def find(self, origin: str, place: str) -> List[str]:
        """The files that an import in the one at ``place`` may mean. None of them for a package from elsewhere."""
        if origin.startswith("."):
            tried = [posixpath.join(posixpath.dirname(place), origin)]
        else:
            tried = [to + origin[len(name):] for name, to in self._aliases(place) if origin.startswith(name)]
            if not self.is_inside(place):  # the app may read a package beside it with its own names
                also = next((found for name, to in self._aliases(self.path("app")) if origin.startswith(name) for found in [self._file(to + origin[len(name):])] if found), [])
                mine = next((found for each in tried for found in [self._file(each)] if found), [])
                if also and mine:
                    return sorted({*also, *mine})
            package = next((name for name in self._packages_here if origin == name or origin.startswith(name + "/")), "")
            if package:
                folder, below = self._packages_here[package], origin[len(package):]
                shown = [self._entry(folder)] if not below else []
                tried += [folder + (below or "/" + each) for each in shown] + [f"{folder}/src{below}", folder + below]
        for each in tried:
            found = self._file(each)
            if found:
                return found
            if not origin.startswith(".") and any(origin == n or origin.startswith(n + "/") for n in self._packages_here) and each == tried[-1]:
                # Its entry may be made by a build: any of its code, then.
                return sorted(p for p in self.files if p.startswith(folder + "/") and _CODE.search(p) and not _TEST.search(p))
        return []

    def _entry(self, folder: str) -> str:
        data = edits.from_json(self.text(f"{folder}/package.json"))
        shown = data.get("exports") if isinstance(data, dict) else None
        shown = shown.get(".") if isinstance(shown, dict) and "." in shown else shown
        for given in (shown, data.get("module"), data.get("main")) if isinstance(data, dict) else ():
            while isinstance(given, dict):
                given = given.get("source") or given.get("import") or given.get("default")
            if isinstance(given, str):
                return given
        return "index"

    def _file(self, given: str) -> List[str]:
        plain = posixpath.normpath(given)
        if "\0" in plain:  # `import(`./${name}.json`)`
            if not plain.strip("\0/.") or plain.startswith("\0"):
                return []
            like = re.compile("[^/]*".join(map(re.escape, plain.split("\0"))) + r"(?:\.\w+|/index\.\w+)?")
            return sorted(p for p in self.files if like.fullmatch(p))
        for ending in _ENDINGS:
            if plain + ending in self.files:
                return [plain + ending]
        folder, _, name = plain.rpartition("/")
        partial = [p for ending in ("", ".scss", ".sass") for p in [f"{folder}/_{name}{ending}".lstrip("/")] if p in self.files]
        bare = re.sub(r"\.[cm]?jsx?$", "", plain)
        return partial[:1] or [bare + e for e in (".ts", ".tsx", ".mts") if bare != plain and bare + e in self.files][:1]

    # -- the pages ---------------------------------------------------------------------------------

    @cached_property
    def _folders(self) -> List[Tuple[str, bool]]:
        """The folders with the app's pages, each with whether it is the older `pages/`."""
        out = []
        for folder, old in (("src/app/", False), ("app/", False), ("src/pages/", True), ("pages/", True)):
            start = self.path(folder)
            if any(p.startswith(start) and (_CODE.search(p) if old else _ROUTE.search(p)) for p in self.files):
                out.append((start, old))
        return out

    @cached_property
    def pages(self) -> List[Tuple[Tuple[str, ...], str]]:
        """``(the parts of the address, the file)``. A part that is filled in is ``[x]``, and several are ``[...x]``."""
        out = []
        for start, old in self._folders:
            for path in sorted(self.files):
                inner = path[len(start):] if path.startswith(start) and not _TEST.search(path) else ""
                if old:
                    folder, _, file = inner.rpartition("/")
                    found = _ROUTE_OLD.search(file) if not _AROUND_OLD.search(inner) else None
                    parts = [p for p in folder.split("/") if p] + ([found.group("name")] if found and found.group("name") != "index" else [])
                else:
                    found = _ROUTE.search(inner)
                    parts = [re.sub(r"^(?:\(\.+\))+", "", p) for p in (found.group("folder") if found else "").split("/") if p and not re.match(r"\((?!\.)[^)]*\)$|@", p)]
                if found:
                    out.append((tuple(parts), path))
        return out

    def is_handler(self, page: str) -> bool:
        """Whether code calls it, and nobody opens it."""
        return bool(re.search(r"(?:^|/)route\.[jt]sx?$", page)) or any(old and page.startswith(start + "api/") for start, old in self._folders)

    def around(self, page: str) -> List[str]:
        """The layouts and the like around a page."""
        old = next((start for start, old in self._folders if old and page.startswith(start)), "")
        if old:
            return [p for p in self.files if p.startswith(old) and _AROUND_OLD.search(p[len(old):])]
        folders = {str(p) for p in PurePosixPath(page).parents}
        out = []
        for path in self._special:
            folder = PurePosixPath(path).parent
            slot = next((p.parent for p in [folder, *folder.parents] if p.name.startswith("@")), None)
            if str(folder) in folders or (slot is not None and str(slot) in folders):
                out.append(path)
        return out

    @cached_property
    def _special(self) -> List[str]:
        return sorted(p for start, old in self._folders if not old for p in self.files
                      if p.startswith(start) and not _TEST.search(p) and (_AROUND.search(p) or "/@" in p and _ROUTE.search(p)))

    def opened(self, text: str) -> List[str]:
        """The pages and handlers that an address in the code may mean. ``\\0`` in it stands for anything."""
        if text.startswith("\1"):  # a regular expression
            text = re.sub(r"\\([/.?+-])", r"\1", text[1:])
            text = re.sub(r"\[\^?[^\]]*\][*+]?|\\[dws][*+]?|\([^()]*\)[?*+]?|\.[*+]", "\0", text).replace("^", "").replace("$", "")
            text = text[text.index("/"):] if "/" in text else ""
        started = text.startswith("\0/")  # `${BASE}/bills`: a site, or a page above it
        text = re.sub(r"^(?:https?://(?:localhost|127\.0\.0\.1|\0)(?::[\d\0]+)?|\*\*|\0|\.)(?=/)", "", text)
        address = re.split(r"[?#]", text, maxsplit=1)[0]
        if not address.startswith("/") or address.startswith("//") or re.search(r"\s", address):
            return []
        unfinished = address.endswith("/") and address != "/"  # `"/clients/" + id`
        parts = [p for p in address.split("/") if p] + (["\0"] if unfinished else [])
        if parts and not any(p.strip("\0") for p in parts):
            return []
        fits = self._fitting(parts)
        if unfinished:
            return [page for _, page in fits + self._fitting(parts[:-1])]
        best = max((score for score, _ in fits), default=None)
        out = [page for score, page in fits if score == best or "\0" in address]
        if started and any("\0" not in part for part in parts):
            out += [page for given, page in self.pages if len(given) > len(parts) and page not in out
                    and all(a == b for a, b in zip(given[-len(parts):], parts) if "\0" not in b)]
        # The app may add the visitor's language to it.
        return out + [page for score, page in self._fitting(parts, True) if page not in out]

    def _fitting(self, parts: Sequence[str], spoken: bool = False) -> List[Tuple[Tuple[int, ...], str]]:
        return [(score, page) for page_parts, page in self.pages if not spoken or (page_parts and _LANGUAGE.search(page_parts[0]))
                for score in [_fits(page_parts[1:] if spoken else page_parts, parts)] if score is not None]

    # -- the graph ---------------------------------------------------------------------------------

    def _next(self, node: Node, by: str) -> Set[Tuple[Node, str]]:
        path, name = node
        out: Set[Tuple[Node, str]] = set()

        def lead(files: Iterable[str], theirs: str = ALL, by: str = by) -> bool:
            before = len(out)
            out.update(((file, theirs if _CODE.search(file) else ALL), by) for file in files if file != path)
            return len(out) > before

        if re.search(r"\.mdx?$", path):
            for each in re.findall(r"^\s*(?:import|export)\b[^\"']*[\"']([^\"']+)[\"']", self.text(path), re.M):
                lead(self.find(each, path))
            return out
        if _STYLE.search(path):
            text = self.text(path)
            for each in re.findall(r"@(?:import|use|forward|reference|config|plugin)\s+(?:url\()?[\"']([^\"']+)|\bfrom\s+[\"']([^\"']+)[\"']", text):
                given = each[0] or each[1]
                _ = lead(self.find(given, path)) or lead(self.find("./" + given, path))
            for each in re.findall(r"url\([\"']?([^\"')?#]+)", text):
                lead(self._served(each) if each.startswith("/") else self.find("./" + each, path))
            return out
        module = self.module(path)
        if name:
            out.add(((path, ""), by))
        if name == ALL:
            out |= {((path, each), by) for each in module.names}
            for each in module.passed_on:
                self._pass_on(path, each, lead)
            for origin in module.stars:
                lead(self.find(origin, path))
            return out
        given = module.names.get(name)
        if given is None:
            self._pass_on(path, name, lead)
            return out
        for word in given.words:
            if word in module.names and word != name:
                out.add(((path, word), by))
            elif word in module.imports:
                origin, theirs = module.imports[word]
                lead(self.find(origin, path), theirs)
        for text in given.strings:
            if "/" in text and not text.startswith(("/", "\1", "\0")) and not re.search(r"\s", text):
                if lead(self.find(text, path) or self._file(self.path(text))):
                    continue
            if text.startswith("/"):
                lead(self._served(text))
            if by != IMPORT and "/" in text:
                for page in self.opened(text):
                    if by == SPEC or self.is_handler(page):
                        lead([page, *(self.around(page) if not self.is_handler(page) else [])], ALL, PAGE)
        return out

    def _served(self, address: str) -> List[str]:
        """The files in `public/` that an address means."""
        return self._file(self.path("public" + address)) if address.strip("/\0") else []

    def _pass_on(self, path: str, name: str, lead: Any) -> None:
        module = self.module(path)
        found = module.passed_on.get(name) or module.imports.get(name)  # `import { a } from "./a"; export { a }`
        for origin, theirs in [found] if found else [(origin, name) for origin in module.stars]:
            lead(self.find(origin, path), theirs)

    def reach(self, starts: Iterable[Node], by: str) -> Dict[str, Set[str]]:
        """``{file: the names in it}`` for all that these lead to."""
        seen: Set[Tuple[Node, str]] = set()
        waiting = [(node, by) for node in starts]
        while waiting:
            each = waiting.pop()
            if each in seen:
                continue
            seen.add(each)
            if each not in self._led:
                self._led[each] = frozenset(self._next(*each))
            waiting += self._led[each] - seen
        out: Dict[str, Set[str]] = {}
        for (path, name), _ in seen:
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
        found = set(self.reach([(p, ALL) for p in [*(p for p in self.files if self.is_config(p)), *self.starters[0]]], IMPORT))
        for path in list(found):  # `"node e2e/server.mjs --port 1"`
            found |= {p for word in self._words(path) if "/" in word and "\0" not in word
                      for p in self._file(self.path(word)) if not any(p.startswith(start) for start, _ in self._folders)}
        return found | set(self.reach([(p, ALL) for p in found if _CODE.search(p)], IMPORT))

    @cached_property
    def _app(self) -> Dict[str, Set[str]]:
        """All that any page leads to."""
        return self.reach([(p, ALL) for _, page in self.pages for p in [page, *self.around(page)]] + self._in_front, PAGE)

    @cached_property
    def _in_front(self) -> List[Node]:
        return [(p, ALL) for p in self.files if self.is_inside(p) and _ALWAYS.search(self.inner(p))]

    def need(self, specs: Sequence[str], texts: Mapping[str, Tuple[str, str]]) -> Tuple[Dict[str, str], str]:
        """``({spec: why}, the reason to run them all)`` for files with these texts before and after."""
        changed: Dict[str, Set[str]] = {}
        for path, (before, after) in texts.items():
            folder, _, name = path.rpartition("/")
            homes = (self.root, self.suite)
            if name in _LOCKS or (name == "package.json" and folder in homes):
                if not any(not folder or home == folder or home.startswith(folder + "/") for home in homes):  # a workspace's is in a folder above
                    continue
                packages = _packages(before, after) if name in ("package.json", "package-lock.json") else None
                using = self._using(packages) if packages is not None else None
                if using is None:
                    return {}, f"{path} changed"
                for place, names in using.items():
                    changed.setdefault(place, set()).update(names)
            elif path in self._set_up or self.is_config(path):
                return {}, f"{path} changed"
            else:
                names = self.changed(path, before, after)
                if names:
                    changed.setdefault(path, set()).update(names)
        if not self.pages:
            first = next((p for p in changed if p not in specs and (_CODE.search(p) or _STYLE.search(p) or _SHOWN.search(p)) and not _TEST.search(p)), "")
            if first:
                return {}, f"nothing says which pages {first} is part of"
        before_all = [p for p in self.files if p in self._config_strings or (_BEFORE.search(p) and any(p.startswith(posixpath.dirname(s) + "/") or posixpath.dirname(s).startswith(posixpath.dirname(p)) for s in specs))]
        for starts, by, why in ((self._in_front, IMPORT, "runs in front of every page"), ([(p, ALL) for p in before_all], SPEC, "is part of what every spec starts with")):
            first = self._hit(self.reach(starts, by), changed)
            if first:
                return {}, f"{first} {why}"
        out: Dict[str, str] = {}
        met: Set[str] = set()
        pages = {page for _, page in self.pages if not self.is_handler(page)}
        for spec in specs:
            reached = self.reach([(spec, ALL)], SPEC)
            met.update(reached)
            path = self._hit(reached, changed)
            if path:
                out[spec] = "changed" if spec in changed else f"opens a page that {path} is part of"
            elif not pages & set(reached) and pages:
                path = self._hit(self._app, changed)
                if path:
                    out[spec] = f"names no page that is known, and {path} is part of one"
        unknown = next((p for p in sorted(changed) if p not in met and p not in self._app and self._is_named(p)), "")
        return ({}, f"{unknown} changed, and nothing says which pages it is part of") if unknown else (out, "")

    @cached_property
    def _config_strings(self) -> Set[str]:
        """What `globalSetup` and `globalTeardown` name."""
        out: Set[str] = set()
        for path in self.files:
            if self._is_suites(path):
                for given in re.findall(r"\bglobal(?:Setup|Teardown)\s*:[^\"'`\n]*[\"'`]([^\"'`]+)", self.text(path)):
                    out.update(self.find(given if given.startswith(".") else "./" + given, path))
        return out

    def _is_named(self, path: str) -> bool:
        """Whether the app may use a file that no page was found to lead to: some code of it names the file, or the folder of a file that is no code."""
        if _TEST.search(path):
            return False
        file = PurePosixPath(path)
        stem = file.name.partition(".")[0].lstrip("_")
        if _CODE.search(path) or _STYLE.search(path):
            return (file.parent.name if stem == "index" else stem) in self._unfound or file.name in self._unfound
        if file.name in self._said:
            return True
        near = stem in self._said or file.parent.name in self._said
        return near and (file.parent.parent.name in self._said or any(file.suffix and each.endswith(file.suffix) for each in self._said))

    @cached_property
    def _said(self) -> Set[str]:
        """The parts of every path in the app's code, and every word on its own: `path.join("content", "a.json")`."""
        return {part for path in self._app for name in self.module(path).names.values() for text in name.strings if not re.search(r"\s", text)
                for part in re.split(r"[/\0]", text)}

    @cached_property
    def _unfound(self) -> Set[str]:
        """The parts of what the app's code imports from the repository, where nothing was found."""
        out: Set[str] = set()
        for path in self._app:
            module = self.module(path)
            given = {origin for origin, _ in [*module.imports.values(), *module.passed_on.values()]} | set(module.stars)
            given |= {text for name in module.names.values() for text in name.strings if text.startswith(("./", "../")) and not re.search(r"\s", text)}
            for origin in given:
                if (origin.startswith(".") or any(name and origin.startswith(name) for name, _ in self._aliases(path))) and not self.find(origin, path):
                    out.update(re.split(r"[/\0]", origin))
        return out

    @staticmethod
    def _hit(reached: Mapping[str, Set[str]], changed: Mapping[str, Set[str]]) -> str:
        """The first changed file that is reached, where it changed."""
        return next((p for p, names in sorted(changed.items()) if p in reached and (ALL in names or ALL in reached[p] or names & reached[p])), "")

    def _using(self, packages: Set[str]) -> Optional[Dict[str, Set[str]]]:
        """The code that uses these packages. None when one is used without saying so."""
        dev = {name for home in (self.root, self.suite) for data in [edits.from_json(self.text(f"{home}/package.json".lstrip("/")))]
               if isinstance(data, dict) for name in data.get("devDependencies") or ()}
        config = "\n".join(self.text(p) for p in self._set_up if _CODE.search(p))
        out: Dict[str, Set[str]] = {}
        for package in packages:
            if package in _EVERYWHERE or _BUILDS.search(package) or re.search(rf"[\"']{re.escape(package)}[\"'/]", config):
                return None
            users = {}
            for path in self.files:
                if _CODE.search(path):
                    ours = {word for word, (origin, _) in self.module(path).imports.items() if origin == package or origin.startswith(package + "/")}
                    names = {name for name, given in self.module(path).names.items() if ours & given.words or any(t == package or t.startswith(package + "/") for t in given.strings)}
                    names |= {name for name, (origin, _) in self.module(path).passed_on.items() if origin == package or origin.startswith(package + "/")}
                    users.update({path: names} if names else {})
                elif _STYLE.search(path) and re.search(rf"[\"'~]{re.escape(package)}[\"'/]", self.text(path)):
                    users[path] = {ALL}
            if not users and package not in dev and not package.startswith("@types/"):
                return None
            for path, names in users.items():
                out.setdefault(path, set()).update(names)
        return out


_LOCKS = frozenset(("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb"))


def _by_name(script: str) -> Pattern[str]:
    """A call of a script in package.json."""
    return re.compile(rf"\b(?:npm|pnpm|yarn|bun)\b[^\n;&|]*\s{re.escape(script)}(?![\w:.-])")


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
            ours = "node_modules/" not in path  # the repository's own package.json, or a workspace's
            for name in {k for key in ("dependencies", "optionalDependencies", "peerDependencies", *(("devDependencies",) if ours else ())) for k in entry.get(key) or ()}:
                needs.setdefault(_installed(here, path, name), set()).add(f"\0{name}" if ours else path)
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
