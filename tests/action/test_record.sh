#!/usr/bin/env bash
# affected/passed/record.sh: writes the record that passed.sh looks for, from the checkout when it
# holds the commit, else from the API.
# shellcheck source=tests/action/lib.sh
. "$(dirname "$0")/lib.sh"

setup
work=$(mktemp -d)
git -C "$work" init -q
git -C "$work" -c user.name=t -c user.email=t@example.invalid commit -q --allow-empty -m one
sha=$(git -C "$work" rev-parse HEAD)
tree=$(git -C "$work" rev-parse 'HEAD^{tree}')
base=1111111111111111111111111111111111111111
name=affected-pr-7-ci.yml-unit-a-b-123
record() { (cd "$work" && env EVENT=pull_request RUN_ID=77 RUN_ATTEMPT=2 RUNNER_TEMP="$work/temp" "$@" bash "$ROOT/affected/passed/record.sh" 2>/dev/null); }

out=$(record RECORD="$name $base $sha")
check "the artifact has the record's name" "name=$name" "$out"
check "and its file the one that passed.sh reads" "file=$work/temp/$name/tested-tree.json" "$out"
check "which says what passed" \
  "{\"tree\":\"$tree\",\"sha\":\"$sha\",\"event\":\"pull_request\",\"run_id\":77,\"run_attempt\":2,\"base\":\"$base\"}" \
  "$(jq -c . "$work/temp/$name/tested-tree.json")"
check "the checkout spares the API" "" "$(cat "$FAKE_GH/calls")"

other=3333333333333333333333333333333333333333
api_tree=4444444444444444444444444444444444444444
serve "repos/acme/app/git/commits/$other" "{\"tree\":{\"sha\":\"$api_tree\"}}"
record RECORD="$name $base $other" > /dev/null
check "a job without the commit asks the API" "$api_tree" "$(jq -r .tree "$work/temp/$name/tested-tree.json")"

rm -rf "$work/temp"
fails() { record "$2" > /dev/null; check "$1" "1 none" "$? $([ -e "$work/temp" ] && echo some || echo none)"; }
fails "a commit nobody knows gives no record" RECORD="$name $base 5555555555555555555555555555555555555555"
fails "nor does a record without a commit" RECORD="$name $base"
fails "or without a base" RECORD="$name  $sha"
fails "or under another name" RECORD="../x $base $sha"
rm -rf "$work"
finish
