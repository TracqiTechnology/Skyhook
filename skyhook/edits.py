"""What an edit to a file amounts to for a build or a test.

A release number, a comment or a newer `actions/checkout` changes a file that sets a project up, and
nothing that any test can see. So the two versions of a file are compared by what they say, not as
text. What can't be read counts as changed.
"""
from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Pattern, Sequence, Set, Tuple

from . import grammars
from .scanner import SOURCE_EXTENSIONS

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

_HASH = re.compile(r"\.(?:ya?ml|toml|py|properties|rb|sh|cfg|ini|exs?|lock)$|(?:^|/)(?:requirements[\w.-]*\.txt|\.tool-versions|\.npmrc)$")
_SLASH = re.compile(r"\.(?:kts?|go|java|groovy|gradle|scala|swift|[cm]?[jt]sx?|xcconfig|pbxproj|mm?|h)$")
#: Comments that a compiler or a tool obeys.
_OBEYED = re.compile(r"^(?:#!|(?://|#)[ \t]*(?:@ts-|type:|eslint|swift-tools-version|-\*-|language=|pragma|noinspection)|//go:|/// <)|@(?:jest|vitest|jsx|vite)[\w-]*")


def is_comment(path: str, line: str) -> bool:
    """Whether a line taken from a file is only a comment."""
    bare = line.strip()
    return bool(_HASH.search(path) and bare.startswith("#")) or bool(_SLASH.search(path) and re.match(r"//|/\*|\*(?:[ /]|$)", bare))


def plain(path: str, text: str) -> List[str]:
    """Its lines without the blank ones and those that are only a comment."""
    hashes, slashes = bool(_HASH.search(path)), bool(_SLASH.search(path))
    out: List[str] = []
    inside = False
    for line in text.splitlines():
        bare = line.strip()
        if inside:
            inside = "*/" not in bare
            if inside or bare.endswith("*/"):
                continue
            bare = bare.partition("*/")[2].strip()
        if slashes and bare.startswith("/*"):
            if "*/" not in bare:
                inside = True
                continue
            if bare.endswith("*/") and bare.count("*/") == 1:
                continue
        comment = (hashes and bare.startswith("#")) or (slashes and bare.startswith("//"))
        if bare and (not comment or _OBEYED.search(bare)):
            out.append(line.rstrip())
    return text.splitlines() if inside else out  # no comment after all: nothing ended it


def same_code(path: str, before: str, after: str) -> bool:
    """Whether two versions of a code file differ in no more than comments and layout."""
    if not before or not after or (path.endswith(".go") and re.search(r'^import "C"', after, re.M)):  # there a comment is C code
        return before == after
    old = _leaves(path, before)
    return before == after or (old is not None and old == _leaves(path, after))


def _leaves(path: str, text: str) -> Optional[List[Tuple[int, str, bytes]]]:
    """How the code reads to its compiler: each word, how deep it is nested, in what. None when it can't be parsed."""
    parser = grammars.get_parser(SOURCE_EXTENSIONS.get(PurePosixPath(path).suffix.lower(), ""), PurePosixPath(path).suffix.lower())
    source = text.encode("utf-8", "replace")
    root = parser.parse(source).root_node if parser else None
    if root is None or root.has_error:
        return None
    out: List[Tuple[int, str, bytes]] = []
    waiting = [(root, 0)]
    expected = -2  # the last line of what a Go example is to print
    while waiting:
        node, depth = waiting.pop()
        if "comment" in node.type:
            comment = node.text.decode("utf-8", "replace")
            listed = path.endswith("_test.go") and (re.match(r"//\s*(?:unordered )?output:", comment, re.I) or node.start_point[0] == expected + 1)
            if listed:
                expected = node.start_point[0]
            elif not _OBEYED.search(comment):
                continue
        out.append((depth, node.type, b"" if node.child_count else node.text))
        # Text that no child stands for: in a string, what is around an escape.
        ends = [node.start_byte, *(child.end_byte for child in node.children)]
        between = [source[a:b] for a, b in zip(ends, [*(child.start_byte for child in node.children), node.end_byte])] if node.child_count else []
        if not _STRING.search(node.type):
            between = [text.strip() for text in between]
        out.extend((depth + 1, str(i), text) for i, text in enumerate(between) if text)
        waiting.extend((child, depth + 1) for child in reversed(node.children))
    return out


_STRING = re.compile(r"string|template|quoted|sigil|heredoc|regex|char|content|literal")


def same_but_version(path: str, before: str, after: str) -> bool:
    """Whether all that is new in a Python module is the version it gives itself."""
    if not path.endswith(".py") or not before or not after or not _DUNDER.search(before):
        return False
    return same_code(path, _DUNDER.sub("", before), _DUNDER.sub("", after))


_DUNDER = re.compile(r"^__version__(?:\s*:\s*str)?\s*=\s*(?:\"[^\"\n]*\"|'[^'\n]*')[ \t]*(?:#.*)?$", re.M)


def from_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def from_toml(text: str) -> Any:
    try:
        return tomllib.loads(text)
    except ValueError:
        return None


# --- CI workflows ---------------------------------------------------------------------------------

_KEY = re.compile(r"""^(?:"([^"]+)"|'([^']+)'|([^\s#'"\[{&*!|>%@`-][^:#]*?|-[^\s:#][^:#]*?|<<))[ ]*:(?:[ ]+(.*)|)$""")


class _Unread(Exception):
    pass


def _yaml(text: str) -> Any:
    """The part of YAML that workflows are written in: maps, lists, block strings. A value in flow
    style stays a string. Raises when a line fits none of that."""
    lines = [(len(raw) - len(raw.lstrip(" ")), raw.strip(), raw) for raw in text.splitlines()]
    if any("\t" in raw[:indent + 1] for indent, _, raw in lines):
        raise _Unread
    value, rest = _node(lines, 0, 0)
    if _next(lines, rest) < len(lines):
        raise _Unread
    return value


def _next(lines: Sequence[Tuple[int, str, str]], at: int) -> int:
    while at < len(lines) and (not lines[at][1] or lines[at][1].startswith("#") or lines[at][1] == "---"):
        at += 1
    return at


def _node(lines: List[Tuple[int, str, str]], at: int, least: int) -> Tuple[Any, int]:
    at = _next(lines, at)
    if at >= len(lines) or lines[at][0] < least:
        return None, at
    indent, bare, raw = lines[at]
    if bare == "-" or bare.startswith("- "):
        items: List[Any] = []
        while at < len(lines) and lines[at][0] == indent and (lines[at][1] == "-" or lines[at][1].startswith("- ")):
            inner = lines[at][1][1:].lstrip()
            if inner and not inner.startswith("#"):
                shift = indent + len(lines[at][1]) - len(inner)
                lines[at] = (shift, inner, " " * shift + inner)
                value, at = _node(lines, at, shift) if _KEY.match(_uncommented(inner)) else _scalar(lines, at, inner, indent)
            else:
                value, at = _node(lines, at + 1, indent + 1)
            items.append(value)
            at = _next(lines, at)
        return items, at
    if not _KEY.match(_uncommented(bare)):  # a value of its own line, or several: `needs:`, and `[a, b]` below it
        whole: List[str] = []
        while at < len(lines) and (lines[at][0] >= indent or not lines[at][1]):
            if lines[at][1] and not lines[at][1].startswith("#"):
                if lines[at][0] == indent and _KEY.match(_uncommented(lines[at][1])) and bare[0] not in "[{":
                    raise _Unread
                whole.append(_uncommented(lines[at][1]))
            at += 1
        return " ".join(whole), at
    found: Dict[str, Any] = {}
    while at < len(lines) and lines[at][0] == indent:
        match = _KEY.match(_uncommented(lines[at][1]))
        if not match:
            raise _Unread
        key = next(g for g in match.groups()[:3] if g is not None)
        if match.group(4):
            found[key], at = _scalar(lines, at, match.group(4), indent)
        else:
            below = _next(lines, at + 1)
            listed = below < len(lines) and lines[below][0] == indent and lines[below][1].startswith("-")
            found[key], at = _node(lines, at + 1, indent if listed else indent + 1)
        at = _next(lines, at)
    if at < len(lines) and lines[at][0] > indent:
        raise _Unread
    return found, at


def _uncommented(value: str) -> str:
    return re.sub(r"[ \t]+#.*$", "", value) if not re.search(r"[\"'][^\"']* #", value) else value


def _scalar(lines: Sequence[Tuple[int, str, str]], at: int, value: str, indent: int) -> Tuple[Any, int]:
    if re.match(r"[|>][+-]?\d?[+-]?(?:\s+#.*)?$", value):
        block: List[str] = []
        at += 1
        while at < len(lines) and (not lines[at][1] or lines[at][0] > indent):
            if lines[at][1] and (not lines[at][1].startswith("#") or _OBEYED.match(lines[at][1])):
                block.append(lines[at][2])
            at += 1
        return block, at
    whole = [_uncommented(value)]
    at += 1
    while at < len(lines) and lines[at][1] and lines[at][0] > indent:  # it goes on in the next lines
        whole.append(_uncommented(lines[at][1]))
        at += 1
    return " ".join(whole), at


#: Actions that put nothing in front of a test, or that this tool is.
_ASIDE = re.compile(r"^(?:actions/(?:cache|upload-artifact|github-script)\b|[\w.-]+/[\w.-]+/(?:tested-tree|affected|last-run|files-changed)\b)", re.I)
_SKYHOOK = re.compile(r"\bskyhook\s+affected\b")
_AFFECTED = re.compile(r"^[\w.-]+/[\w.-]+/affected\b|^\./.*\baffected\b")
_NO_MATTER = {"fetch-depth", "persist-credentials", "token", "all", "base", "cache", "cache-dependency-path", "cache-read-only"}


def _job(job: Any, called: Pattern[str], tool: str, around: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What the tests in a job run on and how they are called. None for a job without any."""
    if not isinstance(job, dict) or not isinstance(job.get("steps"), list):
        return None
    steps: List[Any] = []
    last = 0
    for step in job["steps"]:
        if not isinstance(step, dict):
            raise _Unread
        run, uses = step.get("run"), step.get("uses")
        if run is not None:
            text = "\n".join(run) if isinstance(run, list) else str(run)
            seen: Any = {k: step.get(k) for k in ("env", "working-directory", "shell")}
            seen["run"] = run
            tests = bool(called.search(text) or _SKYHOOK.search(text))
        else:
            name = str(uses or "").strip("\"'").partition("@")[0]
            given = step.get("with")
            # Without `tools` it leaves out what needs a device or a browser.
            tools = (given.get("tools") if isinstance(given, dict) else given) or ("" if re.match(r"android$|playwright\b", tool) else tool)
            tests = bool(_AFFECTED.search(name)) and tool in re.split(r"[\s,\"'\[\]]+", str(tools))
            if isinstance(given, dict):
                given = {k: v for k, v in given.items() if k not in _NO_MATTER} or None
            seen = None if _ASIDE.search(name) and not (_AFFECTED.search(name) and given) else {"uses": name, "with": given, "env": step.get("env")}
        if seen is not None:
            steps.append(seen)
        if tests:
            last = len(steps) or -1
    if not last:
        return None
    strategy = job.get("strategy")
    return {**around, **{k: job.get(k) for k in ("runs-on", "container", "services", "env", "defaults")},
            "matrix": strategy.get("matrix") if isinstance(strategy, dict) else strategy, "steps": steps[:max(last, 0)], "job env": job.get("env")}


def _on_a_change(on: Any) -> bool:
    """Whether a workflow starts when code changes, and not only by hand, by the clock or for a tag."""
    if isinstance(on, dict):
        push = on.get("push")
        if isinstance(push, dict) and push and not {"branches", "branches-ignore", "paths", "paths-ignore"} & set(push):
            on = {k: v for k, v in on.items() if k != "push"}
    return bool(re.search(r"\b(?:push|pull_request|pull_request_target|merge_group|workflow_call)\b", json.dumps(on)))


def _jobs(text: str, called: Pattern[str], tool: str) -> List[Dict[str, Any]]:
    whole = _yaml(text)
    if not isinstance(whole, dict) or not isinstance(whole.get("jobs", whole.get("runs")), dict):
        raise _Unread
    if "jobs" in whole and not _on_a_change(whole.get("on")):
        return []
    around = {f"every {k}": whole.get(k) for k in ("env", "defaults")}
    jobs = whole["jobs"].values() if "jobs" in whole else [whole["runs"]]
    return [seen for seen in (_job(job, called, tool, around) for job in jobs) if seen]


def workflow_alters(path: str, before: str, after: str, called: Pattern[str], tool: str) -> bool:
    """Whether an edited workflow runs a tool's tests on something else, or in another way."""
    if not after or not (called.search(after) or _SKYHOOK.search(after) or re.search(r"/affected@", after)) or plain(path, before) == plain(path, after):
        return False
    try:
        now = _jobs(after, called, tool)
        old = _jobs(before, called, tool) if before else []
    except _Unread:
        return bool(called.search(after))
    return any(job not in old for job in now)


def before_tests(text: str, called: Pattern[str], tool: str) -> List[str]:
    """What a workflow's jobs do up to their last test, one text for each job that runs this tool's."""
    try:
        return ["\n".join(_strings(job["steps"])) for job in _jobs(text, called, tool)]
    except _Unread:
        return []


def _strings(value: Any) -> List[str]:
    if isinstance(value, dict):
        return [s for each in value.values() for s in _strings(each)]
    if isinstance(value, list):
        return [s for each in value for s in _strings(each)]
    return [str(value)] if value is not None else []


def action_alters(before: str, after: str) -> bool:
    """Whether the steps of an edited local action do something else."""
    try:
        old, new = ([_job(whole["runs"], re.compile(""), "", {}) or whole["runs"] for whole in [_yaml(text)]] for text in (before, after))
    except (_Unread, KeyError, TypeError):
        return True
    return old != new


# --- Data ----------------------------------------------------------------------------------------

_RES = re.compile(r"(?:^|/)res/([a-z]+)(?:-[\w-]+)?/([\w.]+?)(?:\.9)?\.\w+$")
_ENTRY = re.compile(r"<(string-array|integer-array|array|string|plurals|color|dimen|bool|integer|style|item|declare-styleable|attr)\b[^>]*?\bname=\"([^\"]+)\"[^>]*?(?:/>|>.*?</\1>)", re.S)
_TABLE = re.compile(r"\b(?:(?:create|alter|drop)\s+(?:unlogged\s+|temporary\s+|temp\s+)?(?:table|(?:materialized\s+)?view)(?:\s+if\s+(?:not\s+)?exists)?(?:\s+only)?"
                    r"|insert\s+into|delete\s+from|update(?:\s+only)?|truncate(?:\s+table)?|references|\bon(?:\s+only)?|join|from)\s+(?:\"?\w+\"?\.)?\"?([a-z_]\w{2,})\"?", re.I)
_SQL_WORDS = frozenset("select set delete update insert the conflict only cascade restrict values where table each row do not null exists lateral unnest generate_series jsonb_array_elements information_schema".split())


def resources(path: str, before: str, after: str) -> Optional[List[str]]:
    """What code calls the parts of an Android resource file that an edit changed. None for any other file."""
    found = _RES.search(path)
    if not found:
        return None
    kind, name = found.groups()
    if kind != "values":
        return [f"R.{kind}.{name}"]
    before, after = (re.sub(r"\s+", " ", re.sub(r"<!--.*?-->", "", text, flags=re.S)).strip() for text in (before, after))
    old, new = ({(tag, entry): whole.group() for whole in _ENTRY.finditer(text) for tag, entry in [whole.groups()]} for text in (before, after))
    tags = {"string-array": "array", "integer-array": "array", "declare-styleable": "styleable"}
    changed = [key for key in sorted(old.keys() | new.keys()) if old.get(key) != new.get(key)]
    if not changed and before != after:
        return None
    return [f"R.{tags.get(tag, tag)}.{re.sub(r'[.-]', '_', entry)}" for tag, entry in changed]


def tables(text: str) -> Set[str]:
    """The tables and views that SQL touches."""
    code = re.sub(r"--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'", " ", text, flags=re.S)
    return {name.lower() for name in _TABLE.findall(code)} - _SQL_WORDS


# --- Gradle ---------------------------------------------------------------------------------------

_OWN_BLOCKS = re.compile(r"^(?:allprojects|subprojects|android|defaultConfig|cocoapods|kotlin|publishing|configure\b.*)$")
_OWN_VERSION = re.compile(r"^version(?:Name|Code)?\s*(?:=\s*|\s+)(?:\"[^\"$]*\"|'[^']*'|\d+)$")
_BUILD_ONLY = re.compile(r"^(?:org\.gradle\.(?:jvmargs|parallel|caching|daemon|workers\.max|configureondemand|vfs\.watch|logging\.|warning\.|console|priority|configuration-cache)"
                         r"|kotlin\.(?:daemon\.|incremental|build\.report))")


def properties(text: str) -> Dict[str, str]:
    pairs = (line.partition("=") for line in plain("a.properties", text))
    return {key.strip(): value.strip() for key, _, value in pairs if not _BUILD_ONLY.match(key.strip())}


def statements(text: str) -> List[str]:
    """A build script's statements at the top, without comments, imports and the project's own version."""
    out: List[str] = []
    blocks: List[str] = []
    current: List[str] = []
    for line in plain("a.kts", text):
        bare = line.strip()
        code = re.sub(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'", '""', bare).partition("//")[0]
        if not (_OWN_VERSION.match(bare) and all(_OWN_BLOCKS.match(b) for b in blocks)) and not (not blocks and bare.startswith("import ")):
            current.append(bare)
        for sign in re.finditer(r"[{}()]", code):
            if sign.group() in "{(":
                blocks.append(code[:sign.start()].strip().rpartition("{")[2].strip() if sign.group() == "{" else "(")
            elif blocks:
                blocks.pop()
        if not blocks and current:
            out.append("\n".join(current))
            current = []
    if current:
        out.append("\n".join(current))
    return out


_TASK = re.compile(r"^(?:val\s+(\w+)\s+by\s+tasks\.(?:registering|creating)\b|(?:val\s+\w+\s*=\s*)?tasks\.(?:register|create)(?:<[\w.]+>)?\(\s*[\"']([\w-]+)[\"']|task\s+(\w+)\b)")
_KIND = re.compile(r"^(?:@[\w.]+(?:\([^)]*\))?\s*)*(?:(?:private|internal|abstract|open|public)\s+)*(?:class|fun|interface|object)\s+(\w+)")
_TEST_TASK = re.compile(r"^task\s+\w+\s*\([^)\n]*\btype:\s*[\w.]*Test\b|^(?:val\s+\w+\s*(?:=|by)\s*)?tasks\.(?:register|create|registering|creating)\w*\s*(?:<[\w.]*Test[\w.]*>|\([^)\n]*\bTest(?:::class|\b))")
_FOR_TESTS = re.compile(r"test|compile|process|generate|resources|sourceSets|classes|preBuild|assets|jar\b", re.I)


def script_alters(before: str, after: str) -> bool:
    """Whether an edited build script changes how code is compiled or tested. A task that only the
    likes of `check` depend on doesn't, nor a plugin that is made available and not applied."""
    old, new = statements(before), statements(after)
    edited = [s for s in old if s not in new] + [s for s in new if s not in old]
    names: Set[str] = set()
    code: Set[str] = set()  # those of them that are functions or classes, and not tasks
    for statement in edited:
        if _PLUGINS.match(statement):
            if _plugins_alter(old, new):
                return True
        elif _TEST_TASK.match(statement):
            return True
        elif _declares(statement):
            names.add(_declares(statement))
            code.update([_declares(statement)] if not _TASK.match(statement) else [])
        else:
            return True
    others = [s for s in dict.fromkeys([*old, *new]) if s not in edited]
    while names:  # what uses these: a task may use a class, and something else that task
        using = re.compile(r"\b(?:" + "|".join(map(re.escape, sorted(names))) + r")\b")
        found = [s for s in others if using.search(s)]
        for statement in found:
            if not _declares(statement) and (_FOR_TESTS.search(using.sub("", statement)) or (
                    not statement.startswith("tasks") and any(re.search(rf"\b{re.escape(name)}\b", statement) for name in code))):
                return True
        code = {_declares(s) for s in found if not _TASK.match(s)}
        others = [s for s in others if s not in found]
        names = {_declares(s) for s in found} - {""}
    return False


def _declares(statement: str) -> str:
    """The name of the task, class or function that is all a statement declares."""
    match = _TASK.match(statement) or _KIND.match(statement)
    return next(g for g in match.groups() if g) if match else ""


_PLUGINS = re.compile(r"plugins\s*\{")


def _plugins_alter(old: Sequence[str], new: Sequence[str]) -> bool:
    def entries(found: Sequence[str]) -> Dict[str, str]:
        lines = [line.strip() for s in found if _PLUGINS.match(s) for line in re.sub(r"^plugins\s*\{|\}$", "", s).split("\n") if line.strip()]
        return {(re.search(r"\(\s*([^)\s]+)\s*\)", line) or re.search(r"(\S+)", line)).group(1): line for line in lines}  # type: ignore[union-attr]

    before, after = entries(old), entries(new)
    for name in before.keys() | after.keys():
        lines = [line for line in (before.get(name), after.get(name)) if line]
        # One that is new and only made available changes nothing until a module applies it.
        if before.get(name) != after.get(name) and (name in before or not lines[0].endswith("apply false")):
            return True
    return False


def modules_added(before: str, after: str) -> Optional[Set[str]]:
    """The modules a settings file newly includes, as folders. None when it changes anything else."""
    rest = [[s for s in statements(text) if not _INCLUDES.match(s)] for text in (before, after)]
    old, new = _included(before), _included(after)
    return new - old if rest[0] == rest[1] and old <= new else None


_INCLUDES = re.compile(r"include\b(?!Build)")


def _included(text: str) -> Set[str]:
    return {name.strip(":").replace(":", "/") for s in statements(text) if _INCLUDES.match(s) for name in re.findall(r"[\"']([^\"']+)[\"']", s)}


def catalog(text: str) -> Dict[Tuple[str, str], str]:
    """A version catalog's entries: ``{(section, alias): value}``."""
    out: Dict[Tuple[str, str], str] = {}
    section = key = ""
    own = False
    for line in plain("a.toml", text):
        bare = line.strip()
        header = re.match(r"\[([\w.-]+)\]$", bare)
        entry = re.match(r"\"?([\w.-]+)\"?\s*=\s*(.*)$", bare)
        if header:
            section, _, key = header.group(1).partition(".")  # [libraries.name] is one entry's table
            own = bool(key)
            if own:
                out[section, key] = ""
        elif entry and own:
            out[section, key] += " " + bare
        elif entry and (not key or out[section, key].count("[") <= out[section, key].count("]")):
            key = entry.group(1)
            out[section, key] = entry.group(2)
        elif key:
            out[section, key] += " " + bare
    return out


_ACCESS = {"versions": "versions.", "libraries": "", "bundles": "bundles.", "plugins": "plugins."}


def catalog_uses(name: str, before: str, after: str) -> Tuple[Optional[Pattern[str]], Optional[Pattern[str]]]:
    """How build scripts write the entries that changed, and those among them that were there before.
    An entry changes with the version it refers to, and a bundle with what is in it."""
    old, new = catalog(before), catalog(after)
    changed = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
    for section, field in (("libraries", "version"), ("plugins", "version")):
        for key in [k for k in old.keys() | new.keys() if k[0] == section]:
            refs = set(re.findall(rf"{field}\.ref\s*=\s*[\"']([^\"']+)[\"']", old.get(key, "") + new.get(key, "")))
            if any(("versions", ref) in changed for ref in refs):
                changed.add(key)
    for key in [k for k in old.keys() | new.keys() if k[0] == "bundles"]:
        if any(("libraries", alias) in changed for alias in re.findall(r"[\"']([^\"']+)[\"']", old.get(key, "") + new.get(key, ""))):
            changed.add(key)

    def written(keys: Iterable[Tuple[str, str]]) -> Optional[Pattern[str]]:
        dotted = [re.escape(_ACCESS[s] + re.sub(r"[-_.]", ".", alias)) for s, alias in keys if s in _ACCESS]
        quoted = [re.escape(alias) for s, alias in keys if s in _ACCESS]
        return re.compile(rf"\b{re.escape(name)}\.(?:{'|'.join(sorted(dotted))})(?!\w)|\bfind(?:Library|Version|Bundle|Plugin)\(\s*[\"'](?:{'|'.join(sorted(quoted))})[\"']") if dotted else None

    return written(changed), written(key for key in changed if key in old)


# --- Test plans -----------------------------------------------------------------------------------

def pins(before: str, after: str) -> Optional[Set[str]]:
    """The dependencies whose version changed in a Package.resolved. None when it can't be read."""
    read = [from_json(text) for text in (before, after)]
    if not all(isinstance(r, dict) and isinstance(r.get("pins"), list) for r in read):
        return None
    old, new = ({str(pin.get("identity")): pin for pin in r["pins"]} for r in read)
    return {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}


_LIMITS = {"defaultTestExecutionTimeAllowance", "maximumTestExecutionTimeAllowance", "testTimeoutsEnabled", "testRepetitionMode", "maximumTestRepetitions"}


def plan_tests(before: str, after: str) -> Optional[Set[str]]:
    """The test classes an Xcode test plan newly runs or leaves out. None when it changes more."""
    named: List[Set[str]] = [set(), set()]

    def rest(value: Any, names: Set[str]) -> Any:
        if isinstance(value, list):
            return [rest(v, names) for v in value]
        if not isinstance(value, dict):
            return value
        for key in ("skippedTests", "selectedTests"):
            listed = value.get(key) or ()
            suites = listed.get("suites") or () if isinstance(listed, dict) else ()
            names.update(f"{key} {name}" for name in listed if isinstance(name, str) and not isinstance(listed, dict))
            names.update(f"{key} {suite['name']} {json.dumps(suite, sort_keys=True)}" for suite in suites if isinstance(suite, dict) and "name" in suite)
        return {k: {name: v[name] for name in v if name != "suites"} if k in ("skippedTests", "selectedTests") else rest(v, names)
                for k, v in value.items() if k not in _LIMITS and (k not in ("skippedTests", "selectedTests") or isinstance(v, dict))}

    old, new = from_json(before), from_json(after)
    if old is None or new is None or rest(old, named[0]) != rest(new, named[1]):
        return None
    return {re.split(r"[ /]", name)[1] for name in named[0] ^ named[1]}
