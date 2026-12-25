#!/usr/bin/env bash
# Install (or --uninstall) the self-updater: a LaunchAgent that runs
# `ai-smartbar --update` at login and every 6 hours. Installed by default
# from install/macos-swift.sh and install/macos.sh — run it directly only to
# change channel or to opt a device out.
#
#   ./install/macos-update.sh                  # release channel (default)
#   ./install/macos-update.sh --channel main   # follow origin/main (dev box)
#   ./install/macos-update.sh --uninstall
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/com.ductran.ai-smartbar.update.plist"
# Present while the plist on disk is newer than the job launchd has loaded.
RELOAD_PENDING="$HOME/.cache/ai-smartbar/update-agent.reload"
# How often launchd fires the check. Resolved by the CLI, not here, so the
# floor and the env-beats-config.env order live in one tested place — and so
# the value can come from ~/.config/ai-smartbar/config.env and therefore
# survive the next update, which re-runs this script.
INTERVAL="$("$REPO/bin/ai-smartbar" --update-interval 2>/dev/null || echo 21600)"
CHANNEL="${SMARTBAR_UPDATE_CHANNEL:-}"
AGENT_PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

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
XAGENT_PATH="$(xml_escape "$AGENT_PATH")"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall)
      launchctl unload "$PLIST" 2>/dev/null || true
      rm -f "$PLIST" "$RELOAD_PENDING"
      echo "Update agent uninstalled — this device no longer self-updates."
      exit 0 ;;
    --channel)   CHANNEL="${2:?--channel needs release|main}"; shift 2 ;;
    --channel=*) CHANNEL="${1#*=}"; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
# No explicit channel: keep whatever this device is already set to. Both the
# updater (which re-runs the installers) and a human re-running one by hand
# must not silently flip a development box onto the release channel.
if [[ -z "$CHANNEL" && -f "$PLIST" ]]; then
  EXISTING="$(/usr/libexec/PlistBuddy -c \
    'Print :EnvironmentVariables:SMARTBAR_UPDATE_CHANNEL' "$PLIST" 2>/dev/null || true)"
  case "$EXISTING" in release|main) CHANNEL="$EXISTING" ;; esac
fi
CHANNEL="${CHANNEL:-release}"
case "$CHANNEL" in
  release|main) ;;
  *) echo "channel must be 'release' or 'main' (got '$CHANNEL')" >&2; exit 2 ;;
esac

# This device's settings (SMARTBAR_UPDATE_INTERVAL, _NOTIFY, SMARTBAR_UPDATE=off…)
# — see install/macos-swift.sh for why config.env exists. The channel is NOT
# taken from there: it has its own flag and its own read-back above, and two
# sources for one key is how the two halves end up disagreeing.
CONFIG_PLIST="$("$REPO/bin/ai-smartbar" --print-config plist || true)"

# launchd hands agents a bare PATH and no TTY, and this repo is typically
# PRIVATE — so prove a non-interactive fetch works NOW instead of letting the
# agent fail silently forever (the bug that kept v2's warmup from ever
# firing). Skipped when the updater itself is re-running this installer: it
# just fetched successfully, and a transient network blip must not fail an
# otherwise good update into a rollback.
if [[ "${SMARTBAR_UPDATE_APPLY:-}" != "1" ]]; then
  # The probe must fail exactly where launchd would: BatchMode + no stdin
  # stops ssh asking for a passphrase on /dev/tty (typed interactively, the
  # probe passed and the agent then failed forever), and SSH_AUTH_SOCK is
  # passed through because launchd DOES provide it — env -i alone rejected
  # every agent-only key.
  if env -i PATH="$AGENT_PATH" HOME="$HOME" GIT_TERMINAL_PROMPT=0 \
       GIT_ASKPASS= SSH_ASKPASS_REQUIRE=never \
       GIT_SSH_COMMAND="ssh -oBatchMode=yes" \
       SSH_AUTH_SOCK="${SSH_AUTH_SOCK:-}" \
       git -C "$REPO" ls-remote --quiet origin HEAD >/dev/null 2>&1 </dev/null; then
    echo "Non-interactive fetch OK."
  else
    ORIGIN="$(git -C "$REPO" remote get-url origin 2>/dev/null || echo '<no origin>')"
    cat >&2 <<MSG
ERROR: cannot fetch $ORIGIN without an interactive prompt.
The updater runs from launchd, where nobody can type a password, so it would
never apply anything. Fix one of these and re-run this installer:
  * HTTPS remote: gh auth login && gh auth setup-git   (token -> keychain)
  * SSH remote:   install a key and set origin to git@github.com:...
MSG
    exit 1
  fi
fi

mkdir -p "$HOME/.cache/ai-smartbar" "$(dirname "$PLIST")"
NEW="$(mktemp)"
cat > "$NEW" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.ductran.ai-smartbar.update</string>
  <key>ProgramArguments</key>
  <array>
    <string>${XREPO}/bin/ai-smartbar</string>
    <string>--update</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>${XAGENT_PATH}</string>
    <key>SMARTBAR_UPDATE_CHANNEL</key><string>${CHANNEL}</string>${CONFIG_PLIST}
  </dict>
  <key>StartInterval</key><integer>${INTERVAL}</integer>
  <key>RunAtLoad</key><true/>
  <key>AbandonProcessGroup</key><true/>
  <key>StandardErrorPath</key><string>${XHOME}/.cache/ai-smartbar/update-agent.log</string>
</dict>
</plist>
EOF

# "Already current" needs BOTH an identical plist AND a job loaded from it:
# after a failed load (or a manual bootout) the bytes matched, every re-run
# exited 0 here, and nothing was actually scheduled until the next login. The
# same goes for a reload an update had to defer. Inside the job (APPLY=1)
# neither can be repaired, so only the bytes count.
if [[ -f "$PLIST" ]] && cmp -s "$NEW" "$PLIST" \
   && { [[ "${SMARTBAR_UPDATE_APPLY:-}" == "1" ]] \
        || { [[ ! -e "$RELOAD_PENDING" ]] \
             && launchctl list com.ductran.ai-smartbar.update >/dev/null 2>&1; }; }; then
  rm -f "$NEW"
  echo "Update agent already current (channel=$CHANNEL, every $((INTERVAL/3600))h)."
  exit 0
fi
mv "$NEW" "$PLIST"

if [[ "${SMARTBAR_UPDATE_APPLY:-}" == "1" ]]; then
  # We ARE the update job right now: unloading would kill this very process
  # mid-update. The new plist takes effect at the next login, or when this
  # script is next run by hand.
  : > "$RELOAD_PENDING"
  echo "Update agent plist refreshed; reload deferred (running inside the job)."
  exit 0
fi
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
rm -f "$RELOAD_PENDING"
echo "Update agent installed (channel=$CHANNEL, every $((INTERVAL/3600))h + at login)."
echo "Log: ~/.cache/ai-smartbar/update.log — opt out: $0 --uninstall"
