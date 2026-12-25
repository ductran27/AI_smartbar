"""Warmup runner: one gate-checked pass over all registered accounts.

Invoked by `ai-smartbar --warmup-once` from launchd/cron every ~10 min.
Security: no credentials touched — `cswap run <n>` provides the account
context and the official `claude` CLI owns auth. Fixed one-char prompt,
one turn, output discarded, every attempt logged, failures notified
(first failure and the giving-up notice only — no half-hourly spam).

launchd quirk that broke v1: agents get a bare PATH, and cswap resolves
`claude` itself via shutil.which — so every subprocess env must carry a
PATH that contains the claude CLI. Everything after `--` in `cswap run`
is passed to claude as ARGUMENTS (cswap picks the binary), so the claude
path itself must never appear there.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone

from smartbar.core import (agy, branding, cswap, engine, paths, portable,
                           warmup)
from smartbar.core.cswap import CswapError
from smartbar.core.model import account_identity

_DEFAULT_CACHE_DIR = paths.cache_dir()
CACHE_DIR = _DEFAULT_CACHE_DIR
STATE_FILE = os.path.join(CACHE_DIR, "warmup-state.json")
LOCK_FILE = os.path.join(CACHE_DIR, "warmup.lock")
LOG_FILE = os.path.join(CACHE_DIR, "warmup.log")
PING_TIMEOUT = 120
PREFS_LOCK_WAIT = 5
AGENT_PLIST = "~/Library/LaunchAgents/com.ductran.ai-smartbar.warmup.plist"

log = logging.getLogger("ai-smartbar-warmup")


def claude_binary():
    """The `claude` CLI: env override, then PATH, then well-known installs.

    Both the fallback list and the test for "is this candidate runnable"
    are platform-specific. On POSIX `os.access(candidate, os.X_OK)` is a
    real permission check; Windows has no execute bit — a file is
    executable if its extension says so — so that test degrades into a
    clumsy existence check, and the POSIX candidate paths are wrong there
    anyway (nothing installs into /opt/homebrew/bin). Windows installs of
    the CLI land under %APPDATA%\\npm (a global npm install) or
    %LOCALAPPDATA%\\Programs\\claude (the packaged installer), named
    claude.cmd or claude.exe depending on which, so the win32 arm walks
    both directories against every extension PATHEXT lists and confirms
    with os.path.isfile — which is what actually matters there.
    """
    override = os.environ.get("SMARTBAR_CLAUDE")
    if override:
        # ~ is the natural thing to write in config.env; unexpanded it
        # prepended "<cwd>/~/.local/bin" to PATH and resolved nothing.
        return os.path.expanduser(override)
    found = shutil.which("claude")
    if found:
        return found
    if sys.platform == "win32":
        directories = []
        appdata = os.environ.get("APPDATA")
        if appdata:
            directories.append(os.path.join(appdata, "npm"))
        localappdata = os.environ.get("LOCALAPPDATA")
        if localappdata:
            directories.append(os.path.join(localappdata, "Programs", "claude"))
        exts = [ext for ext
                in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
                if ext]
        # Lower-cased because what npm and the installer actually write is
        # "claude.cmd", not PATHEXT's traditional upper case. On Windows the
        # case would not matter, but this suite also runs on case-SENSITIVE
        # CI filesystems, where an uppercase candidate misses the real file.
        for directory in directories:
            for ext in [""] + [e.lower() for e in exts]:
                candidate = os.path.join(directory, "claude" + ext)
                if os.path.isfile(candidate):
                    return candidate
        return None
    for candidate in (os.path.expanduser("~/.local/bin/claude"),
                      "/opt/homebrew/bin/claude",
                      "/usr/local/bin/claude"):
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def _needs_claude_shim(claude: str) -> bool:
    """Does cswap's by-name lookup of `claude` miss this override?

    On Windows the lookup goes through PATHEXT, so `claude.exe` and
    `claude.cmd` (npm's real install) both already answer to the name;
    only a differently-named file (`claude-2.1.241.exe`) needs a shim."""
    name = os.path.basename(claude)
    if sys.platform == "win32":
        return os.path.splitext(name)[0].lower() != "claude"
    return name != "claude"


def _write_cmd_shim(shim: str, target: str) -> None:
    """A one-line batch wrapper, rewritten only when its text changed.

    Not a symlink: creating one needs a privilege most Windows accounts
    lack, and a bare `claude` file would never match PATHEXT anyway. A
    `claude.cmd` is exactly the shape npm installs the real CLI as, so
    whatever resolves that resolves this."""
    body = f'@"{target}" %*\r\n'
    try:
        with open(shim, encoding="utf-8", newline="") as fh:
            if fh.read() == body:
                return
    except OSError:
        pass
    with open(shim, "w", encoding="utf-8", newline="") as fh:
        fh.write(body)


def env_with_claude_on_path(claude: str) -> dict:
    """Subprocess env whose PATH is guaranteed to resolve `claude`.

    Prepends the resolved binary's own directory plus the usual install
    dirs to whatever PATH launchd handed us (deduplicated, order kept).

    Which dirs those are, and what to fall back to when PATH is missing
    altogether, are both platform-specific: launchd's bare "/usr/bin:/bin"
    default is a POSIX thing, and ~/.local/bin, /opt/homebrew/bin and
    /usr/local/bin are POSIX locations nothing on Windows ever populates.
    The win32 equivalent is the same %APPDATA%\\npm /
    %LOCALAPPDATA%\\Programs\\claude pair claude_binary() searches, with
    %SystemRoot% as the fallback instead of a path that resolves nothing.
    """
    env = dict(os.environ)
    claude_dir = os.path.dirname(os.path.abspath(claude))
    if _needs_claude_shim(claude):
        # cswap resolves `claude` BY NAME on PATH — an override pointing at
        # a differently-named binary (a versioned install) silently did
        # nothing. A shim directory holding a `claude` symlink (POSIX) or a
        # one-line `claude.cmd` (Windows) makes the override real.
        shim_dir = os.path.join(CACHE_DIR, "claude-shim")
        try:
            os.makedirs(shim_dir, exist_ok=True)
            target = os.path.abspath(claude)
            if sys.platform == "win32":
                _write_cmd_shim(os.path.join(shim_dir, "claude.cmd"), target)
            else:
                shim = os.path.join(shim_dir, "claude")
                if not (os.path.islink(shim) and os.readlink(shim) == target):
                    try:
                        os.unlink(shim)
                    except OSError:
                        pass
                    os.symlink(target, shim)
            claude_dir = shim_dir
        except OSError:
            log.warning("could not shim %s as `claude`; cswap may not "
                        "find it", claude)
    if sys.platform == "win32":
        prepend = [claude_dir]
        appdata = os.environ.get("APPDATA")
        if appdata:
            prepend.append(os.path.join(appdata, "npm"))
        localappdata = os.environ.get("LOCALAPPDATA")
        if localappdata:
            prepend.append(os.path.join(localappdata, "Programs", "claude"))
        default_path = os.environ.get("SystemRoot", "C:\\Windows")
    else:
        prepend = [claude_dir,
                   os.path.expanduser("~/.local/bin"),
                   "/opt/homebrew/bin", "/usr/local/bin"]
        default_path = "/usr/bin:/bin"
    parts = []
    for part in prepend + env.get("PATH", default_path).split(os.pathsep):
        if part and part not in parts:
            parts.append(part)
    env["PATH"] = os.pathsep.join(parts)
    return env


def ping_argv(account_number: int, extra: list) -> list:
    """`cswap run <n> -- <claude args>`. cswap resolves the claude binary
    itself; post-`--` tokens are claude's arguments only.

    --strict-mcp-config keeps the ping MCP-free: without it every warmup
    booted ALL user-scope MCP servers, and Serena's dashboard popped a
    browser tab on each unattended run (~10/day; found 2026-08-18). With
    the flag and no --mcp-config, zero MCP servers load — the ping only
    needs to start the 5h window, and it starts faster too.

    --setting-sources local keeps it HOOK-free for the same reason: with
    the user's settings loaded, every unattended ping ran their
    SessionStart hooks and Stop hooks (a Discord webhook fired ~10×/day
    from this very machine; found in the 2026-08-24 audit). Only the
    project-local settings of the empty ping cwd load — i.e. nothing —
    and OAuth is untouched (verified live: keychain auth still works).

    --no-share-history and --no-session-persistence keep it out of the
    user's history: claude-swap 1.7 and later link a slot's history into
    ~/.claude unless told not to, and claude saves a transcript per ping."""
    return [cswap._binary(), "run", str(account_number),
            "--no-share-history", "--",
            *extra, "-p", ".", "--max-turns", "1", "--strict-mcp-config",
            "--setting-sources", "local", "--no-session-persistence"]


def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
        if isinstance(state, dict):
            return state
        log.warning("state file %s held %s, not a dict — starting fresh "
                    "(caps and cooldowns reset)", STATE_FILE, type(state))
    except OSError:
        pass                       # missing file is the normal first run
    except ValueError as exc:
        log.warning("state file %s unreadable (%s) — starting fresh "
                    "(caps and cooldowns reset)", STATE_FILE, exc)
    return {"days": {}, "last": {}}


def save_state(state: dict) -> None:
    try:
        portable.write_json_atomic(STATE_FILE, state)
    except OSError:
        log.exception("could not persist state")


def _prefs_file() -> str:
    base = CACHE_DIR if CACHE_DIR != _DEFAULT_CACHE_DIR else paths.cache_dir()
    return os.path.join(base, "warmup-prefs.json")


def load_prefs() -> dict:
    try:
        with open(_prefs_file(), encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _prefs_lock():
    """The lock around a change of the prefs file, or None when it stays
    busy: the change is then written without it rather than dropped."""
    path = os.path.join(os.path.dirname(_prefs_file()), "warmup-prefs.lock")
    deadline = time.monotonic() + PREFS_LOCK_WAIT
    while True:
        handle = portable.lock(path)
        if handle is not None or time.monotonic() >= deadline:
            return handle
        time.sleep(0.05)


def save_prefs(*, paused=None, quiet=None, agy_mode=None) -> dict:
    os.makedirs(os.path.dirname(_prefs_file()), exist_ok=True)
    lock = _prefs_lock()
    try:
        prefs = load_prefs()
        if paused is not None:
            prefs["paused"] = bool(paused)
        if quiet is not None:
            clean = str(quiet).strip()
            prefs["quiet"] = "" if clean.lower() == "off" else clean
        if agy_mode is not None:
            prefs["agy"] = str(agy_mode).strip().lower()
        portable.write_json_atomic(_prefs_file(), prefs)
    finally:
        if lock is not None:
            lock.close()
    return prefs


def effective_paused(prefs: dict | None = None) -> bool:
    data = load_prefs() if prefs is None else prefs
    if isinstance(data.get("paused"), bool):
        return data["paused"]
    return False


def effective_quiet(prefs: dict | None = None) -> str:
    data = load_prefs() if prefs is None else prefs
    if isinstance(data.get("quiet"), str):
        return data["quiet"]
    return os.environ.get("SMARTBAR_WARMUP_QUIET", "").strip()


def effective_agy_mode(prefs: dict | None = None) -> str:
    data = load_prefs() if prefs is None else prefs
    raw = data.get("agy") if isinstance(data.get("agy"), str) else None
    groups = warmup.agy_warmup_groups(raw)
    if not groups:
        return "off"
    if len(groups) == 2:
        return "on"
    return groups[0]


def scheduled() -> bool | None:
    """Whether the agent that runs this every 10 minutes is installed. None
    off macOS, where the user's own crontab does it."""
    if sys.platform != "darwin":
        return None
    return os.path.exists(os.path.expanduser(AGENT_PLIST))


def status_payload(now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    prefs = load_prefs()
    state = load_state()
    paused = effective_paused(prefs)
    quiet = effective_quiet(prefs)
    agy_mode = effective_agy_mode(prefs)
    day_bucket = state.get("days", {}).get(warmup._day_key(now), {})
    attempts_today = sum(
        int(v) for v in day_bucket.values() if isinstance(v, (int, float))
    ) if isinstance(day_bucket, dict) else 0
    last_map = state.get("last", {})
    last_ts = None
    if isinstance(last_map, dict) and last_map:
        nums = [float(v) for v in last_map.values() if isinstance(v, (int, float))]
        if nums:
            last_ts = max(nums)
    parts = ["Paused" if paused else "Active"]
    if not paused and quiet and warmup.in_quiet_hours(quiet, now):
        parts[0] = f"Quiet ({quiet})"
    installed = scheduled()
    if installed is False:
        parts[0] = "Not installed"
    if attempts_today:
        noun = "ping" if attempts_today == 1 else "pings"
        parts.append(f"{attempts_today} {noun} today")
    return {
        "paused": paused,
        "quiet": quiet,
        "agy": agy_mode,
        "attemptsToday": attempts_today,
        "lastPingAt": last_ts,
        "scheduled": installed,
        "summary": " · ".join(parts),
    }


def notify_failure(title: str, body: str) -> None:
    """Best-effort desktop notification, one native mechanism per platform.

    Every branch is subprocess.run(..., check=False) under a blanket
    `except OSError`, because a notification failing must never fail the
    warmup run itself. That swallowing is exactly what makes a MISSING
    branch dangerous: with no win32 arm the else branch shells out to
    notify-send, which is not there, and the FileNotFoundError it raises is
    an OSError the handler below eats silently — every warmup notification
    on Windows would vanish leaving nothing in the log to say why. The
    win32 arm drives the WinRT toast API through PowerShell: the closest
    dependency-free analogue to osascript, needing no extra package, only
    the interpreter every Windows box already ships.
    """
    if os.environ.get("SMARTBAR_WARMUP_NOTIFY", "") == "off":
        return
    try:
        if sys.platform == "darwin":
            # Backslashes BEFORE quotes: a detail ending in "\" otherwise
            # escaped our own closing quote and the osascript silently
            # failed to compile (check=False ate the error).
            def _esc(text: str) -> str:
                return text.replace("\\", "\\\\").replace('"', '\\"')
            script = ('display notification "{}" with title "{}"'
                      .format(_esc(body), _esc(title)))
            subprocess.run(["/usr/bin/osascript", "-e", script],
                           timeout=10, check=False)
        elif sys.platform == "win32":
            # '' is how a single quote is escaped inside a PowerShell
            # single-quoted string; nothing else needs escaping there.
            quoted_title = title.replace("'", "''")
            quoted_body = body.replace("'", "''")
            script = (
                "[Windows.UI.Notifications.ToastNotificationManager, "
                "Windows.UI.Notifications, ContentType=WindowsRuntime] > $null; "
                "$xml = [Windows.UI.Notifications.ToastNotificationManager]"
                "::GetTemplateContent("
                "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
                "$t = $xml.GetElementsByTagName('text'); "
                f"$t.Item(0).AppendChild($xml.CreateTextNode('{quoted_title}'))"
                " > $null; "
                f"$t.Item(1).AppendChild($xml.CreateTextNode('{quoted_body}'))"
                " > $null; "
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
                "[Windows.UI.Notifications.ToastNotificationManager]"
                "::CreateToastNotifier('AI smartbar').Show($toast)")
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive",
                            "-Command", script],
                           timeout=10, check=False, **portable.no_window())
        else:
            # -a/-i name the sender and give it the project's logo; the
            # WinRT arm above already names itself via CreateToastNotifier.
            # An icon-theme miss degrades to an iconless notification.
            subprocess.run(["notify-send", "-u", "normal",
                            "-a", branding.APP_NAME, "-i", branding.ICON_NAME,
                            title, body],
                           timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        # TimeoutExpired is a SubprocessError, not an OSError. Every branch
        # above sets timeout=10, so the bare OSError this replaces could not
        # catch a notifier that HANGS -- only one that fails to start. This
        # runs inside run_once()'s `for account in snap.accounts` loop, and a
        # session-less timer/cron run with no D-Bus daemon is exactly where
        # notify-send hangs, so the escape aborted the whole warmup batch
        # part-way through instead of skipping one notification.
        log.exception("notification failed")


def _ping_cwd() -> str:
    """A dedicated empty directory for pings. Under launchd the cwd was "/"
    and under cron it was $HOME — where `-p .` picked up the user's
    CLAUDE.md and project context. An empty cwd keeps the ping inert."""
    path = os.path.join(CACHE_DIR, "warmup-cwd")
    try:
        os.makedirs(path, exist_ok=True)
        return path
    except OSError:
        return CACHE_DIR


def _names_model(proc) -> bool:
    """Whether a failed haiku ping was refused because of its model."""
    return bool(re.search("haiku|selected model",
                          f"{proc.stderr or ''}\n{proc.stdout or ''}",
                          re.IGNORECASE))


def ping(account_number: int, claude: str) -> tuple[bool, str]:
    """One minimal message as the given account. (ok, detail)."""
    env = env_with_claude_on_path(claude)
    proc = None
    detail = ""
    # The default model only when haiku itself is refused: any other failure
    # would repeat there and spend that model's weekly budget.
    for extra in (["--model", "haiku"], []):
        try:
            # encoding pinned: on Windows text=True decodes with the ANSI
            # code page, and one non-cp1252 byte in cswap's output raised
            # out of here AFTER the attempt was recorded — cap consumed,
            # no failure recorded, no brake.
            # Outside cswap.lane(): a ping can last minutes and would hold
            # up a switch.
            proc = subprocess.run(ping_argv(account_number, extra),
                                  capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=PING_TIMEOUT, env=env,
                                  cwd=_ping_cwd(),
                                  **portable.own_session())
        except subprocess.TimeoutExpired:
            return False, f"ping timed out after {PING_TIMEOUT}s"
        except OSError as exc:
            return False, f"could not run ping: {exc}"
        if proc.returncode == 0:
            return True, "ok (haiku)" if extra else "ok"
        detail = (proc.stderr or proc.stdout or "").strip()[:160]
        if extra:
            if not _names_model(proc):
                break
            # Why the cheap model failed is worth a line before the plain
            # retry silently spends the default model's budget instead.
            log.warning("haiku ping failed (%s); retrying with the "
                        "account's default model", detail)
    return False, f"claude exited rc={proc.returncode}: {detail}"


AGY_GEMINI_MODELS = ("gemini-4-hydrogen-low", "gemini-4-carbon-low", "")
AGY_3P_MODELS = ("claude-sonnet-5-5-low",)


def agy_models_for_group(group: str) -> tuple[str, ...]:
    """Model fallback list for warming an AGY quota bucket."""
    if group == "gemini":
        override = os.environ.get("SMARTBAR_WARMUP_AGY_GEMINI_MODEL", "").strip()
        return (override,) if override else AGY_GEMINI_MODELS
    if group == "3p":
        override = os.environ.get("SMARTBAR_WARMUP_AGY_3P_MODEL", "").strip()
        return (override,) if override else AGY_3P_MODELS
    return ("",)


def agy_ping_argv(binary: str, model_name: str = "") -> list:
    """One minimal prompt against `agy` to start a 5h quota bucket."""
    return [
        binary,
        *(["--model", model_name] if model_name else []),
        "--effort", "low",
        "--disable-slash-commands",
        "--print-timeout", f"{PING_TIMEOUT}s",
        "--output-format", "text",
        "-p", ".",
    ]


def ping_agy(group: str, binary: str) -> tuple[bool, str]:
    """One minimal message through `agy` for `group`. (ok, detail)."""
    models = agy_models_for_group(group)
    proc = None
    detail = ""
    for idx, model_name in enumerate(models):
        try:
            proc = subprocess.run(
                agy_ping_argv(binary, model_name),
                capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=PING_TIMEOUT,
                cwd=_ping_cwd(),
                **portable.no_window(),
            )
        except subprocess.TimeoutExpired:
            return False, f"ping timed out after {PING_TIMEOUT}s"
        except OSError as exc:
            return False, f"could not run ping: {exc}"
        if proc.returncode == 0:
            return True, f"ok ({model_name})" if model_name else "ok"
        detail = (proc.stderr or proc.stdout or "").strip()[:160]
        if idx < len(models) - 1:
            next_model = models[idx + 1] or "default"
            log.warning("agy %s ping with %s failed (%s); retrying with %s",
                        group, model_name or "default", detail, next_model)
    return False, f"agy exited rc={proc.returncode}: {detail}"


def _existing_identities(state: dict) -> set[str]:
    keys: set[str] = set()
    for day_map in state.get("days", {}).values():
        if isinstance(day_map, dict):
            keys.update(day_map.keys())
    for section in ("last", "fail", "skip"):
        entries = state.get(section, {})
        if isinstance(entries, dict):
            keys.update(entries.keys())
    return keys


def _new_report() -> dict:
    """What a pass did. `held`: why an idle window was left alone, or ""."""
    return {"busy": False, "sent": 0, "failed": 0, "held": ""}


def _note_skip(state: dict, report: dict, ident: str, label: str,
               reason: str, idle: bool, reading: str = "",
               always: bool = False) -> None:
    if idle and not report["held"]:
        report["held"] = reason
    changed = warmup.new_skip_reason(state, ident, reason)
    if changed:
        save_state(state)
    if changed or always:
        log.info("skip %s: %s", label,
                 f"{reason} ({reading})" if reading else reason)


def _note_agy_error(state: dict, error: str) -> None:
    """Log why `agy` could not be read, once until it changes or clears."""
    if error == state.get("agyError", ""):
        return
    if error:
        state["agyError"] = error
        log.warning("agy read failed: %s", error)
    else:
        del state["agyError"]
    save_state(state)


def _run_agy_warmup(state: dict, now, *, quiet: str | None = None,
                    agy_raw: str | None = None,
                    report: dict | None = None) -> tuple[int, list[str]]:
    """Gate-checked warmup pass over the live AGY account's 5h buckets."""
    report = _new_report() if report is None else report
    groups = warmup.agy_warmup_groups(agy_raw)
    if not agy.enabled() or not groups:
        return 0, []
    binary = agy._binary()
    if not binary:
        return 0, []
    try:
        # raw_resets: the idle rule and the log need the time agy sent.
        accts = agy.accounts(now, fresh=True, raw_resets=True)
    except Exception as exc:
        log.warning("agy accounts fetch failed: %s", exc)
        return 0, []
    error = agy.last_error()
    _note_agy_error(state, error)
    account = next((a for a in accts if a.active and a.ok), None)
    if account is None:
        if error and not report["held"]:
            report["held"] = "no usage data"
        return 0, []

    failures = 0
    known_identities: list[str] = []
    fetched_at = warmup.parse_iso(account.fetched_at)
    for group in groups:
        ident = warmup.agy_identity(account.email, group)
        known_identities.append(ident)
        ok, reason = warmup.should_warm_agy(
            account, group, now, state, fetched_at, quiet=quiet)
        if not ok:
            _note_skip(state, report, ident, f"agy {account.email} ({group})",
                       reason, warmup.agy_window_idle(account, group, now),
                       reading=warmup.agy_reading(account, group),
                       always=warmup.agy_window_late(state, ident, now))
            continue
        warmup.record_attempt(state, ident, now)
        save_state(state)
        sent, detail = ping_agy(group, binary)
        if not sent:
            failures += 1
            report["failed"] += 1
            streak = warmup.record_failure(state, ident, now)
            save_state(state)
            log.error("warmup agy %s (%s) failed: %s",
                      account.email, group, detail)
            if streak == 1:
                notify_failure("AI smartbar warmup failed",
                               f"agy {account.email} ({group}): {detail}")
            elif streak == warmup.MAX_CONSECUTIVE_FAILURES:
                notify_failure(
                    "AI smartbar warmup paused",
                    f"agy {account.email} ({group}): {streak} failures "
                    "in a row — paused until tomorrow (see warmup.log)")
            continue
        report["sent"] += 1
        warmup.record_success(state, ident)
        save_state(state)
        log.info("pinged agy %s (%s) (%s) — window verified on the next run",
                 account.email, group, detail)
    return failures, known_identities


def run_once(*, manual: bool = False, report: dict | None = None) -> int:
    """One pass; 0, or 1 when something failed. `report`, when given, is
    filled in with what the pass did (see _new_report)."""
    report = {} if report is None else report
    report.update(_new_report())
    os.makedirs(CACHE_DIR, exist_ok=True)
    portable.setup_log(LOG_FILE)
    prefs = load_prefs()
    if not manual and effective_paused(prefs):
        log.info("warmup paused in app; skipping")
        return 0
    quiet_override = "" if manual else (
        prefs["quiet"] if isinstance(prefs.get("quiet"), str) else None
    )
    agy_override = prefs["agy"] if isinstance(prefs.get("agy"), str) else None
    # Bound to a local for the rest of the run on purpose: dropping the last
    # reference to the handle releases the lock (see core.portable.lock).
    lock = portable.lock(LOCK_FILE)
    if lock is None:
        log.info("another warmup run is in progress; skipping")
        report["busy"] = True
        return 0

    state = load_state()
    claude_failed = False
    claude_idents: list[str] | None = None
    failures = 0

    claude = claude_binary()
    if claude is None:
        log.error("claude CLI not found (set SMARTBAR_CLAUDE)")
        # Once, not every 10 minutes: the silent version of this is the
        # exact failure class that kept v1's warmup dead for weeks.
        if not state.get("claudeMissingNotified"):
            state["claudeMissingNotified"] = True
            save_state(state)
            notify_failure("AI smartbar warmup",
                           "The claude CLI was not found, so accounts are "
                           "not being warmed. Set SMARTBAR_CLAUDE in "
                           "config.env (see warmup.log).")
        claude_failed = True
    else:
        if state.pop("claudeMissingNotified", None):
            save_state(state)
        try:
            snap = cswap.fetch()
        except CswapError as exc:
            log.warning("cswap fetch failed: %s", exc)
            claude_failed = True
        else:
            now = datetime.now(timezone.utc)
            session_safe = engine.keeps_session_tokens()
            if snap.accounts and not any(a.ok for a in snap.accounts):
                report["held"] = "no usage data"
            claude_idents = [account_identity(a.email, a.org_uuid)
                             for a in snap.accounts]
            for account in snap.accounts:
                # This account's OWN measurement time, never the snapshot's
                # display aggregate: cswap refreshes each slot on its own
                # plan, so one shared stamp both skipped every account
                # whenever the stamped one happened to be stale, and warmed
                # accounts whose 5h window was hours old.
                ok, reason = warmup.should_warm(
                    account, now, state, warmup.parse_iso(account.fetched_at),
                    quiet=quiet_override, session_safe=session_safe)
                ident = account_identity(account.email, account.org_uuid)
                if not ok:
                    _note_skip(state, report, ident,
                               f"#{account.number} {account.email}", reason,
                               warmup.window_idle(account, now))
                    continue
                warmup.record_attempt(state, ident, now)
                # persist BEFORE the ping: a crash must not re-ping
                save_state(state)
                sent, detail = ping(account.number, claude)
                if not sent:
                    failures += 1
                    report["failed"] += 1
                    streak = warmup.record_failure(state, ident, now)
                    save_state(state)
                    log.error("warmup #%s %s failed: %s",
                              account.number, account.email, detail)
                    # Notify on the first failure of a streak and on the
                    # giving-up notice; the streak gate silences everything
                    # in between.
                    if streak == 1:
                        notify_failure("AI smartbar warmup failed",
                                       f"{account.email}: {detail}")
                    elif streak == warmup.MAX_CONSECUTIVE_FAILURES:
                        notify_failure(
                            "AI smartbar warmup paused",
                            f"{account.email}: {streak} failures in a row — "
                            "paused until tomorrow (see warmup.log)")
                    continue
                report["sent"] += 1
                warmup.record_success(state, ident)
                save_state(state)
                # No immediate re-fetch "verification": cswap serves rows
                # younger than its 180 s TTL from the store, so the new
                # window CANNOT be visible yet — the old check logged a false
                # WARNING for nearly every real success (7 "started" vs 397
                # "not visible" in the live log). The NEXT run's gate check
                # is the real verification: it logs "window running" when the
                # ping took.
                log.info("pinged #%s %s (%s) — window verified on the next run",
                         account.number, account.email, detail)

    now = datetime.now(timezone.utc)
    agy_failures, agy_idents = _run_agy_warmup(
        state, now, quiet=quiet_override, agy_raw=agy_override,
        report=report)

    if claude_idents is not None or agy_idents:
        existing = _existing_identities(state)
        known = set(claude_idents) if claude_idents is not None else {
            k for k in existing if not k.startswith("agy:")
        }
        if agy_idents:
            known.update(agy_idents)
        else:
            known.update(k for k in existing if k.startswith("agy:"))
        before = json.dumps(state, sort_keys=True)
        warmup.prune_state(state, known, now)
        if json.dumps(state, sort_keys=True) != before:
            save_state(state)

    return 1 if (claude_failed or failures or agy_failures) else 0
