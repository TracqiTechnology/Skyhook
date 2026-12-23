#!/usr/bin/env bash
# The commit to compare with: `base=<sha>`, or `base=` for none, which does everything.
#
# A merge queue entry starts from the entry ahead of it, not from the branch. A queue that asks only
# the last entry of a group to pass (GitHub's "require all queue entries to pass" is off) lands the
# ones ahead with it even when they failed. So an entry is compared with the branch, and answers for
# every change it would land.
#
# Env: GIVEN (the caller's), QUEUE_REF (the ref a merge queue lands on), OTHER (another event's base),
# GH_TOKEN (`contents: read`), REPO (owner/name).
set -uo pipefail

if [ -n "${GIVEN:-}" ]; then
  base=$GIVEN
elif [ -n "${QUEUE_REF:-}" ]; then
  base=$(gh api "repos/$REPO/git/ref/${QUEUE_REF#refs/}" --jq '.object.sha // ""' 2>/dev/null) || base=""
  if ! [[ "$base" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Could not look up ${QUEUE_REF#refs/heads/}." >&2
    base=""
  fi
else
  base=${OTHER:-}
fi
echo "base=$base"
