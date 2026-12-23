# Doc map

These are the authoritative sources for this repository. The canonical agent skills read
this file before they plan, implement or review.

| Topic | Path or command | Notes |
|---|---|---|
| Architecture overview | [README.md](../README.md#how-skyhook-solves-it), [README.md](../README.md#why-it-works-this-way) | No separate architecture doc. The package is `skyhook/`: `scanner.py` walks the repository, `astextract.py` and `grammars.py` parse it with the tree-sitter queries in `skyhook/queries/<language>/`, `graphstore.py` keeps the SQLite call graph, `resolve.py` resolves call names, `links.py` links what runs without a call to it (overrides, Dagger bindings, Spring events, GenServer messages, field reads), `route.py` and `impact.py` answer a task or a change, `affected.py` what to build and test for it (`runners.py` has one adapter per build tool, `edits.py` says what an edit to a build file or workflow amounts to, and [../affected/](../affected/action.yml) is the GitHub action), `mcp_server.py`, `hooks.py` and `wire.py` hand them to an agent, and `cli.py` is the entry point |
| Boundary and layering rules | none | |
| ADRs | none | |
| Contracts (API, events, DB schema, shared types) | [README.md](../README.md#commands), [README.md](../README.md#configuration), [../examples/config.yaml](../examples/config.yaml) | The CLI commands, the `skyhook mcp` tools ([README](../README.md#skyhook-mcp)), the `.skyhook/` artifacts and the config file. The map schema is `skyhook/schema.py` (`SCHEMA_VERSION`, `validate_map`); the graph tables are in `skyhook/graphstore.py` |
| Domain knowledge | [benchmarking.md](benchmarking.md), [README.md](../README.md#benchmarks) | How to measure a tool like this honestly, the 17-bug benchmark and what it showed |
| Design system: overview | none | CLI and MCP server with no UI |
| Design system: tokens | none | |
| Design system: components | none | |
| Design system: usage notes | none | |
| Design handoffs and parity references | none | |
| Testing guide | none | No testing guide. Tests are `unittest` modules in `tests/`, named for the area they cover; [README.md](../README.md#development) has the command. Most tests build a throwaway git repository in a temporary directory |
| Fast loop (build or typecheck, targeted tests, lint) | `python3 -m unittest discover -s tests` | 546 tests in about two minutes, all pass on `main` (Python 3.12). Install first with `pip install -e '.[mcp]'`: without the `mcp` extra the MCP tests skip. One module: `python3 -m unittest tests.test_route`. No linter or type checker is configured |
| Full gate | `python3 -m unittest discover -s tests` | The same command. CI ([ci.yml](../.github/workflows/ci.yml)) runs the tests a change needs, once, through this repository's own action, with the `mcp` extra on Python 3.10 and 3.12 on `ubuntu-latest`. It fails if any of them is skipped, and reports one `ci-ok` check for the whole workflow |
| Architecture and fitness checks | `python3 -m unittest tests.test_no_local_paths` | Nothing Skyhook writes into a repo names the machine it ran on. `tests.test_offline`: no command opens a network connection. It also runs in the full suite. `skyhook check` is the user-facing check that committed `.skyhook/` artifacts are current |
| Mutation tool | none | |
| Bug-fix revert check | Revert the production change in a throwaway worktree | The new test must fail: `python3 -m unittest tests.<module>.<Class>.<test>` |
| Device and simulator rules | none | No device, simulator or emulator is involved |
| Repo tools (Skyhook, Cairn, ...) | `python3 -m skyhook init`, `python3 -m skyhook route --profile implementation --task "<task>"`, `python3 -m skyhook check` | Skyhook run against itself: writes `.skyhook/` (ignored by git). `init --dry-run` writes nothing. `skyhook bench` is the artifact-size comparison that [benchmarking.md](benchmarking.md#two-things-people-measure-wrong) explains |
| Consumers and producers in other repos | `TracqiTechnology/skeleton-crew` `apps/crew_core/lib/crew/workflows/admiral/skyhook.ex`, `admiral/skyhook_maps.ex`, `wayfinding/skyhook_runner.ex` and `session_skyhook.ex` | skeleton-crew runs the `skyhook` CLI against its own maps and gives `route` and `impact` to its agent sessions. A change to a command's flags, exit codes or JSON output reaches it. Other repositories wire Skyhook into their own agents with `skyhook wire` and `.skyhook/mcp.json` |
| Recipes (add a feature, endpoint, entity, ...) | none | |
