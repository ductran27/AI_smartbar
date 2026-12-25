#!/usr/bin/env bash
# Install (or --uninstall) the auto window-starter: a LaunchAgent that runs
# `ai-smartbar --warmup-once` every 10 minutes. Installing this agent IS the
# opt-in — nothing warms without it. See the warmup spec in docs/superpowers.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.ductran.ai-smartbar.warmup"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
UPDATING=0; [[ "${SMARTBAR_UPDATE_APPLY:-}" == "1" ]] && UPDATING=1

# Plist bodies below splice paths into XML: a checkout under "~/R&D/…" or a
# HOME with "<" produced a plist launchd rejects (an update-apply rollback
# loop). Escape once, use the escaped copies inside every heredoc.
xml_escape() {
  local s="$1"
  s="${s//&/&amp;}"; s="${s//</&lt;}"; s="${s//>/&gt;}"; s="${s//\"/&quot;}"
  printf '%s' "$s"
}
XREPO="$(xml_escape "$REPO")"
XHOME="$(xml_escape "$HOME")"

if [[ "${1:-}" == "--uninstall" ]]; then
  launchctl unload "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "AI_smartbar warmup agent uninstalled."
  exit 0
fi

# The updater runs with a bare PATH and rolls the whole update back when an
# installer fails, so there a tool that is not found leaves the agent alone.
missing() {
  if [[ "$UPDATING" == "1" ]]; then
    echo "$1 not found; the warmup agent stays as it is."
    exit 0
  fi
  echo "$2"
  exit 1
}

# The claude to bake into the plist: launchd's PATH misses one installed by
# nvm, volta or asdf. An update sees no such PATH either and keeps the one
# the plist already has.
find_claude() {
  local installed="" on_path candidate
  if [[ -f "$PLIST" ]]; then
    installed="$(/usr/libexec/PlistBuddy -c \
      'Print :EnvironmentVariables:SMARTBAR_CLAUDE' "$PLIST" 2>/dev/null || true)"
  fi
  on_path="$(command -v claude || true)"
  if [[ "$UPDATING" == "1" ]]; then
    set -- "$installed" "$on_path"
  else
    set -- "$on_path" "$installed"
  fi
  for candidate in "${SMARTBAR_CLAUDE:-}" "$@" "$HOME/.local/bin/claude"; do
    candidate="${candidate/#\~\//$HOME/}"
    if [[ -f "$candidate" && -x "$candidate" ]]; then
      printf '%s' "$candidate"
      return
    fi
  done
}

command -v cswap >/dev/null || [[ -x "$HOME/.local/bin/cswap" ]] \
  || missing cswap "Install claude-swap first (pipx install claude-swap)"

# This device's settings (SMARTBAR_WARMUP_DAILY_CAP, _QUIET…) — see the note
# in install/macos-swift.sh for why config.env exists and why it is re-read
# here on every install rather than remembered.
CONFIG_PLIST="$("$REPO/bin/ai-smartbar" --print-config plist || true)"

# config.env's own SMARTBAR_CLAUDE (already in CONFIG_PLIST) wins; only add
# ours when the user set none, to keep the plist free of duplicate keys.
CLAUDE_PLIST=""
if ! printf '%s' "$CONFIG_PLIST" | grep -q "SMARTBAR_CLAUDE"; then
  CLAUDE_BIN="$(find_claude)"
  [[ -n "$CLAUDE_BIN" ]] \
    || missing claude "Install the claude CLI first (the warmup pings through it)"
  CLAUDE_PLIST="
    <key>SMARTBAR_CLAUDE</key><string>$(xml_escape "$CLAUDE_BIN")</string>"
fi

# launchd hands agents a bare PATH (/usr/bin:/bin) — cswap resolves the
# claude CLI via PATH, so bake the usual install dirs in. The runner also
# hardens its subprocess PATH itself; this is belt and suspenders.
# AbandonProcessGroup: unloading the job must not kill a cswap or claude that
# is in the middle of a token refresh.
mkdir -p "$HOME/.cache/ai-smartbar" "$(dirname "$PLIST")"
NEW="$(mktemp)"
cat > "$NEW" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${XREPO}/bin/ai-smartbar</string>
    <string>--warmup-once</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${XHOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>${CLAUDE_PLIST}${CONFIG_PLIST}
  </dict>
  <key>StartInterval</key><integer>600</integer>
  <key>RunAtLoad</key><true/>
  <key>AbandonProcessGroup</key><true/>
  <key>StandardErrorPath</key><string>${XHOME}/.cache/ai-smartbar/warmup-agent.log</string>
</dict>
</plist>
EOF
# Every run starts the checkout's current code, so an unchanged job that is
# loaded needs no reload.
if [[ -f "$PLIST" ]] && cmp -s "$NEW" "$PLIST" \
   && launchctl list "$LABEL" >/dev/null 2>&1; then
  rm -f "$NEW"
  echo "Warmup agent already current."
  exit 0
fi
mv "$NEW" "$PLIST"
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "Warmup agent installed (every 10 min, gate-checked)."
echo "Log: ~/.cache/ai-smartbar/warmup.log — uninstall: $0 --uninstall"
