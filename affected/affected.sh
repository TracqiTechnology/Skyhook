#!/usr/bin/env bash
# Builds and tests what the change needs, with `skyhook affected`.
#
# Every doubt does everything: ALL=true, no base to compare against, or a base this checkout
# doesn't have.
#
# TESTED is an earlier commit of this work whose tests passed (passed.sh finds it): what neither the
# change nor the difference from that commit reaches is not run again. FAILED is a file with the tests
# that did not pass there, which are.
#
# With RUN=true the tests that fail now are written to NOT_PASSED, for the record. With RUN=false
# EXPECT gets what a report will call each planned test, for `affected/passed`.
#
# Env: ALL, BASE, TESTED, FAILED, NOT_PASSED, EXPECT, RUN, TOOLS (build tools, separated by spaces; none means every one), THROUGH (put
# before each command), SKYHOOK (the command, for example `python -m skyhook`).
set -uo pipefail

null_sha=0000000000000000000000000000000000000000
read -ra skyhook <<<"${SKYHOOK:?}"
what=()

everything() {
  echo "::notice::Building and testing everything: $1"
  what=(--all)
}

if [ "${ALL:-}" = true ]; then
  everything "the caller asked for it"
elif [ -z "${BASE:-}" ] || [ "$BASE" = "$null_sha" ]; then
  everything "no base commit to compare against"
else
  # A shallow checkout has neither the base nor the commit where the change left it.
  if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
    git fetch --quiet --no-tags --unshallow origin || true
  fi
  if git merge-base "$BASE" HEAD > /dev/null 2>&1; then
    what=(--base "$BASE")
    [ -z "${TESTED:-}" ] || what+=(--tested "$TESTED" ${FAILED:+--failed "$FAILED"})
  else
    everything "$BASE and this commit have no common commit in this checkout"
  fi
fi

for tool in ${TOOLS:-}; do what+=(--tool "$tool"); done

if [ -n "${GITHUB_OUTPUT:-}" ]; then
  plan=$("${skyhook[@]}" affected "${what[@]}" ${EXPECT:+--expect "$EXPECT"} --json) || exit 2
  # Skyhook has no command for an Xcode project: its tests alone say that there is something to do.
  needed=$(jq '[.projects[] | (.build_commands, .test_commands, (select(.known == false) | .tests // []))[]] != [] or .unknown != []' <<<"$plan") || needed=true
  # The run that failed may have stopped before its other steps, which go by this.
  [ -z "${TESTED:-}" ] || [ -z "${FAILED:-}" ] || needed=true
  echo "needed=$needed" >> "$GITHUB_OUTPUT"
  file=$(mktemp "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/affected-plan.XXXXXX") && jq -c . <<<"$plan" > "$file" && echo "file=$file" >> "$GITHUB_OUTPUT"
  delimiter=plan-$RANDOM$RANDOM
  printf 'plan<<%s\n%s\n%s\n' "$delimiter" "$(jq -c . <<<"$plan")" "$delimiter" >> "$GITHUB_OUTPUT"
fi
if [ "${RUN:-true}" = true ]; then
  what+=(--run ${NOT_PASSED:+--not-passed "$NOT_PASSED"})
  [ -z "${THROUGH:-}" ] || what+=(--through "$THROUGH")
  "${skyhook[@]}" affected "${what[@]}"
else
  "${skyhook[@]}" affected "${what[@]}"
fi
