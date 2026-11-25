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

## The honest takeaway

Skyhook's measured value is not correctness, and not a headline token multiplier. It is
**efficiency and predictability**: on the order of a quarter to a third less cost, roughly
half the turns, and — most usefully — it clamps the worst-case exploration that otherwise
makes agent cost unpredictable. Per task that is modest. Across many tasks, a consistent
cost reduction plus a tighter variance is a real, defensible win, and it is one you can
reproduce with the method above rather than take on faith.

Caveats: both bugs were ultimately solvable by the baseline agent, so a bug the baseline
genuinely cannot locate might still show a correctness benefit — these did not produce one.
n is small (4 per side per bug); the effect is consistent but not precise. Results are for
one agent and one model; a weaker model may lean on Skyhook more.
