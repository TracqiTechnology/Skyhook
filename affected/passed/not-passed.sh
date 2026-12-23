#!/usr/bin/env bash
# Prints a file with the tests of a plan that did not pass, one to a line, as the reports of the run
# tell it. Prints nothing when everything passed. Fails when there is no telling, and nothing to record.
#
# Env: STATUS (how this job is doing) and OUTCOME (how the one with the tests ended, if given), RECORD (the `record` output of `affected`, whose plan left <name>-expected in this run),
# REPORTS (files and folders, one to a line), RUN_ID, RUNNER_TEMP, GH_TOKEN (`actions: read`), REPO.
set -euo pipefail

if [ "${STATUS:-}" = success ]; then
  [ "${OUTCOME:-}" != success ] || exit 0
  [ -n "${OUTCOME:-}${REPORTS:-}" ] || exit 0
fi
[ -n "${REPORTS:-}" ] || exit 1

read -r name _ <<<"${RECORD:-}"
folder=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/affected.XXXXXX")
gh run download "$RUN_ID" -R "$REPO" -n "$name-expected" -D "$folder" >&2 ||
  { echo "Could not read what was planned, so nothing is recorded." >&2; exit 1; }
places=()
while IFS= read -r place; do [ -z "$place" ] || places+=("$place"); done <<<"${REPORTS:-}"
python=$(command -v python3 || command -v python) || { echo "No Python to read the reports with." >&2; exit 1; }
"$python" -I "$(dirname "$0")/../../skyhook/reports.py" "$folder/expected.json" "${places[@]}" > "$folder/not-passed"
# If the reports show every test to have passed, then what failed is something that they know nothing of.
grep -q . "$folder/not-passed" || { echo "The reports name no test that failed, so nothing is recorded." >&2; exit 1; }
echo "$folder/not-passed"
