#!/usr/bin/env bash
# affected/base.sh against a fake `gh`.
# shellcheck source=tests/action/lib.sh
source "$(dirname "$0")/lib.sh"
setup

given=1111111111111111111111111111111111111111
tip=2222222222222222222222222222222222222222
other=3333333333333333333333333333333333333333
base() { env -u GIVEN -u QUEUE_REF -u OTHER "$@" bash "$ROOT/affected/base.sh" 2>/dev/null; }

check "a pull request or push has its own base" "base=$other" "$(base OTHER="$other")"
check "none, as on a schedule" "base=" "$(base)"

# An entry behind another one starts from that one, which may have failed. The queue lands both when
# only the last one has to pass, so the last one answers for all of them.
serve repos/acme/app/git/ref/heads/main "{\"object\":{\"sha\":\"$tip\"}}"
check "a queue entry compares with the branch" "base=$tip" "$(base QUEUE_REF=refs/heads/main)"
serve repos/acme/app/git/ref/heads/release/1.0 "{\"object\":{\"sha\":\"$other\"}}"
check "whichever branch that is" "base=$other" "$(base QUEUE_REF=refs/heads/release/1.0)"

: > "$FAKE_GH/calls"
check "the caller's base comes first" "base=$given" "$(base GIVEN="$given" QUEUE_REF=refs/heads/main OTHER="$other")"
check "without a lookup" "" "$(cat "$FAKE_GH/calls")"

# No base is everything.
check "a failed lookup gives none" "base=" "$(base QUEUE_REF=refs/heads/gone)"
serve repos/acme/app/git/ref/heads/main '{"object":{}}'
check "nor does an answer without a commit" "base=" "$(base QUEUE_REF=refs/heads/main)"
finish
