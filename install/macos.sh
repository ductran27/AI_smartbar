#!/usr/bin/env bash
# Install (default) or --uninstall ai-smartbar on macOS.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SUPPORT="$HOME/Library/Application Support/ai-smartbar"
VENV="$SUPPORT/venv"
PLIST="$HOME/Library/LaunchAgents/com.ductran.ai-smartbar.plist"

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
XVENV="$(xml_escape "$VENV")"

AUTO_UPDATE=1
CHANNEL_ARG=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall)
      launchctl unload "$PLIST" 2>/dev/null || true
      rm -f "$PLIST"
      rm -rf "$SUPPORT"
      "$REPO/install/macos-update.sh" --uninstall >/dev/null 2>&1 || true
      # The warmup agent kept pinging every 10 minutes after an
      # "uninstall" — real claude requests per account, forever.
      "$REPO/install/macos-warmup.sh" --uninstall >/dev/null 2>&1 || true
      echo "ai-smartbar uninstalled."
      exit 0 ;;
    --no-auto-update) AUTO_UPDATE=0; shift ;;
    --channel)   CHANNEL_ARG=(--channel "${2:?--channel needs release|main}"); shift 2 ;;
    --channel=*) CHANNEL_ARG=(--channel "${1#*=}"); shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

command -v cswap >/dev/null || { echo "Install claude-swap first (pipx install claude-swap)"; exit 1; }
mkdir -p "$SUPPORT"
python3 -m venv "$VENV"
"$VENV/bin/pip" install --quiet --upgrade pip rumps

# A LaunchAgent gets no login shell and inherits nothing, and the plist below
# is rewritten from scratch on every update, so ~/.config/ai-smartbar/config.env
# is the only durable home for a device's SMARTBAR_* settings — folded in here,
# and therefore re-applied by every update, since applying an update IS
# re-running this script. This installer was the one shape that never did it:
# a user could edit config.env, re-run it, and get a silent no-op. Never fatal:
# a device with an unreadable config still gets a working agent.
CONFIG_PLIST="$("$REPO/bin/ai-smartbar" --print-config plist || true)"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.ductran.ai-smartbar</string>
  <key>ProgramArguments</key>
  <array>
    <string>${XVENV}/bin/python3</string>
    <string>${XREPO}/bin/ai-smartbar</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>SMARTBAR_REPO_ROOT</key><string>${XREPO}</string>${CONFIG_PLIST}
  </dict>
  <key>RunAtLoad</key><true/>
  <!-- A restart must not kill a cswap that is saving a login. -->
  <key>AbandonProcessGroup</key><true/>
  <key>StandardErrorPath</key><string>${XHOME}/Library/Logs/ai-smartbar.log</string>
</dict>
</plist>
EOF
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "ai-smartbar installed — check your menu bar."

# An old claude-swap can lose logins. Only a warning: the updater re-runs this
# script and rolls the whole release back when it fails.
ENGINE_NOTICE="$(PYTHONPATH="$REPO" python3 -c \
  'from smartbar.core import engine; print(engine.notice())' 2>/dev/null || true)"
[[ -z "$ENGINE_NOTICE" ]] \
  || echo "WARNING: ${ENGINE_NOTICE}: $REPO/bin/ai-smartbar --update-engine" >&2

# Self-updating is ON by default (see install/macos-update.sh); the last arm is
# explained in install/macos-swift.sh.
if [[ "$AUTO_UPDATE" == "1" ]]; then
  "$REPO/install/macos-update.sh" ${CHANNEL_ARG[@]+"${CHANNEL_ARG[@]}"} || \
    echo "WARNING: update agent NOT installed — this device will not self-update." >&2
elif [[ "${SMARTBAR_UPDATE_APPLY:-}" != "1" ]]; then
  "$REPO/install/macos-update.sh" --uninstall
fi
