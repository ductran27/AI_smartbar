<div align="center">

<img src="assets/ai-smartbar.png" alt="AI smartbar" width="120">

# AI smartbar

### Your Claude, ChatGPT / Codex &amp; Gemini usage limits — always visible in your menu bar

**See how much of your Claude, ChatGPT / Codex, and Gemini (`agy`) usage you've already spent,
right in the menu bar — and switch to a fresh account in one click,
before you hit the wall.**

[![Latest release](https://img.shields.io/github/v/release/ductran27/AI_smartbar?sort=semver&label=release&color=2ea043)](https://github.com/ductran27/AI_smartbar/releases)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
![Platforms: macOS · Linux · Windows](https://img.shields.io/badge/platform-macOS%20%C2%B7%20Linux%20%C2%B7%20Windows-6c6c6c)

[**Install**](#install) · [FAQ](#faq) · [Troubleshoot](#troubleshooting) · [Docs](#advanced)

<img src="assets/screenshot-claude-dark.png" alt="AI smartbar panel showing Claude usage across accounts with colour-coded status bars" width="360">

</div>

## What it does

- 🔋 **Glanceable usage.** Twin-pill menu-bar icon fills as you spend, colour-coded green → yellow → red → purple. Read your limit without opening anything.
- ⚡ **One-click account switch.** `Make Active` to flip your Claude account instantly. New sessions use the new account; see [Automatic switching](#automatic-switching) for running ones.
- 🌙 **Automatic switching.** Off by default: moves to another Claude account before the one in use reaches a limit, so work goes on while you are away.
- 🤖 **Claude + ChatGPT + Gemini.** Claude via [claude-swap](https://github.com/realiti4/claude-swap); ChatGPT/Codex from the installed Codex, or its local files; Gemini &amp; 3P Claude quotas via Antigravity CLI (`agy`).
- 🎛️ **Custom status bar &amp; trackers.** Turn off unused providers in **More options → Trackers**, pin any provider (or **Auto · most constrained**) to the menu bar, and hover for a multi-provider summary.
- 🖥️ **Cross-platform.** Native SwiftUI on macOS 13+; the same unit-tested panel on Linux and Windows.
- 🔒 **Local & private.** Usage from Anthropic's API (same as `/usage`) and local files. Credentials never leave your machine.

## Install

**Requirements:** [claude-swap](https://github.com/realiti4/claude-swap) for Claude accounts (`pipx install claude-swap`). Python 3 on all platforms.

```bash
git clone https://github.com/ductran27/AI_smartbar ~/tools/AI_smartbar
cd ~/tools/AI_smartbar

# macOS (native app, recommended):
./install/macos-swift.sh

# macOS (Python fallback for older Macs):
./install/macos.sh

# Linux:
./install/linux.sh

# Windows:
.\install\windows.ps1
```

That's it — the icon appears in your menu bar within a minute, and updates itself automatically. Uninstall with `--uninstall` (or `-Uninstall` on Windows).

<details>
<summary><b>More screenshots</b> — light appearance, ChatGPT tab, Gemini tab</summary>

<br>

|  |  |
| :---: | :---: |
| **Claude · dark** | **Claude · light** |
| <img src="assets/screenshot-claude-dark.png" width="330" alt="Claude tab in dark appearance"> | <img src="assets/screenshot-claude-light.png" width="330" alt="Claude tab in light appearance"> |
| **ChatGPT / Codex** | **Gemini (`agy`)** |
| <img src="assets/screenshot-openai.png" width="330" alt="ChatGPT and Codex usage tab"> | <img src="assets/screenshot-gemini.png" width="330" alt="Gemini and 3P Claude usage tab"> |

</details>

## FAQ

**Is AI smartbar free?**
Yes — Apache 2.0 open source.

**Does it read or upload my Claude credentials?**
No. It reads usage from Anthropic's own API (the one behind `/usage`) and from the installed Codex, which asks OpenAI. Your credentials and usage go nowhere except to the providers' own servers. The Tibo reset line is fetched from tiboreset.com with no account data, and device counting pushes a device label and a hash of the active account to the git remote (`SMARTBAR_PRESENCE=off` stops it).

**Do I need claude-swap?**
For Claude, yes — it handles account switching. Sign in to Claude Code once; auto-registration handles the rest. ChatGPT/Codex works with just Codex signed in.

**How is "usage" measured?**
Every percentage is "% used" on the exact scale Claude Code's `/usage` shows — no conversion, no estimates.

**Does switching interrupt my running session?**
New sessions use the new account at once, and running ones follow within about a minute. Recent Claude Code versions stop a running session to ask first, and end its subagents; `cswap config set claude.disableAccountDialog true` lets sessions started after it go on without asking.

**Which platforms are fully supported?**
The macOS app is live-tested. Linux and Windows run the same unit-tested layout — see [Platform status](advanced#platform-status) below if you're on those.

**Does polling burn through my rate limit?**
No. It polls adaptively (60s near a limit, 180s when calm) and stays within claude-swap's per-account budget. See [Data freshness](#advanced) for details.

## Troubleshooting

```bash
ai-smartbar --once          # print icon state and usage rows
ai-smartbar --check-update  # is a newer release waiting?

# Logs:
tail ~/.cache/ai-smartbar/tray.log        # Linux
tail ~/Library/Logs/ai-smartbar.log       # macOS
type %LOCALAPPDATA%\ai-smartbar\tray.log  # Windows (PowerShell)
```

**Nothing appears on Windows?** See [`docs/windows-bring-up.md`](docs/windows-bring-up.md) for the manual checklist.

**"Re-login required" on an account?** Press **Sign in** on its card (macOS, claude-swap 1.7+), or sign in to Claude Code as that account once; the bar stores it by itself. See [Credential lifecycle](#advanced).

**Purple means spent** — a metric at 100% used shows purple (not dim).

---

## Advanced

All the details below are optional reading. Most users don't need to touch any of this.

<details>
<summary><b>Full contents</b></summary>

- [Platform status](#platform-status)
- [The anatomy](#the-anatomy)
- [Features deep dive](#features-deep-dive)
- [Configuration (environment variables)](#configuration-environment-variables)
- [Settings that survive an update](#settings-that-survive-an-update)
- [Device presence](#device-presence)
- [The OpenAI tab details](#the-openai-tab)
- [The Linux panel details](#the-linux-panel)
- [Updating and releases](#updating-and-releases)
- [Credential lifecycle](#credential-lifecycle)
- [Automatic switching](#automatic-switching)
- [Auto window-starter (warmup)](#auto-window-starter)
- [Data freshness](#data-freshness)
- [Development](#development)

</details>

### Platform status

**macOS:** Native SwiftUI app, live-verified (v1.5.1), macOS 13+. Needs Xcode Command Line Tools for build only. Light and dark appearances both supported.

**Linux:** The same unit-tested panel painted with cairo (not GTK). Live-tested on XFCE/GNOME; should work on any distro with Python 3, GTK3 bindings, AyatanaAppIndicator3 and a StatusNotifier-capable tray. See [The Linux panel details](#the-linux-panel) for hotkeys and configuration.

**Windows:** The same panel in tkinter+pystray. Never run on real hardware yet — unverified. Full manual bring-up checklist at [`docs/windows-bring-up.md`](docs/windows-bring-up.md).

### The anatomy

```
Menu bar / tray:   … [▮▮] 🔋 📶 🔊 …          (two pills, filled by %)

The panel (same on all platforms):

 AI smartbar  Updated 9:56 PM              ⟳ ⏻
 [✳ Claude]  ❁ OpenAI
  ┌──────────────────────────────────────────┐
  │ ● abuilder@mail.example  20x [Make Active] │
  │ 5h   resets in 2h 43m                45% │
  │ ██████████████████────────────────────── │
  │                        ╷                 │
  │ 7d   resets in 6d 14h                24% │
  │ ██████████────────────────────────────── │
  │                       ╷                  │
  │ Fable  resets in 6d 14h              34% │
  │ ██████████████────────────────────────── │
  └──────────────────────────────────────────┘
 ▌┌──────────────────────────────────────────┐
 ▌│ ● other@account           5x    [ACTIVE] │
 ▌│ 5h   resets in 1h 02m                62% │
 ▌│ █████████████████████████─────────────── │
 ▌│                   ╷                      │
 ▌└──────────────────────────────────────────┘
   v1.3.5                    [Update to 1.3.6]

Numbers are % USED (same scale as /usage). ▌ marks the ACTIVE account.
╷ (pace tick) shows whether you're ahead or behind schedule for the window.
```

### Features deep dive

- **Native macOS popover** with live countdowns, one card per account, one row per window (5h / 7d / per-model).
- **Status ramp** — green (low) → yellow (≥50%) → light red (≥75%) → dark red (≥90%) → purple (100% spent). Thresholds tunable via `SMARTBAR_YELLOW`, `SMARTBAR_LOW`, `SMARTBAR_RED`.
- **Pace tick** under each bar — if it's *after* the fill, you're ahead of schedule; *before* means you're burning faster than the clock.
- **One-click switching** — `Make Active` flips the account instantly. New sessions pick it up at once.
- **Automatic switching** — moves on before a limit is reached. See [Automatic switching](#automatic-switching).
- **Remove an account** — hover a card and click the ✕ that appears. Claude removal runs `cswap remove`; OpenAI removal just forgets the card.
- **Device presence** (macOS) — hover a card's header to see how many of your devices have that account active right now, all burning the same budget. Only shown if >1 device.
- **ChatGPT / Codex tab** — automatically appears when you sign in with Codex. Read-only (no switch); numbers update every 3 minutes, with fire-once threshold notifications at the red threshold. Remembers signed-out accounts and forgets them on hover.
- **⌃⌥A hotkey** (macOS/Windows) to open the panel from anywhere (no permission needed).
- **Adaptive polling** — 60s when something is near a limit, 180s when calm. Respects claude-swap's per-account budget; never exceeds the API rate limit.
- **Self-updating** — every device checks at login and every 6 hours. A red dot appears on the icon when an update is waiting; click **Update to vX.Y.Z** to apply it. Rolls back if it fails, never touches uncommitted work.
- **Plan badges** — shows your subscription tier (20x / 5x / Pro / etc.) next to each account. Disable with `SMARTBAR_PLANS=off`.
- **Credential re-capture & healing** — OAuth tokens rotate; the bar registers new logins and heals a dead active slot automatically. See [Credential lifecycle](#credential-lifecycle).

### Configuration (environment variables)

Put settings in `~/.config/ai-smartbar/config.env` — they survive updates:

```bash
mkdir -p ~/.config/ai-smartbar
cat > ~/.config/ai-smartbar/config.env <<'EOF'
SMARTBAR_INTERVAL=90                    # poll every 90s (default 60)
SMARTBAR_INTERVAL_IDLE=300              # every 5 min when calm (default 180)
SMARTBAR_AUTO_ADD=off                   # don't auto-register new accounts
SMARTBAR_PLANS=off                      # hide subscription badges
SMARTBAR_OPENAI=off                     # hide ChatGPT tab
SMARTBAR_UPDATE=off                     # disable self-updating
SMARTBAR_PRESENCE=off                   # don't publish device count
SMARTBAR_WARMUP_DAILY_CAP=3             # max 3 warmup pings per account/day
EOF
./install/macos-swift.sh                # re-apply to pick up changes
```

**Why a file?** GUI apps get no shell environment, and updaters rewrite agents from scratch. A file outside the checkout survives updates.

**All SMARTBAR_* settings:**

| Variable | Default | Meaning |
|---|---|---|
| `SMARTBAR_INTERVAL` | 60 | Poll period (seconds) when busy or data missing |
| `SMARTBAR_INTERVAL_IDLE` | 180 | Relaxed poll when everything is calm |
| `SMARTBAR_PANEL` | popover | `always` keeps the Linux panel permanently on screen |
| `SMARTBAR_AUTO_ADD` | on | Auto-run `cswap add` when you sign into a new account |
| `SMARTBAR_RECAPTURE` | on | Auto-run `cswap add` to heal the active account's dead credential |
| `SMARTBAR_YELLOW` | 50 | Turn yellow at or above this % used |
| `SMARTBAR_LOW` | 75 | Turn light red at or above this % used |
| `SMARTBAR_RED` | 90 | Turn dark red + notify at or above this % used |
| `SMARTBAR_PLANS` | on | `off` hides subscription badges |
| `SMARTBAR_OPENAI` | on | `off` hides the ChatGPT/Codex tab |
| `SMARTBAR_OPENAI_FORECAST` | on | `off` hides the OpenAI tab's "Tibo reset" odds |
| `SMARTBAR_AGY` | on | `off` hides the Antigravity CLI (Gemini) tab |
| `SMARTBAR_AGY_INTERVAL` | 180 | Minimum seconds between background `agy` polls (min 30) |
| `SMARTBAR_WARMUP_AGY` | on | Gemini warmup groups: `on` (both), `gemini`, `3p`/`claude`, or `off` |
| `SMARTBAR_UPDATE` | on | `off` disables self-updating |
| `SMARTBAR_UPDATE_INTERVAL` | 21600 | Seconds between update checks (min 300) |
| `SMARTBAR_PRESENCE` | on | `off` disables device counting |
| `SMARTBAR_PRESENCE_LABEL` | `mac`, `linux` or `win` | Name this device shows under in the device count |
| `SMARTBAR_WARMUP_DAILY_CAP` | 6 | Max warmup pings per account per day |
| `SMARTBAR_CSWAP` | – | Path override for cswap binary |
| `SMARTBAR_CLAUDE` | – | Path override for claude CLI |
| `SMARTBAR_CODEX_HOME` | `CODEX_HOME`, else ~/.codex | Where Codex CLI keeps its files |
| `SMARTBAR_AGY_BIN` | – | Path override for `agy` CLI binary |
| `SMARTBAR_CODEX_BIN` | – | Path override for the `codex` CLI binary |
| `SMARTBAR_OPENAI_LIVE` | on | `off` never starts Codex and reads only its local files |
| `SMARTBAR_AGY_SWITCHER` | – | Path or command for a companion Gemini/`agy` account switcher CLI (enables **Make Active** on Gemini cards) |
| `SMARTBAR_WARMUP_AGY_GEMINI_MODEL` | – | Model override for Gemini-group warmup pings |
| `SMARTBAR_WARMUP_AGY_3P_MODEL` | – | Model override for Claude-group warmup pings via `agy` |

### Settings that survive an update

See [Configuration](#configuration-environment-variables) — put everything in `~/.config/ai-smartbar/config.env` and the installers will fold it into every agent they create.

### Device presence

**On macOS:** hover a card's header to see how many devices have that account active right now (only if >1).

**On any platform:**
```bash
ai-smartbar --presence-status
```

Shows each device as `mac`, `linux` or `win`, or by the name you set in `SMARTBAR_PRESENCE_LABEL`, and which account each is using. Each device publishes a git ref under `refs/smartbar/` every 5 minutes. It holds that label, a random device id, the time and a hash of the active account, never the computer name, an address or a credential. Disabled with `SMARTBAR_PRESENCE=off`.

### The OpenAI tab

When you sign in with `codex login` or the ChatGPT desktop app, an **OpenAI** tab appears alongside Claude. Shows usage for every ChatGPT/Codex account. The limits come from the installed Codex (`codex app-server`), which asks OpenAI with its own login. Without an answer they come from Codex's local session files. When an account has saved resets, its card says how many and until when; the app never uses one.

Above the cards, a **Tibo reset** line shows the odds that Tibo (@thsottiaux) resets everyone's Codex limits early, e.g. `Tibo reset: 11% in 24h, 20% in 48h` with the forecast's confidence on the right. It comes from the unofficial [tiboreset.com](https://tiboreset.com/forecast) forecast, fetched at most once an hour with no account data sent; hover it for the last reset and the usual reset window, click it to open the site. Turn it off with `SMARTBAR_OPENAI_FORECAST=off`.

**Differences from Claude:**
- Numbers are read every 3 minutes, whether Codex is running or not. Offline, the last ones stay, with their time.
- No "Make Active" (claude-swap has no Codex equivalent). The live login wears the ACTIVE chip.
- Signed-out accounts are remembered and shown as read-only, with a ✕ to forget them (nothing is deleted from `~/.codex`).
- A second Codex home beside `~/.codex` (such as `~/.codex-2`, used with `CODEX_HOME`) gets its own card.

Disable with `SMARTBAR_OPENAI=off`.

### The Gemini tab &amp; menu-bar options

When [Antigravity CLI (`agy`)](https://antigravity.dev/) is signed in, a **Gemini** tab appears with live `Gemini 5h / 7d` and `Claude 5h / 7d` (3P) bars, reset countdowns, threshold notifications, and optional warmup pings.

- **Account switching:** Configure a companion switcher CLI implementing `list --json`, `switch <email>`, and `remove <email>` via **More options → Gemini switcher → Choose Switcher Script…**, via `SMARTBAR_AGY_SWITCHER`, or by placing `agy-swap` / `agy-switch` on `PATH` / `~/.local/bin`. Disable discovery with `SMARTBAR_AGY_SWITCHER=off`.
- **Trackers &amp; Status bar icon:** Toggle individual providers off in **More options → Trackers** (disabled trackers stop polling completely). Under **Status bar icon**, choose **Follow selected tab**, **Auto (most constrained)**, or pin Claude / OpenAI / Gemini — plus choose whether Gemini's status-bar icon reads **Worst of Gemini &amp; Claude**, **Gemini models**, or **Claude models (3P)**.
- **Multi-provider hover:** Hovering the menu-bar icon shows all enabled AI providers with live countdowns when more than one is active.

### The Linux panel

The Linux UI is the same panel as macOS, not a stripped menu. Open it with **middle-click** the tray icon, or **right-click → Open AI smartbar**.

**Hotkey:** Linux has no portable system-wide hotkey API without a new dependency. Instead, `ai-smartbar --open-panel` tells the tray to show the panel. Bind it in your DE's keyboard settings:

```bash
# GNOME: Settings → Keyboard → Keyboard Shortcuts → +
#   Command: /path/to/AI_smartbar/bin/ai-smartbar --open-panel
#   Shortcut: ⌃⌥A (to match macOS/Windows)

# KDE/XFCE: similar, in your DE's own settings
```

**Or keep it always on:** `SMARTBAR_PANEL=always` pins the panel to your top-right corner permanently (one gesture = zero gestures).

**Wayland vs. X11:** On Wayland, positioning doesn't work, so the panel opens centered and you can't drag it. On X11, it opens top-right and full drag support works. The app prefers X11 via XWayland if both are available; falls back to native Wayland if X11 isn't there.

**Why painted, not widgets?** Every pixel comes from cairo (same as macOS), so it looks identical on XFCE, GNOME, KDE. No themes, no drift. Trade-off: no keyboard nav or screen-reader support in the panel itself; the tray menu stays fully native.

Look at it without a Linux box:
```bash
ai-smartbar --preview-popover out.png        # your real accounts
ai-smartbar --preview-popover out.png --demo # demo data, no cswap needed
ai-smartbar --preview-popover --scheme light # light appearance
```

### Updating and releases

Every device self-updates. A LaunchAgent (macOS) or systemd user timer (Linux) runs `ai-smartbar --update` **at login and every 6 hours**; the popover's **Update to vX.Y.Z** button runs it immediately.

**Check for updates now:**
```bash
ai-smartbar --check-update     # report only; exit 10 if update waiting
ai-smartbar --update           # apply it now
ai-smartbar --update --force   # re-apply current version (repair)
```

On macOS, **More options → Check for Updates** also works.

**Changing the poll cadence:** `SMARTBAR_UPDATE_INTERVAL=3600` checks hourly (floor 300s). Set it in `config.env` and the installers will fold it into every agent they create.

**What a release looks like:** A red dot badges the icon. A desktop notification fires once applied (on `release` channel, shows the GitHub Release notes; on `main` channel, shows the `git log` of commits). The popover shows **Update to vX.Y.Z** when one is waiting.

**Channels:**

| channel | for |
|---|---|
| `release` (default) | ordinary devices — follows the newest vX.Y.Z tag |
| `main` | development checkouts — follows origin/main fast-forward-only |

**Update safety:** The app never walks backward to an older release. An update is refused if the checkout has uncommitted changes or unpushed commits (use `--reset` to override, which parks local work in a rescue ref first). A failed build is rolled back automatically and doesn't count against your device. After 3 failures in a day against the same ref, the device stops retrying.

**Cutting a release** (from your development checkout, on `main`, clean and synced):
```bash
./install/release.sh patch      # or minor / major / X.Y.Z
```

Bumps the version, commits, pushes to `main`, then creates and pushes the `vX.Y.Z` tag. It runs no tests and waits on no CI, so run the [test suite](#testing) before you merge. Devices on the release channel converge within 6 hours, or instantly from the button.

### Credential lifecycle

**The problem:** Anthropic rotates OAuth refresh tokens. Claude Code replaces the live token about every 8 hours, but claude-swap's copy of that account is only as new as the last time it was stored. The next `/login` overwrites the live token, and if the copy is an older one, that account is signed out for good (`invalid_grant`).

**What the bar does:**

- **Rotation:** Every poll compares the live token with the stored copy. When they differ, Anthropic is asked whose token it is, and it is stored only if that matches the account Claude Code is signed in to.
- **New login:** The bar looks at Claude Code's config every 5 seconds. A login to another account is fetched, stored and shown within seconds, with "Signed in. Loading usage…" on its card meanwhile.
- **Heal:** If the ACTIVE account's stored copy is dead, the live login is stored again. A failed attempt is repeated after 20 s, 1 min, 5 min and then every 10 min, per login, and the card says why it failed.
- **One at a time:** All claude-swap runs of the app (polls, switches, removals) wait for each other; warmup pings run beside them, because two at once can spend the same token twice.

**claude-swap version:** 1.7 or newer is needed for the full protection, including accounts used through `cswap run`. With an older one the popover shows an update line; the same update runs from a terminal with `ai-smartbar --update-engine`, which installs the release this app was tested with (currently 1.8.0).

**Adding accounts:** On macOS with claude-swap 1.7+, **Add account** in the menu opens `cswap login` in Terminal. It signs in to the new account without touching the login Claude Code is using, so nothing can be lost. `/login` in Claude Code works too.

**Before a login ends:** With claude-swap 1.7+, the card says "Login ends …" from 3 days before, and one notification names the account. Sign in again on the card, or run `cswap login N`.

**If an inactive account dies:** Press **Sign in** on its card (macOS, claude-swap 1.7+), or sign in to Claude Code as that account once with `/login`. Until then its card shows "Re-login required" and the switch button is disabled.

**Multi-machine:** Sign in on each machine once (auto-registration handles it). Do NOT copy claude-swap backups between machines — two machines refreshing the same grant rotate each other's tokens dead.

### Automatic switching

A session that has stopped at a limit does not go on by itself after a switch, so the switch has to come first. Turn on **More options → Auto switch** (on Linux and Windows in the tray menu, or `ai-smartbar --auto-switch on` anywhere). It is off by default and needs claude-swap 1.7+. The app then runs [`cswap auto`](https://github.com/realiti4/claude-swap/blob/main/docs/auto-switch.md) once a minute, and right after the computer wakes up:

- **When it leaves an account:** at 85% of the 5h window, or 98% of the weekly one or of Fable's.
- **Where it goes:** to the account below those lines whose weekly window resets soonest, so that less of it expires unused. An account whose login is dead is left out.
- **Fable** counts only while some account has Fable left. After that, work with the other models goes on.
- **Every account at its limit:** you get one notification, and it looks again every 10 minutes and right after the first reset.

A notification names both accounts and the window that caused the switch, and the menu shows the last one. `~/.cache/ai-smartbar/auto-switch.log` keeps the figures behind every decision. The app has to be running and the computer awake.

**Running sessions:** Turning it on also runs `cswap config set claude.disableAccountDialog true`, so that Claude Code sessions started afterwards go on after a switch, and their subagents with them. Sessions that were already open may stop and ask. Going on means that the conversation is sent under the new account. To undo it, set the option to `false`.

**Before you turn it on:** Anthropic does not forbid having several paid accounts, but one of its help pages names getting around usage limits with multiple accounts next to fraud and abuse, and it can suspend accounts without notice. Read its current terms and decide for yourself. There is no automatic switching for ChatGPT.

### Companion Gemini (`agy`) switcher (`SMARTBAR_AGY_SWITCHER`)

AI smartbar stays credential-free: by default, the Gemini tab reads `agy login --status` and `agy usage --json` in read-only mode. To enable one-click **Make Active** switching (and plan badges / best-switch alerts) on Gemini cards, point `SMARTBAR_AGY_SWITCHER` in `~/.config/ai-smartbar/config.env` at your own companion switcher CLI implementing three subcommands:

- `<switcher> list --json` → prints `{"accounts": [{"email": "you@gmail.com", "active": true, "plan": "Pro", "switchable": true}, ...]}` (AI smartbar merges in live/cached `agy usage --json` metrics automatically)
- `<switcher> switch <email>` → activates that saved account (exit `0` on success; stderr message on failure)
- `<switcher> remove <email>` → deletes a saved inactive account (exit `0` on success; stderr message on failure). AI smartbar runs `agy login --status` and `list --json` first, never removes the live account, and calls `remove` only for accounts in that list

### Auto window-starter

The Claude 5-hour window starts at your **first message** — keeping one running means resets come as early as possible.

The warmup agent checks every 10 minutes. For every registered Claude account whose 5h window is idle, it sends one minimal ping (`claude -p "."`) via `cswap run` — just enough to start the window. Accounts that are not active are pinged only with claude-swap 1.7 or later, because older versions can lose a token that a ping refreshed. When `agy` is installed and signed in, it also warms idle 5h windows for the active Gemini account (both Gemini and Claude groups by default; configure via `SMARTBAR_WARMUP_AGY`).

```bash
# Opt in (macOS):
./install/macos-warmup.sh

# Opt out:
./install/macos-warmup.sh --uninstall

# Linux: add this to crontab
*/10 * * * * ~/tools/AI_smartbar/bin/ai-smartbar --warmup-once
```

**In-app controls (macOS):** Open **More options → Warmup** to check today's ping summary, pause or resume scheduled warmups, pick quiet hours (`23:00–05:00`, `22:00–06:00`, `00:00–07:00`, or Off), set Gemini warmup scope, or click **Warm up idle windows now** to start any idle 5h windows immediately. The schedule controls stay off until the agent is installed.

**Gates before pinging:** window is actually idle, weekly limit not reached, usage data is fresh (≤30 min), 30-min per-account cooldown, daily cap (`SMARTBAR_WARMUP_DAILY_CAP`), optional quiet hours (`SMARTBAR_WARMUP_QUIET`), and 3-failure brake. All attempts are logged to `~/.cache/ai-smartbar/warmup.log`.

Each ping spends a sliver of your general budgets — that's the cost of the earlier reset.

### Data freshness

claude-swap's `cswap list --json` serves its local usage store. Real API fetches run on an adaptive per-account plan under Anthropic's rate limit (roughly 20/hour against a ~28–30/hour cap). Each poll is one combined process that primes the store and serves the list — no more than one process per poll.

A fresh-and-not-yet-due account is never re-fetched, and an account that Anthropic has just refused is left to the slower plan claude-swap makes for it, so the budget holds. Combined with refresh-on-open, refresh-on-wake, and refresh-on-switch triggers, the display tracks `/usage` within the active poll plan.

Full audit: see `docs/superpowers/specs/` for design docs.

### Development

**The logo** (`assets/ai-smartbar.png`) is generated, not hand-drawn:

```bash
python3 -m smartbar.paint.app_icon assets/ai-smartbar.png
```

Edit the painter (`smartbar/paint/app_icon.py`), never the PNG. Tests fail if they drift.

**Releasing a signed macOS DMG:** Alongside the checkout install, there's a notarized DMG for people who drag apps into `/Applications`. Full setup and runbook: [`docs/dmg-release.md`](docs/dmg-release.md).

<a id="testing"></a>**Testing** runs locally. GitHub Actions only runs `ruff check` on pull requests that touch Python, to save Actions minutes.

```bash
python3 -m unittest discover -s tests -v   # unit tests
./tests/e2e-warmup.sh                      # warmup loop
./tests/e2e-autoadd.sh                     # auto-registration
./tests/e2e-update.sh                      # self-update
./tests/e2e-presence.sh                    # device presence
./tests/e2e-config.sh                      # config.env → agents
```

**Architecture:** `smartbar/core/` holds all logic and the popover geometry (unit-tested, Python 3.9+). `smartbar/paint/` paints with cairo (GTK-free, works everywhere). `smartbar/linux/`, `smartbar/windows/`, `smartbar/macos/`, and `macos-swift/` host platform-specific UIs. All use the same tested state machine and painter where possible.
