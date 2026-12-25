#!/bin/bash
# Closed-loop E2E for auto-registration, driving the built macOS binary
# against the stateful mock cswap (no real accounts touched).
#   Run A: unregistered login -> exactly one `add`, then a re-list that
#          shows the active account.
#   Run B: MOCK_ADD_FAIL=1 -> add fails once; the cooldown holds further
#          attempts despite continued polls.
#   Run C: a different login appears in the Claude config between two polls
#          -> the app fetches it within seconds.
set -euo pipefail
cd "$(dirname "$0")/.."
BIN="macos-swift/.build/release/AISmartbar"
MOCK="$PWD/tests/mocks/mock-cswap-autoadd"
# macOS only (it launches the real Swift app); run on any other platform it is
# a pass, not a "build first" failure.
[[ "$(uname)" == "Darwin" ]] || { echo "E2E auto-registration: skipped (not macOS)"; exit 0; }
# Test the code under review, not whatever stale binary is lying around.
(cd macos-swift && swift build -c release >/dev/null 2>&1) \
  || { echo "swift build -c release failed"; exit 1; }
[ -x "$BIN" ] || { echo "build produced no binary at $BIN"; exit 1; }

# This suite launches the REAL app binary, so every way it can reach the
# outside world has to be fenced off — not just cswap. Presence is the one
# feature that does NOT go through SMARTBAR_CSWAP: it talks to git directly,
# and its repoRoot() falls back to the real checkout, so an unfenced run
# publishes a junk beacon to the real origin and overwrites the user's real
# device counts. (Observed: a test run replaced this Mac's beacon with
# "no active account" and blanked the live badges.) PRESENCE=off stops the
# remote write; CACHE_DIR keeps all other state off the user's disk.
#
# The guard below watches the ISOLATED cache, not the user's real one. The
# obvious check — fingerprint ~/.cache/ai-smartbar/presence-state.json before
# and after — looks stronger but fails at random: on any machine with the app
# installed, the real app rewrites that file on its own 300s beat, and a
# beat landing inside the ~20s test window is indistinguishable from a leak.
# (That false positive is not hypothetical; it fired here.) With presence
# disabled the app must write no presence state at all, so its absence in the
# directory we handed the child is the race-free form of the same assertion.

# CLAUDE_CONFIG_DIR keeps the login watch off the user's own login. With
# SMARTBAR_CSWAP set and no interpreter named, the app runs only the mock.
launch() {
  SMARTBAR_CSWAP="$MOCK" SMARTBAR_CSWAP_PYTHON= \
    CLAUDE_CONFIG_DIR="$state/claude" \
    MOCK_STATE_DIR="$state" MOCK_ADD_FAIL="$1" SMARTBAR_INTERVAL="$2" \
    SMARTBAR_PRESENCE=off SMARTBAR_CACHE_DIR="$state/cache" \
    SMARTBAR_OPENAI=off \
    SMARTBAR_AGY=off \
    "$BIN" >/dev/null 2>&1 &
  pid=$!
}

sign_in() {
  mkdir -p "$state/claude"
  printf '{"oauthAccount":{"accountUuid":"%s","emailAddress":"%s@x.com"}}' \
    "$1" "$1" > "$state/claude/.claude.json.new"
  mv "$state/claude/.claude.json.new" "$state/claude/.claude.json"
}

run_login_case() {
  state=$(mktemp -d)
  pid=""
  trap '[ -z "${pid:-}" ] || kill "$pid" 2>/dev/null || true; [ -z "${state:-}" ] || rm -rf "$state"; true' EXIT
  : > "$state/calls.log"
  : > "$state/registered"
  sign_in first
  launch 0 600
  sleep 7
  local before after
  before=$(grep -c " list --json$" "$state/calls.log" || true)
  sign_in second
  sleep 10   # one watch interval, the settling time and the fetch
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  after=$(grep -c " list --json$" "$state/calls.log" || true)
  if [ "$before" -ne 1 ] || [ "$after" -ne 2 ]; then
    echo "FAIL(new-login): $before fetches before the login, $after after it (want 1 and 2)"
    cat "$state/calls.log"; exit 1
  fi
  echo "PASS(new-login): fetched without waiting for the next poll"
  rm -rf "$state"
}

run_case() {
  local name="$1" add_fail="$2" want_adds="$3"
  # `state` and `pid` are deliberately NOT local: the EXIT trap below
  # outlives this function, and with locals it saw empty strings after a
  # clean run — `kill ""` failed, and under `set -e` a failing command in
  # the trap turned an ALL PASS run into exit 1 (caught by the v1.3.1
  # release gate). Every step in the trap is guarded so it can only ever
  # clean up, never decide the exit status.
  state=$(mktemp -d)
  pid=""
  # An interrupted run (Ctrl-C during the sleep) otherwise orphaned the
  # REAL app, polling the mock every 2 s forever.
  trap '[ -z "${pid:-}" ] || kill "$pid" 2>/dev/null || true; [ -z "${state:-}" ] || rm -rf "$state"; true' EXIT
  : > "$state/calls.log"
  launch "$add_fail" 2
  sleep 9
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true

  local adds lists_after_add
  adds=$(grep -c " add$" "$state/calls.log" || true)
  if [ "$adds" -ne "$want_adds" ]; then
    echo "FAIL($name): expected $want_adds add call(s), saw $adds"; cat "$state/calls.log"; exit 1
  fi
  if [ "$add_fail" = "0" ]; then
    lists_after_add=$(awk '/ add$/{seen=1;next} seen && / list --json$/{n++} END{print n+0}' "$state/calls.log")
    if [ "$lists_after_add" -lt 1 ]; then
      echo "FAIL($name): no re-list after add"; cat "$state/calls.log"; exit 1
    fi
  fi
  if [ -e "$state/cache/presence-state.json" ]; then
    echo "FAIL($name): the app under test ran a presence beat — it can reach"
    echo "  the real origin and the user's real device counts. Restore the"
    echo "  SMARTBAR_PRESENCE=off / SMARTBAR_CACHE_DIR fence above."
    exit 1
  fi
  echo "PASS($name): adds=$adds, no presence leak"
  rm -rf "$state"
}

# Side by side: each has its own state folder and app process.
run_case "register-on-login" 0 1 & first=$!
run_case "cooldown-on-failure" 1 1 & second=$!
run_login_case & third=$!
failed=0
for job in "$first" "$second" "$third"; do wait "$job" || failed=1; done
[ "$failed" -eq 0 ] || exit 1
echo "E2E auto-registration: ALL PASS"
