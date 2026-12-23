#!/usr/bin/env bash
# affected/passed.sh: finding the commit an earlier run of the same job passed for a pull request.
# shellcheck source=tests/action/lib.sh
source "$(dirname "$0")/lib.sh"
setup

work=$(mktemp -d)
commit() { git -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m "$1"; }
git init -q -b main "$work/origin" && cd "$work/origin" || exit 1
git config uploadpack.allowAnySHA1InWant true
echo one > a && git add a && commit "one"
first=$(git rev-parse HEAD)
git switch -q -c merge && echo two > a && git add a && commit "merge of the pull request"
passed=$(git rev-parse HEAD); tree=$(git rev-parse 'HEAD^{tree}')
git switch -q -c other main && commit "another branch"; other=$(git rev-parse HEAD)
git switch -q main && commit "moved on"; base=$(git rev-parse HEAD)
git branch -qD merge
git clone -q "file://$work/origin" "$work/checkout" && cd "$work/checkout" || exit 1

jobs() { serve "repos/acme/app/actions/runs/99/attempts/${2:-1}/jobs?per_page=100" "{\"jobs\":[$1]}"; }
job() { printf '{"name":"%s","runner_name":"%s","status":"%s"}' "$1" "$2" "${3:-in_progress}"; }
run() {
  env RUNNER_TEMP= RUN_ID=99 RUN_ATTEMPT=1 RUNNER=mac-1 WORKFLOW_REF=acme/app/.github/workflows/ci.yml@refs/heads/x TOOLS=gradle \
    BASE="$base" "$@" bash "$ROOT/affected/passed.sh" 2>/dev/null
}
name() { sed -n 's/^record=//p' <<<"$1"; }
record() { # record <artifact id> <sha> <tree> [base]
  jq -n --arg sha "$2" --arg tree "$3" --arg base "${4-$first}" '{sha: $sha, tree: $tree, base: $base}' > "$work/tested-tree.json"
  rm -f "$work/$1.zip"; (cd "$work" && zip -q "$1.zip" tested-tree.json)
  cp "$work/$1.zip" "$FAKE_GH/repos_acme_app_actions_artifacts_$1_zip"
}
artifact() { # artifact <id> <created> [expired] [head repository]
  printf '{"id":%s,"created_at":"%s","expired":%s,"workflow_run":{"id":5,"repository_id":1,"head_repository_id":%s}}' "$1" "$2" "${3:-false}" "${4:-1}"
}
list() { local IFS=,; serve "repos/acme/app/actions/artifacts?name=$mine&per_page=100" "{\"artifacts\":[$*]}"; }

check "without \`actions: read\` there is nothing to go by" "" "$(run PR=7)"
jobs "$(job "unit (a/b)" mac-1),$(job lint mac-2),$(job setup mac-1 completed)"
mine=$(name "$(run PR=7)")
check "the record is named for the pull request, workflow and job" "affected-pr-7-ci.yml-unit-a-b" "${mine%-*}"
refute "no earlier run" "tested=$passed" "$(run PR=7)"

record 1 "$passed" "$tree"
list "$(artifact 1 2026-01-01T00:00:00Z)"
check "a pull request finds its earlier run, and fetches the commit" "tested=$passed" "$(run PR=7)"
check "so does its queue entry" "tested=$passed" "$(run REF=refs/heads/gh-readonly-queue/main/pr-7-0123456789abcdef0123456789abcdef01234567)"
check "a queue on a branch with a slash" "tested=$passed" "$(run REF=refs/heads/gh-readonly-queue/release/2.0/pr-7-0123456789abcdef0123456789abcdef01234567)"
git switch -q -c landed
commit "Add a thing (#7)"; check "and the push that squashed it" "tested=$passed" "$(run REF=refs/heads/main)"
commit "Merge pull request #7 from acme/x"; check "or merged it" "tested=$passed" "$(run REF=refs/heads/main)"
commit "Fix #7 for good"; check "a push that only mentions one is not that pull request's" "" "$(run REF=refs/heads/main)"

differs() { if [ -n "$2" ] && [ "$2" != "$mine" ]; then check "$1" ok ok; else check "$1" "a name of its own" "$2"; fi; }
differs "another build tool's part has its own record" "$(name "$(run PR=7 TOOLS=node)")"
differs "another workflow too" "$(name "$(run PR=7 WORKFLOW_REF=acme/app/.github/workflows/other/ci.yml@x)")"
differs "and a step that runs them another way" "$(name "$(run PR=7 THROUGH="env DB=pg16")")"
temp=$(mktemp -d)
check "the first of two steps that are alike has a record" "$mine" "$(name "$(run PR=7 RUNNER_TEMP="$temp")")"
check "the second has none" "" "$(run PR=7 RUNNER_TEMP="$temp")"
rm -rf "$temp"; temp=$(mktemp -d)
check "a step that only plans" "$mine" "$(name "$(run PR=7 RUN=false RUNNER_TEMP="$temp")")"
check "leaves the record to the one that runs" "$mine" "$(name "$(run PR=7 RUN=true RUNNER_TEMP="$temp")")"
rm -rf "$temp"
check "the order of the tools doesn't matter" "$(name "$(run PR=7 TOOLS="node gradle")")" "$(name "$(run PR=7 TOOLS="gradle node")")"
jobs "$(job "unit (a-b)" mac-1)"; differs "another leg of the matrix, however alike" "$(name "$(run PR=7)")"
jobs "$(job "unit (a/b)" mac-1),$(job other mac-1)"; check "a job it can't tell apart gets none" "" "$(run PR=7)"
jobs "$(job "unit (a/b)" mac-2)"; check "nor does one it can't find" "" "$(run PR=7)"
jobs "$(job "unit (a/b)" mac-1)" 2
again=$(run PR=7 RUN_ATTEMPT=2)
refute "a second attempt looks at no record" "tested=$passed" "$again"
check "but makes one" "record=$mine" "$again"
jobs "$(job "unit (a/b)" mac-1)"

record 1 "$passed" "$tree" "$other"
refute "a run compared with another branch says nothing of that branch's changes" "tested=$passed" "$(run PR=7)"
record 1 "$passed" "$tree" "$base"
check "the same base will do" "tested=$passed" "$(run PR=7)"
refute "without a base nothing can be compared" "tested=$passed" "$(run PR=7 BASE=)"
jq -n --arg sha "$passed" --arg tree "$tree" '{sha: $sha, tree: $tree}' > "$work/tested-tree.json"
(cd "$work" && rm -f 1.zip && zip -q 1.zip tested-tree.json && cp 1.zip "$FAKE_GH/repos_acme_app_actions_artifacts_1_zip")
refute "nor with a record that has none" "tested=$passed" "$(run PR=7)"
record 1 "$passed" "$tree"

record 2 "$(git rev-parse HEAD)" "$(git rev-parse 'HEAD^{tree}')"
list "$(artifact 1 2026-01-01T00:00:00Z)" "$(artifact 2 2026-01-02T00:00:00Z)"
check "the newest run counts" "tested=$(git rev-parse HEAD)" "$(run PR=7)"
list "$(artifact 1 2026-01-01T00:00:00Z)" "$(artifact 2 2026-01-02T00:00:00Z true)"
check "an expired one doesn't" "tested=$passed" "$(run PR=7)"
list "$(artifact 1 2026-01-01T00:00:00Z)" "$(artifact 2 2026-01-02T00:00:00Z false 5)"
check "a fork's doesn't" "tested=$passed" "$(run PR=7)"
list "$(artifact 1 2026-01-01T00:00:00Z)" "$(artifact 2 2026-01-02T00:00:00Z false null)"
check "nor one whose fork is gone" "tested=$passed" "$(run PR=7)"

list "$(artifact 1 2026-01-01T00:00:00Z)" "$(artifact 2 2026-01-02T00:00:00Z | sed 's/"id":5/"id":99/')"
check "nor one of this very run" "tested=$passed" "$(run PR=7)"

list "$(artifact 1 2026-01-01T00:00:00Z)"
record 1 "$passed" "$(git rev-parse 'HEAD^{tree}')"
check "a record whose tree is not the commit's" "record=$mine" "$(run PR=7)"
record 1 1111111111111111111111111111111111111111 "$tree"
check "a commit that is gone" "record=$mine" "$(run PR=7)"
rm "$FAKE_GH/repos_acme_app_actions_artifacts_1_zip"
check "a record that can't be read" "record=$mine" "$(run PR=7)"

record 1 "$passed" "$tree"
git clone -q --depth 1 "file://$work/origin" "$work/shallow" && cd "$work/shallow" || exit 1
check "a shallow checkout gets the history it needs" "tested=$passed" "$(run PR=7)"
rm -rf "$work"
finish
