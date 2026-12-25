<p align="center">
  <img src="assets/skyhook-social.png" alt="Skyhook. A fast wayfinding layer for coding agents." width="100%">
</p>

# Skyhook

Skyhook builds a small, readable map of a repository — backed by a tree-sitter
**AST symbol + call graph** and an index of the words in the code — and uses it
to tell a coding agent where a task lands (file, lines, functions), what calls
that code, and which tests reach it. It hands that to the agent with the prompt,
checks what the agent's change reaches before it finishes, and answers the same
questions on the command line and over MCP.

It is not a vector database or full semantic index. It is a fast wayfinding
layer backed with a structural graph. It helps agents know where to start reading, which docs and tests matter, which files an edit impacts, and what calls what. And it can do it without the
agent grep-exploring the repo.

On 17 real bugs across three repositories, with the route in the prompt, agents made 40% fewer exploration calls and reached the fix 39% sooner, for 12% less cost and 28% fewer turns. Correctness did not change. See [Benchmarks](#benchmarks).

## The Problem

Large repositories burn time and tokens before useful work starts. A new agent session often has to rediscover the same things:

- where the main entrypoints are
- which directories own which features or domains
- where architecture docs, ADRs, C4 diagrams, and design notes live
- which tests matter for a change
- which files are likely edit targets for a bug, review, or implementation task
- what local conventions are worth reading before touching code

Normal search helps after you know what to search for. A full index can help too, but it is heavier than many teams need and can still bury the starting point in too much detail. Skyhook is smaller than that. It produces a compact map that agents can read before they open a broad set of files.

## How Skyhook Solves It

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
`exists`, `symbols-in-file`, `search`, `defs`, `implementations`,
`supertypes`); `skyhook mcp` serves the same as
read-only MCP tools for any agent/editor.

`skyhook route` takes a task, issue, review note, or bug report and builds a smaller route pack from the map. For an edit task it starts with `startHere`: the file, line range and functions where the task's words appear in the code (string literals, comments, atoms and names, which is where a bug report's words live), the tests whose calls reach them, and their callers in other files. A request numbered "(1) ... (2) ..." gets starts for each part. Each sentence is also ranked on its own, so a report whose incident has rarer words than its cause still gets a start where the cause sentence lands. Text the request quotes (an error atom, a log line, a file pattern) is looked up verbatim in every tracked text file, parsed or not, and listed with its `file:line` when it appears in only a few places. Route packs are shaped by profile:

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
using one as JSX is an edge.

Some code runs without a call to it, and the graph links it to what runs it:

- **Inheritance.** A class, interface, protocol, Swift extension or Elixir
  `@behaviour` names its supertypes, and each method or property overrides or
  implements the one of its name in the nearest supertype that has it (a SCIP
  index can name one of another name; an Elixir function implements the
  `@callback` of its name and arity, and a behaviour's own `adapter.create(x)`
  calls its callback, by a guess). A call of `Repository.save` runs an
  implementation, so a change to `RoomRepository.save` reaches the callers of
  `Repository.save`. That reach is a guess (`approximate`) unless the change is
  to the one implementation outside the tests of a member with no body of its
  own (an interface's or protocol's, an Elixir `@callback`, or one marked
  `abstract` or `@abstractmethod`), or to the one a Dagger/Hilt `@Binds` or `@Provides` binds
  the interface to; and every link on the way is precise.
- **Fields.** Properties and fields are symbols. A read or write on `this`,
  `self`, a type's name (`Retry.LIMIT`) or a variable whose declaration gives
  its type (`v: Vehicle`, `Vehicle v`, `y = Vehicle()`, `z := &Vehicle{}`,
  `if let car = car`, `self.car = Car()`, `constructor(private car: Car)`, a Go
  struct's field), or one a SCIP index names, is an edge into the field, so
  a changed field reaches the code that uses it. Go reads one on a method's
  receiver, and Elixir's `defstruct` declares them.
  `graph.fields: false` leaves them out.
- **Frameworks.** A Spring `publishEvent(OrderPlaced(...))` reaches each
  `@EventListener` of `OrderPlaced` or of a supertype of it, and an Elixir
  `GenServer.call(__MODULE__, {:list, x})`, `GenServer.cast` or `send(self(), :tick)`
  reaches the `handle_call`, `handle_cast` or `handle_info` clause of that tag
  (a guess when it is sent to a pid).

Calls resolve through a
staged ladder (same file, qualifier (`Foo.bar()` resolves to `bar` inside
`Foo`), imports, same package, then a repo-wide name match as the last resort;
production code never binds by name into a test file, and a name match never
crosses language families). In Kotlin, a call on a variable whose declaration
gives its type (`entity: Vehicle`, `val entity = x as? Vehicle`,
`val gson = Gson()`) binds only to that type's own method or an extension of
it (`fun Vehicle.toJson()`), when the repo has one, so the right `toJson()` is
found among dozens. Every edge carries its `resolution` grade, so consumers can tell a
scope-resolved binding from a heuristic guess instead of treating everything as
approximate. The graph is what lets `skyhook route` embed call chains and blast
radius so agents stop guessing about what a change touches.

Skyhook never calls a model and sends nothing off the machine. The map comes from filenames, docs, symbols, imports, tests, and repository structure, so the same tree always gives the same map.

## Benchmarks

17 real, already-fixed bugs in three production repositories (Elixir and TypeScript), 4 runs
per bug per arm, Claude Code on Sonnet, graded by each fix's own tests. Ratios are Skyhook
(route in the prompt + Stop-hook impact check) against the same agent without it:

| bugs | pass | cost | turns | exploration calls | calls to first fix edit |
|---|---|---|---|---|---|
| all 17 | 61/68 vs 59/68 | 0.88× (p<0.001) | 0.72× (p<0.001) | 0.60× (p<0.001) | 0.61× (p<0.001) |
| 9 original | 32/36 vs 30/36 | 0.87× (p=0.004) | 0.69× (p<0.001) | 0.56× (p<0.001) | 0.59× (p<0.001) |
| 8 cross-module / mismatched-wording bugs | 29/32 vs 29/32 | 0.90× (p=0.01) | 0.77× (p<0.001) | 0.65× (p<0.001) | 0.63× (p<0.001) |

The method, the earlier audit that found the MCP-only version cost 16% *more*, and what Skyhook
does not do (it does not change correctness, and a report whose words point elsewhere can send
the agent to the wrong file first) are in [docs/benchmarking.md](docs/benchmarking.md).

Bug by bug, the agent reached a file the real fix changed sooner on all 17:

<img src="assets/skyhook-calls-to-fix.svg" alt="Dot plot, one row per bug: median tool calls before the first edit of a file the real fix changed, without and with Skyhook. Skyhook is lower on all 17 bugs, from 10.5 to 3 on tw-logkeys and 12 to 5.5 on sc-captainrerun down to 6 to 5.5 on tw-xdf." width="680">

The route costs little to carry. With the hooks wired, the agent's first prompt was about 1,100
tokens longer (median 43,781 against 42,678): the route brief plus Skyhook's lines in
`CLAUDE.md`. Four runs per bug per side, so treat each row as consistent rather than precise.

## Agent Setup

This setup is meant to be done by a coding agent. Paste this prompt into
Claude Code or Codex running in the repository you want mapped and review
what it reports back:

```text
Set up Skyhook in this repository so agent sessions start from a task-scoped
route pack and structural queries instead of grep-exploring the repo.

Done means `.skyhook/INDEX.md` exists, `skyhook check` passes, `skyhook route
--task "<a real task for this repo>" --format brief` names files and lines that
exist, and `skyhook wire --dry-run` lists the hooks (Claude Code, Codex) or the
MCP server (Cursor) it will install.

Work from the README at https://github.com/TracqiTechnology/Skyhook and `skyhook --help`:

1. Install it: `python3 -m pip install "skyhook-graph[mcp]"` (the MCP extra
   needs Python >= 3.10).
2. Run `skyhook init` from the repository root. It is deterministic and sends
   nothing off the machine.
3. In a monorepo, add include/exclude entries to `.skyhook/config.yaml` so the
   scan stays focused, then rerun `skyhook init`.
4. Run `skyhook wire --dry-run`, show the user what it would change, then run
   `skyhook wire`. Claude Code and Codex get a prompt hook and a Stop hook;
   in Codex, open `/hooks` and trust them, or Codex skips them. For an MCP
   entry (Cursor, or Claude Code with `--mcp`), keep `alwaysLoad: true`:
   without it the server connects after the session starts and the tools never
   appear.
5. Verify with observable state: `skyhook check` exits 0, `skyhook route`
   points at real files, and `skyhook graph query callers <a symbol you know>`
   matches what the code says.

Constraints: do not commit `.skyhook/` unless the repository already commits
generated artifacts or the user asks for it. Flag any write outside the
repository before making it (`skyhook wire --mcp` for Codex writes the global ~/.codex/config.toml). Finish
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
python3 -m pip install "git+https://github.com/TracqiTechnology/Skyhook.git"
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

After this, point agents at `.skyhook/INDEX.md` first. For task-specific work, use `skyhook route`.

## Wire It Into Your Agent

An agent told to call a tool first calls it, then greps anyway, and never asks
who calls the code it changed. So for Claude Code and Codex, `skyhook wire` does not rely
on the agent remembering. It installs two hooks:

- **UserPromptSubmit** (`skyhook hook prompt`): a coding request arrives with a
  few lines of route (start here, file:lines, tests, callers, where quoted text appears) in its context.
  Short follow-ups, slash commands and prompts with no match in the code get
  nothing.
- **Stop** (`skyhook hook stop`): when the agent stops with uncommitted changes
  and no test has run since its last edit, Skyhook maps the diff to the
  functions it touched, follows their callers into other files, finds the
  tests that reach them, and blocks the stop once with that list. A test run
  after the last edit lets the stop through, unless a listed test mentions the
  function or constant that changed and that run did not include it.

Codex gets the same two hooks: it sends hooks the same payload and reads the
same output, and the Stop hook reads Codex's rollout for the test runs and
edits. Codex runs a new hook only after you trust it in `/hooks`. Cursor gets
the MCP server and a short protocol instead. Claude Code and Codex get the MCP
server too with `--mcp`. `wire` detects the agents, shows exactly what it will
change, and asks before writing:

```sh
skyhook wire                        # detect agents, confirm, write (project scope)
skyhook wire --dry-run              # preview only, write nothing
skyhook wire --agent cursor --yes   # one agent, no prompt
```

Writes are idempotent (re-run to update) and never touch content outside their own markers:

- **Claude Code**: the two hooks in `.claude/settings.json` (other settings and hooks are kept) + a marked block in `CLAUDE.md`. With `--mcp`, also `skyhook` in the repo's `.mcp.json` (with `alwaysLoad`). Nothing names a checkout path, so commit them and every clone and worktree shares them.
- **Cursor**: `skyhook` in `.cursor/mcp.json` + a `.cursor/rules/skyhook.mdc` rule.
- **Codex**: the two hooks in the repo's `.codex/hooks.json` (other hooks are kept) + a marked block in the repo's `AGENTS.md`. With `--mcp`, also a per-repo `[mcp_servers.skyhook-<repo>]` in the global `~/.codex/config.toml` (the one global write, flagged before it happens).

Restart your agent session afterward so it picks up the new config.

## Configuration

Optional config lives at `.skyhook/config.yaml`.

```yaml
version: 1
outputDir: .skyhook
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
  workers: 8  # the most processes a full scan parses files in (see below)
graph:
  exportJson: false
  scip:  # SCIP indexes whose references bind calls exactly (see skyhook graph)
    - index.scip
  fields: true  # properties and fields as symbols, and the code that reads them
mcp:
  maxResultChars: 8000
  refreshSeconds: 10
  tools: core  # route, callers_of, impact; "all" adds the other graph queries
peers:  # sibling repositories for impact's and route's wire edges (see skyhook impact)
  web: ../web
wire:
  topics:  # names that mark a string as a message topic (see Message topics)
    publish:
      - publish
      - "publish*"
    subscribe:
      - subscribe
      - "*Topic*"
      - "*Mqtt*"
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

A full scan parses its files in up to `workers` processes, never more than the
machine has CPUs, and only when there are a few hundred files or more to share
out; `1` parses them all in Skyhook's own process. `SKYHOOK_SCAN_WORKERS`
overrides the setting, for a machine shared with other work. Each worker is a
fresh interpreter that loads the grammars, about 100 MB, for the seconds the
scan takes.

## No Model Provider

Earlier versions could ask an OpenAI-compatible endpoint to write the map's
summaries, and did so by default when `OPENAI_API_KEY` was set. That is gone.
A `model:` section in `.skyhook/config.yaml`, `scan.maxSourceSamples` and the
`SKYHOOK_*` model variables are ignored. `skyhook init --provider static` still
works and changes nothing; any other provider is an error.

## Building On Skyhook

Tools built on Skyhook should open a repository with
`skyhook.workspace.open_workspace(repo_root)`. It returns the map and an
up-to-date read-only graph, building or refreshing `graph.db` as needed, so
`build_route(workspace.map, task, graph=workspace.graph)` gets the same
ranking, call chains and blast radius as `skyhook route`. Close the workspace
when done.

## Commands

### `skyhook --version`

```sh
$ skyhook --version
skyhook 0.17.0 (graph schema 13) (reads graph schema 12 and later)
```

The graph schema is the format of `graph.db`. Skyhook rebuilds a graph written
in another schema from a full scan when it reads it, so a tool that keeps maps
(Skeleton Crew's server does) compares this number with its maps' and rebuilds
them ahead of time.

The second number is the oldest schema whose graphs this Skyhook still reads
as they were built. With `--no-rebuild`, `route`, `impact` and `graph query`
or `graph stats` use such a graph as it is: they bring it up to date with the
files that changed and add the columns a newer schema has, but they keep its
other rows and the schema it records, so it is still rebuilt later. A tool that
keeps maps can go on serving a map in such a schema while it rebuilds it.
With `--no-rebuild` and any other graph, or none, they build nothing: `route`
works from the map alone and the others fail.
A peer's map (`--peer`) in such a schema is read the same way, with or without
the flag, and left on disk as it is.

### `skyhook init`

Generate or refresh the map:

```sh
skyhook init
```

Preview whether output would change:

```sh
skyhook init --dry-run
```

Keep the parsed source files between builds, and parse again only those that
changed:

```sh
skyhook init --parse-cache ~/.cache/skyhook
```

A file is reused when its path, size and bytes, the settings extraction reads
(`wire.topics`, `graph.fields`, `scan.maxFileBytes`), Skyhook's own code and
the grammar that parsed it are all the same, so a graph built from the cache is
the one a full parse builds. Any checkout can share the directory: a map for
each commit of a branch parses only what the commit changed.
`SKYHOOK_PARSE_CACHE` names the directory for every full scan that is not given
one. There is none by default, and a config file cannot name one. Records are
Python pickles, which can run code when read, so Skyhook does not read a cache
that another user could have written. A record no scan has used for 30 days is
dropped.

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

Emit JSON for a harness, or the few lines the prompt hook adds to an agent's context:

```sh
skyhook route --task-file issue.md --format json
skyhook route --task-file issue.md --format brief
```

Name sibling repositories with `--peer NAME=PATH` (or `peers` in the config) to
also list the other side of the HTTP routes and calls where the task lands
(see [The other side of the wire](#the-other-side-of-the-wire)).

For a change wider than one bug (a refactor, a restyle, a plan member), add
`--wide` to also list the files it is likely to touch, 100 by default:

```sh
skyhook route --task-file plan-member.md --wide        # 100 files
skyhook route --task-file plan-member.md --wide 50 --format json
```

`footprint.files` starts with the route's own files, then fuses the task's
words across every file (no 20-file cap) with the files that past commits
changed alongside the route's. A commit that touched more than 40 files is a
sweep and does not count. On four MxT plan members that changed 25 to 81
existing files each, the plain route found 18% of those files. The footprint
found 34% in 50 files and 44% in 100, at about one file in five correct.
Files the change creates are not listed: they were a quarter to half of each
member's files.

Persist the route under `.skyhook/routes/`:

```sh
skyhook route --task-file issue.md --save
```

Files are ranked over the whole graph by fusing two signals: BM25 over each
file's code (the words a bug report uses are in its strings and comments more
often than in its names) and whole-term matches on paths and symbol names. A
symbol the task names outright (`record_sync_state`) wins. Inside the top files,
each function is scored on its own lines plus the comment above it, and the best
become the `startHere` line ranges; neighbouring functions that match become one
range. The task is ranked whole and one sentence at a time: a start that two
sentences rank first can take the last slot, so a sentence that states the cause
is not outvoted by the rarer words of the incident around it. `graph.db` is gitignored, so the first
`skyhook route` in a fresh clone or worktree builds it.

After that the graph follows the working tree. Each `route`, `graph query`
and MCP call compares file sizes and mtimes, which parses nothing, and
re-parses only the files that changed. A running MCP server checks at most
every `mcp.refreshSeconds` (ten by default). Listing the files is most of what
a query takes; `--no-refresh` skips it, for a checkout that nothing edits, such
as a map kept at a commit: `route`, `graph query` and `graph stats` then
answer from the graph as it was built (one that is missing is still built).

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
skyhook graph query implementations Repository       # what extends or implements it
skyhook graph query implementations Repository.save  # what overrides it
skyhook graph query supertypes RoomRepository        # what it extends or implements
skyhook graph query consumers BillDetailDto --peer web=../web   # clients that call its routes
skyhook graph query producers /bills/prioritized --peer api=../api  # the route that answers
skyhook graph query consumers topic:{uid}/vehicle/upsert --peer android=../android  # its subscribers
skyhook graph query unmatched --peer android=../android   # topics with no other side
skyhook graph query callers fetchBill --in web           # ask a sibling repository's map (--peer or config)
skyhook graph stats
```

Add `--json` for a harness. Every call edge carries a `resolution` grade
(`scip`, `same_file`, `qualified`, `imported` and `same_package` are precise;
`global`, `named` and `candidate` are heuristic and keep the `approximate` flag).
`skyhook graph stats` breaks resolution down by stage. A call outside every named
function (in a test's callback, a property's initializer, a script's own code) has
the caller `(top level)`: `callers` lists each such file once, after the named ones.

#### Exact references from a SCIP index

A SCIP index, written by a language's own indexer, says which definition each
reference names. Skyhook reads one when it finds it and never runs an indexer
itself. A call the index covers takes that binding and the `scip` grade, ahead
of the name ladder. A call the index says names a library method (`line.trim()`
is `String#trim`) is not bound to a repo function that happens to share the
name. On a 1,200-file TypeScript app the index bound 15,043 calls and kept
3,400 library calls (`Locator.click()`, `Set.add()`, `String.trim()`) from
landing in repo functions of the same name.

| Language | Indexer, run in the package root |
|---|---|
| TypeScript, JavaScript | `npx @sourcegraph/scip-typescript index` |
| Python | `npx @sourcegraph/scip-python index . --project-name <name>` |
| Java, Kotlin, Scala | `scip-java index` |
| Go | `scip-go` |
| Rust | `rust-analyzer scip .` |

What the index says a type implements or a method overrides counts too, ahead
of what the names say: a Swift protocol witness or a Kotlin override is linked to
its requirement wherever the two are declared, and a read of a field the index
names is an edge into the field.

Each writes `index.scip` where it ran. `graph.scip` lists the indexes to read,
relative to the repository root, and defaults to `index.scip`; a listed file
that does not exist is skipped:

```yaml
graph:
  scip:
    - index.scip
    - web/index.scip
```

Skyhook reads an index again when its size or modification time changes. A
source file changed after the index was written is left to the name ladder,
since its lines may have moved, so regenerate the index after large edits, or
in CI after each merge. The index is an input, not an artifact: Skyhook neither
writes nor commits it.

### `skyhook mcp`

Serve the graph as read-only MCP tools for any MCP client. Requires the `mcp`
extra (`pip install 'skyhook-graph[mcp]'`, Python >= 3.10).

Every tool's schema sits in the agent's prompt on every turn, so a client sees
four by default:

- `route`: where a task lands (file:lines and functions, tests, callers).
  `wide: true` adds the footprint of a large change; with `peers` in the
  config, the other side of the routes and calls where it lands (`wire`).
- `callers_of`: who calls or uses a symbol, precise edges first.
- `impact`: what the uncommitted change reaches (callers in other files, tests),
  and the files that usually change with it; with `peers` in the config, the
  other side of each changed HTTP route, call or topic (`wire`).

- `affected`: what to build and which tests to run to verify the change, as
  [`skyhook affected`](#skyhook-affected) answers it.

`mcp.tools: all` adds `find_symbol`, `search`, `symbols_in_file`,
`callees_of`, `blast_radius`, `implementations`, `file_exists` and `graph_stats`.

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

### `skyhook affected`

What to build and which tests to run to verify your change. An agent can also ask with the MCP tool
`affected`; CI runs the same command.

```sh
skyhook affected                             # what to build and test, and why
skyhook affected --run                       # do it; exits with the first failure's code
skyhook affected --json                      # for a harness or CI
skyhook affected --base release/2.0          # default: where this work left the default branch
skyhook affected --run --all                 # everything, whatever changed: for a merge queue
skyhook affected --run --tested 1a2b3c4       # leave out what already passed on that commit
skyhook affected --run --through "nice -n 10"     # put a command in front of each one
skyhook affected --run --tool gradle         # one build tool's part, for a CI job that has only that
skyhook affected --tool android              # the Android tests that need a device, for a job that has one
skyhook affected --tool playwright           # the Playwright specs, for a job that has a browser
skyhook affected --tool playwright:playwright.live.config.ts   # those of a configuration with another name
```

The change is your working tree, committed or not, against the merge base. A test file is picked when it
calls into a changed function (through up to three other files), names a changed file or a type declared in
one, walks the source tree the way an architecture check does, or was edited itself. One that walks the
tree and names the endings it looks at isn't picked for a data file with another ending. A changed data file
counts as the code that reads it, and a changed type as whatever makes one. A UI test, which calls nothing
in the app, is picked by the text and identifiers it looks for on the nearest screens that show the change.

What changed in a file decides, not the file's name. A comment or a reformatted line needs no test. Neither
does a new release number, an edit to a CI job that runs no tests, or a newer `actions/checkout`: the build
file or workflow is compared with its old version by what it says. A dependency concerns the modules that
use it.

What gets built is each changed module and the modules that use it, with their tests, less what running
the picked tests compiles anyway. That covers an app module without tests, and tests that need a device
or a browser: they are compiled, not run. TypeScript gets a type check, and a bundle only when its
configuration or dependencies changed.

It does more when it can't tell: the nearest tests for changed code that no test reaches, a module's tests
when no code gives the path of a data file that changed in it, those of a module and its users when its build changed,
and the whole project for a lockfile, a shared build script, or another way for CI to run the tests. Changed
code that no picked test stands for is listed under "No test was found for".

It reads the build tool from the repository: Gradle, Vitest, Jest, Create React App, TypeScript, Mix,
pytest, unittest, SwiftPM and Go. In a JavaScript workspace it type-checks only the packages you changed.

For an Xcode project it lists the tests and leaves the commands to you, and `--run` exits with 3 when that
leaves something out. In the JSON, each test's `only` is what `xcodebuild -only-testing:` takes:
`["ShopTests/CartTests"]`. Android tests that need a device are listed, or run on the connected one, only
with `--tool android`.

Playwright specs are listed, or run, only with `--tool playwright`. No call leads from a spec to a page, so
they are picked by the addresses in them. In a Next.js app such an address is a page with the layouts around
it, and all that these import, name by name: a spec runs when what changed is in there, or in the spec and
its helpers. What is behind every page (`proxy.ts`, `next.config`, the Playwright configuration and the
servers that it starts) runs them all. So does any changed code when the repository has specs and no Next.js
pages. A page that a spec only comes to by a click, and never names, isn't seen.

`--tool playwright` means the configuration that `npx playwright test` takes by itself. A suite with
another one, such as the specs that run against a deployed app, is asked for by its file name:
`--tool playwright:playwright.live.config.ts`. That is also its `tool` in the JSON, so a job that asks for
`playwright` never gets its specs. A script that starts it runs them all when it changes.

A JUnit class with a tag that the Gradle build's own test task excludes, such as a slow suite with a task of
its own, is listed with that `tag` and is no part of the commands. The job that has that suite can take its
classes from the JSON: `.projects[].tests[] | select(.tag == "replay") | .only[]`.

`--tested` takes a commit (or a tree) on which the tests this work needed have already passed. A test
is then left out when nothing it reaches differs from that commit, and so is one that only reaches what
others have landed on the default branch since. Use it for a second push, and in a merge queue after the
default branch has moved. That commit must have been tested against the same default branch: a branch that
was stacked on another one still needs the tests of what the other one brings.

If some of them failed there, name those in a file, one to a line, and give it with `--failed`: they stay.
`--run --not-passed FILE` writes such a file. It tells the tests apart by the JUnit XML that Gradle and
pytest leave. With any other tool, a command that fails counts against all of its project's tests, and so
does a class whose tests go by other names there, as parameterized ones do.

#### In GitHub Actions

```yaml
  test:
    permissions:
      contents: read
      actions: read                 # to find what an earlier run passed
    steps:
      - uses: actions/checkout@v7   # then set up the JDK, Node or whatever the build needs
      - uses: TracqiTechnology/Skyhook/affected@v0
        with:
          tools: gradle             # optional: this job's part, when others have the rest
          through: nice -n 10       # optional: put before each command
```

It runs what the change needs, once. When that passes, it records the commit under the pull request's
number. The next run (another push, the merge queue entry, the push that lands it) finds the record and
runs only the tests that both the change and whatever differs from that commit reach: usually none, even
when the default branch has moved. Run it under the same workflow, job name and inputs for all of those
events. Running a job again by hand looks at no record, so it really does run again.

One failed test doesn't bring the others back. After a failure the record names the tests that did not
pass, and the next run is those and whatever the new push reaches. A failed build records nothing.

A job that runs the tests itself, on a simulator or in shards, asks for the plan and says when they passed:

```yaml
      - id: affected
        uses: TracqiTechnology/Skyhook/affected@v0
        with:
          run: "false"
      - if: steps.affected.outputs.needed == 'true'
        run: ./run-tests "$PLAN_FILE"
        env:
          PLAN_FILE: ${{ steps.affected.outputs.file }}   # the JSON of `skyhook affected --json`
      - uses: TracqiTechnology/Skyhook/affected/passed@v0
        with:
          record: ${{ steps.affected.outputs.record }}
```

The last step can be in another job, one that needs every job the tests ran in. Pass `record` on as a job
output. It records a job in which everything passed. To keep what passed when one shard fails, tell it where
the JUnit XML reports are, and let it run after a failure too:

```yaml
  record:
    needs: [plan, shard]
    if: always()
    steps:
      - uses: actions/download-artifact@v8   # what the shards uploaded
        with:
          path: test-results
      - uses: TracqiTechnology/Skyhook/affected/passed@v0
        with:
          record: ${{ needs.plan.outputs.record }}
          outcome: ${{ needs.shard.result }}
          reports: test-results
```

A test counts as passed only when a report names every test of its class and no failure, so a crash or a
lost report does more, not less. Give `reports` only for tests that run once each: a report from one target
or device says nothing of another that never ran.

In a merge queue, an entry is compared with the branch it lands on, so it answers for the ones
ahead of it too. Without a commit to compare with, as on a schedule, everything runs.

A cache that only the default branch's run saves needs care, because that run now usually has nothing to do.
`gradle/actions/setup-gradle` on a hosted runner would save an empty Gradle home, and every pull request
would restore that one and compile everything again. Let it save only when Gradle ran:

```yaml
      - uses: gradle/actions/setup-gradle@v5
        with:   # read again after the job, when GRADLE_RAN is known
          cache-read-only: ${{ github.ref != 'refs/heads/main' || env.GRADLE_RAN != 'true' }}
      - id: affected
        uses: TracqiTechnology/Skyhook/affected@v0
      - if: ${{ !cancelled() && contains(steps.affected.outputs.plan, '"tool":"gradle"') }}
        run: echo GRADLE_RAN=true >> "$GITHUB_ENV"
```

It follows the calls it can see. A test that only a framework, reflection or another process connects to the
change is missed, unless it names the file or the type.

### `skyhook impact`

What your uncommitted change reaches:

```sh
skyhook impact                 # working tree against HEAD
skyhook impact --base main     # against another ref
skyhook impact --json
skyhook impact --next 20       # list at most 20 files that usually change with it (default 50, 0 skips)
```

It maps each hunk of `git diff` to the function around it (a closure counts as
its enclosing function), follows callers inside that file to the functions
other files use, and lists the code in other files that calls them and the
tests whose calls reach them. A changed constant or module attribute counts as
a change to the functions in its file that read it; a comment between functions
lists only the tests that name the module. Tests that mention what changed are
listed first.

It also lists the files that usually change with the ones you changed
(`alsoChange`): files that past commits changed alongside them, fused with
files whose code calls into them or imports from their package. Once a large
change is under way, this list is sharper than the route's prediction from the task text. On the
same four MxT plan members, five changed files found 46% of the remaining
changed files in 50, with 37% of the 50 correct. The Stop hook does not show
this list.

#### The other side of the wire

A response DTO, a serializer setting or a client's schema is a contract with
another repository, and one repository's call graph cannot see it. Name the
sibling repositories and `impact` lists the other side of each changed HTTP
route or call, and of each changed message topic ([Message topics](#message-topics)):

```sh
skyhook impact --peer web=../billfold-web --peer ios=../billfold-ios
```

(a relative path is from the working directory), or once, in
`.skyhook/config.yaml` (relative to the repo; `--peer` wins for the same name):

```yaml
peers:
  web: ../billfold-web        # the repo, its .skyhook/, or a map directory
  ios: ../billfold-ios
```

Each map keeps the routes its repository serves (Spring mapping annotations in
Kotlin and Java, Phoenix router scopes, verbs and `resources`) and the paths it
calls (string and template literals passed to a call, path constants passed by
name, segment lists such as `listOf("admiral", "plans", id)`, in TypeScript,
JavaScript, Kotlin, Swift and Java). Security matchers, navigation and string
tests are not calls. `impact` opens each peer's map read-only and joins them by path:

- A changed handler, or a changed type its response or its request holds (up to
  three levels down), lists the peer's calls to that route, with the schema each
  parses with and the peer's tests that reach the call. So does a route that is
  gone since the base (`removed`). At most six calls are listed for a route, the
  first of every repository before the second of any, and `moreSites` counts the rest.
- A changed calling function, or a changed schema it parses with (and the
  schemas in its file built from it), lists the route that answers, with its
  response type and the types that type holds.
- A changed JSON library dependency, or a line that configures the app's
  serializer (`setSerializationInclusion`, `SerializationFeature`,
  `registerTypeAdapter`, `default-property-inclusion`, ...) in application
  config or in a configuration class, converter or content-negotiation setup,
  is reported against every route, with how many peer calls reach them
  (`wireWide`). Tests, test-scoped dependencies, docs, comments, imports, a
  class's private mapper, a mapper built for an HTTP client the app calls, and
  XML, CSV or YAML mappers never are.

`impact` says first what the change does to each repository that calls a route it
reaches (`wireScope` in the JSON, `verdict` and `why` on each route):

```
Other repositories this change reaches:
  - web: can break it. BillDto.stage is gone; BillDto gains status
  - ios: only adds to it. NoteDto gains author
  - android: what it sends and reads keeps its shape
```

It compares each changed file with the base's, and what every reached route takes
and returns, down through the types it names:

| Verdict | The change |
|---|---|
| `breaks` | a route, a field, a parameter or a request's enum value is gone; one has another type; a response's field can now be null; a response's enum has a new value, or a sealed response a new kind; a request needs something new, or no longer takes null |
| `check` | the declarations do not say: a changed handler whose response names no type (`Map<String, Any>`, no declared type), a changed validation or JSON annotation, default or serializer, a kind of an open type, one of several types of the same name, a Phoenix action |
| `adds` | only new response fields, optional parameters or request fields, or routes |
| `none` | the same request and response: the handler's body changed |

A field's name is the one on the wire (`@JsonProperty`, `@SerializedName`, `@SerialName`),
and `Int` and `Long` are alike. Only Kotlin and Java declare a route's types, and a
`String` does not declare what it accepts: a new sort order is `none`, and a `String`
parameter that becomes a `UUID` is a `check`. `breaks`
says what a client could trip over, not that it reads the field: the sites below say
where to look. The verdict is about what this repository serves or publishes, so a
changed call has none, and neither has a query or a `route`, which compare nothing.

Paths match from the end, segment by segment, so a client's own prefix
(`/api` added by its HTTP helper, `/api/billfold` behind a proxy) does not
stop a match; such a match, or one through a route parameter, is marked
`approximate` (`~` in the text). A client's interpolated segment never matches
a literal route segment. When a call fits several routes, a literal route wins
over a parameter one beside it, a route whose extra prefix holds a parameter the
call never fills loses, and a route the call spells in full wins over one with
an extra prefix; routes left tied (`/admin/x` and `/api/x` for a call to `/x`)
are all listed. A call of one segment (`/bills`), or one that two routes answer
(`/bills` and `/api/bills`), is read as the other calls in its file are, or in its
repository: with the prefix they need, as it is spelled, or both when they do both. A peer with no map, or a map in a graph schema this Skyhook does not read, is a note in
`wireNotes`, never an error. Without peers, the output has no `wire` keys.

`route` takes the same `--peer` and `peers`, before there is a change to
compare: it reads its `startHere` regions as if they changed and lists the
other side of their routes and calls (`wire`, `wireNotes`, `wireMore` in
`--format json`, the best-ranked start's first; at most three of them, two
sites each, in `--format brief`; an "Other Side Of The Wire" section in
markdown). So a plan or a task can see that billfold-web parses the route a
billfold DTO answers before anyone edits it. With no other side found, the
brief and markdown are the plain route's: a peer's note (a configured `../web`
that is not beside a worktree) stays in the JSON. The MCP `route` shortens the
wire with the rest of the result to fit the budget, and leaves it out when the
route and its first entry cannot both fit. A route predicts where edits go, so
it reports no serializer-wide change (`wireWide`); `impact` does, once the
change exists. The prompt hook opens no peers.

The match says where to look, not what crosses: confirm a field against the
serializer's real output (null omission, naming strategy) before you rely on it.

##### Message topics

Repositories that talk over MQTT, or another broker with slash-separated
topics, meet at topic strings rather than routes. Each map also keeps the
topics its repository publishes and subscribes to: a string passed to a call
named `publish`, `publish*` (`publishAtLeastOnce`) or `subscribe`, or one held by
a symbol named like `publish*`, `*Topic*` or `*Mqtt*` (`publishTopic`,
`userTopics()`, `MqttTopicRegistry`), in TypeScript, JavaScript, Kotlin, Swift
and Java. A topic has two segments or more and one literal segment, and no
leading `/`; interpolations become `{}` (`"$uid/vehicle/upsert"` is
`{}/vehicle/upsert`), same-file constants are filled in, `+` and a last `#`
are kept as wildcards, and a shared subscription's `$share/<group>/` is dropped.
A publish takes its topic first or labelled (`topic:`, `to:`), so
`publish(file, "Movies/x")` publishes no topic; a subscribe takes topics
anywhere, in a list (`subscribe(listOf("a/b", "c/d"))`) or in an object built
with one (`subscribe(to: [Info(topicFilter: "a/b")])`). A local
`val topic = "..."` takes its role from the call it is passed to in the same
function. Only a call named by a pattern without a wildcard (`publish`,
`subscribe`) is sure; through calls nested in it, the nearest such call wins
(`publish(MqttMessage(topic = "a/b"))` publishes). A topic a glob gives (a call
like `createTopic(...)`, or a symbol named `*Topic*` or `*Mqtt*`) must also look
like one: not passed to an HTTP request (a call whose name holds a verb,
`fetch`, `http` or `api`), a log or an import, not held by a variable named for
a URL or path, not under a base URL (`${API_URL}/topics`, `$BASE/x`), not
starting `api/` or `v1/`, and not two literal segments (`Europe/Paris`); and if
it is also an HTTP call, it stays one. Topics built by
concatenation (`"sync/" + id`) or by a builder (`publishWith().topic(...)`) are
not read. Set the names in `.skyhook/config.yaml`; each is a case-sensitive
glob, tried on the call first and then on the symbols around the string,
innermost first, publish before subscribe:

```yaml
wire:
  topics:
    publish: [publish, "publish*", "*Publisher"]  # the defaults, and a class named for it
    subscribe: [subscribe, "*Topic*", "*Mqtt*"]
```

A graph read under other names is rebuilt from scratch; the hooks use none
meanwhile (the prompt hook starts the rebuild in the background). A topic published here meets a peer's
subscription segment by segment, case-sensitive: `+` takes one segment, a last
`#` the rest, and an interpolated `{}` on either side any one segment, which
marks the match `approximate`. They must share a literal segment, so a
`{}/#` subscription meets nothing. `impact` lists a topic's other side when the
symbol that publishes or subscribes to it changed, its line changed, or what it
builds the message from changed: a symbol it calls or names, or a type a
function it calls names (`onPostInsert` -> `toJson()` -> `VehicleJson`). Each
topic is listed once, with how many more places here send or take it:

```
Subscribers of topic {}/vehicle/upsert, onPostInsert src/.../VehicleService.kt:27 and 1 more here (via VehicleJson):
  - android:app/.../VehicleDatabaseModule.kt:190 provideVehicleEventService topic {}/vehicle/upsert ~
```

`graph query consumers topic:{uid}/vehicle/upsert` names the subscribers of a
topic published here (`producers` the publishers of one subscribed to here), and
`graph query unmatched [TEXT]` the topics, containing `TEXT` if given, that no
peer subscribes to or publishes: a topic one side renamed, or a subscription
nothing feeds. It says so when no peer's map could be read.

### `skyhook hook`

The entry points for an agent's hooks. `skyhook wire` installs `prompt` and `stop`;
`search` is yours to add. Each reads the hook payload on stdin, prints its decision,
and never fails the session:

- `skyhook hook prompt`: adds the route to a coding prompt's context.
- `skyhook hook search`: after a search of the code for a name (`grep -r`, `rg`,
  `git grep`, or the Grep tool), adds where the map has the name defined and the
  files sure to use it.
- `skyhook hook stop`: blocks the stop once when the change reaches tests and no
  test runner has come back since the newest changed file was written, or when
  the runs since then left out a listed test that mentions what changed (a run
  of the whole suite, the file or a folder holding it counts). Reading a test
  file is not running it.

None builds a graph from scratch inside the hook. In a fresh worktree the
prompt hook starts a background build and adds nothing until it is ready.

The search hook answers an agent that greps whatever it was told to ask first:

```text
Skyhook's map on names this search looked for (it may lag behind this checkout):
- AppBranding: defined at Core/AppBranding.swift:4-110; used in Core/FeatureFlag.swift:157, Onboarding/PaywallView.swift:9 and 12 more files (`skyhook graph query callers AppBranding`)
```

It leaves out the files the search showed, checks each line it names against the
checkout, and says nothing of a plain word (`report`), a name with more than three
definitions, a search of one file or of another repository, or a name it has already
answered in that conversation. It reads the graph as it was last built, and adds
nothing without one. To use it in Claude Code, add it to `.claude/settings.json`:

```json
{"hooks": {"PostToolUse": [{"matcher": "Bash|Grep", "hooks": [{"type": "command", "command": "skyhook hook search"}]}]}}
```

A harness that keeps its maps elsewhere passes `--output-dir DIR` (the map to answer
from), `--told DIR` (where to remember the names a conversation was told of; the git
directory otherwise) and `--ask COMMAND` (what an answer names for the rest of a long list).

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
      - run: python3 -m pip install "git+https://github.com/TracqiTechnology/Skyhook.git"
      - run: skyhook check
```

## Development

```sh
python3 -m unittest discover -s tests
python3 -m skyhook init --dry-run
python3 -m skyhook route --profile implementation --task "add retry handling to sync failures"
```
