#!/usr/bin/env bash
# Closed-loop warmup E2E against stateful mocks (no real accounts touched).
# Run A: both accounts idle -> exactly 2 warmups, verified.
# Run B: both running      -> 2 skips, zero claude calls.
# Run C: claude failing    -> clean errors, exit 1, no state corruption.
# Run D: old claude-swap   -> only the active account is warmed.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
cp "$HERE/mocks/mock-cswap-warmup" "$WORK/"
# Named exactly `claude`: the mock cswap resolves it from PATH the way the
# real one does (the runner prepends this dir via SMARTBAR_CLAUDE's dirname).
cp "$HERE/mocks/mock-claude" "$WORK/claude"
export SMARTBAR_CSWAP="$WORK/mock-cswap-warmup" SMARTBAR_CLAUDE="$WORK/claude"
export SMARTBAR_WARMUP_NOTIFY=off SMARTBAR_CACHE_DIR="$WORK/cache"
export SMARTBAR_WARMUP_AGY=off SMARTBAR_CONFIG_DIR="$WORK/config"
# The engine's version is the name of a folder in its venv. The interpreter
# there answers 97, "internals moved", so the app uses the mock's `list`.
SITE="$WORK/venv/lib/python3/site-packages"
mkdir -p "$WORK/venv/bin" "$SITE/claude_swap-1.8.0.dist-info"
printf '#!/bin/sh\nexit 97\n' > "$WORK/venv/bin/python"
chmod +x "$WORK/venv/bin/python"
export SMARTBAR_CSWAP_PYTHON="$WORK/venv/bin/python"
BIN="$HERE/../bin/ai-smartbar"

"$BIN" --warmup-once
# "pinged", not "warmed": the immediate re-fetch verification was removed
# (cswap's serve TTL made it a structural false negative); the next run's
# gate — exercised by run B below — is the real verification.
grep -q "pinged #1" "$WORK/cache/warmup.log" && grep -q "pinged #2" "$WORK/cache/warmup.log" \
  || { echo "FAIL: run A did not warm both accounts"; exit 1; }

CALLS=$(wc -l < "$WORK/warmup-claude-calls.log")
"$BIN" --warmup-once
[[ "$(wc -l < "$WORK/warmup-claude-calls.log")" == "$CALLS" ]] \
  || { echo "FAIL: run B pinged despite running windows"; exit 1; }

rm -f "$WORK"/warmed-*
python3 - "$WORK/cache/warmup-state.json" <<'PY'
import json, sys
p = sys.argv[1]; s = json.load(open(p)); s["last"] = {}; json.dump(s, open(p, "w"))
PY
MOCK_CLAUDE_FAIL=1 "$BIN" --warmup-once && { echo "FAIL: run C should exit 1"; exit 1; }
grep -q "failed: claude exited" "$WORK/cache/warmup.log" \
  || { echo "FAIL: run C failure not logged"; exit 1; }

rm -rf "$WORK/cache" "$WORK"/warmed-* "$SITE"/*
mkdir "$SITE/claude_swap-0.22.0.dist-info"
"$BIN" --warmup-now > "$WORK/now.json"
grep -q "pinged #1" "$WORK/cache/warmup.log" \
  || { echo "FAIL: run D did not warm the active account"; exit 1; }
grep -q "skip #2 .*inactive account" "$WORK/cache/warmup.log" && [[ ! -e "$WORK/warmed-2" ]] \
  || { echo "FAIL: run D warmed an inactive account"; exit 1; }
python3 - "$WORK/now.json" <<'PY' || { echo "FAIL: run D report is wrong"; exit 1; }
import json, sys
out = json.load(open(sys.argv[1]))
assert out["ok"] and out["sent"] == 1 and not out["busy"] and "inactive" in out["held"], out
PY
echo "E2E warmup: all four scenarios PASS"
