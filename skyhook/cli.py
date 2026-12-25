from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from .artifacts import check_outputs, load_existing_map, output_dir, outputs_would_change, write_outputs, write_route
from .config import load_config
from .footprint import NEXT_FILES, WIDE_FILES
from .buildtools import TOOLS
from .model import ModelError
from .profiles import DEFAULT_PROFILE, profile_names
from .scanner import scan_repo
from .schema import canonical_json, validate_map


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            return cmd_init(args)
        if args.command == "check":
            return cmd_check(args)
        if args.command == "route":
            return cmd_route(args)
        if args.command == "graph":
            return cmd_graph(args)
        if args.command == "mcp":
            return cmd_mcp(args)
        if args.command == "bench":
            return cmd_bench(args)
        if args.command == "wire":
            return cmd_wire(args)
        if args.command == "impact":
            return cmd_impact(args)
        if args.command == "affected":
            return cmd_affected(args)
        if args.command == "hook":
            return cmd_hook(args)
    except KeyboardInterrupt:
        print("skyhook: interrupted", file=sys.stderr)
        return 130
    except (ModelError, ValueError) as exc:
        print(f"skyhook: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"skyhook: {exc}", file=sys.stderr)
        return 2
    parser.print_help(sys.stderr)
    return 2


def _version() -> str:
    """``skyhook 0.16.1 (graph schema 13) (reads graph schema 12 and later)``: a tool that keeps
    maps built by Skyhook reads the schema here to rebuild a map written in another one, and
    keeps reading one in a schema from the second number on with ``--no-rebuild`` meanwhile."""
    from importlib import metadata

    from . import __version__
    from .graphstore import READS_FROM, SCHEMA_VERSION

    try:
        version = metadata.version("skyhook-graph")
    except metadata.PackageNotFoundError:
        version = __version__
    return f"skyhook {version} (graph schema {SCHEMA_VERSION}) (reads graph schema {READS_FROM} and later)"


class _Version(argparse.Action):
    """``--version``, worked out when it is asked for: the package metadata takes longer to read
    than a query takes to answer."""

    def __call__(self, parser, namespace, values, option_string=None):
        print(_version())
        parser.exit()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="skyhook", description="Generate lightweight code and documentation maps for agents.")
    parser.add_argument(
        "--version", action=_Version, nargs=0,
        help="print the version and the graph schema its maps are written in (a map in another schema is rebuilt)",
    )
    sub = parser.add_subparsers(dest="command")

    init = sub.add_parser("init", help="scan a repo and generate Skyhook map artifacts")
    add_common_args(init)
    init.add_argument("--dry-run", action="store_true", help="scan and synthesize without writing files")
    init.add_argument("--export-json", action="store_true", help="also write graph.json, a diffable export of the graph (config: graph.exportJson)")
    init.add_argument("--parse-cache", metavar="DIR",
                      help="keep the parsed source files in DIR and reuse those that have not changed, here or in "
                           "another checkout (default: SKYHOOK_PARSE_CACHE, else none)")

    check = sub.add_parser("check", help="validate Skyhook map artifacts for CI")
    add_common_args(check, provider=False)

    route = sub.add_parser("route", help="create a task-specific route pack from an existing Skyhook map")
    add_common_args(route, provider=False)
    _add_no_rebuild(route)
    _add_no_refresh(route)
    route.add_argument("--task", default=None, help="task or issue text to route")
    route.add_argument("--task-file", default=None, help="file containing task or issue text")
    route.add_argument("--profile", default=DEFAULT_PROFILE, help="route profile: " + ", ".join(profile_names()))
    route.add_argument("--format", choices=["markdown", "json", "brief"], default="markdown",
                       help="output format (brief: the few lines the prompt hook adds to an agent's context)")
    route.add_argument("--save", action="store_true", help="write route artifacts under .skyhook/routes")
    route.add_argument("--wide", nargs="?", type=int, const=WIDE_FILES, default=0, metavar="N",
                       help=f"also list up to N files (default {WIDE_FILES}) a large change such as a refactor "
                            "is likely to touch")
    route.add_argument("--peer", action="append", metavar="NAME=PATH",
                       help="a sibling repository's map (its repo, .skyhook/ or map directory): list the other side "
                            "of the HTTP routes and calls where the task likely lands (repeatable; config: peers)")

    graph = sub.add_parser("graph", help="build or query the AST symbol+call graph")
    gsub = graph.add_subparsers(dest="graph_command")

    gbuild = gsub.add_parser("build", help="build .skyhook/graph.db from source")
    add_common_args(gbuild, provider=False)
    gbuild.add_argument("--full", action="store_true", help="rebuild from scratch (default: incremental)")
    gbuild.add_argument("--export-json", action="store_true", help="also write graph.json, a diffable export of the graph (config: graph.exportJson)")

    gquery = gsub.add_parser("query", help="query the graph")
    add_common_args(gquery, provider=False)
    gquery.add_argument(
        "kind",
        choices=["defs", "callers", "callees", "blast-radius", "exists", "symbols-in-file", "search",
                 "implementations", "supertypes", "consumers", "producers", "unmatched"],
    )
    gquery.add_argument("arg", nargs="?", default=None,
                        help="symbol name, file path, route path, topic:TOPIC, or search text "
                             "(for unmatched: text the topics must contain, optional)")
    gquery.add_argument("--peer", action="append", metavar="NAME=PATH",
                        help="a sibling repository's map, for consumers/producers/unmatched and --in (repeatable; config: peers)")
    gquery.add_argument("--in", dest="sibling", default=None, metavar="NAME",
                        help="ask the map of the sibling repository NAME (a --peer or the config's peers; a part of "
                             "its name will do) instead of this one's")
    gquery.add_argument("--json", action="store_true", help="emit JSON")
    _add_no_rebuild(gquery)
    _add_no_refresh(gquery)
    gquery.add_argument("--depth", type=int, default=3, help="blast-radius depth")
    gquery.add_argument("--strict", action="store_true", help="resolved-only (no candidate matches)")

    gstats = gsub.add_parser("stats", help="graph coverage stats")
    add_common_args(gstats, provider=False)
    gstats.add_argument("--json", action="store_true", help="emit JSON")
    _add_no_rebuild(gstats)
    _add_no_refresh(gstats)

    mcp = sub.add_parser("mcp", help="run the read-only MCP server over the graph")
    add_common_args(mcp, provider=False, repo_default=None)

    bench = sub.add_parser("bench", help="estimate the token reduction of a graph route pack")
    add_common_args(bench, provider=False)
    bench.add_argument("--task", required=True, help="task text to route + measure")
    bench.add_argument("--profile", default="implementation")

    impact = sub.add_parser("impact", help="what your uncommitted change reaches: callers in other files and tests")
    add_common_args(impact, provider=False)
    impact.add_argument("--base", default="HEAD", help="compare the working tree against this ref (default HEAD)")
    _add_no_rebuild(impact)
    impact.add_argument("--json", action="store_true", help="emit JSON")
    impact.add_argument("--next", type=int, default=NEXT_FILES, metavar="N",
                        help=f"list up to N files that usually change with the changed ones (default {NEXT_FILES}, 0 to skip)")
    impact.add_argument("--peer", action="append", metavar="NAME=PATH",
                        help="a sibling repository's map (its repo, .skyhook/ or map directory): list the other side "
                             "of each changed HTTP route or call (repeatable; config: peers)")

    affected = sub.add_parser("affected", help="what to build and which tests to run to verify your change")
    add_common_args(affected, provider=False)
    affected.add_argument("--base", default=None, help="compare with where this work left this ref (default: the default branch)")
    affected.add_argument("--all", action="store_true", help="everything, whatever changed: for a merge queue, or when there is nothing to compare with")
    affected.add_argument("--tested", default=None, metavar="COMMIT", help="a commit or tree this work's tests passed on: leave out what would run on the same code again")
    affected.add_argument("--failed", default=None, metavar="FILE", help="with --tested, the tests that did not pass there, one to a line: they stay")
    affected.add_argument("--json", action="store_true", help="emit JSON")
    affected.add_argument("--run", action="store_true", help="run them; exits with the first failure's code")
    affected.add_argument("--through", default="", metavar="COMMAND", help="with --run, put this before each command: \"nice -n 10\"")
    affected.add_argument("--not-passed", default=None, metavar="FILE",
                          help="with --run, write the tests that did not pass, as --failed takes them; no file when a build failed or some could not run")
    affected.add_argument("--expect", default=None, metavar="FILE", help="write what a JUnit report names for each test, as JSON (skyhook/reports.py reads it)")
    affected.add_argument("--tool", action="append", type=_tool, metavar="TOOL",
                          help=f"only this build tool's part, for a CI job that has just that one set up (repeatable): {', '.join(TOOLS)}, or "
                               "playwright:FILE for the specs of a Playwright configuration with another name")

    hook = sub.add_parser("hook", help="agent hooks (reads the hook payload on stdin)")
    hook.add_argument(
        "event",
        choices=["prompt", "search", "stop"],
        help="prompt: add the route for a coding request to its context; "
        "search: add where the names a code search looked for are defined and used; "
        "stop: block once when a change reaches tests and none ran after the last edit",
    )
    hook.add_argument("--output-dir", default=None,
                      help="search: the directory of the map to answer from (default: this repository's own)")
    hook.add_argument("--told", default=None, metavar="DIR",
                      help="search: where to remember the names a conversation was told of (default: in the git directory)")
    hook.add_argument("--ask", default="skyhook graph query callers", metavar="COMMAND",
                      help="search: the command an answer names for the rest of a long list")

    wire = sub.add_parser("wire", help="register Skyhook with your coding agent(s) and add the query-first protocol")
    add_common_args(wire, provider=False)
    wire.add_argument("--agent", action="append", choices=["claude", "codex", "cursor"],
                      help="target agent (repeatable); default: all detected")
    wire.add_argument("--yes", action="store_true", help="apply without confirmation")
    wire.add_argument("--dry-run", action="store_true", help="preview changes, write nothing")
    wire.add_argument("--mcp", action="store_true",
                      help="Claude Code and Codex: also register the MCP server (hooks alone are the default)")
    return parser


def _tool(given: str) -> str:
    tool, named, config = given.partition(":")
    if tool not in TOOLS or (named and (tool != "playwright" or not config)):
        raise argparse.ArgumentTypeError(f"not one of {', '.join(TOOLS)} or playwright:FILE: {given!r}")
    return given


def add_common_args(
    parser: argparse.ArgumentParser, provider: bool = True, repo_default: Optional[str] = "."
) -> None:
    repo_help = (
        "repository root, default: current directory"
        if repo_default is not None
        else "repository root, default: the git worktree the client started the server for"
    )
    parser.add_argument("--repo", default=repo_default, help=repo_help)
    parser.add_argument("--config", default=None, help="path to .skyhook/config.yaml")
    parser.add_argument("--output-dir", default=None, help="override output directory")
    if provider:
        parser.add_argument(
            "--provider", default=None, help="kept for older scripts: Skyhook never calls a model, so `static` changes nothing"
        )
        parser.add_argument("--max-files", type=int, default=None, help="maximum files to scan")


def cmd_init(args: argparse.Namespace) -> int:
    repo_root, cfg, out_dir = load_runtime(args)
    if args.parse_cache:
        cfg.scan.parse_cache = args.parse_cache
    data, scan = build_map(
        repo_root,
        cfg,
        provider=getattr(args, "provider", None),
        max_files=getattr(args, "max_files", None),
        error_prefix="generated map",
    )
    if getattr(args, "dry_run", False):
        print_report("init", scan, out_dir, wrote=False, would_change=outputs_would_change(out_dir, data))
        return 0
    write_outputs(out_dir, data)
    _build_graph_artifacts(scan, out_dir, export_json=_export_json(args, cfg), scip=cfg.graph.scip)
    _write_integration_config(out_dir)
    print_report("init", scan, out_dir, wrote=True)
    print(
        f"skyhook: wrote {out_dir}/mcp.json. Run `skyhook wire` to register Skyhook with your "
        f"agent (Claude Code, Codex, Cursor) and add the query-first protocol, or point your "
        f"agent at {out_dir}/mcp.json by hand (keep alwaysLoad so the tools connect in time)."
    )
    return 0


def cmd_wire(args: argparse.Namespace) -> int:
    from .wire import build_plan, detect

    repo_root, _cfg, _out_dir = load_runtime(args)
    home = Path.home()
    agents = args.agent or detect(repo_root, home)
    if not agents:
        print(
            "skyhook wire: no supported agent detected (Claude Code, Codex, Cursor). "
            "Use --agent to force one.",
            file=sys.stderr,
        )
        return 0

    actions = build_plan(repo_root, agents, home=home, mcp=getattr(args, "mcp", False))
    print("skyhook wire will make these changes (project scope):")
    for action in actions:
        tag = "  [GLOBAL ~/.codex]" if action.global_ else ""
        print(f"  {action.agent:7} {action.desc}{tag}")
        print(f"          -> {action.target}")

    if args.dry_run:
        print("(dry run: nothing written)")
        return 0

    if not args.yes:
        if not sys.stdin.isatty():
            print(
                "Non-interactive shell; re-run with --yes to apply or --dry-run to preview.",
                file=sys.stderr,
            )
            return 0
        try:
            resp = input("Proceed? [y/N] ").strip().lower()
        except EOFError:
            resp = ""
        if resp not in ("y", "yes"):
            print("aborted.")
            return 0

    for action in actions:
        status = action.run()
        print(f"  {action.agent:7} {action.target} [{status}]")
    print("Done. Restart your agent session so it picks up the new config.")
    if "codex" in agents:
        print("Codex runs a new hook only after you approve it: open /hooks in Codex and trust "
              "Skyhook's two hooks (Codex also asks you to trust this folder first).")
    return 0


def _write_integration_config(out_dir: Path) -> None:
    """Write ``.skyhook/mcp.json``: a ready-to-use MCP registration for coding agents.

    ``alwaysLoad`` is REQUIRED, not cosmetic: without it, clients (e.g. Claude Code)
    start the session before the stdio server finishes connecting, so Skyhook's tools
    never enter the agent's toolset (the server stays ``pending`` and the agent silently
    falls back to grep). With ``alwaysLoad`` the client waits for the connection and all
    tools (``route`` + the graph queries) are present from the first turn.
    """
    from .wire import _format_json, portable_server

    cfg = {"mcpServers": {"skyhook": portable_server(always_load=True)}}
    (out_dir / "mcp.json").write_text(_format_json(cfg))


def _export_json(args: argparse.Namespace, cfg) -> bool:
    """``--export-json`` on the command line, or ``graph.exportJson`` in the config."""
    return bool(getattr(args, "export_json", False) or cfg.graph.export_json)


def _build_graph_artifacts(
    scan, out_dir: Path, full: bool = False, export_json: bool = False, scip: Optional[Sequence[str]] = None
) -> None:
    """Build .skyhook/graph.db from an existing scan.

    graph.json, the diffable export, is written only on request, or when the
    repo already keeps one (so it stays current and `skyhook check` holds). It
    runs to tens of megabytes on a large repo and no query is answered from it.
    """
    from .graphstore import build_graph

    export = export_json or (out_dir / "graph.json").exists()
    build_graph(scan, out_dir / "graph.db", full=full, export_json=export, scip=scip)
    _ensure_graph_gitignore(out_dir)


def _ensure_graph_gitignore(out_dir: Path, ignore_all: bool = False) -> None:
    from .workspace import ensure_graph_gitignore

    ensure_graph_gitignore(out_dir, ignore_all=ignore_all)


def _ensure_graph(repo_root: Path, cfg, out_dir: Path, no_rebuild: bool = False, no_refresh: bool = False) -> Path:
    """Return a queryable, up-to-date graph.db: built if absent, refreshed if files
    changed. Used by ``route``/``mcp``/``graph query``/``graph stats`` so they work
    in a fresh worktree and keep following it. See :mod:`skyhook.workspace`."""
    from .workspace import ensure_graph

    return ensure_graph(repo_root, cfg, out_dir, no_rebuild=no_rebuild, no_refresh=no_refresh)[0]


def _add_no_rebuild(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-rebuild", action="store_true",
                        help="never build the graph from a full scan: use one of an older schema this Skyhook reads "
                             "as it was built (see --version), and fail when there is none")


def _add_no_refresh(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-refresh", action="store_true",
                        help="answer from the graph as it stands, without checking the files for changes since it "
                             "was built: for a checkout nothing edits, such as a map pinned to a commit "
                             "(a missing graph is still built)")


def _ensure_served_graph(repo_root: Path, cfg, out_dir: Path) -> Path:
    """``_ensure_graph`` for the MCP server, plus the generated map that lets
    ``route`` work when the repo commits no ``map.json``."""
    db_path = _ensure_graph(repo_root, cfg, out_dir)
    if load_existing_map(out_dir) is None:
        try:
            from .workspace import generated_map

            generated_map(repo_root, cfg, db_path)
        except Exception:
            pass  # route then reports the missing map; the graph tools still work
    return db_path


def cmd_graph(args: argparse.Namespace) -> int:
    from .graphstore import GraphStore

    repo_root, cfg, out_dir = load_runtime(args)
    db_path = out_dir / "graph.db"
    sub = getattr(args, "graph_command", None)

    if sub == "build":
        scan = scan_repo(repo_root, cfg)
        _build_graph_artifacts(scan, out_dir, full=getattr(args, "full", False), export_json=_export_json(args, cfg),
                               scip=cfg.graph.scip)
        store = GraphStore(str(db_path), read_only=True)
        print(f"skyhook graph: built {db_path}")
        print(f"- {store.stats()}")
        store.close()
        return 0

    if sub == "query" and args.sibling is not None:
        return _query_sibling(args, cfg, repo_root)
    db_path = _ensure_graph(repo_root, cfg, out_dir, no_rebuild=getattr(args, "no_rebuild", False),
                            no_refresh=getattr(args, "no_refresh", False))
    store = GraphStore(str(db_path), read_only=True)
    try:
        if sub == "stats":
            _emit_graph(store.stats(), args)
            return 0
        if sub == "query" and args.arg is None and args.kind != "unmatched":
            raise ValueError(f"graph query {args.kind} needs a symbol, path or text")
        if sub == "query" and args.kind in ("consumers", "producers", "unmatched"):
            from .impact import render_unmatched, render_wire
            from .wirelink import close_peers, lookup, unmatched

            peers = _open_peers(args, cfg, repo_root)
            if not peers:
                raise ValueError(f"graph query {args.kind} needs a sibling map: --peer NAME=PATH or peers in the config")
            try:
                if args.kind == "unmatched":
                    result = unmatched(store, peers, args.arg or "")
                else:
                    result = lookup(store, peers, args.arg, args.kind)
            finally:
                close_peers(peers)
            if getattr(args, "json", False):
                import json as _json

                print(_json.dumps(result, indent=2))
            elif args.kind == "unmatched":
                print(render_unmatched(result))
            else:
                print(render_wire(result) or f"no {args.kind} of {args.arg} in the peers' maps")
            return 0
        if sub == "query":
            _emit_graph(_run_graph_query(store, args), args)
            return 0
    finally:
        store.close()
    raise ValueError("skyhook graph requires a subcommand: build, query, or stats")


def _query_sibling(args: argparse.Namespace, cfg, repo_root: Path) -> int:
    """``graph query KIND ARG --in NAME``: the question asked of a peer's map, read as it is."""
    from .wirelink import close_peers, named_peer

    if args.kind in ("consumers", "producers", "unmatched"):
        raise ValueError(f"graph query {args.kind} joins this repository to its peers; it takes no --in")
    if args.arg is None:
        raise ValueError(f"graph query {args.kind} needs a symbol, path or text")
    peers = _open_peers(args, cfg, repo_root) or []
    try:
        peer = named_peer(peers, args.sibling)
        result = _run_graph_query(peer.store, args)
    finally:
        close_peers(peers)
    if not args.json:
        print(f"in {peer.name}:")
    _emit_graph(result, args)
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    """Compare a graph-enriched route pack against reading the relevant files."""
    from .route import build_route

    repo_root, _cfg, out_dir = load_runtime(args)
    data = load_existing_map(out_dir)
    if data is None:
        raise ModelError("run `skyhook init` first")
    graph = _open_graph(out_dir)
    try:
        route = build_route(data, args.task, profile=args.profile, graph=graph)
    finally:
        if graph is not None:
            graph.close()
    pack_chars = len(canonical_json(route))

    paths = list(route.get("likelyEditTargets", []) or [])
    if route.get("blastRadius"):
        paths += route["blastRadius"].get("impactedFiles", []) or []
    paths = list(dict.fromkeys(p for p in paths if isinstance(p, str)))
    baseline_chars = 0
    read = 0
    for p in paths:
        fp = repo_root / p
        if fp.exists() and fp.is_file():
            baseline_chars += len(fp.read_text(errors="replace"))
            read += 1

    tok = lambda c: c // 4
    print(f"task: {args.task}")
    print(f"graph route pack : {pack_chars:>8} chars  (~{tok(pack_chars)} tokens)  [graph={'on' if graph else 'off'}]")
    print(f"read-files baseline: {baseline_chars:>8} chars  (~{tok(baseline_chars)} tokens)  over {read} files")
    if pack_chars and baseline_chars:
        print(f"context reduction: {baseline_chars / pack_chars:.1f}x")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    if args.repo is None:
        # The committed registration names no path (it is shared by every clone
        # and worktree), so work out which repository this server was started for.
        session_root = _session_repo_root()
        if session_root is None:
            print(
                "skyhook mcp: not inside a git repository. Pass --repo <path> to serve a "
                "directory explicitly.",
                file=sys.stderr,
            )
            return 2
        args.repo = str(session_root)
    repo_root, cfg, out_dir = load_runtime(args)
    from . import mcp_server

    # Self-bootstrap (transient, tree-clean) so the server works in a fresh
    # worktree without a prior `skyhook init`/`graph build`. The build is handed
    # to the server rather than run here: a first build takes seconds on a large
    # repo, and a client only waits a few seconds for a stdio server to connect.
    try:
        mcp_server.serve(
            lambda: _ensure_served_graph(repo_root, cfg, out_dir),
            out_dir=out_dir,
            refresh_interval=cfg.mcp.refresh_seconds,
            repo_root=repo_root,
            max_result_chars=cfg.mcp.max_result_chars,
            tools=cfg.mcp.tools,
        )
    except mcp_server.McpUnavailable as exc:
        print(f"skyhook: {exc}", file=sys.stderr)
        return 2
    return 0


def _git_toplevel(path: Path) -> Optional[Path]:
    """Root of the git worktree containing ``path`` (a linked worktree's own root), or None."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(path),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return None
    top = result.stdout.strip()
    if result.returncode != 0 or not top:
        return None
    return Path(top).resolve()


def _session_repo_root() -> Optional[Path]:
    """Repository an MCP client started this server for, or None outside git.

    Claude Code names the project in ``CLAUDE_PROJECT_DIR`` and does not document
    the server's working directory, so that wins; other clients and manual runs
    fall back to the working directory. Either may be a subdirectory. Only a git
    worktree qualifies: an unbounded walk of an arbitrary directory (a home
    directory, say) is never what a client meant.
    """
    candidates = []
    project_dir = os.environ.get("CLAUDE_PROJECT_DIR")
    if project_dir:
        candidates.append(Path(project_dir))
    candidates.append(Path.cwd())
    for candidate in candidates:
        if candidate.is_dir():
            root = _git_toplevel(candidate)
            if root is not None:
                return root
    return None


def _open_graph(out_dir: Path):
    """Open the graph read-only if it exists, else None (route degrades gracefully)."""
    db_path = out_dir / "graph.db"
    if not db_path.exists():
        return None
    try:
        from .graphstore import GraphStore

        return GraphStore(str(db_path), read_only=True)
    except Exception:
        return None


def _run_graph_query(store, args: argparse.Namespace):
    kind, arg = args.kind, args.arg
    if kind == "exists":
        return {"path": arg, "exists": store.file_exists(arg)}
    if kind == "defs":
        return store.find_symbol(arg)
    if kind == "symbols-in-file":
        return store.symbols_in_file(arg)
    if kind == "callers":
        return store.callers_of(arg, strict=getattr(args, "strict", False))
    if kind == "callees":
        return store.callees_of(arg)
    if kind == "blast-radius":
        return store.blast_radius(arg, depth=getattr(args, "depth", 3))
    if kind == "search":
        return store.search(arg)
    if kind == "implementations":
        return store.implementations(arg)
    if kind == "supertypes":
        return store.supertypes(arg)
    raise ValueError(f"unknown query kind: {kind}")


def _emit_graph(result, args: argparse.Namespace) -> None:
    import json as _json

    if getattr(args, "json", False):
        print(_json.dumps(result, indent=2))
        return
    if isinstance(result, dict) and "impacted" in result:  # blast-radius
        note = " (approximate)" if result.get("approximate") else ""
        print(f"blast radius of {result['target']}{note}: {len(result['impacted'])} symbols, "
              f"{len(result.get('impactedFiles', []))} files")
        for item in result["impacted"][:40]:
            print(f"  d{item['distance']}  {item['path']}::{item['name']}")
        return
    if isinstance(result, dict):
        for k, v in result.items():
            print(f"{k}: {v}")
        return
    for item in result:
        if isinstance(item, dict):
            loc = item.get("path", "")
            line = item.get("startLine") or item.get("line")
            loc = f"{loc}:{line}" if line else loc
            print(f"  {item.get('name','')}  [{item.get('structuralKind') or item.get('kind','')}]  {loc}".rstrip())
        else:
            print(f"  {item}")


def cmd_impact(args: argparse.Namespace) -> int:
    import json as _json

    from .graphstore import GraphStore
    from .footprint import next_files
    from .impact import diff_hunks, diff_impact, render_impact, render_next

    repo_root, cfg, out_dir = load_runtime(args)
    root = _git_toplevel(repo_root) or repo_root
    db_path = _ensure_graph(root, cfg, out_dir, no_rebuild=args.no_rebuild)
    store = GraphStore(str(db_path), read_only=True)
    peers = _open_peers(args, cfg, repo_root)
    try:
        hunks = diff_hunks(root, args.base)
        impact = diff_impact(store, hunks, root, peers=peers, base=args.base)
        impact["alsoChange"] = next_files(store, root, list(hunks), args.next) if args.next > 0 else []
    finally:
        store.close()
        if peers:
            from .wirelink import close_peers

            close_peers(peers)
    if args.json:
        print(_json.dumps(impact, indent=2))
        return 0
    from .impact import render_wire

    parts = [render_impact(impact)] if impact["changed"] else ["skyhook impact: no changed source symbols"]
    if not impact["changed"] and render_wire(impact):
        parts.append(render_wire(impact))
    if impact["alsoChange"]:
        parts.append(render_next(impact["alsoChange"]))
    print("\n".join(parts))
    return 0


def cmd_affected(args: argparse.Namespace) -> int:
    import json as _json
    import shlex

    from . import affected
    from .grammars import tree_sitter_available
    from .graphstore import GraphStore
    from .workspace import seed_graph

    repo_root, cfg, out_dir = load_runtime(args)
    root = _git_toplevel(repo_root)
    if root is None:
        raise ValueError(f"{repo_root} is not in a git repository")
    if args.all and args.tested:
        raise ValueError("--tested leaves out what already passed, and --all leaves out nothing: give one of them")
    failed = frozenset(Path(args.failed).read_text(encoding="utf-8").split("\n")) - {""} if args.failed and args.tested else frozenset()
    try:
        base, described = ("", "") if args.all else affected.find_base(root, args.base)
        changes = {} if args.all else affected.change_set(root, base)
        tested = affected.find_tree(root, args.tested) if args.tested else ""
        since = affected.change_set(root, tested) if tested else {}
        if since and not tree_sitter_available():
            print("skyhook: without tree-sitter the map is not good enough to leave out what passed: --tested is ignored", file=sys.stderr)
            tested, since = "", {}
    except affected.NoBase as error:
        raise ValueError(str(error)) from None
    store = None
    if changes and (since or failed or not tested):
        try:
            seed_graph(root, out_dir)
            store = GraphStore(str(_ensure_graph(root, cfg, out_dir)), read_only=True)
        except (OSError, sqlite3.Error) as error:
            print(f"skyhook: no map of the code: {error}", file=sys.stderr)
    try:
        result = affected.affected(root, store, base, changes, "--all was given" if args.all else "", tested, since,
                                   device="android" in (args.tool or ()), failed=failed,
                                   browser=[t.partition(":")[2] for t in args.tool or () if t.partition(":")[0] == "playwright"])
    finally:
        if store is not None:
            store.close()
    if args.tool:
        result = {**result, "projects": [p for p in result["projects"] if p["tool"] in args.tool], "unknown": []}
    if args.expect:
        Path(args.expect).write_text(_json.dumps({test: names for p in result["projects"] for test, names in affected.reported(p).items()}), encoding="utf-8")
    if args.json:
        print(_json.dumps({"base": base, "changed": list(changes), **({"tested": tested, "since": list(since)} if tested else {}), **affected.as_json(result)}, indent=2))
    else:
        print(affected.render(f"{base[:9]}, {described}" if base else "", changes, result, since if tested else None), flush=True)
    if not args.run:
        return 0
    not_passed = [] if args.not_passed else None
    code = affected.run(root, result, shlex.split(args.through), not_passed)
    if not_passed:
        Path(args.not_passed).write_text("\n".join(not_passed) + "\n", encoding="utf-8")
    return code


def _route_wire(graph, peers, route) -> dict:
    """A route's ``wire`` and ``wireNotes``: the other side of its start regions'
    routes and calls. Without a graph there are no regions to read."""
    from .wirelink import for_route

    if graph is None:
        notes = [peer.note for peer in peers if peer.note]
        return {"wire": [], "wireNotes": notes + ["wire edges need this repository's graph; run `skyhook graph build`"]}
    return for_route(graph, peers, route.get("startHere") or [])


def _open_peers(args: argparse.Namespace, cfg, root: Path):
    """The peers named by ``--peer`` (a relative path is from the working
    directory, as a shell argument is) and the config's ``peers`` (relative to
    the repo), opened read-only; None when there are none (the output then has
    no wire keys). ``--peer`` wins over the config for the same name."""
    from .wirelink import open_peers, parse_peer_args

    given = parse_peer_args(getattr(args, "peer", None))
    configured = {name: path for name, path in cfg.peers.items() if name not in given}
    if not given and not configured:
        return None
    return open_peers(configured, base=root) + open_peers(given, base=Path.cwd())


def cmd_hook(args: argparse.Namespace) -> int:
    """Agent hook entry point. Never fails the session: any error means no decision."""
    import json as _json

    try:
        payload = _json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    try:
        if args.event == "stop":
            from .impact import stop_hook

            decision = stop_hook(payload, _hook_store)
        elif args.event == "search":
            from .hooks import search_hook

            told = Path(args.told) if args.told else None
            decision = search_hook(payload, lambda root: _hook_built(root, args.output_dir), told, args.ask)
        else:
            from .hooks import prompt_hook

            decision = prompt_hook(payload, _hook_graph)
        if decision:
            print(_json.dumps(decision))
    except Exception:
        return 0
    return 0


def _hook_store(root: Path):
    """The repo's graph, refreshed, or None when Skyhook has not built one here.
    A hook must stay fast, so it never builds a graph from scratch."""
    from .graphstore import GraphStore
    from .workspace import exclude_output_dir, graph_is_current, refresh_graph

    cfg = load_config(root, None)
    out_dir = output_dir(root, cfg.output_dir, None)
    exclude_output_dir(root, cfg, out_dir)
    db_path = out_dir / "graph.db"
    if not graph_is_current(db_path, cfg):
        return None
    refresh_graph(root, cfg, db_path)
    return GraphStore(str(db_path), read_only=True)


def _hook_built(root: Path, out_dir: Optional[str]):
    """The graph in ``out_dir``, or the repo's own, as it was built, or None when there is
    none this Skyhook wrote. Every search waits for this, so it is never refreshed here."""
    from .graphstore import SCHEMA_VERSION, GraphStore
    from .workspace import graph_db_version

    where = Path(out_dir) if out_dir else output_dir(root, load_config(root, None).output_dir, None)
    db_path = where / "graph.db"
    if not db_path.exists() or graph_db_version(db_path) != str(SCHEMA_VERSION):
        return None
    return GraphStore(str(db_path), read_only=True)


def _hook_graph(root: Path):
    """``(graph, map)`` for the prompt hook, or None. With no graph yet, start
    building one in the background so the next prompt has it, and add nothing now."""
    from .workspace import graph_is_current

    cfg = load_config(root, None)
    out_dir = output_dir(root, cfg.output_dir, None)
    db_path = out_dir / "graph.db"
    if not graph_is_current(db_path, cfg):
        try:
            subprocess.Popen(
                [sys.executable, "-m", "skyhook", "graph", "stats", "--repo", str(root)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            pass
        return None
    store = _hook_store(root)
    if store is None:
        return None
    from .workspace import load_map

    data = load_map(root, out_dir)
    if data is None or validate_map(data):
        data = store.static_map()
    if data is None:
        store.close()
        return None
    return store, data


def cmd_check(args: argparse.Namespace) -> int:
    repo_root, cfg, out_dir = load_runtime(args)
    scan = scan_repo(repo_root, cfg)
    errors = check_outputs(out_dir, scan.digest)
    errors += _check_graph(scan, out_dir, cfg.graph.scip)
    if errors:
        print("skyhook check failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        print("Run `skyhook init` to refresh artifacts.", file=sys.stderr)
        return 1
    print(f"skyhook check passed: {out_dir}")
    return 0


def _check_graph(scan, out_dir: Path, scip: Optional[Sequence[str]] = None) -> list:
    """When a committed graph.json exists, verify it matches a fresh in-memory build."""
    import json as _json

    graph_json = out_dir / "graph.json"
    if not graph_json.exists():
        return []
    from .graphstore import GraphStore
    from .resolve import resolve_calls

    store = GraphStore(":memory:")
    store.build(scan, full=True)
    resolve_calls(store, repo_root=scan.root, scip=scip)
    fresh = store.export_dict()
    store.close()
    try:
        committed = _json.loads(graph_json.read_text())
    except (OSError, ValueError):
        return ["graph.json is unreadable; run `skyhook graph build`"]
    # Compare structure (ignore the upstream scanDigest + informational summary).
    fresh.pop("scanDigest", None)
    committed.pop("scanDigest", None)
    fresh.pop("resolutionSummary", None)
    committed.pop("resolutionSummary", None)
    if _json.dumps(fresh, sort_keys=True) != _json.dumps(committed, sort_keys=True):
        return ["graph.json is stale; run `skyhook graph build`"]
    return []


def cmd_route(args: argparse.Namespace) -> int:
    from .render import render_route_markdown
    from .route import build_route

    repo_root, cfg, out_dir = load_runtime(args)
    # graph.db is gitignored, so a fresh clone or worktree has no graph, and one
    # built earlier describes the tree as it was. Build or refresh it on demand:
    # route ranks edit targets over the graph.
    db_path = None
    try:
        db_path = _ensure_graph(repo_root, cfg, out_dir, no_rebuild=args.no_rebuild, no_refresh=args.no_refresh)
    except Exception as exc:
        print(f"skyhook route: graph unavailable ({exc}); using the map only", file=sys.stderr)
    from .workspace import generated_map, load_map

    data = load_map(repo_root, out_dir)
    if data is None and db_path is not None:
        # The repo keeps map.json out of git: use the map generated with the graph.
        data = generated_map(repo_root, cfg, db_path, older=args.no_rebuild)
    if data is None:
        raise ModelError(f"missing map artifact: {out_dir / 'map.json'}. Run `skyhook init` first.")
    errors = validate_map(data)
    if errors:
        raise ModelError("map failed validation: " + "; ".join(errors))
    graph = _open_graph(out_dir)
    peers = _open_peers(args, cfg, repo_root)
    try:
        route = build_route(data, _read_task(args), profile=args.profile, graph=graph, repo_root=repo_root,
                            wide=max(0, args.wide or 0))
        if peers is not None:
            route.update(_route_wire(graph, peers, route))
    finally:
        if graph is not None:
            graph.close()
        if peers:
            from .wirelink import close_peers

            close_peers(peers)
    if getattr(args, "save", False):
        paths = write_route(out_dir, route)
        print(f"skyhook route: wrote {out_dir / 'routes'}", file=sys.stderr)
        for path in paths:
            print(f"- {path}", file=sys.stderr)
    if getattr(args, "format", "markdown") == "json":
        print(canonical_json(route), end="")
    elif args.format == "brief":
        from .render import render_route_brief

        print(render_route_brief(route) or "skyhook route: no confident starting point for this task")
    else:
        print(render_route_markdown(route), end="")
    return 0


def build_map(
    repo_root: Path,
    cfg: Any,
    provider: Optional[str] = None,
    max_files: Optional[int] = None,
    error_prefix: str = "generated map",
):
    """The map and the scan it came from. ``provider`` is what ``--provider`` said: Skyhook used to
    have a model provider, and asking for one is an error rather than a different map."""
    if provider not in (None, "auto", "static", "none", "no-model"):
        raise ModelError(f"Skyhook no longer calls a model, so it has no provider {provider!r}. Leave out --provider.")
    if max_files:
        cfg.scan.max_files = max_files
    from .analysis import enrich_map
    from .model import orientation_map

    scan = scan_repo(repo_root, cfg)
    data = enrich_map(orientation_map(scan), scan)
    errors = validate_map(data)
    if errors:
        raise ModelError(f"{error_prefix} failed validation: " + "; ".join(errors))
    return data, scan


def load_runtime(args: argparse.Namespace):
    repo_root = Path(args.repo).resolve()
    cfg = load_config(repo_root, args.config)
    out_dir = output_dir(repo_root, cfg.output_dir, args.output_dir)
    try:
        rel_output = out_dir.relative_to(repo_root).as_posix()
    except ValueError:
        rel_output = ""
    if rel_output and rel_output not in cfg.scan.exclude:
        cfg.scan.exclude.append(rel_output)
    return repo_root, cfg, out_dir


def print_report(command: str, scan, out_dir: Path, wrote: bool, would_change: Optional[bool] = None) -> None:
    action = "wrote" if wrote else "dry-run"
    print(f"skyhook {command}: {action} {out_dir}")
    print(f"- files scanned: {len(scan.files)}")
    if getattr(scan, "dropped", 0):
        print(f"- files left out by scan.maxFiles: {scan.dropped}")
    hidden = getattr(scan, "excluded_source", None) or {}
    if hidden:
        shown = ", ".join(f"{path} ({count})" for path, count in list(hidden.items())[:5])
        more = f" and {len(hidden) - 5} more" if len(hidden) > 5 else ""
        print(f"- excluded directories holding source: {shown}{more}. List one under scan.keep to scan it.")
    print(f"- primary languages: {', '.join(list(scan.language_counts.keys())[:5]) or 'none detected'}")
    print(f"- frameworks: {', '.join(scan.frameworks) or 'none detected'}")
    print(f"- docs: {len(scan.docs)}")
    if would_change is not None:
        print(f"- artifacts would change: {'yes' if would_change else 'no'}")
    if wrote:
        print("- artifacts: INDEX.md, map.md, map.json, docs.md, architecture.md, tests.md, areas/*.md")


def _read_task(args: argparse.Namespace) -> str:
    if getattr(args, "task", None):
        return str(args.task)
    if getattr(args, "task_file", None):
        return Path(args.task_file).read_text(encoding="utf-8")
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("skyhook route requires --task, --task-file, or task text on stdin")


if __name__ == "__main__":
    raise SystemExit(main())
