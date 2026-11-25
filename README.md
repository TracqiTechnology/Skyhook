<p align="center">
  <img src="assets/skyhook-social.png" alt="Skyhook. A fast wayfinding layer for coding agents." width="100%">
</p>

# Skyhook

**Makes agents more efficient by keeping agents from getting lost.**

A coding agent dropped into a large repository spends its first turns finding
where to start. It greps for the symptom, opens files that turn out not to
matter, and rereads them as its context grows. That exploration is where the
tokens go, and it is the least predictable part of a session.

Skyhook hands the agent the starting point instead: the files a task most
likely touches, the tests that cover them, the docs to read first, and what
calls what.

- **About half the turns.** On a real concurrency bug in a ~594k-line
  production monorepo, Claude Code averaged 15.5 turns with Skyhook against
  30.25 without, and cost about 32% less.
- **A tighter worst case.** Without Skyhook the same fix took anywhere from 10
  to 65 turns. With it, every run took 13–18.
- **A small first read.** On the same repository, the route pack is
  3.4–4.6k tokens, 3.8–5.4× smaller than the files it points at.
- **Usually the right files.** Replaying 60 recent commits in each of nine
  production repositories, with the commit message as the task, a file the
  commit changed was among the route pack's likely edit targets 85% of the
  time, and in the top five 67%.

<img src="assets/skyhook-turns-variance.svg" alt="Dot plot of turns to fix per run. With Skyhook the four runs took 13, 15, 16 and 18 turns, average 15.5. Without Skyhook they took 10, 11, 35 and 65 turns, average 30.25." width="680">

<img src="assets/skyhook-bench-reduction.svg" alt="Bar chart: on a real production monorepo, the route pack was 3.4–4.6k tokens against 14–18k to read the relevant files. That is 3.8× smaller on a bug task, 3.9× on a feature, and 5.4× on planning." width="680">

Skyhook does not make the fix more correct: both conditions fixed the bug
every run. It changes how much the agent wanders on the way there. The agent
figures are four runs per side on one model, so treat them as consistent
rather than precise. The method and caveats are in
[docs/benchmarking.md](docs/benchmarking.md).

## How It Works

1. **Map the repository once.** `skyhook init` parses the source with
   tree-sitter into a symbol and call graph (`.skyhook/graph.db`) and writes a
   compact map: entrypoints, code areas, docs and tests.
2. **Route each task.** Given a task, bug report or review note,
   `skyhook route` ranks every file in the graph against the task's terms and
   returns a route pack: the likely edit targets, the tests paired with them,
   the docs to read first, and the call chains and blast radius around the
   targets.
3. **Answer structural questions from the graph.** Over MCP, the agent asks
   who calls a symbol, what an edit impacts or whether a path exists, instead
   of grepping and reading files to find out. Each result is sized to fit the
   client's tool-result limit.
4. **Stay current.** The graph follows the working tree and re-parses only the
   files that changed, so a long-lived worktree does not drift.

The tools only help if the agent reaches for them. `skyhook wire` registers
the MCP server and tells the agent, in the instruction file it always reads,
to call `route` before exploring.

Skyhook is not a vector database or a semantic index, and it runs no service.
Its output is files that an agent or a person can read, diff and commit.
Static mode is deterministic and sends nothing to a model.

## What Skyhook Writes

`skyhook init` scans the repository and writes generated orientation artifacts under `.skyhook/`.

The important artifacts are:

- `.skyhook/INDEX.md`: short entrypoint for agents
- `.skyhook/map.md`: full generated overview
- `.skyhook/map.json`: canonical machine-readable map
- `.skyhook/docs.md`: documentation inventory
- `.skyhook/architecture.md`: architecture and design references
- `.skyhook/tests.md`: discovered tests and verification hints
- `.skyhook/areas/<area>.md`: focused notes for detected code areas
- `.skyhook/graph.db`: the SQLite graph queried by `skyhook graph`, `skyhook route` and `skyhook mcp` (regenerable; gitignored)
- `.skyhook/graph.json`: optional diffable export of the graph, written with `--export-json` or `graph.exportJson`
- `.skyhook/mcp.json`: ready-to-use MCP registration (with `alwaysLoad`) so a coding agent can call the graph tools (see `skyhook mcp`)

`skyhook init` builds the map **and** the graph in one pass. `skyhook graph
query` answers structural questions (`callers`, `callees`, `blast-radius`,
`exists`, `symbols-in-file`, `search`, `defs`); `skyhook mcp` serves the same as
read-only MCP tools for any agent/editor.

`skyhook route` takes a task, issue, review note, or bug report and builds a smaller route pack from the map. Route packs are shaped by profile:

- `product_planning`
- `requirements_planning`
- `technical_breakdown`
- `implementation`
- `code_review`
- `bug_hunt`

The route pack is the part an agent should read for a specific job. The map is the durable repo orientation.

## Why It Works This Way

Skyhook favors generated files over a service because agents and humans can inspect the output, commit it if they want, diff it in review, and use it on local machines or CI runners without extra infrastructure.

The map is navigational, good enough to point to the right code and docs
quickly. The **AST graph** underneath it adds the precise layer: real symbols
(functions, classes, methods with scope), imports, member calls with their
receivers, type references, and package declarations, parsed with tree-sitter
(Python, Swift, Kotlin, Java, JavaScript, TypeScript, Go, Elixir).

An edge is a call or a reference. A type that is only injected, annotated or
inherited has no call site, so Kotlin, Swift, Java and TypeScript types named
in a signature, property or supertype are `ref` edges, as is an object or
Elixir module used through its members. React components are symbols, and
using one as JSX is an edge. Calls resolve through a
staged ladder (same file, qualifier (`Foo.bar()` resolves to `bar` inside
`Foo`), imports, same package, then a repo-wide name match as the last resort)
and every edge carries its `resolution` grade, so consumers can tell a
scope-resolved binding from a heuristic guess instead of treating everything as
approximate. The graph is what lets `skyhook route` embed call chains and blast
radius so agents stop guessing about what a change touches.

Model usage is optional. With an OpenAI-compatible provider, Skyhook can produce better summaries. Without a key, static mode still produces deterministic output from filenames, docs, symbols, imports, tests, and repository structure.

## Agent Setup

This setup is meant to be done by a coding agent. Paste this prompt into
Claude Code or Codex running in the repository you want mapped and review
what it reports back:

```text
Set up Skyhook in this repository so agent sessions start from a task-scoped
route pack and structural queries instead of grep-exploring the repo.

Done means `.skyhook/INDEX.md` exists, `skyhook check` passes, `skyhook route
--task "<a real task for this repo>"` names files that exist, and the skyhook
MCP tools show up in the agent's toolset after a session restart.

Work from the README at https://github.com/KalebKE/Skyhook and `skyhook --help`:

1. Install it: `python3 -m pip install "skyhook-graph[mcp]"` (the MCP extra
   needs Python >= 3.10).
2. Run `skyhook init --provider static` from the repository root. Static mode
   is deterministic and sends nothing to a model. Only use `--provider openai`
   if an API key is already configured and the user approves.
3. In a monorepo, add include/exclude entries to `.skyhook/config.yaml` so the
   scan stays focused, then rerun `skyhook init`.
4. Run `skyhook wire --dry-run`, show the user what it would change, then run
   `skyhook wire`. Keep `alwaysLoad: true` in the MCP entry. Without it the
   server connects after the session starts and the tools never appear.
5. Verify with observable state: `skyhook check` exits 0, `skyhook route`
   points at real files, and `skyhook graph query callers <a symbol you know>`
   matches what the code says.

Constraints: do not commit `.skyhook/` unless the repository already commits
generated artifacts or the user asks for it. Do not send source to a model
provider without approval. Flag any write outside the repository before making
it (the Codex wire entry lands in the global ~/.codex/config.toml). Finish
with a short summary of what was installed, what wire changed, and the
verification output.
```

The sections below cover the same setup by hand.

## Install

From PyPI (the distribution name is `skyhook-graph`; the command is `skyhook`):

```sh
python3 -m pip install "skyhook-graph[mcp]"
```

From a checkout:

```sh
python3 -m pip install -e .
```

From another repository or a remote runner:

```sh
python3 -m pip install "git+https://github.com/KalebKE/Skyhook.git"
```

Run without installing:

```sh
python3 -m skyhook --help
```

## First Run

From the repository you want to map:

```sh
skyhook init
```

Use deterministic offline mode:

```sh
skyhook init --provider static
```

Use a model when an API key is available:

```sh
OPENAI_API_KEY=... skyhook init --provider openai
```

After this, point agents at `.skyhook/INDEX.md` first. For task-specific work, use `skyhook route`.

## Wire It Into Your Agent

Connecting the tools is not enough on its own. The agent also has to be told
to reach for them, in context it will read, or it falls back to grep.
`skyhook wire` does both. It registers the MCP server and writes the
query-first protocol into your agent's always-on context. It detects Claude
Code, Codex, and Cursor, shows exactly what it will change, and asks before
writing:

```sh
skyhook wire                        # detect agents, confirm, write (project scope)
skyhook wire --dry-run              # preview only, write nothing
skyhook wire --agent cursor --yes   # one agent, no prompt
```

Writes are idempotent (re-run to update) and never touch content outside their own markers:

- **Claude Code**: `skyhook` in the repo's `.mcp.json` (with `alwaysLoad`) + a marked block in `CLAUDE.md`. The entry names no checkout path, so commit it and every clone and worktree shares it.
- **Cursor**: `skyhook` in `.cursor/mcp.json` + a `.cursor/rules/skyhook.mdc` rule.
- **Codex**: a per-repo `[mcp_servers.skyhook-<repo>]` in the global `~/.codex/config.toml` (the one global write, flagged before it happens) + a marked block in the repo's `AGENTS.md`.

Restart your agent session afterward so it picks up the new config.

## Configuration

Optional config lives at `.skyhook/config.yaml`.

```yaml
version: 1
outputDir: .skyhook
model:
  provider: auto
  model: auto
  timeoutSeconds: 90
  maxPromptBytes: 96000
scan:
  include:
    - .
  exclude:
    - build
    - dist
    - node_modules
    - .git
    - .gradle
    - .sim-worktrees
  keep:
    - coverage
  maxFiles: 20000
  maxFileBytes: 2000000
graph:
  exportJson: false
mcp:
  maxResultChars: 8000
  refreshSeconds: 10
docs:
  extraGlobs:
    - "docs/**/*.md"
    - "adr/**/*.md"
    - "architecture/**/*.md"
    - "**/*ADR*.md"
    - "**/*C4*.md"
```

The YAML parser supports a small subset. Skyhook does not require PyYAML.

Use `include` to keep the scan focused in monorepos. Use `exclude` for generated output, dependency directories, build artifacts, and large local worktrees.

An `exclude` entry is a name, matched against every directory on a path, or a
path. The default list includes `build`, `coverage`, `dist`, `target` and
`vendor`, which are also ordinary module and package names. `skyhook init`
reports each excluded directory that holds source files:

```text
- excluded directories holding source: coverage (38). List one under scan.keep to scan it.
```

`keep` scans what an exclude entry would hide. A name (`coverage`) is kept
wherever it appears. A path (`vendor/mylib`) keeps that directory, and the
excludes still apply below it. An `exclude` list you write yourself replaces
the defaults.

A repo with more files than `maxFiles` keeps its source, docs and manifests
first, and the scan says how many files it left out. Source files are parsed
whole. One over `maxFileBytes`, or a minified one-line bundle, is indexed as a
file without symbols.

## Model Provider

Skyhook supports an OpenAI-compatible chat completions endpoint through the Python standard library.

Skyhook reads these environment variables:

- `OPENAI_API_KEY` or `SKYHOOK_API_KEY`
- `OPENAI_BASE_URL` or `SKYHOOK_BASE_URL`
- `SKYHOOK_MODEL`
- `SKYHOOK_TIMEOUT_SECONDS`
- `SKYHOOK_MAX_PROMPT_BYTES`

The default model is `gpt-4.1-mini`.

Model-backed map generation keeps each request below `maxPromptBytes` by
analyzing large scans in stable path-ordered chunks and reducing the partial
results into one map. The 96,000-byte default is safe for 128k-context models;
lower it for an OpenAI-compatible model with a smaller context window.

If no API key is available and provider is `auto`, Skyhook uses static mode.

Tools built on Skyhook should open a repository with
`skyhook.workspace.open_workspace(repo_root)`. It returns the map and an
up-to-date read-only graph, building or refreshing `graph.db` as needed, so
`build_route(workspace.map, task, graph=workspace.graph)` gets the same
ranking, call chains and blast radius as `skyhook route`. Close the workspace
when done.

They can also reuse the provider plumbing through the public
helper `skyhook.model.chat_json(config, messages, provider_override=None)`.
It returns a parsed JSON object, or `None` when the resolved provider is
static so callers can fall back to deterministic behavior. Provider resolution
is exposed as `skyhook.model.resolve_provider(config, provider_override=None)`.

## Commands

### `skyhook init`

Generate or refresh the map:

```sh
skyhook init
```

Preview whether output would change:

```sh
skyhook init --provider static --dry-run
```

### `skyhook route`

Route a task through the map:

```sh
skyhook route --task "add retry handling to sync failures"
```

Use a task file:

```sh
skyhook route --profile implementation --task-file issue.md
```

Use a profile that matches the work:

```sh
skyhook route --profile technical_breakdown --task-file issue.md
skyhook route --profile code_review --task-file pr-notes.md
skyhook route --profile bug_hunt --task "diagnose empty dashboard cards"
```

Emit JSON for a harness:

```sh
skyhook route --task-file issue.md --format json
```

Persist the route under `.skyhook/routes/`:

```sh
skyhook route --task-file issue.md --save
```

Likely edit targets are ranked over every file in the graph, matching whole
terms from paths and symbol names. `graph.db` is gitignored, so the first
`skyhook route` in a fresh clone or worktree builds it.

After that the graph follows the working tree. Each `route`, `graph query`
and MCP call compares file sizes and mtimes, which parses nothing, and
re-parses only the files that changed. A running MCP server checks at most
every `mcp.refreshSeconds` (ten by default).

`route` does not need a committed `map.json`. A repo can keep it out of git,
and Skyhook then uses a static map it generates when it builds the graph and
keeps inside `graph.db`.

A committed `map.json` is as old as its last commit. Paths in it that no
longer exist are left out of the pack, and relevant tests come from the graph:
first the tests paired by name with the likely edit targets, then the test
files that match the task.

### `skyhook graph`

Build and query the AST symbol + call graph. `skyhook init` builds it
automatically; `skyhook graph build` rebuilds it on its own (incremental by
default, `--full` to rebuild from scratch).

Queries are answered from `graph.db`, never from `graph.json`. The export
exists for reviewing graph changes in a diff, and it is large: several
megabytes in a mid-sized repo, and most of the line churn in a repo that
commits it. `init` and `graph build` write it only with `--export-json`, with
`graph.exportJson: true` in the config, or when the repo already has one, which
they keep current. To stop committing it,
`git rm .skyhook/graph.json` and add `graph.json` to `.skyhook/.gitignore`.

```sh
skyhook graph build
skyhook graph query callers BillingService          # who calls it
skyhook graph query callees BillingService          # what it calls
skyhook graph query blast-radius src/billing.py      # what an edit impacts
skyhook graph query exists src/billing.py            # does this path exist?
skyhook graph query symbols-in-file src/billing.py
skyhook graph query search Billing
skyhook graph stats
```

Add `--json` for a harness. Every call edge carries a `resolution` grade
(`same_file`/`qualified`/`imported`/`same_package` are precise; `global` and
`candidate` are heuristic and keep the `approximate` flag). `skyhook graph
stats` breaks resolution down by stage.

### `skyhook mcp`

Serve the graph as read-only MCP tools for any MCP client. Requires the `mcp`
extra (`pip install 'skyhook-graph[mcp]'`, Python >= 3.10).

- `route`: turns a task into an orientation pack (where to start, likely edit
  targets, tests, call chains, blast radius). Call this **first** for a coding
  task, instead of grepping to find where to work.
- `find_symbol`, `search`, `symbols_in_file`: locate definitions.
- `callers_of`, `callees_of`, `blast_radius`: trace structure and impact.
- `file_exists`, `graph_stats`: coverage checks.

```sh
skyhook mcp
```

`skyhook init` writes a ready-to-use registration to `.skyhook/mcp.json`. Point
your client at it (Claude Code: `claude --mcp-config .skyhook/mcp.json`):

```json
{ "mcpServers": { "skyhook": { "command": "skyhook", "args": ["mcp"], "alwaysLoad": true } } }
```

With no `--repo`, the server serves the git worktree it was started for. It
reads `CLAUDE_PROJECT_DIR` when the client sets it and falls back to the
working directory, so one committed registration works in every clone and
worktree. Outside a git repository it exits instead of scanning. Pass
`--repo <path>` to serve a specific directory.

The server answers the client before a first-time graph build finishes. The
first tool call in a fresh worktree waits for that build.

Every result is compact JSON sized to fit the client's tool-result limit. A
client that caps results (Claude Code's `MAX_MCP_OUTPUT_TOKENS`) does not
deliver an oversized one. It spills it to a file the agent has to read back.
The budget is `mcp.maxResultChars` in the config, 8,000 characters by default.
It follows `MAX_MCP_OUTPUT_TOKENS` when that is smaller, and
`SKYHOOK_MCP_MAX_CHARS` overrides both. A result that
left rows out says `"truncated": true`, reports the full `total`, and gives
the `nextOffset` to continue from. `route` always keeps every likely edit
target and trims the supporting lists first.

**Keep `alwaysLoad: true`.** It is not cosmetic: without it, clients start the
session before the stdio server finishes connecting, so Skyhook's tools never
enter the agent's toolset. The server stays `pending` and the agent silently
falls back to grep. With it, the client waits for the connection and every tool
is present from the first turn.

### `skyhook bench`

Estimate the context reduction of a graph route pack versus reading the files an
agent would otherwise open:

```sh
skyhook bench --task "fix retry handling in BillingService"
```

This measures the *artifact* (how much smaller the pack is than the files it
points at) and assumes the agent uses the pack instead of grep-exploring. It is
not a measurement of agent behavior. For that, and for what Skyhook does and
does not change (efficiency and consistency, not correctness or a headline
token multiplier), see [docs/benchmarking.md](docs/benchmarking.md).

### `skyhook check`

Use this when `.skyhook/` artifacts are committed and you want CI to catch a
stale map, and a stale `graph.json` if the repo commits one:

```sh
skyhook check
```

`check` fails when `.skyhook/map.json` does not match the current repository scan digest,
or when a committed `graph.json` does not match a fresh build.

## When To Rerun

Run `skyhook init`:

- when adding Skyhook to a repository
- after large directory moves or module splits
- after adding or removing major entrypoints
- after changing important architecture, ADR, design, or testing docs
- before handing a stale repository to a new agent session
- before opening a PR if `.skyhook/` artifacts are part of the repo contract

Run `skyhook route` for each meaningful task. A route is task-specific and should not be treated as a permanent repo map.

Run `skyhook check` in CI only if you commit `.skyhook/` artifacts and want freshness enforced.

## CI Example

This example assumes the repository commits `.skyhook/` artifacts and wants pull requests to fail when the map is stale.

```yaml
name: skyhook

on:
  pull_request:

jobs:
  check-map:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - run: python3 -m pip install "git+https://github.com/KalebKE/Skyhook.git"
      - run: skyhook check
```

## Development

```sh
python3 -m unittest
python3 -m skyhook init --provider static --dry-run
python3 -m skyhook route --profile implementation --task "add retry handling to sync failures"
```
