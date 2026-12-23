#!/usr/bin/env bash
# affected/affected.sh against a fake `skyhook` that prints its arguments.
# shellcheck source=tests/action/lib.sh
source "$(dirname "$0")/lib.sh"
setup
unset GITHUB_OUTPUT

work=$(mktemp -d)
cat > "$BIN/skyhook" <<'SH'
#!/usr/bin/env bash
case "$*" in *--json*) cat "$FAKE_GH/plan" ;; *) echo "skyhook $*" ;; esac
case "$*" in *--run*) exit "${FAKE_EXIT:-0}" ;; esac
SH
chmod +x "$BIN/skyhook"
plan() { printf '{\n "projects": [%s],\n "unknown": [%s]\n}\n' "${1:-}" "${2:-}" > "$FAKE_GH/plan"; }
plan
commit() { git -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m "$1"; }
git init -q -b main "$work/origin" && cd "$work/origin" && commit one && commit two && commit three
first=$(git rev-parse HEAD~2)
run() { env SKYHOOK=skyhook "$@" bash "$ROOT/affected/affected.sh" 2>&1; }

check "compares with the base" "skyhook affected --base $first --run" "$(run BASE="$first")"
check "no base does everything" "skyhook affected --all --run" "$(run BASE=)"
check "a new branch's push does everything" "skyhook affected --all --run" "$(run BASE=0000000000000000000000000000000000000000)"
check "an unknown base does everything" "skyhook affected --all --run" "$(run BASE=1111111111111111111111111111111111111111)"
check "the merge queue does everything" "skyhook affected --all --run" "$(run ALL=true BASE="$first")"
check "one build tool, behind a prefix" "skyhook affected --base $first --tool gradle --tool node --run --through nice -n 10" \
  "$(run BASE="$first" TOOLS="gradle node" THROUGH="nice -n 10")"
check "everything of one build tool" "skyhook affected --all --tool gradle --run" "$(run BASE= TOOLS=gradle)"
check "what an earlier run passed is left out" "skyhook affected --base $first --tested $first --tool node --run" \
  "$(run BASE="$first" TESTED="$first" TOOLS=node)"
check "but for the tests that failed in it" "skyhook affected --base $first --tested $first --failed /a b --run" \
  "$(run BASE="$first" TESTED="$first" FAILED="/a b")"
check "which mean nothing by themselves" "skyhook affected --base $first --run" "$(run BASE="$first" FAILED=/a)"
check "the tests that fail now are written down" "skyhook affected --base $first --run --not-passed /n --through nice" \
  "$(run BASE="$first" NOT_PASSED=/n THROUGH=nice)"
check "but not when everything runs" "skyhook affected --all --run" "$(run ALL=true BASE="$first" TESTED="$first")"
check "only the plan" "skyhook affected --base $first" "$(run RUN=false BASE="$first")"
run FAKE_EXIT=7 BASE="$first" > /dev/null; check "the exit code comes through" 7 "$?"

git clone -q --depth 1 "file://$work/origin" "$work/shallow"
cd "$work/shallow" || exit 1
check "a shallow checkout gets its history" "skyhook affected --base $first --run" "$(run BASE="$first")"

run BASE="$first" GITHUB_OUTPUT="$work/output" > /dev/null
check "the plan is an output, on one line" '{"projects":[],"unknown":[]}' "$(cat "$work/output")"
cat > "$BIN/spy" <<'SH'
#!/usr/bin/env bash
echo "$*" >> "$FAKE_GH/asked"
exec skyhook "$@"
SH
chmod +x "$BIN/spy"
run RUN=false BASE="$first" EXPECT=/e SKYHOOK=spy GITHUB_OUTPUT="$work/ignored" > /dev/null
check "a plan says what the reports will name" "affected --base $first --expect /e --json" "$(cat "$FAKE_GH/asked")"
check "nothing is needed" "needed=false" "$(cat "$work/output")"
needs() { plan "$@"; : > "$work/output"; run RUN=false BASE="$first" GITHUB_OUTPUT="$work/output" > /dev/null; cat "$work/output"; }
check "tests are" "needed=true" "$(needs '{"build_commands":[],"test_commands":[["npx"]]}')"
check "a build is" "needed=true" "$(needs '{"build_commands":[["npx"]],"test_commands":[]}')"
plan; : > "$work/output"; run RUN=false BASE="$first" TESTED="$first" FAILED=/a GITHUB_OUTPUT="$work/output" > /dev/null
check "after a run that failed, the job's other steps are, whatever is left of the tests" "needed=true" "$(cat "$work/output")"
needs '{"build_commands":[["npx"]],"test_commands":[]}' > /dev/null
check "the plan is in a file too" "$(sed -n '/^plan<</{n;p;}' "$work/output")" "$(cat "$(sed -n 's/^file=//p' "$work/output")")"
check "a project with neither is not" "needed=false" "$(needs '{"build_commands":[],"test_commands":[]}')"
check "tests that the repository runs itself are" "needed=true" "$(needs '{"known":false,"build_commands":[],"test_commands":[],"tests":[{"path":"a"}]}')"
check "but not without any" "needed=false" "$(needs '{"known":false,"build_commands":[],"test_commands":[],"tests":[]}')"
check "tests that no known tool runs are" "needed=true" "$(needs '' '"a.go"')"
rm -rf "$work"
finish
