"""A ChatGPT account's limits, asked from the installed Codex itself.

`codex app-server` speaks JSON over stdio, one object per line. It signs in
with the auth.json of its CODEX_HOME, so the answer is the server's own
number for exactly that login. READ is the only account method ever sent:
its neighbours spend what the account has saved.

Asking takes about a second and the network, so an answer is kept for
ASK_EVERY_S in `<cache>/codex-live.json`, one per home: limits and counts
only, nothing from the tokens.
"""
from __future__ import annotations

import concurrent.futures
import glob
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
from datetime import datetime, timezone

from smartbar import __version__
from smartbar.core import portable
from smartbar.core.reset_countdown_format import parse_iso

log = logging.getLogger(__name__)

ASK_EVERY_S = 180
TIMEOUT_S = 20
EXIT_S = 3              # Codex ends by itself once its stdin is closed
READ = "account/rateLimits/read"

_USUAL_DIRS = ("~/.npm-global/bin", "/opt/homebrew/bin", "/usr/local/bin")
_BUNDLED = "~/.codex/packages/app-server-daemon/releases/*/bin/codex"


class _NoAnswer(Exception):
    """Codex could not be asked, or said nothing usable."""


def enabled() -> bool:
    """False when SMARTBAR_OPENAI_LIVE=off: Codex is never started."""
    return os.environ.get("SMARTBAR_OPENAI_LIVE", "").strip().lower() != "off"


def _binary() -> str | None:
    """The installed `codex`, or None."""
    override = os.environ.get("SMARTBAR_CODEX_BIN", "").strip()
    if override:
        found = os.path.expanduser(override)
        found = found if os.path.exists(found) else None
    else:
        found = shutil.which("codex") or next(
            (path for path in (os.path.join(os.path.expanduser(folder), "codex")
                               for folder in _USUAL_DIRS)
             if os.path.exists(path)), None)
        if not found:
            bundled = glob.glob(os.path.expanduser(_BUNDLED))
            found = max(bundled, key=os.path.getmtime) if bundled else None
    if found and sys.platform == "win32" and found.lower().endswith(
            (".cmd", ".bat")):
        return None     # these run through a console window
    return found


def _environment(binary: str, home: str) -> dict:
    """The child's environment. The npm `codex` is a node script, and an app
    started at login has a PATH without node, so the usual places are added."""
    folders = [os.path.dirname(binary),
               *os.environ.get("PATH", "").split(os.pathsep),
               os.path.dirname(os.path.realpath(binary)),
               *map(os.path.expanduser, _USUAL_DIRS)]
    return {**os.environ, "CODEX_HOME": home,
            "PATH": os.pathsep.join(dict.fromkeys(filter(None, folders)))}


def _kill(proc) -> None:
    """Stop Codex and what it started (the npm script runs a second one)."""
    if sys.platform != "win32":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    proc.kill()


def _send(proc, message: dict) -> None:
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()


def _result(proc, request: int) -> dict:
    """The result for a request; notifications in between are skipped."""
    for line in proc.stdout:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if (not isinstance(message, dict) or "method" in message
                or message.get("id") != request):
            continue
        if not isinstance(message.get("result"), dict):
            raise _NoAnswer(str(message.get("error"))[:200])
        return message["result"]
    raise _NoAnswer("codex app-server ended without an answer")


def _ask(binary: str, home: str) -> dict:
    """The result of READ for the login of `home`."""
    try:
        proc = subprocess.Popen(
            [binary, "app-server"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            encoding="utf-8", errors="replace", cwd=home,
            env=_environment(binary, home), **portable.own_session())
    except OSError as exc:
        raise _NoAnswer(str(exc)) from exc
    timer = threading.Timer(TIMEOUT_S, _kill, [proc])
    timer.daemon = True
    timer.start()
    try:
        _send(proc, {"id": 0, "method": "initialize", "params": {
            "clientInfo": {"name": "ai_smartbar", "title": "AI smartbar",
                           "version": __version__}}})
        _result(proc, 0)
        _send(proc, {"method": "initialized", "params": {}})
        _send(proc, {"id": 1, "method": READ})
        return _result(proc, 1)
    except OSError as exc:
        raise _NoAnswer(str(exc)) from exc
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(EXIT_S)
        except subprocess.TimeoutExpired:
            _kill(proc)
            proc.wait()
        timer.cancel()
        proc.stdout.close()


def _window(window) -> dict | None:
    if not isinstance(window, dict):
        return None
    return {"used_percent": window.get("usedPercent"),
            "window_minutes": window.get("windowDurationMins"),
            "resets_at": window.get("resetsAt")}


def _limits(result: dict) -> list:
    """The limits of an answer, in the shape Codex writes to its rollouts."""
    by_id = result.get("rateLimitsByLimitId")
    rows = (list(by_id.values()) if isinstance(by_id, dict) and by_id
            else [result.get("rateLimits")])
    out = [{"limit_id": row.get("limitId"), "limit_name": row.get("limitName"),
            "plan_type": row.get("planType"),
            "primary": _window(row.get("primary")),
            "secondary": _window(row.get("secondary"))}
           for row in rows if isinstance(row, dict)]
    if not out:
        raise _NoAnswer("no limits in the answer")
    return out


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _saved(result: dict, now) -> tuple:
    """(saved resets or None when unknown, when the first one ends or "").

    The count is the server's; its list of resets can be shorter or absent."""
    saved = result.get("rateLimitResetCredits")
    count = saved.get("availableCount") if isinstance(saved, dict) else None
    if not _is_number(count) or count < 0:
        return None, ""
    ends = [row["expiresAt"] for row in saved.get("credits") or []
            if isinstance(row, dict) and _is_number(row.get("expiresAt"))
            and row.get("status") in (None, "available")
            and now.timestamp() < row["expiresAt"] < 1e11]
    if not count or not ends:
        return int(count), ""
    stamp = datetime.fromtimestamp(min(ends), timezone.utc)
    return int(count), stamp.isoformat().replace("+00:00", "Z")


def _read_one(binary: str, home: str, account: str, now) -> dict:
    """What is kept of an answer; {} when there is none for this account."""
    try:
        result = _ask(binary, home)
        answered = result.get("accountId")
        if answered and account and answered != account:
            raise _NoAnswer("the answer is another account's")
        count, until = _saved(result, now)
        return {"limits": _limits(result), "saved": count, "savedUntil": until}
    except (_NoAnswer, AttributeError, TypeError, ValueError) as exc:
        log.info("no limits from codex: %s", exc)
        return {}


def _cache_path() -> str:
    cache = (os.environ.get("SMARTBAR_CACHE_DIR")
             or os.path.expanduser("~/.cache/ai-smartbar"))
    return os.path.join(cache, "codex-live.json")


def _save(entries: dict) -> None:
    try:
        portable.write_json_atomic(_cache_path(), {"homes": entries},
                                   sort_keys=True)
    except OSError:
        pass            # a read-only cache just means asking every time


def answers(logins: dict, now, fresh: bool = False) -> dict:
    """{home: {at, limits, saved, savedUntil}} for the homes whose last
    question was answered. `logins` is {home: [email, account id]}; a home is
    asked again after ASK_EVERY_S, when its login changed, or when `fresh`."""
    if not enabled() or not logins:
        return {}
    stored = (portable.read_json_dict(_cache_path()) or {}).get("homes")
    stored = stored if isinstance(stored, dict) else {}
    entries, due = {}, []
    for home, login in logins.items():
        entry = stored.get(home)
        if not isinstance(entry, dict) or entry.get("login") != list(login):
            entry = {"login": list(login)}
        asked = parse_iso(str(entry.get("askedAt") or ""))
        if (fresh or asked is None
                or not 0 <= (now - asked).total_seconds() < ASK_EVERY_S):
            due.append(home)
        entries[home] = entry
    binary = _binary() if due else None
    if due:
        now_iso = now.isoformat().replace("+00:00", "Z")
        for home in due:
            entries[home]["askedAt"] = now_iso
        # Saved before asking: a try that gets this process killed counts too.
        _save(entries)
    if binary:
        with concurrent.futures.ThreadPoolExecutor(len(due)) as pool:
            found = pool.map(lambda home: _read_one(
                binary, home, logins[home][1], now), due)
            for home, answer in zip(due, found):
                if answer:
                    entries[home].update(answer, at=now_iso)
        _save(entries)
    return {home: entry for home, entry in entries.items()
            if entry.get("at") and entry["at"] == entry["askedAt"]}
