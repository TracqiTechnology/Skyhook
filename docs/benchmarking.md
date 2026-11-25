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

## Does the route pack point at the right files?

The agent runs above say what Skyhook changes for one bug. A cheaper check, which
scales to many tasks and repositories, is whether the route pack names the files a
real change touched.

Replay a repository's history. For each of the 60 most recent commits on the default
branch, give `skyhook route` the commit message as the task, with the repository as it
stands today, and check the pack against the commit:

- **Truth** is the non-test source files the commit modified (not added) that still
  exist. Commits with none, or more than 10, are skipped, as are release, revert and
  Skyhook/BurnPlan commits.
- **Any-hit** is the share of commits where at least one of those files is among the
  pack's likely edit targets (up to 20). **Top five** counts only the first five.
- **Test listed** is the share of commits that modified a test where at least one of
  those tests is among the pack's relevant tests.

Results on nine production repositories, with the `implementation` profile:

| Repository | Stack | Any-hit | Top five | Test listed |
| --- | --- | --- | --- | --- |
| Force-Server | Kotlin, Spring | 93% | 78% | 93% |
| skeleton-crew | Elixir umbrella | 93% | 77% | 54% |
| billfold-ios | Swift | 92% | 63% | 83% |
| OBD2 (Android) | Kotlin, Android | 88% | 78% | 92% |
| TrackLite | Kotlin, Android | 85% | 72% | 85% |
| tracqi-ios | Swift | 85% | 75% | 82% |
| billfold-web | TypeScript, Next.js | 80% | 47% | 64% |
| tracqi-web | TypeScript, Next.js | 77% | 57% | 57% |
| billfold (backend) | Kotlin, Spring | 75% | 58% | 93% |
| **Mean** | | **85%** | **67%** | **78%** |

This flatters the pack in one way: a commit message often names what it changed, which a
real task description may not. It understates it in another: the agent needs a correct
place to start, not every file the change touched.

## A larger rerun: nine real bugs

The experiment above used an older Skyhook, two bugs and four runs a side. In November
2026 it was rerun on the current Skyhook, with nine real bugs from three production
repositories and 78 runs in all. It did not reproduce the result.

Method, the same ground-truth approach with these specifics:

- **Bugs:** fixes that shipped with a regression test, in tracqi-web and billfold-web
  (TypeScript, Next.js) and skeleton-crew (an Elixir umbrella app of about 1,900 files).
  For each, the fix's test was checked to fail on the parent commit and pass with the fix.
- **Tree:** the fix's parent commit, imported into a fresh repository with no history.
- **Task:** a symptom-only bug report written from the commit message, naming no file or
  function.
- **Grading:** the fix's own tests, added only after the run. The agent never saw them.
- **Agent:** Claude Code, headless, on Sonnet 5.5, with user settings, hooks and user MCP
  servers excluded.
- **Without Skyhook:** `.skyhook/`, the instruction block and the MCP entry removed, and
  the `skyhook` command unavailable.
- **With Skyhook:** `skyhook init --provider static` and `skyhook wire --agent claude`, so
  the MCP server loads with `alwaysLoad` and the agent is told to call `route` first.
- **Runs:** five a side for the six Elixir bugs and three a side for the three TypeScript
  bugs, in shuffled order.

| Bug | Repository | Runs a side | Median turns, without → with | Worst run, without → with | Fixed, without · with | Mean cost, without → with |
| --- | --- | --- | --- | --- | --- | --- |
| XDF maps filed one category off | tracqi-web | 3 | 11 → 8 | 13 → 10 | 3/3 · 3/3 | $0.22 → $0.26 |
| blank definition fields empty the library | tracqi-web | 3 | 8 → 9 | 10 → 22 | 3/3 · 2/3 | $0.19 → $0.26 |
| a stale read undoes a save | billfold-web | 3 | 5 → 8 | 5 → 8 | 2/3 · 3/3 | $0.11 → $0.12 |
| `.test.mjs` files not seen as tests | skeleton-crew | 5 | 10 → 9 | 13 → 11 | 4/5 · 2/5 | $0.18 → $0.18 |
| live-session re-adoption counted as a ghost recovery | skeleton-crew | 5 | 13 → 12 | 26 → 20 | 2/5 · 2/5 | $0.22 → $0.24 |
| wip ref not passed to the invariant check | skeleton-crew | 5 | 9 → 10 | 16 → 18 | 5/5 · 5/5 | $0.18 → $0.20 |
| stale base-ref override wins over newer commits | skeleton-crew | 5 | 9 → 14 | 17 → 16 | 5/5 · 5/5 | $0.19 → $0.23 |
| transcript output shields a zombie forever | skeleton-crew | 5 | 14 → 16 | 17 → 21 | 1/5 · 0/5 | $0.25 → $0.31 |
| a timeout approves a branch with no commits | skeleton-crew | 5 | 20 → 19 | 33 → 38 | 3/5 · 4/5 | $0.34 → $0.37 |

| | Without Skyhook | With Skyhook |
| --- | --- | --- |
| Median turns | 10 | 11 |
| Runs over 1.5× their bug's median turns | 4 of 39 | 9 of 39 |
| Fixed, by the hidden test | 28 of 39 | 26 of 39 |
| Search and read steps per run (mean) | 10.5 | 9.7 |
| Cost per run (mean) | $0.21 | $0.25 |

- **Turns: no difference.** Within each bug, runs with Skyhook took 1.08× the turns of
  runs without (geometric mean; stratified permutation test, p = 0.34).
- **Worst case: not tighter.** The narrowing of the first experiment did not reappear.
- **Cost: about 14% higher** with Skyhook, $0.03 a run (p = 0.04): the route pack is read
  and the exploration that follows is about the same.
- **Correctness: no difference.**
- **The route pack was usually right, and it did not matter.** The agent called `route`
  first in 36 of 39 runs. The pack listed the file the real fix changed in its top five
  in 29 of those 36 runs, and missed it for one bug every time. The agent then searched
  and read about as much as without it.

These bug reports use the code's own words ("zombie sweep", "ghost recovery",
"base_ref_override"), so a search finds the right file in a step or two and the pack has
little left to save. The first experiment's bug was chosen for a symptom far from its
cause. Whether Skyhook saves turns on bugs like that is still open; on bugs like these, it
does not.

## The honest takeaway

Skyhook's measured value is not correctness, and not a headline token multiplier. The
first experiment suggested efficiency and predictability: a quarter to a third less cost,
roughly half the turns, and a clamped worst case. The larger rerun found none of that.
What holds up is narrower: the route pack usually names the right files (85% any-hit
across nine repositories), and an agent wired with `alwaysLoad` reads it first. Turning
that into fewer turns has not been shown on bugs whose reports name the code they touch.

Caveats: both experiments used one agent and one model, and Sonnet locates most of these
bugs on its own within a few searches. A weaker model, a bug whose symptom does not name
its cause, or a task that is not a bug fix may lean on Skyhook more. Neither experiment
measured those.
