# shellcheck shell=bash
# Shared helpers for the tests: a fake `gh` on PATH, fixtures, and assertions.
set -uo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
FAILED=0
PASSED=0

setup() {
  FAKE_GH=$(mktemp -d)
  BIN=$(mktemp -d)
  ln -s "$ROOT/tests/action/fake-gh" "$BIN/gh"
  JQ=$(command -v jq) # `gh` has its own, whatever a test puts first on the PATH
  export JQ FAKE_GH PATH="$BIN:$PATH" GH_TOKEN=fake REPO=acme/app
  : > "$FAKE_GH/calls"
}

serve() { # serve <endpoint> <json>
  printf '%s' "$2" > "$FAKE_GH/$(printf '%s' "$1" | tr '/?&=' '____')"
}

check() { # check <name> <expected substring> <actual>
  if grep -qxF -- "$2" <<<"$3"; then
    PASSED=$((PASSED + 1))
  else
    FAILED=$((FAILED + 1))
    # shellcheck disable=SC2001
    printf 'FAIL %s\n  expected line: %s\n  got:\n%s\n' "$1" "$2" "$(sed 's/^/    /' <<<"$3")"
  fi
}

refute() { # refute <name> <unexpected line> <actual>
  if grep -qxF -- "$2" <<<"$3"; then
    FAILED=$((FAILED + 1))
    printf 'FAIL %s\n  unexpected line: %s\n' "$1" "$2"
  else
    PASSED=$((PASSED + 1))
  fi
}

finish() {
  printf '%s: %d passed, %d failed\n' "$(basename "$0")" "$PASSED" "$FAILED"
  [ "$FAILED" -eq 0 ]
}
