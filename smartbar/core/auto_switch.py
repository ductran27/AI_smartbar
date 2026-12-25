"""Moves to another Claude account before the one in use reaches a limit.

A session that has stopped at a limit does not resume after a switch, so the
switch must come first. claude-swap decides and switches (`cswap auto --once`);
this module picks its settings, calls it once a minute, and says what happened.

The settings were chosen by replaying recorded use: leave at 85% of the 5h
window (bursts of 15 points in 5 minutes are rare) and at 98% of a weekly one,
for the account whose weekly window resets soonest, so that less of it expires.

Off by default. One file holds the choice and the last result, so every app on
the device shows the same.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone

from smartbar.core import cswap, engine, model, paths, portable
from smartbar.core.reset_countdown_format import parse_iso

log = logging.getLogger(__name__)

EVERY_SECONDS = 60
LINE_5H = 85
LINE_WEEK = 98
MODEL = "Fable"         # the model with a weekly window of its own
MODEL_KEY = f"scoped:{MODEL}"
# Fable stops counting once the account in use has no other room left either.
MODEL_LINE_5H = 95
MODEL_LINE_WEEK = 99
EXHAUSTED_WAIT = 600    # between two looks while every account is empty
FAILURES_TO_REPORT = 10
LOG_BYTES = 4_000_000   # two weeks of changes, and as much again in .old


def _path(name: str) -> str:
    return os.path.join(paths.cache_dir(), name)


def load() -> dict:
    return portable.read_json_dict(_path("auto-switch.json")) or {}


def _save(state: dict) -> None:
    os.makedirs(paths.cache_dir(), exist_ok=True)
    portable.write_json_atomic(_path("auto-switch.json"), state)


def is_on() -> bool:
    return load().get("on") is True


def status(state: dict | None = None) -> dict:
    """What the menus show: {on, available, text}."""
    state = load() if state is None else state
    on = state.get("on") is True
    return {"on": on, "available": engine.keeps_session_tokens(),
            "text": (state.get("problem") or state.get("text") or "")
            if on else ""}


def set_on(on: bool) -> dict:
    """Turn it on or off. Without the setting made here, Claude Code stops
    its open sessions after a switch to ask, and ends their subagents."""
    if on:
        if not engine.keeps_session_tokens():
            return {**status(), "error": "Update claude-swap first"}
        try:
            cswap.config_set("claude.disableAccountDialog", "true")
        except cswap.CswapError as exc:
            return {**status(), "error": str(exc)}
    # Nothing of the last time it was on still holds.
    state = {"on": on}
    _save(state)
    _record({"event": "on" if on else "off"})
    return status(state)


def _pct(account, key: str):
    """% used of one window, from the last reading when there is no new one."""
    for metric in account.metrics or account.last_good or []:
        if metric.key == key:
            return metric.pct
    return None


def counts_model(snap) -> bool:
    """Whether the weekly window of MODEL counts: only while some account can
    still serve it. After that it would bench accounts whose other models
    still work."""
    def below(account, five_hours, week):
        own = _pct(account, MODEL_KEY)
        return (own is not None and own < LINE_WEEK
                and (_pct(account, "7d") or 0) < week
                and (_pct(account, "5h") or 0) < five_hours)

    return any(below(a, MODEL_LINE_5H, MODEL_LINE_WEEK) if a.active
               else a.ok and below(a, LINE_5H, LINE_WEEK)
               for a in snap.accounts)


def arguments(snap) -> list:
    found = ["--strategy", "weekly-first", "--threshold", str(LINE_5H),
             "--weekly-threshold", str(LINE_WEEK)]
    return found + ["--model", MODEL] if counts_model(snap) else found


def _why(switch: dict, windows: dict) -> str:
    """"5h 86%", the windows at their line, or that nothing could be read."""
    if switch.get("trigger") in ("failover", "active-stale"):
        return "its usage could not be read"
    number = str((switch.get("from") or {}).get("number"))
    over = [f"{label} {model.used_pct(pct)}%"
            for label, pct in (windows.get(number) or {}).items()
            if pct >= (LINE_5H if label == "5h" else LINE_WEEK)]
    return ", ".join(over) or "its limit"


def _digest(events: list, state: dict, now) -> dict:
    """Fold one run into the state; returns {switched, title, body}, a title
    only when the user should be told."""
    by_kind = {event.get("event"): event for event in events}
    windows = (by_kind.get("poll") or {}).get("windowsPct") or {}
    told = {"switched": False, "title": "", "body": ""}
    clock = model.clock_text(now.isoformat())
    state.pop("notBefore", None)
    dead = by_kind.get("account-quarantined")
    if dead:
        told.update(title="Sign in again",
                    body=f"{dead.get('email')} is left out until then.")
    if "switch" in by_kind:
        switch = by_kind["switch"]
        old = (switch.get("from") or {}).get("email") or "?"
        new = (switch.get("to") or {}).get("email") or "?"
        why = _why(switch, windows)
        state.update(failures=0, exhausted=False, problem="",
                     text=f"{clock} to {new} ({why})")
        body = f"{old}: {why}"
        if dead:
            body += f"\nSign in again: {dead.get('email')}"
        told.update(switched=True, title=f"Switched to {new}", body=body)
    elif "all-exhausted" in by_kind:
        first = parse_iso(by_kind["all-exhausted"].get("earliestResetAt") or "")
        until = now + timedelta(seconds=EXHAUSTED_WAIT)
        if first is not None and first > now:
            until = min(until, first + timedelta(seconds=EVERY_SECONDS))
        state["notBefore"] = until.isoformat()
        resets = model.clock_text(first.isoformat()) if first else ""
        if not state.get("exhausted"):
            told.update(title="Every Claude account is at its limit",
                        body=f"First reset {resets}" if resets else "")
        state.update(failures=0, exhausted=True,
                     problem="Every account is at its limit")
    elif "error" in by_kind or not events:
        return {**told, **_failed(
            state, (by_kind.get("error") or {}).get("message") or "no answer")}
    else:
        state.update(failures=0, problem="")
        if (by_kind.get("no-switch") or {}).get("reason") == "below-threshold":
            state["exhausted"] = False
    return told


def _failed(state: dict, reason: str) -> dict:
    """Count a failed run. Only a lasting failure is worth a notification:
    nobody would otherwise know that the accounts are not being watched."""
    failures = state["failures"] = int(state.get("failures") or 0) + 1
    state["problem"] = f"Failed: {reason}"[:120]
    if failures != FAILURES_TO_REPORT:
        return {"switched": False, "title": "", "body": ""}
    return {"switched": False, "title": "Auto switch is not working",
            "body": reason[:200]}


def run_once(now=None) -> dict:
    """One look, and a switch when it is time. Returns status() with
    {switched, title, body}; safe to call from several programs at once."""
    now = now or datetime.now(timezone.utc)
    quiet = {"switched": False, "title": "", "body": ""}
    state = load()
    wait = parse_iso(state.get("notBefore") or "")
    if (state.get("on") is not True
            or (wait is not None and now < wait <= now
                + timedelta(seconds=EXHAUSTED_WAIT))):
        return {**status(state), **quiet}
    os.makedirs(paths.cache_dir(), exist_ok=True)
    lock = portable.lock(_path("auto-switch.lock"))
    if lock is None:
        return {**status(state), **quiet}
    try:
        try:
            with cswap.lane():
                args = arguments(cswap.fetch())
                events = cswap.auto(args)
            told = _digest(events, state, now)
            _record({"model": MODEL in args, "events": events})
        except cswap.CswapError as exc:
            told = _failed(state, str(exc))
            _record({"event": "error", "message": str(exc)})
        if not is_on():     # turned off meanwhile
            return {**status(), **told}
        _save(state)
        return {**status(state), **told}
    finally:
        lock.close()


def _record(entry: dict) -> None:
    """Add a line to auto-switch.log when it says something new, so that a
    wrong decision can be traced to the figures behind it."""
    path = _path("auto-switch.log")
    events = [{key: value for key, value in event.items()
               if key not in ("schemaVersion", "ts")}
              for event in entry.pop("events", [])]
    line = json.dumps({**entry, **({"events": events} if events else {})})
    try:
        os.makedirs(paths.cache_dir(), exist_ok=True)
        try:
            with open(path, "rb") as handle:
                handle.seek(max(0, os.path.getsize(path) - 20000))
                last = handle.read().decode("utf-8", "replace").splitlines()[-1]
            if last.split(" ", 1)[-1] == line:
                return
            if os.path.getsize(path) > LOG_BYTES:
                os.replace(path, path + ".old")
        except (OSError, IndexError):
            pass
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{stamp} {line}\n")
    except OSError:
        log.warning("could not write %s", path)
