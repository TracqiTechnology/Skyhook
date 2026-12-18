# Benchmarking Skyhook honestly

Most "how many tokens did it save" numbers for tools like this are misleading, and
Skyhook's own headline number used to be one of them. This doc explains what is easy to
measure wrong, and a method that measures the thing that actually matters: what a real
coding agent does differently when Skyhook is wired in.

## Two things people measure wrong

1. **Artifact size is not adoption.** `skyhook bench` compares the size of a route pack
   (~2–5k tokens) against reading the files it points at (~14–18k), and reports a "4–5x
   context reduction." That ratio is real, but it measures the *artifact*: it silently
   assumes the agent reads the pack *instead of* grepping and re-reading. An agent that
   ignores the pack realizes none of it. Adoption has to be measured separately.

2. **The saved tokens are mostly cached anyway.** Agentic sessions are dominated by the
   model re-reading its accumulated (cached) context every turn. Cache reads cost a small
   fraction of fresh input, so even a large reduction in the *orientation* slice nets a
   modest change in the total bill. A raw token multiplier over-states the dollar effect.

So a route pack being "Nx smaller than the files" tells you about the pack, not about
what an agent does with it. To learn that, you have to run an agent.

## The ground-truth method

Take a real bug that was really fixed, with a test that catches it. Revert the fix, hand
the agent the symptom (not the location), let it fix the bug, and grade by running the
test. Do it with and without Skyhook wired in. This gives an objective correct/incorrect
per run, plus cost and exploration.

The details that make it valid:

- **Pick a bug whose fix location is non-obvious** — the symptom shows up far from the
  fix (a data-flow / wiring / concurrency bug), so an agent that greps the symptom can
  land in the wrong place. A bug localized to one obviously-named file is too easy to tell
  anything.
- **The test must not reference symbols the fix introduced**, or reverting the fix stops
  the test compiling. Prefer fixes that change existing logic, graded by a behavioral test.
- **Commit the buggy state.** If you only revert in the working tree, the agent will find
  the fix one `git checkout HEAD -- <file>` away and "solve" it in one turn. Commit the
  revert so `HEAD` *is* the bug. Better still, base the checkout at the fix's parent commit
  and graft in only the test, so the fix commit is not even in `git log`'s ancestry.
  Exclude any run that reads the fix out of git history (`git show`/`log`/`checkout <ref>`).
- **Wire Skyhook with `alwaysLoad: true`.** Without it the MCP server connects after the
  session starts, its tools never enter the toolset, and the agent silently falls back to
  grep — you end up measuring a disconnected server, not Skyhook. `skyhook init` writes a
  ready `.skyhook/mcp.json` with this set.
- **Grade with the bug's own test**, not by eyeballing the diff. Any behaviorally-correct
  fix passes, wherever the agent put it.

## What it actually showed

Measured on a real ~594k-line, 24-module production monorepo, two bugs (one localized, one
a non-obvious concurrency bug), baseline vs Skyhook, 4 runs per side, graded by the bugs'
own unit tests. Agent: Claude Code on Sonnet.

- **Correctness: no change.** Both conditions produced correct fixes on both bugs
  (baseline 4/4 and 4/4; Skyhook 3/4 and 4/4, the single miss an unrelated non-compiling
  serializer). On the hard bug, *every* run — baseline included — found the right file. A
  capable modern agent locates a non-obvious fix given enough exploration; Skyhook did not
  make fixes more correct.
- **Efficiency and consistency: real.** On the hard bug, Skyhook runs averaged ~32% lower
  cost and about half the turns — but the bigger effect was variance. Baseline ranged from
  10 to 65 turns (one run cost 2x the others); every Skyhook run was 13–18 turns. The route
  pack gives a reliable starting point, so the agent does not rabbit-hole. The localized
  bug showed the same shape at smaller magnitude (~26% cheaper).
- **Adoption: reliable once connected.** With `alwaysLoad`, the agent called `route` first
  on every Skyhook run.

## Second audit: what changed and what it measured (2026-11)

A larger rerun (9 bugs across three repos, 4–6 runs per side, 135 runs) contradicted the result
above. The agent called `route` first in 36 of 39 runs, and the Skyhook runs still cost **1.16×**
baseline (p=0.007) with more slow outliers (10 vs 4). The transcripts showed why:

- The pack named files, not places. The fix files ran 1k–7k lines, and after `route` the agent
  grepped five more times to find the function. It reached the fix file one call sooner and paid
  for the pack, the nine tool schemas and the protocol on every turn after.
- Most of the pack was noise: 20 edit targets, tests paired by file name (missing the ones agents
  ran), generic docs, constraints and search terms.
- Route ranked only paths and symbol names, so a report whose words live in string literals and
  comments ("force-approved", "no commits from this cycle") missed the fix file entirely.
- `callers_of`, `callees_of` and `blast_radius` were called **0 times in 39 runs**. Asking for
  impact analysis in CLAUDE.md does not get it done.

What changed:

1. **Route answers "where in the file"**: BM25 over each function's own words (strings, comments,
   atoms, names), fused with the path/name ranking; neighbouring matches merge into one line range;
   tests are found through call edges; callers in other files are listed. The MCP pack for an edit
   task is about 1k characters.
2. **Impact runs at the stop, not on request**: a Stop hook maps the diff to changed functions,
   follows callers into other files, finds the tests that reach them, and blocks once if the agent
   never looked at those callers or ran those tests.
3. **The route arrives with the prompt**: a `UserPromptSubmit` hook adds the route to the context of
   a coding request. No MCP server, no tool schemas, no round trip. MCP keeps three tools by default.
4. **The bench measures what Skyhook can change**: 8 new bugs (cross-module fixes, or reports whose
   words do not name the fix file), and per-run exploration calls and calls to the first edit of a
   fix file, which test waiting cannot swamp.

Results, 4 runs per bug per arm, same Claude Code version and day, Sonnet, graded by each fix's own
tests (effect = geometric-mean ratio to baseline within each bug; p from a within-bug permutation test).
Pass counts include the sc-testmjs regrade described in the next section.

| arm | bugs | pass | cost | turns | exploration calls | calls to first fix edit |
|---|---|---|---|---|---|---|
| route + Stop hook, via MCP | 9 original | 35/36 vs 30/36 | 0.95× (p=0.21) | 0.92× (p=0.14) | **0.77×** (p<0.001) | **0.82×** (p=0.001) |
| route in the prompt + Stop hook | 9 original | 32/36 vs 30/36 | **0.88×** (p=0.001) | **0.75×** (p<0.001) | **0.57×** (p<0.001) | **0.59×** (p<0.001) |
| route in the prompt + Stop hook | 8 new, harder | 24/32 vs 24/32 | 0.97× (p=0.50) | 0.92× (p=0.14) | **0.79×** (p<0.001) | **0.74×** (p<0.001) |
| route in the prompt + Stop hook | all 17 | 56/68 vs 54/68 | **0.92×** (p=0.005) | **0.83×** (p<0.001) | **0.66×** (p<0.001) | **0.66×** (p<0.001) |

The MCP arm's 35/36 vs 30/36 (p=0.04) rests mostly on one bug (sc-zombie, 0/4 at baseline) and is
one comparison among many; the prompt-hook arms show no pass-rate change.

The prompt hook adds about 900 tokens to the first prompt, against 3,500 for the MCP tools.
"Exploration calls" counts tool calls that neither edit nor run or wait on tests; a single shell
command that edits and then runs the tests counts as neither.

What the second audit reported it did not do (the third pass below revisits the last two):

- **Correctness did not change.** No arm's pass rate differs from baseline beyond noise.
- **The Stop hook verifies; it has not caught anything.** It blocked 65 of 104 Skyhook runs. The
  agent then made about one more call, usually running the listed tests, and edited the fix
  afterwards in 1 of 65.
- **Lexical routing can point the wrong way.** On sc-mergeddep, whose report talks about
  dependencies while the fix is in the evidence checks, the hooks arm reached the fix later than
  baseline (8.5 vs 5.5 calls) and cost more. It also reported that fixes outside the indexed
  languages are invisible to route and impact, citing sc-testmjs; that was wrong.

## Third pass: what the second audit got wrong, and a cheaper Stop hook (2026-11)

The second audit listed three open problems. Checking each against the transcripts changed two of
them.

- **sc-testmjs was a grading artifact, not a blind spot.** Every sc-testmjs failure, in every arm and
  in the first audit, failed one assertion: that the generated hook script's regex contains the
  literal text `[mc][jt]s`. Agents that wrote `[cm]?[tj]sx?` or listed the extensions fixed the bug
  and failed. Every run had found and edited the Elixir generator that renders the script. The bench
  now grades that test by behaviour (the script's grep must accept `.test.mjs`, `.spec.cts` and
  friends and reject `src/a.mjs`); the override fails on the pre-fix code and passes all 12 runs.
- **The Stop hook was the largest remaining cost.** About 10% of the hooks arm's spend came after a
  block, which fired in 42 of 68 runs and changed a fix once. Replaying the transcripts: agents had
  run a test after their last edit in 67 of those 68 runs before the hook fired; it blocked because
  they ran a different test file than the one Skyhook listed, or had not opened a caller. The hook
  now blocks only when no test runner came back after the newest changed file was written (tool
  result timestamps against file modification times). Callers it lists, but no longer demands.
  A check that the code a diff replaced still appears unchanged elsewhere was tried and dropped: on
  172 final diffs it fired 37 times, almost all on passing runs.
- **Lexical misroutes are real.** sc-mergeddep's report tells the incident (a work item parked at
  `captain_required`) before the cause (the dependency check), and the narrative's rarer words win.

Route changes, scored offline first (an evaluator that checks whether each bug's fix lines fall
inside a start range, no agent runs):

- A request numbered "(1) ... (2) ..." is routed one part at a time, without the shared preamble
  (repeated in every part, the incident story pulled them all to the same code). On sc-faultpr the
  PR-closer fix moved from fourth start to first.
- Text the request quotes is looked up verbatim with `git grep` over every tracked text file,
  ignoring backslashes, retried at its longest prefix ending on punctuation (`.test.mjs` is quoted
  because the code lacks it; `.test.` is there), and listed when it appears in at most eight
  places outside tests and docs. On sc-captainrerun the quoted refusal message points at the fix
  line; on sc-testmjs `.spec.` lists all three fix sites, none of which a start range covered.
- Tried and not kept, because none beat the current ranking on the 17 bugs: query term frequency,
  keeping repeated template words, up-weighting "must/should" sentences, file scores from the best
  units instead of whole-file BM25, and a best-line-window proximity score.

Results (the p3 build, 68 runs, against the same baseline):

| bugs | pass | cost | turns | exploration calls | calls to first fix edit |
|---|---|---|---|---|---|
| 9 original | 31/36 vs 30/36 | **0.81×** (p<0.001) | **0.66×** (p<0.001) | **0.58×** (p<0.001) | **0.58×** (p<0.001) |
| 8 new, harder | 24/32 vs 24/32 | 1.00× (p=0.96) | 0.91× (p=0.19) | **0.75×** (p=0.001) | **0.74×** (p<0.001) |
| all 17 | 55/68 vs 54/68 | **0.89×** (p=0.001) | **0.77×** (p<0.001) | **0.65×** (p<0.001) | **0.65×** (p<0.001) |

Against the previous build directly, cost is 0.97× (p=0.27) and turns 0.93× (p=0.13): in the right
direction, not significant. The Stop hook fired in 6 of 68 runs; each time the agent had edited after
its last test run, ran the tests once, and finished.

Still open:

- **Misroutes still cost.** sc-mergeddep reaches the fix later than baseline (7.0 vs 5.5 calls to
  the first fix edit), and one sc-blocking run followed a start into `station.ex` and edited the
  wrong file. The harder 8 bugs show no cost saving.
- **Two bugs fail in every arm** on hidden tests that pin choices the report does not state:
  sc-recoverybrief (a brief must not follow its stage into a later generation) and tw-revnum (the
  test expects a particular mocked call). They still count for cost and turns.

Bench changes that matter for anyone rerunning it: run mix with `MIX_ENV=test` (an exported
`MIX_ENV=dev` hides `test/support` and fails some graders before and after the fix), count an
ungraded run as missing, not failed, and replace a hidden test that checks a fix's spelling with
one that checks its behaviour (`grade-overrides/`).

## Fourth pass: the two always-failing bugs, misroutes, and the test that pins a change (2026-12)

- **Both always-failing bugs were graders.** tw-revnum's hidden test served a car's existing
  revisions only through the sync store; runs that read them from the API (`fetchTuneRevisions`)
  fixed the bug and failed. The override serves the same revisions through both, keeping the
  API's contract (a full fetch drops soft-deleted rows). sc-recoverybrief's fix shipped a test that
  pins what a per-task brief does when a later operator retry regenerates its stage; the report
  never says, and no run in any arm chose what it pins. The override drops that one test. Both
  overrides fail on the pre-fix code and pass on the fix. Regraded, tw-revnum passes every run in
  every arm, and sc-recoverybrief passes 1/4 baseline, 3/4 hooks, 2/4 p3, 2/4 p4. Earlier tables
  in this file predate the regrade (p3 is 61/68 against 59/68 after it).
- **Ranking units v2.** A function's unit now includes the comment, doc or decorator block above
  it, which says what the function is for. A module's or class's own lines split into runs between
  its functions (at most 40 lines, split at blank lines), each scored alone, so one commented
  module attribute is not diluted by the rest of a long module. Offline, fix sites inside a start
  range went from 16 to 19 of 61.
- **Files past the starts carry their best lines.** "Also likely" in the brief and the MCP route
  lists `path:first-last` for the best unit in each file, not just the path.
- **Cost is now also reported as wcost.** A run's first model call writes the prompt cache
  ($4/M) unless an identical prompt was cached moments before, which depends on queue order, not on
  the arm. wcost bills that first write as a read ($0.10/M).

Results (the p4 build, 68 runs, against the same baseline, after the regrade):

| bugs | pass | cost | wcost | turns | exploration calls | calls to first fix edit |
|---|---|---|---|---|---|---|
| 9 original | 30/36 vs 30/36 | **0.78×** (p<0.001) | **0.67×** (p<0.001) | **0.64×** (p<0.001) | **0.54×** (p<0.001) | **0.55×** (p<0.001) |
| 8 new, harder | 30/32 vs 29/32 | 0.94× (p=0.15) | 0.89× (p=0.06) | **0.80×** (p=0.001) | **0.74×** (p<0.001) | **0.73×** (p<0.001) |
| all 17 | 60/68 vs 59/68 | **0.85×** (p<0.001) | **0.76×** (p<0.001) | **0.71×** (p<0.001) | **0.62×** (p<0.001) | **0.63×** (p<0.001) |

Against p3 directly the gains are in the right direction (turns 0.93×, p=0.10) and not
significant. sc-mergeddep reaches the fix in 6.0 calls (p3 7.0, baseline 5.5).

**sc-blocking failed on a test the agent never ran.** All four p4 runs failed it; three had edited
the right file (`evidence.ex`, adding a kind to `@blocking_kinds`) and broke route handling that
the existing `evidence_preflight_test.exs` already checks. No failing run in any arm ran that test.
Two changes:

- `skyhook impact` treats a changed constant or module attribute as a change to the functions in
  its file that read it. Before, an edit to `@blocking_kinds` reached only tests that name the
  module. Reaching tests that mention what changed are listed first; on these diffs that is
  `evidence_preflight_test.exs`.
- The Stop hook also blocks once when tests ran after the last edit but none of them was a listed
  test that mentions what changed. Running the whole suite, the file, or a folder holding it
  counts; a helper module beside the tests is not a test to run; a run counts as after the edit by
  the file's clock or by the transcript's order (a `git stash` / `git stash pop` comparison rewrites
  the file without editing it). Replayed over all 204 recorded p4, p3 and baseline runs, this
  fires 5 times, all on failing sc-blocking runs, and on no passing run. The broader rule the third
  pass removed (block when none of the listed tests ran) would fire on 17 passing runs.

Eight sc-blocking runs on the build with both changes (p5):

| arm | pass | median cost | calls to first fix edit |
|---|---|---|---|
| baseline | 3/4 | $0.26 | 8.5 |
| p3 | 1/4 | $0.22 | 5.5 |
| p4 | 0/4 | $0.18 | 4.5 |
| p5 | **7/8** | $0.35 | 5.0 |

The hook blocked 6 of the 8. Two agents ran `evidence_preflight_test.exs`, saw it fail and changed
their fix; three had a right fix already and paid one more test run (one of them the `git stash`
case above, fixed after this run); one still failed. Passing costs more here: 1.35× baseline
(p=0.03). The full 17-bug bench was not rerun on p5; the route is unchanged from p4 and the replay
above is how the new block would have behaved on every recorded run.

## Fifth pass: the cause sentence, and a Stop-hook timestamp bug (2026-12)

- **sc-mergeddep's route was pulled by the incident, not the cause.** It passed in every arm; the
  cost was reaching the fix later (p4 6.0 calls against baseline's 5.5). The fix adds `"MERGED"`
  next to `"CLOSED"` in `evidence.ex`. The report's cause sentence ("The dependency check listed
  #542 as an open dependency with state MERGED") ranks the fix's function first of 3,791 units on
  its own, but in the whole report the incident sentence's rarer words (captain_required, sat,
  behind, park) win, and `evidence.ex` fell to eighth.
- **The route now also ranks each sentence on its own.** Each sentence's top two starts vote
  alongside the whole report's starts, which count three times as much (reciprocal-rank votes;
  starts that overlap pool them). A start two sentences rank first displaces the whole report's
  last start when no sentence holds that one; one sentence alone displaces nothing. Offline, fix
  sites in a start range went from 19 to 20 of 61 and no other bug's coverage changed. The
  weighting was picked from six tried on these same 17 bugs. It adds 100–160 ms to the prompt hook
  (sc-mergeddep: 461 → 612 ms).
- **The Stop hook misread untimed transcript copies.** A Claude Code transcript repeats a turn
  later as an `api-request-blob` entry with no timestamp. The hook took that copy's missing time as
  the test result's, so a test run after the edit read as untimed, and the hook blocked with "you
  changed this code after your last test run". Of the "no test since the edit" blocks, this made 4
  of 6 false in p3, 2 of 2 in p4 and 6 of 9 in p6 (block counts in the passes above include them).
  A result's first timestamp now stands.

Results (p6 = p5 + sentence ranking, still with the timestamp bug; 68 runs, after the regrade):

| bugs | pass | cost | wcost | turns | exploration calls | calls to first fix edit |
|---|---|---|---|---|---|---|
| 9 original | 32/36 vs 30/36 | **0.87×** (p=0.004) | **0.72×** (p<0.001) | **0.69×** (p<0.001) | **0.56×** (p<0.001) | **0.59×** (p<0.001) |
| 8 new, harder | 29/32 vs 29/32 | **0.90×** (p=0.01) | **0.82×** (p=0.001) | **0.77×** (p<0.001) | **0.65×** (p<0.001) | **0.63×** (p<0.001) |
| all 17 | 61/68 vs 59/68 | **0.88×** (p<0.001) | **0.76×** (p<0.001) | **0.72×** (p<0.001) | **0.60×** (p<0.001) | **0.61×** (p<0.001) |

Against p4 directly nothing moves significantly (wcost 1.00×, turns 1.02×, exploration calls
0.97×; every p ≥ 0.19). sc-mergeddep reaches the fix in 4.0 calls (p4 6.0, baseline 5.5) and
explores 4.0 (p4 6.5, baseline 5.5). tw-xdf's cost rose to $0.28 from $0.16 on the same number of
calls: it ran first, on a cold prompt cache, which wcost removes.

sc-blocking on p6 passed 1/4. Two failing runs got the false block, then ran `mix test` from
`apps/crew_core`, where this umbrella app does not boot (every arm hits that; all four baseline
runs did), and stopped. Eight runs on the fixed build (p7):

| arm | pass | median cost | calls to first fix edit |
|---|---|---|---|
| baseline | 3/4 | $0.26 | 8.5 |
| p4 | 0/4 | $0.18 | 4.5 |
| p5 | 7/8 | $0.35 | 5.0 |
| p6 | 1/4 | $0.21 | 6.5 |
| p7 | **6/8** | $0.21 | 7.0 |

The hook blocked 4 of the 8, every one on the named test, and none false. The two failing runs
edited `station.ex`, the brief's first start, instead of `evidence.ex`; their test runs did not
boot, and no listed test names the function they changed, so there was nothing to block on.

Still open: that `station.ex` misroute (2 of 8 on p7), and the sentence weighting, which has been
measured only on the bugs it was tuned on.

## Sixth pass: changes wider than a route (2026-12)

The bench above measures how soon an agent reaches *a* file the fix needs. A different question
came from planning: which files will a plan member change? A route answers it poorly. On four
MxT plan members (PRs #224 theme, #225 projects, #227 logs, #228 draft revision), each routed from
its original brief on a graph built at its base commit, the route's 20 files held 39% of files
that changed and found 18% of the 25 to 81 existing files each member changed. A quarter to half
of each member's files were new, which no path prediction can name; directory-level prediction
did no better.

Two additions, scored the same way (existing changed files, tests included):

| what | files listed | precision | recall |
|---|---|---|---|
| route (today) | ≤20 | 39% | 18% |
| `route --wide` | 50 | 32% | 34% |
| `route --wide` | 100 | 20% | 44% |
| `route --wide 150` | 150 | 16% | 53% |
| `impact` alsoChange, after 5 of the member's files changed (20 draws) | 50 | 37% | 46% |

`--wide` fuses the task's words over every file (BM25 on code plus path and name matches, no cap)
with git co-change seeded by the route's files. Text alone did as well at 100 on average but
varied more: 88% on the theme member, 23% on #228. History alone more than doubled recall at 50 on #227
and #228. A call-and-import fan-out from the route's files added nothing for `--wide`, so it is
left out. For `alsoChange`, the fan-out matters: matching any import from a changed file's package, not
only its class name, lifted recall from 36% to 46%, because Kotlin files import a package's
classes and top-level functions by name.

The ceiling: every signal together reaches 95% of the changed files, but only by listing about
450 of the repo's 550. A brief that describes a feature rather than the code (#225's "customers,
cars and revisions") gives the text nothing to match: 8% recall in the route, 32% at 100.
Four members from one repository is a small sample; treat the numbers as a direction.

New files were measured too, and nothing ships for them. Of the 102 code files the four members
created, 59 went into directories that did not exist at the base commit. Naming ten directories
(the new file's own, or the nearest existing one above it, counts as a hit) placed 36% of them when
the directories came from the `--wide` footprint (84% on the theme member, 0% on #227). Taking
the ten directories where the repo's recent commits added files placed 51%, but that list was the
same for every member (the replay tests, `ui/components`): it describes the repo, not the task.
Neither tells an agent where its new files belong.

## The honest takeaway

Skyhook's measured value is not correctness, and not a headline token multiplier. It is
**less searching**: with the route in the prompt, agents made about 40% fewer exploration calls
and reached the fix 39% sooner, for 12% less cost (24% with the first cache write billed as a
read) and 28% fewer turns across 17 bugs (13% less cost and 31% fewer turns on the original 9;
10% less cost and 23% fewer turns on the harder 8). Per task that is modest.
Across many tasks, a consistent cost reduction plus a tighter variance is a real, defensible win,
and it is one you can reproduce with the method above rather than take on faith.

Caveats: both bugs were ultimately solvable by the baseline agent, so a bug the baseline
genuinely cannot locate might still show a correctness benefit — these did not produce one.
n is small (4 per side per bug); the effect is consistent but not precise. Results are for
one agent and one model; a weaker model may lean on Skyhook more.
