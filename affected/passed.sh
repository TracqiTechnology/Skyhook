#!/usr/bin/env bash
# Finds the last commit of this pull request on which the tests it needed passed, so that only what
# both the change and the difference from that commit reach is run again.
#
# A passing run of the action publishes an artifact that names the commit, its tree and the base it
# was compared with. Prints:
#   record=<name>    what to publish this run's own record as; nothing when it can't be told apart
#   tested=<commit>  the commit that passed
#   failed=<file>    the tests that did not pass there, one to a line, when that run failed
# Any doubt prints no `tested`, and every test the change needs runs.
#
# A record counts only if
#   - this very step made it: the same workflow, job (a matrix leg is one of its own) and inputs, in
#     an earlier run. Two steps of one job, alike in all that, get no record;
#   - its base is behind this run's. A pull request once tested against another branch, and then
#     pointed at this one, now also brings that branch's changes, which that run left out;
#   - it is a run's first attempt that asks. Running a job again is how somebody asks for the tests
#     again.
#
# Env: GH_TOKEN (`actions: read`), REPO (owner/name), RUN_ID, RUN_ATTEMPT, RUNNER (the runner's
# name), RUNNER_TEMP, WORKFLOW_REF, RUN, TOOLS, THROUGH and SKYHOOK (the action's inputs), BASE, and
# PR (a pull request's number) or REF (github.ref, whose merge queue branch names it). On a push,
# the last commit's message names it.
set -uo pipefail

none() {
  echo "$1; running every test the change needs." >&2
  exit 0
}

pr="${PR:-}"
if [ -z "$pr" ] && [[ "${REF:-}" =~ ^refs/heads/gh-readonly-queue/.+/pr-([0-9]+)-[0-9a-f]+$ ]]; then
  pr="${BASH_REMATCH[1]}"
fi
if [ -z "$pr" ]; then
  subject=$(git log -1 --format=%s 2>/dev/null)
  if [[ "$subject" =~ ^Merge\ pull\ request\ \#([0-9]+)\  ]] || [[ "$subject" =~ \(\#([0-9]+)\)$ ]]; then
    pr="${BASH_REMATCH[1]}"
  fi
fi
[[ "$pr" =~ ^[0-9]+$ ]] || none "No pull request to look up"
[[ "${BASE:-}" =~ ^[0-9a-f]{40}$ ]] || none "No base to compare with"

# The job's own name tells matrix legs and callers of one reusable workflow apart, which github.job
# doesn't. A runner does one job at a time.
for wait in ${WAITS:-3 10 0}; do # GitHub may list a job as running only some seconds after it began
  job=$(gh api "repos/$REPO/actions/runs/$RUN_ID/attempts/$RUN_ATTEMPT/jobs?per_page=100" --jq "
    [.jobs[] | select(.status == \"in_progress\" and .runner_name == \"${RUNNER:-}\") | .name] | if length == 1 then .[0] else \"\" end" 2>/dev/null) ||
    none "Could not look up this run (the job needs \`actions: read\`)"
  [ -z "$job" ] || break
  sleep "$wait"
done
[ -n "$job" ] || none "Could not tell which job of the run this is"
workflow="${WORKFLOW_REF%%@*}"
tools=$(tr ' ' '\n' <<<"${TOOLS:-}" | grep . | sort -u | paste -sd, -)
name="$workflow / $job / $tools / ${THROUGH:-} / ${SKYHOOK:-}"
# An artifact's name takes few characters, so the checksum keeps apart what the letters don't.
readable=$(tr -cs 'A-Za-z0-9._' '-' <<<"${workflow##*/} $job" | cut -c1-80)
name="affected-pr-$pr-${readable%-}-$(cksum <<<"$name" | cut -d' ' -f1)"
# A second step with the same name can't tell its record from the first one's.
seen="${RUNNER_TEMP:-}/affected-$RUN_ID-$RUN_ATTEMPT-$name"
[ ! -e "$seen" ] || none "Another step of this job does the same"
[ -z "${RUNNER_TEMP:-}" ] || [ "${RUN:-true}" != true ] || : > "$seen"
echo "record=$name"

[ "${RUN_ATTEMPT:-1}" = 1 ] || none "This is a second attempt"

# Only a run of this repository's own code counts, not a fork's.
run=$(gh api "repos/$REPO/actions/artifacts?name=$name&per_page=100" --jq '
  [.artifacts[] | select((.expired | not) and .workflow_run.id != '"$RUN_ID"' and .workflow_run.head_repository_id == .workflow_run.repository_id)]
  | max_by(.created_at) | .workflow_run.id // ""' 2>/dev/null | tr -d '\r') || none "Could not list the earlier runs"
[[ "$run" =~ ^[0-9]+$ ]] || none "No earlier run of pull request $pr passed here"

folder=$(mktemp -d)
trap 'rm -rf "$folder"' EXIT
# `gh` unpacks it itself: Git Bash, on Windows, has no unzip.
gh run download "$run" -R "$REPO" -n "$name" -D "$folder" 2>/dev/null ||
  none "Could not read the record of the earlier run"
# The record of a run that failed has another name, so that nothing takes it for a pass.
found="$folder/tested-tree.json"
[ -e "$found" ] || found="$folder/partly-tested-tree.json"
read -r sha tree base <<<"$(jq -r '[.sha, .tree, .base] | map(. // "-") | join(" ")' "$found" 2>/dev/null | tr -d '\r')"
[[ "$sha $tree $base" =~ ^[0-9a-f]{40}\ [0-9a-f]{40}\ [0-9a-f]{40}$ ]] || none "The record of the earlier run is incomplete"

# A shallow checkout has neither the base nor the commit where the change left it.
if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
  git fetch --quiet --no-tags --unshallow origin || true
fi
git merge-base --is-ancestor "$base" "$BASE" 2>/dev/null || none "The earlier run compared with $base, which is not behind $BASE"

# A pull request's run tests a merge commit that no branch keeps, so it is rarely in the checkout.
if ! git cat-file -e "$sha^{commit}" 2>/dev/null; then
  git fetch --quiet --no-tags origin "$sha" 2>/dev/null ||
    # The checkout may not have kept its credentials. The empty value drops any it did keep:
    # GitHub refuses two.
    GIT_CONFIG_COUNT=2 \
      GIT_CONFIG_KEY_0=http.https://github.com/.extraheader GIT_CONFIG_VALUE_0="" \
      GIT_CONFIG_KEY_1=http.https://github.com/.extraheader \
      GIT_CONFIG_VALUE_1="AUTHORIZATION: basic $(printf 'x-access-token:%s' "$GH_TOKEN" | base64 | tr -d '\n')" \
      git fetch --quiet --no-tags origin "$sha" 2>/dev/null ||
    none "Could not fetch $sha, which passed earlier"
fi
[ "$(git rev-parse -q --verify "$sha^{tree}" 2>/dev/null)" = "$tree" ] || none "$sha doesn't have the tree its record names"
if [ "$found" = "$folder/partly-tested-tree.json" ]; then
  failed=$(mktemp "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/affected-failed.XXXXXX")
  jq -r '.failed[]' "$found" 2>/dev/null | tr -d '\r' > "$failed"
  [ -s "$failed" ] || none "The record of the earlier run doesn't say what failed"
  echo "Comparing with $sha, where all but $(grep -c . "$failed") of the tests passed for pull request $pr." >&2
  echo "failed=$failed"
else
  echo "Comparing with $sha, which passed earlier for pull request $pr." >&2
fi
echo "tested=$sha"
