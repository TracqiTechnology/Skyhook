#!/usr/bin/env bash
# Writes the record that later runs of a pull request look for (passed.sh): tested-tree.json, with the
# commit whose tests passed, its source tree and the commit it was compared with. Prints name=<name>
# and file=<path> for the upload step.
#
# After a run that failed, NOT_PASSED names the tests that did not pass, one to a line. The file is then
# partly-tested-tree.json, which lists them too. Without a name in it there is no telling, and no record.
#
# The tree comes from the local checkout when it holds the commit, else from the API.
#
# Env: RECORD (the `record` output of `affected`: name, base, commit), EVENT, RUN_ID, RUN_ATTEMPT,
# RUNNER_TEMP, NOT_PASSED (a file; empty when everything passed), and GH_TOKEN + REPO for the API.
set -euo pipefail

read -r name base sha rest <<<"${RECORD:-}"
[[ "${name:-}" =~ ^affected-pr-[0-9]+-[A-Za-z0-9._-]+$ && "${base:-} ${sha:-}" =~ ^[0-9a-f]{40}\ [0-9a-f]{40}$ && -z "${rest:-}" ]] ||
  { echo "::error::Not a record from \`affected\`: ${RECORD:-}" >&2; exit 1; }
[[ "${RUN_ID:-}" =~ ^[0-9]+$ ]] || { echo "::error::No run id" >&2; exit 1; }
[[ "${RUN_ATTEMPT:-}" =~ ^[1-9][0-9]*$ ]] || { echo "::error::No run attempt" >&2; exit 1; }

file=tested-tree.json failed='[]'
if [ -n "${NOT_PASSED:-}" ]; then
  file=partly-tested-tree.json
  failed=$(jq -Rn '[inputs | select(. != "")]' "$NOT_PASSED" 2>/dev/null) || failed='[]'
  [ "$failed" != '[]' ] || { echo "The run doesn't tell which tests passed, so the next one repeats them." >&2; exit 0; }
fi

tree=$(git rev-parse --verify --quiet "$sha^{tree}" 2>/dev/null) || tree=""
if ! [[ "$tree" =~ ^[0-9a-f]{40}$ ]]; then
  tree=$(gh api "repos/$REPO/git/commits/$sha" --jq '.tree.sha') || tree=""
fi
[[ "$tree" =~ ^[0-9a-f]{40}$ ]] || { echo "::error::Could not read the tree of $sha" >&2; exit 1; }

mkdir -p "$RUNNER_TEMP/$name"
file="$RUNNER_TEMP/$name/$file"
jq -n --arg tree "$tree" --arg sha "$sha" --arg event "${EVENT:-}" --arg base "$base" \
  --argjson run_id "$RUN_ID" --argjson run_attempt "$RUN_ATTEMPT" --argjson failed "$failed" \
  '{tree: $tree, sha: $sha, event: $event, run_id: $run_id, run_attempt: $run_attempt, base: $base}
    + if $failed == [] then {} else {failed: $failed} end' > "$file"
echo "name=$name"
echo "file=$file"
