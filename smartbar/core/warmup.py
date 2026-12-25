"""Auto window-starter ("warmup") gate logic — pure, no I/O.

The Claude 5-hour window starts at the first message; keeping one running
means the budget reset is always as early as possible. The runner warms an
account only when this gate says so. See
docs/superpowers/specs/2026-07-19-ai-smartbar-warmup-design.md.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from .model import account_identity
from .reset_countdown_format import parse_iso  # re-exported: gate + runner use it

DEFAULT_DAILY_CAP = 6
COOLDOWN_MINUTES = 30
MAX_SNAPSHOT_AGE_MINUTES = 30
STATE_KEEP_DAYS = 7
# After this many failed pings in a row an account pauses until the next
# day: a broken environment must not eat the daily cap or spam alerts.
MAX_CONSECUTIVE_FAILURES = 3

# AGY (Antigravity CLI) exposes two independent 5h quota buckets: Gemini
# ("gemini:5h") and 3P/Claude ("3p:5h"). Before a bucket's window has been
# started, `agy usage --json` reports pct == 0.0 and a rolling reset_time of
# `now + 5h` (rather than an empty string), so anything within this slack of
# a full 5h remaining at 0% used is treated as unstarted/idle.
AGY_DEFAULT_GROUPS = ("gemini", "3p")
AGY_WINDOW_SLACK_MINUTES = 2
# An AGY window is five hours long, yet the next one is often started later
# than that. In this span after a ping every skip is logged with its reading.
AGY_LATE_HOURS = (5, 7)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def five_hour_metric(account):
    if account is None or not account.ok:
        return None
    for metric in account.metrics:
        if metric.key == "5h":
            return metric
    return None


def weekly_limit_spent(account, now, key: str = "7d") -> bool:
    """True while the account is out of weekly budget: every ping is refused."""
    for metric in account.metrics:
        if metric.key == key and metric.pct >= 100:
            resets = parse_iso(metric.resets_at) if metric.resets_at else None
            return resets is not None and resets > now
    return False


def window_idle(account, now) -> bool:
    """True when the account's 5h window is not running.

    An empty resets_at or one at/before now means the reported window has
    ended — the account is idle regardless of the reported pct (which
    describes the ended window). Unparseable resets_at is treated as
    running (conservative: never ping on data we can't read).
    """
    metric = five_hour_metric(account)
    if metric is None:
        return False
    if not metric.resets_at:
        return True
    resets = parse_iso(metric.resets_at)
    if resets is None:
        return False
    return resets <= now


def in_quiet_hours(spec: str, now) -> bool:
    """spec "23-05" (wraps midnight) or "13-15"; empty/garbage = never.

    The hour is read off the LOCAL clock, not the UTC one. Callers hand this
    a UTC-aware `now` (warmup_runner uses datetime.now(timezone.utc)), so
    reading now.hour directly meant "23-05" silenced 23:00-05:00 UTC -- on a
    UTC+7 device that is 06:00-12:00 in the morning the user is actually at
    the keyboard, and warmups fired at 3am instead. _day_key() below already
    localises for exactly this reason; this is the same rule, applied to the
    setting a user is far more likely to notice getting wrong.
    """
    if not spec:
        return False
    try:
        start, end = (int(part) for part in spec.split("-", 1))
    except ValueError:
        return False
    hour = now.astimezone().hour
    if start <= end:
        return start <= hour < end
    return hour >= start or hour < end


def _day_key(now) -> str:
    return now.astimezone().strftime("%Y-%m-%d")


def attempts_today(state: dict, ident: str, now) -> int:
    return state.get("days", {}).get(_day_key(now), {}).get(ident, 0)


def consecutive_failures(state: dict, ident: str, now) -> int:
    """Today's unbroken failure streak; a new day resets it to 0."""
    entry = state.get("fail", {}).get(ident)
    if not isinstance(entry, dict) or entry.get("day") != _day_key(now):
        return 0
    try:
        return int(entry.get("count", 0))
    except (TypeError, ValueError):
        return 0


def _rate_gate(state: dict, ident: str, now) -> tuple[bool, str]:
    streak = consecutive_failures(state, ident, now)
    if streak >= MAX_CONSECUTIVE_FAILURES:
        return False, f"paused until tomorrow after {streak} failures"
    last = state.get("last", {}).get(ident)
    if last is not None and now - datetime.fromtimestamp(last, tz=timezone.utc) \
            < timedelta(minutes=COOLDOWN_MINUTES):
        return False, f"{COOLDOWN_MINUTES} min cooldown"
    cap = _env_int("SMARTBAR_WARMUP_DAILY_CAP", DEFAULT_DAILY_CAP)
    if attempts_today(state, ident, now) >= cap:
        return False, f"daily cap ({cap}) reached"
    return True, "idle window, all gates passed"


def should_warm(account, now, state, fetched_at, quiet: str | None = None,
                session_safe: bool = False):
    """(bool, reason). fetched_at: aware datetime of the snapshot, or None.

    session_safe: the installed claude-swap keeps a token that a `cswap run`
    session refreshed. Without that, a ping of a slot that is not active can
    sign it out. The active account runs on the default login either way.
    """
    quiet_spec = os.environ.get("SMARTBAR_WARMUP_QUIET", "") if quiet is None else quiet
    if in_quiet_hours(quiet_spec, now):
        return False, "quiet hours"
    # The account-state branches come BEFORE the staleness gate on purpose.
    # An account with no 5h metric has no measurement whose age could mean
    # anything, and cswap emits usageFetchedAt only alongside a non-null
    # `usage` (claude_swap/json_output.py: "Emitted only alongside a non-null
    # usage") — so every dead-credential slot arrives here with fetched_at
    # None. Gating on staleness first therefore answered "snapshot stale or
    # unknown age" for exactly the accounts whose real, actionable reason is
    # "re-login required", making these branches unreachable in production
    # and the warmup log actively misleading. Staleness protects a decision
    # made ON data; with no data the state reason is both true and more use.
    if five_hour_metric(account) is None:
        status = getattr(account, "status", "") or ""
        if status == "relogin_required":
            return False, "re-login required (stored credential dead)"
        if status and status != "ok":
            return False, f"no usage data ({status})"
        if status == "ok" and account.metrics:
            return False, "no 5-hour limit on this account"
        return False, "no 5h usage data"
    if fetched_at is None or now - fetched_at > timedelta(minutes=MAX_SNAPSHOT_AGE_MINUTES):
        return False, "stale usage data"
    if not window_idle(account, now):
        return False, "window running"
    if weekly_limit_spent(account, now):
        return False, "weekly limit reached"
    if not (account.active or session_safe):
        return False, "inactive account, needs a newer claude-swap"
    ident = account_identity(account.email, account.org_uuid)
    return _rate_gate(state, ident, now)


def agy_warmup_groups(raw: str | None = None) -> tuple[str, ...]:
    """AGY 5h quota groups warmup should start, from SMARTBAR_WARMUP_AGY."""
    val = os.environ.get("SMARTBAR_WARMUP_AGY", "on") if raw is None else raw
    val = val.strip().lower()
    if val in ("off", "0", "false", "none"):
        return ()
    if val in ("", "on", "all", "true", "1"):
        return AGY_DEFAULT_GROUPS
    groups: list[str] = []
    for token in val.split(","):
        name = token.strip()
        if name == "claude":
            name = "3p"
        if name in AGY_DEFAULT_GROUPS and name not in groups:
            groups.append(name)
    return tuple(groups)


def agy_identity(email: str, group: str) -> str:
    """State key for one AGY (account, quota-group) pair."""
    return f"agy:{email}:{group}"


def agy_five_hour_metric(account, group: str):
    """The `{group}:5h` metric for an active, ok AGY account, or None."""
    if account is None or not account.ok or not account.active:
        return None
    target = f"{group}:5h"
    for metric in account.metrics:
        if metric.key == target:
            return metric
    return None


def agy_reading(account, group: str) -> str:
    """The figures behind a decision, for the log; "" without a reading."""
    metric = agy_five_hour_metric(account, group)
    if metric is None:
        return ""
    return f"{metric.pct:g}% used, resets {metric.resets_at or 'unknown'}"


def agy_window_late(state: dict, ident: str, now) -> bool:
    """Whether the window the last ping started should just have ended."""
    last = state.get("last", {}).get(ident)
    if last is None:
        return False
    hours = (now.timestamp() - last) / 3600
    return AGY_LATE_HOURS[0] < hours < AGY_LATE_HOURS[1]


def agy_window_idle(account, group: str, now) -> bool:
    """True when the AGY account's `{group}:5h` window is not running.

    Unlike Claude, `agy usage --json` reports an unstarted 5h bucket as
    pct == 0.0 with a floating `reset_time` of `now + 5h`. Once started,
    pct climbs above 0 or `resets - now` counts down below 5h.
    """
    metric = agy_five_hour_metric(account, group)
    if metric is None:
        return False
    if not metric.resets_at:
        return True
    resets = parse_iso(metric.resets_at)
    if resets is None:
        return False
    if resets <= now:
        return True
    full_window = timedelta(hours=5) - timedelta(minutes=AGY_WINDOW_SLACK_MINUTES)
    if metric.pct <= 0.0 and (resets - now) >= full_window:
        return True
    return False


def should_warm_agy(account, group: str, now, state, fetched_at,
                    quiet: str | None = None) -> tuple[bool, str]:
    """(bool, reason) for one AGY quota group on the live account."""
    quiet_spec = os.environ.get("SMARTBAR_WARMUP_QUIET", "") if quiet is None else quiet
    if in_quiet_hours(quiet_spec, now):
        return False, "quiet hours"
    if agy_five_hour_metric(account, group) is None:
        if account is None:
            return False, f"no {group}:5h usage data"
        if not account.active or not account.ok:
            status = getattr(account, "status", "") or ""
            if status and status != "ok":
                return False, f"no usage data ({status})"
            return False, "account not active"
        return False, f"no {group}:5h usage data"
    if fetched_at is None or now - fetched_at > timedelta(minutes=MAX_SNAPSHOT_AGE_MINUTES):
        return False, "stale usage data"
    if not agy_window_idle(account, group, now):
        return False, "window running"
    if weekly_limit_spent(account, now, f"{group}:7d"):
        return False, "weekly limit reached"
    ident = agy_identity(account.email, group)
    return _rate_gate(state, ident, now)


def record_attempt(state: dict, ident: str, now) -> None:
    day = state.setdefault("days", {}).setdefault(_day_key(now), {})
    day[ident] = day.get(ident, 0) + 1
    state.setdefault("last", {})[ident] = now.timestamp()
    # The next skip is logged again: "window running" shows the ping took.
    state.get("skip", {}).pop(ident, None)


def new_skip_reason(state: dict, ident: str, reason: str) -> bool:
    """Remember why `ident` was skipped; True when that changed. A state
    that lasts for days is then one log line, not one every ten minutes."""
    reasons = state.setdefault("skip", {})
    if reasons.get(ident) == reason:
        return False
    reasons[ident] = reason
    return True


def record_failure(state: dict, ident: str, now) -> int:
    """Bump the consecutive-failure streak; returns the new count."""
    fail = state.setdefault("fail", {})
    entry = fail.get(ident)
    if not isinstance(entry, dict) or entry.get("day") != _day_key(now):
        entry = {"count": 0}
    count = int(entry.get("count", 0)) + 1
    fail[ident] = {"count": count, "day": _day_key(now)}
    return count


def record_success(state: dict, ident: str) -> None:
    """A ping went through — clear the failure streak."""
    state.get("fail", {}).pop(ident, None)


def _from_today(entry, now) -> bool:
    """Whether a "last" (timestamp) or "fail" (dict) entry is from today."""
    if isinstance(entry, dict):
        return entry.get("day") == _day_key(now)
    return isinstance(entry, (int, float)) \
        and _day_key(datetime.fromtimestamp(entry, tz=timezone.utc)) == _day_key(now)


def prune_state(state: dict, current_identities, now) -> None:
    """Drop day buckets older than STATE_KEEP_DAYS and unknown identities.

    Only the live AGY login and the chosen groups are known in a run, so
    today's entries of the others stay: the daily cap and the failure pause
    must still hold when that account or group comes back."""
    keep_from = _day_key(now - timedelta(days=STATE_KEEP_DAYS))
    known = set(current_identities)
    days = state.get("days", {})
    for day in [d for d in days if d < keep_from]:
        del days[day]
    for day, counts in days.items():
        for ident in [e for e in counts if e not in known
                      and not (e.startswith("agy:") and day == _day_key(now))]:
            del counts[ident]
    for section in ("last", "fail", "skip"):
        entries = state.get(section, {})
        for ident in [e for e in entries if e not in known
                      and not (e.startswith("agy:")
                               and _from_today(entries[e], now))]:
            del entries[ident]
