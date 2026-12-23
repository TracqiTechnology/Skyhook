#!/usr/bin/env bash
# affected/passed/not-passed.sh: which planned tests the reports of a failed job don't show to have passed.
# shellcheck source=tests/action/lib.sh
source "$(dirname "$0")/lib.sh"
setup

work=$(mktemp -d)
name=affected-pr-7-ci.yml-unit-123
mkdir -p "$FAKE_GH/99/$name-expected" "$work/shard 1" "$work/shard-2"
echo '{"a/ATest.kt": {"a.ATest": ["x"]}, "b/BTest.kt": {"b.BTest": ["x"]}, "c/CTest.kt": {"c.CTest": ["x"]}}' > "$FAKE_GH/99/$name-expected/expected.json"
report() { echo "<testsuite><testcase classname='$2' name='x'>${3:-}</testcase></testsuite>" > "$work/$1/TEST-$2.xml"; }
run() {
  local file
  file=$(env RECORD="$name base sha" RUN_ID=99 RUNNER_TEMP="$work" REPORTS="$work/shard 1
$work/shard-2
" "$@" bash "$ROOT/affected/passed/not-passed.sh" 2>/dev/null) || { echo none; return; }
  [ -n "$file" ] || return 0
  tr '\n' ' ' < "$file"
}

report "shard 1" a.ATest
report shard-2 b.BTest "<failure/>"
check "the one that failed, and the one that never ran" "b/BTest.kt c/CTest.kt " "$(run)"
check "a job that left no reports passed none" "a/ATest.kt b/BTest.kt c/CTest.kt " "$(run REPORTS="$work/nowhere")"
report shard-2 b.BTest
report shard-2 c.CTest
check "reports that know of no failure don't explain the job's" "none" "$(run)"
check "when all went well there is nothing to look for" "" "$(run STATUS=success OUTCOME=success)"
check "nor without reports, in the job of the tests" "" "$(run STATUS=success REPORTS=)"
check "but another job's failure counts" "b/BTest.kt " "$(report shard-2 b.BTest "<failure/>"; run STATUS=success OUTCOME=failure)"
check "without reports too" "none" "$(run STATUS=success OUTCOME=failure REPORTS=)"
check "and one that isn't told goes by the reports" "b/BTest.kt " "$(run STATUS=success)"
check "without the plan there is no telling" "none" "$(run RUN_ID=98)"
check "nor without a place to look" "none" "$(run REPORTS=)"
rm -rf "$work"
finish
