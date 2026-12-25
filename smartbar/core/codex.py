"""OpenAI/ChatGPT accounts for the OpenAI tab.

Who is signed in (and their plan) comes from the label claims inside
~/.codex/auth.json. The limits come from the installed Codex, asked for that
login (codex_live.py). For a login it never answered for, they come from the
rate-limit snapshots Codex writes into its own session rollouts; those do not
say whose they are, so events are attributed by login time and matched on
plan type and reset time. A second Codex home beside the usual one (~/.codex-2, used with
CODEX_HOME) is a second signed-in account. Token strings are decoded only
far enough to read a few claims and never leave `_login_claims()`; nothing is
written under a codex home. Design note:
docs/superpowers/specs/2026-07-25-openai-provider-tabs-design.md
"""
from __future__ import annotations

import base64
import glob
import json
import os
import re
import sys
from datetime import datetime, timezone

from smartbar.core import codex_live, model, portable, reset_forecast
from smartbar.core.reset_countdown_format import parse_iso

DEFAULT_CODEX_HOME = "~/.codex"

# Rollout files grow to gigabytes and interleave accounts; only their tails
# are ever read, and only recently-touched files are considered (31 days
# covers the longest window Codex reports, Free's 30-day one). The plan
# filter in rate_limits keeps a big tail from mixing in another account's
# events, and _sync keeps the windows a tail no longer shows.
TAIL_BYTES = 1048576
MAX_FILES = 16
RECENT_DAYS = 31
# Codex restates one window's reset time a few seconds apart; two accounts
# rarely reset this close together.
SAME_RESET_S = 120
# chatgpt_plan_type -> badge, as Codex names them. Unknown plans fall back to
# title-case so a new tier degrades to something readable instead of hiding
# the account.
_PLANS = {"free": "Free", "plus": "Plus", "pro": "Pro (More)",
          "prolite": "Pro", "promax": "Pro (Max)",
          "team": "Team", "enterprise": "Enterprise", "edu": "Edu",
          "business": "Business"}
# Codex reads both names in a token but writes only the second in its events.
_PLAN_ALIASES = {"hc": "enterprise", "education": "edu"}
_AUTH_CLAIM = "https://api.openai.com/auth"
_PROFILE_CLAIM = "https://api.openai.com/profile"


def enabled() -> bool:
    """False when SMARTBAR_OPENAI=off — hides the tab and skips all reads."""
    return os.environ.get("SMARTBAR_OPENAI", "").strip().lower() != "off"


def codex_home() -> str:
    return os.path.expanduser(
        os.environ.get("SMARTBAR_CODEX_HOME", "")
        or os.environ.get("CODEX_HOME", "") or DEFAULT_CODEX_HOME)


def _same_file(one: str, other: str) -> bool:
    try:
        return os.path.samefile(one, other)
    except OSError:
        return one == other


def _homes(known=()) -> list:
    """The Codex homes: codex_home() first, then the usual one and those
    beside it (~/.codex-2) that hold a login or are among the `known`.

    The latest login file comes first among these: an older one for the same
    account is a copy, and using a copy can sign the real one out."""
    usual = os.path.expanduser(os.environ.get("SMARTBAR_CODEX_HOME", "")
                               or DEFAULT_CODEX_HOME).rstrip("/")
    dated = []
    for home in [usual, *glob.glob(glob.escape(usual) + "-*")]:
        try:
            dated.append((os.path.getmtime(os.path.join(home, "auth.json")),
                          home))
        except OSError:
            if home in known and os.path.isdir(home):
                dated.append((0.0, home))
    homes = [codex_home()]
    for _changed, home in sorted(dated, reverse=True):
        if not any(_same_file(home, listed) for listed in homes):
            homes.append(home)
    return homes


def _plan_type(raw) -> str:
    plan = str(raw or "").strip().lower()
    return _PLAN_ALIASES.get(plan, plan)


def plan_label(plan_type) -> str:
    """"promax" -> "Pro (Max)"; unknown -> title-case; empty -> no badge."""
    plan = _plan_type(plan_type)
    return _PLANS.get(plan, plan.replace("_", " ").title())


def _claims(id_token: str) -> dict:
    """The JWT's payload claims (unverified — labels, not authentication)."""
    payload = id_token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))


def _login_claims(home: str = ""):
    """(email, raw plan type, workspace id) of the login of `home`, or None.

    Reads ONLY those labels; the token strings themselves never leave this
    function. `auth_mode: apikey` (or no auth.json) is "no
    ChatGPT login" — API-key use has no subscription windows. Raises
    ValueError when auth.json exists but cannot be read or does not parse:
    Codex rewrites it in place on sign-in and token refresh, so a poll can
    land mid-write, and that is "unknown", not "signed out".
    """
    try:
        with open(os.path.join(home or codex_home(), "auth.json"),
                  encoding="utf-8") as handle:
            auth = json.load(handle) or {}
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(str(exc)) from exc
    try:
        tokens = auth.get("tokens") or {}
        token = tokens.get("id_token") or ""
        if token.count(".") != 2:
            return None
        claims = _claims(token)
        email = (claims.get("email")
                 or (claims.get(_PROFILE_CLAIM) or {}).get("email")
                 or "").strip()
        labels = claims.get(_AUTH_CLAIM) or {}
        plan = _plan_type(labels.get("chatgpt_plan_type"))
        workspace = str(tokens.get("account_id")
                        or labels.get("chatgpt_account_id") or "").strip()
        return (email, plan, workspace) if email else None
    except (ValueError, IndexError, AttributeError):
        return None


def login():
    """(email, plan badge) of the live ChatGPT login, or None."""
    try:
        claims = _login_claims()
    except ValueError:
        return None
    return (claims[0], plan_label(claims[1])) if claims else None


def _auth_changed(now, home: str = "") -> datetime:
    """When auth.json last changed: a sign-in, a token refresh or a switcher.

    A switcher can move an old file into place, or point a link at one;
    only the change time (ctime) of the file or the link shows that. Windows
    keeps no such time (st_ctime is the creation there)."""
    path = os.path.join(home or codex_home(), "auth.json")
    stamps = []
    try:
        for stat in (os.stat(path), os.lstat(path)):
            stamps.append(stat.st_mtime)
            if sys.platform != "win32":
                stamps.append(stat.st_ctime)
    except OSError:
        return now
    return min(now, datetime.fromtimestamp(max(stamps), timezone.utc))


# path -> ((mtime, size), [(timestamp, rate_limits), ...]). Every --openai
# call is a fresh process, so this only saves re-reads within one process
# (a long-lived UI); a grown file re-reads its tail.
_scan_cache: dict = {}


def _tail_lines(path: str) -> list:
    """The last TAIL_BYTES of a file as whole lines (first partial dropped)."""
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - TAIL_BYTES))
        data = handle.read()
    if size > TAIL_BYTES:
        data = data.split(b"\n", 1)[-1]
    return data.decode("utf-8", "replace").splitlines()


def _iso(epoch: float) -> str:
    stamp = datetime.fromtimestamp(epoch, timezone.utc)
    return stamp.isoformat().replace("+00:00", "Z")


def _events(path: str) -> list:
    """Rate-limit events in a rollout's tail — [(timestamp, rate_limits)]."""
    try:
        stat = os.stat(path)
        key = (stat.st_mtime, stat.st_size)
        hit = _scan_cache.get(path)
        if hit is not None and hit[0] == key:
            return hit[1]
        events = []
        for line in _tail_lines(path):
            if "rate_limit" not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            payload = event.get("payload") or {}
            limits = (payload.get("rate_limits")
                      or (payload.get("info") or {}).get("rate_limits"))
            if isinstance(limits, dict):
                events.append((event.get("timestamp") or "", limits))
        _scan_cache[path] = (key, events)
        return events
    except OSError:
        return []


_start_cache: dict = {}     # path -> when the rollout began


def _started(path: str):
    """When a rollout began (the stamp on its first line), or None."""
    if path not in _start_cache:
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                stamp = re.search(r'"timestamp"\s*:\s*"([^"]+)"',
                                  handle.readline(TAIL_BYTES))
        except OSError:
            return None
        _start_cache[path] = parse_iso(stamp.group(1)) if stamp else None
    return _start_cache[path]


def _recent_rollouts(home: str, now) -> list:
    """Recently-touched rollout paths, newest first, capped."""
    pattern = os.path.join(home, "sessions", "*", "*", "*", "rollout-*.jsonl")
    aged = []
    floor = now.timestamp() - RECENT_DAYS * 86400
    for path in glob.glob(pattern):
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime >= floor:
            aged.append((mtime, path))
    aged.sort(reverse=True)
    return [path for _mtime, path in aged[:MAX_FILES]]


def _window_key(minutes: int) -> str:
    """Bucket label for a window length — ROUNDED, not floored: real Codex
    payloads report 299 and 10079 minutes, which flooring mislabelled as
    4h/6d (and gave the pace math the wrong window length)."""
    if 290 <= minutes <= 310:
        return "5h"
    if 10020 <= minutes <= 10140:
        return "7d"
    if minutes >= 1440:
        return f"{max(1, round(minutes / 1440))}d"
    return f"{max(1, round(minutes / 60))}h"


def _event_plan(limits: dict) -> str:
    """The plan an event names; Codex writes "unknown" for one it has no
    name for, which says as little as no plan."""
    plan = _plan_type(limits.get("plan_type"))
    return "" if plan == "unknown" else plan


def _used(window: dict) -> float:
    return float(window.get("used_percent") or 0.0)


def _reset_epoch(window: dict, at):
    """When a reported window resets, or None when Codex did not say.

    Older Codex payloads carry only resets_in_seconds; deriving the absolute
    time from the event stamp keeps them from reading as already-reset (0%)
    while the user may be at 90%."""
    resets = window.get("resets_at")
    relative = window.get("resets_in_seconds")
    if (not isinstance(resets, (int, float))
            and isinstance(relative, (int, float))):
        resets = at.timestamp() + relative
    if isinstance(resets, (int, float)) and 0 < resets < 1e11:
        return resets
    return None             # not given, or not a time in seconds


def _windows(limits: dict) -> list:
    """The usable windows of one event — [(minutes, window)]."""
    out = []
    for window in (limits.get("primary"), limits.get("secondary")):
        if not isinstance(window, dict):
            continue
        minutes = window.get("window_minutes")
        if isinstance(minutes, (int, float)) and minutes > 0:
            out.append((int(minutes), window))
    return out


def _scoped_label(limit_id: str, limit_name: str) -> str:
    """Codex supplies the human model name (limit_name); the limit_id is an
    internal codename the user never sees in Codex itself."""
    fallback = limit_id[6:] if limit_id.startswith("codex_") else limit_id
    return limit_name or fallback.title()


def _repeats(limits: dict, at, known: dict) -> bool:
    """Whether an event reports the usage of the account whose stored windows
    are `known`, {window key: (reset epoch, % used)}.

    Until a window resets, its reset time stands still and its use only
    grows. So an event that repeats the account's reset times, at no lower
    use, is that account's."""
    limit_id = limits.get("limit_id") or "codex"
    repeated = False
    for minutes, window in _windows(limits):
        key = _window_key(minutes)
        if limit_id != "codex":
            if key != "7d":
                continue        # only the weekly scoped window is stored
            key = "scoped:" + _scoped_label(limit_id,
                                            limits.get("limit_name") or "")
        resets = _reset_epoch(window, at)
        known_resets, known_used = known.get(key, (0, 0))
        # A window at 0% has not started, so its reset time still moves.
        if (resets is None or known_used <= 0
                or known_resets <= at.timestamp()):
            continue
        if (abs(resets - known_resets) > SAME_RESET_S
                or _used(window) < known_used - 1):
            return False
        repeated = True
    return repeated


def _own_events(home: str, now, cutoff_at, others=()) -> list:
    """[(path, time, raw time, rate_limits)] after `cutoff_at`, without the
    events of the `others` (_known_windows): a Codex started before a new
    sign-in goes on as the old account."""
    paths = _recent_rollouts(home, now)
    folder = os.path.join(home, "sessions", "")
    for cache in (_scan_cache, _start_cache):
        for path in [p for p in cache if p.startswith(folder)]:
            if path not in paths:
                cache.pop(path, None)
    out = []
    for path in paths:
        for raw_ts, limits in _events(path):
            at = parse_iso(raw_ts)
            if at is None or (cutoff_at is not None and at <= cutoff_at):
                continue
            if not any(_repeats(limits, at, known) for known in others):
                out.append((path, at, raw_ts, limits))
    return out


def _plan_in_use(claimed: str, events: list, login_at, other_plans=()) -> str:
    """The plan the live login is on now: `claimed`, or a newer one.

    The token names the plan it was issued for until Codex renews it, while
    each event names the plan of the moment. So one other plan that shows up
    in the `events` since the token was issued, later than every event of
    the claimed plan, is a plan change. It counts only from rollouts started
    by this login, and not when another remembered account is on that plan:
    those events may be that account's."""
    if not claimed:
        return claimed
    claimed_until = None
    found: dict = {}            # plan -> its earliest event
    for path, at, _raw, limits in events:
        plan = _event_plan(limits)
        if plan == claimed:
            claimed_until = max(claimed_until or at, at)
        elif plan and (_started(path) or _EPOCH) >= login_at:
            found[plan] = min(found.get(plan, at), at)
    if len(found) != 1:
        return claimed
    plan, since = next(iter(found.items()))
    if plan in other_plans or (claimed_until and since <= claimed_until):
        return claimed
    return plan


def rate_limits(home=None, cutoff="", now=None, plan_type="", others=()):
    """Latest %-used per window from the rollout tails.

    Returns ({metric key: {label, short, pct, resets_at}}, measured_at).
    Events at or before `cutoff` are ignored — they belong to whoever was
    signed in before the current login (rollouts carry no account id). A
    window whose reset time has passed reads 0% with no countdown: the
    budget is back, and showing the old number would lie. ({}, "") when
    nothing is readable. With `plan_type` (the raw claim, e.g. "prolite"),
    events stamped with a different plan belong to another account and are
    skipped. Events with no plan_type are accepted: current Codex builds
    leave it empty on some snapshots, and on real data those are the live
    login's own (dropping them froze a Free card at 25% while it was at
    93%). Events of the `others` (_own_events) are skipped too. Each window
    also carries `at`, the time of its event, which _merge_windows uses to
    keep the later of a stored and a scanned reading.
    """
    now = now or datetime.now(timezone.utc)
    events = _own_events(home or codex_home(), now, parse_iso(cutoff), others)
    return _latest([(at, raw_ts, limits) for _path, at, raw_ts, limits in events
                    if not plan_type
                    or _event_plan(limits) in ("", plan_type)], now)


def _latest(events: list, now) -> tuple:
    """(metrics, raw time of the newest) of [(time, raw time, rate_limits)],
    the latest reading per window."""
    seen: dict = {}     # limit_id -> {window key: (time, minutes, window, name)}
    measured = None     # (event time, raw timestamp string)
    for at, raw_ts, limits in events:
        windows = _windows(limits)
        rows = seen.setdefault(limits.get("limit_id") or "codex", {})
        for minutes, window in windows:
            key = _window_key(minutes)
            if key not in rows or at > rows[key][0]:
                rows[key] = (at, minutes, window,
                             limits.get("limit_name") or "")
        # "when these numbers were measured" must only move when an
        # event actually carried a window — credits-only events used to
        # stamp measuredAt days after the real measurement.
        if windows and (measured is None or at > measured[0]):
            measured = (at, raw_ts)

    def ends(at, minutes, window):
        # Without a reset time, the window's length still bounds it.
        resets = _reset_epoch(window, at)
        return at.timestamp() + minutes * 60 if resets is None else resets

    def entry(label, short, at, minutes, window):
        out = {"label": label, "short": short, "pct": _used(window),
               "resets_at": "", "at": _iso(at.timestamp())}
        if ends(at, minutes, window) <= now.timestamp():
            out["pct"] = 0.0    # the window already reset: budget back
        elif _reset_epoch(window, at) is None:
            out["ends"] = _iso(ends(at, minutes, window))
        else:
            out["resets_at"] = _iso(ends(at, minutes, window))
        return out

    metrics: dict = {}
    for limit_id, rows in seen.items():
        # A window that ended and is not in the limit's newest reading is one
        # Codex no longer reports.
        newest = max((row[0] for row in rows.values()), default=now)
        rows = {key: row for key, row in rows.items()
                if row[0] == newest or ends(*row[:3]) > now.timestamp()}
        if limit_id == "codex":
            for key, row in rows.items():
                metrics[key] = entry(key, key, *row[:3])
        elif rows:
            # The weekly bucket is the scoped row (mirrors the Claude cards);
            # without one, the largest window this limit reported stands in.
            row = rows.get("7d") or max(rows.values(), key=lambda r: r[1])
            label = _scoped_label(limit_id, row[3])
            metrics[f"scoped:{label}"] = entry(label, label[:1].upper(),
                                               *row[:3])
    return metrics, (measured[1] if measured else "")


def _registry_path() -> str:
    # Not paths.cache_dir(): on Windows that is %LOCALAPPDATA%, and moving
    # the file there would forget every remembered ChatGPT account.
    cache = (os.environ.get("SMARTBAR_CACHE_DIR")
             or os.path.expanduser("~/.cache/ai-smartbar"))
    return os.path.join(cache, "openai-accounts.json")


def _load_registry() -> dict:
    return portable.read_json_dict(_registry_path()) or {}


def _save_registry(reg: dict) -> None:
    """Atomic registry write (tmp + os.replace).

    A concurrent reader — every UI polls this file — must never see a
    half-written registry, and a crash mid-write must never shred the list
    of remembered accounts. Raises OSError; callers decide whether that is
    fatal (a removal) or ignorable (a routine sync on a read-only cache).
    """
    portable.write_json_atomic(_registry_path(), reg, sort_keys=True)


def remove_account(email: str) -> None:
    """Forget a remembered ChatGPT account — registry entry only.

    Nothing under the codex home is ever touched, so the address reappears
    the moment it signs in with Codex again. The LIVE login is refused
    rather than removed: _sync would re-register it on the next poll, so
    removing it could only ever look like a silent failure.
    """
    reg = _load_registry()
    accounts = reg.get("accounts") or {}
    if email not in accounts:
        raise ValueError(f"no remembered OpenAI account {email!r}")
    if email in _signed_in(reg):
        raise ValueError("this is the live Codex login — sign out in "
                         "Codex first, then remove the card it leaves")
    del accounts[email]
    _save_registry(reg)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _ends(window: dict):
    """When a stored window ends, or None when that is unknown."""
    return parse_iso(window.get("resets_at") or window.get("ends") or "")


def _merge_windows(stored: dict, scanned: dict, now) -> dict:
    """Fold a rollout scan into an account's stored windows.

    A scan sees only rollout tails, so a window it misses — or reads from
    an older event than the stored one — is not news: per window the later
    measurement wins, and a stored window the scan lacks stands while its
    reset is still ahead. One that has reset and is no longer reported is
    dropped, so a window Codex stopped sending cannot linger as a 0% row.
    """
    def measured(window):
        return parse_iso(window.get("at") or "") or _EPOCH

    merged = {key: window for key, window in stored.items()
              if (_ends(window) or now) > now}
    for key, window in scanned.items():
        if key not in merged or measured(window) >= measured(merged[key]):
            merged[key] = window
    return merged


def _signed_in(reg: dict) -> list:
    """The accounts signed in at a Codex home, the main one's first."""
    states = [reg, *(reg.get("homes") or {}).values()]
    return list(dict.fromkeys(filter(None, (s.get("active") for s in states))))


def _known_windows(entries: dict, email: str) -> list:
    """The stored windows of every account but `email`, for _repeats —
    [{window key: (reset epoch, % used)}].

    A reset time `email` shares says nothing about whose event it is, so it
    is left out: OpenAI now and then resets everyone at once."""
    def windows(entry):
        out = {}
        for key, window in (entry.get("metrics") or {}).items():
            resets = parse_iso(window.get("resets_at") or "")
            if resets is not None:
                out[key] = (resets.timestamp(), float(window.get("pct") or 0.0))
        return out

    own = windows(entries.get(email) or {})
    return [{key: known for key, known in windows(entry).items()
             if key not in own or abs(known[0] - own[key][0]) > SAME_RESET_S}
            for other, entry in entries.items() if other != email]


def _note_login(reg: dict, state: dict, home: str, live, now) -> dict:
    """Record who is signed in at a home, `live` being its claims or None.

    `state` keeps {active, cutoff, loginAt} of the home: the registry itself
    for the main one. Returns the login's {home, email, plan, cutoff, loginAt,
    issuedAt}, or {} when nobody is signed in there."""
    entries = reg.setdefault("accounts", {})
    now_iso = _iso(now.timestamp())
    previous = state.get("active") or ""
    if not live:
        if previous or "cutoff" not in state:
            if previous in entries:
                entries[previous]["lastSeen"] = now_iso
            state["active"] = ""
            state["cutoff"] = now_iso
            state.pop("loginAt", None)
        return {}
    email, plan, workspace = live
    issued_at = _auth_changed(now, home)
    # Windows cannot date a file moved into place, so there a new login
    # counts from the poll that saw it.
    login_at = now if sys.platform == "win32" else issued_at
    cold = "cutoff" not in state and not (state is reg and entries)
    entry = entries.setdefault(email, {"lastSeen": now_iso})
    moved = bool(workspace and entry.get("workspace")
                 and entry["workspace"] != workspace)
    if previous != email or moved:
        if previous in entries:
            entries[previous]["lastSeen"] = now_iso
        state["cutoff"] = "" if cold else _iso(login_at.timestamp())
        state["active"] = email
        state["loginAt"] = _iso(login_at.timestamp())
    elif not state.get("loginAt"):
        state["loginAt"] = _iso(login_at.timestamp())
    if workspace:
        entry["workspace"] = workspace
    if moved:
        _forget_numbers(entry)
    login_at = parse_iso(state["loginAt"]) or login_at
    return {"home": home, "email": email, "plan": plan,
            "cutoff": state["cutoff"], "loginAt": login_at,
            "issuedAt": max(issued_at, login_at)}


def _forget_numbers(entry: dict) -> None:
    for key in ("metrics", "measuredAt", "liveAt", "savedResets",
                "savedResetsUntil"):
        entry.pop(key, None)


def _apply_live(entry: dict, login: dict, answer: dict, now) -> None:
    """What the server says of a login replaces everything stored."""
    limits = answer["limits"]
    plan = next(filter(None, map(_event_plan, limits)), login["plan"])
    at = parse_iso(answer["at"]) or now
    metrics, _measured = _latest([(at, answer["at"], row) for row in limits],
                                 now)
    entry.update(plan=plan_label(plan), planType=plan, metrics=metrics,
                 measuredAt=answer["at"], liveAt=answer["at"],
                 savedResets=answer.get("saved"),
                 savedResetsUntil=answer.get("savedUntil") or "")


def _apply_rollouts(entries: dict, login: dict, now) -> None:
    """Fold what Codex wrote to its rollouts into a login's entry."""
    entry = entries[login["email"]]
    plan, issued_at = login["plan"], login["issuedAt"]
    others = _known_windows(entries, login["email"])
    raw_plan = _plan_in_use(
        plan, _own_events(login["home"], now, issued_at, others),
        login["loginAt"],
        {e.get("planType") for k, e in entries.items() if k != login["email"]})
    _set_plan(entry, raw_plan)
    metrics, _measured = rate_limits(
        home=login["home"],
        cutoff=(login["cutoff"] if raw_plan == plan
                else _iso(issued_at.timestamp())),
        now=now, plan_type=raw_plan, others=others)
    if metrics:
        merged = _merge_windows(entry.get("metrics") or {}, metrics, now)
        entry["metrics"] = merged
        entry["measuredAt"] = max(
            (w["at"] for w in merged.values() if w.get("at")), key=parse_iso)


def _set_plan(entry: dict, plan: str) -> None:
    """Numbers stored under another plan (or before planType existed) may
    hold a different account's windows, so they go; a rescan starts clean."""
    entry["plan"] = plan_label(plan)
    if entry.get("planType") != plan:
        _forget_numbers(entry)
        entry["planType"] = plan


def _sync(now, fresh: bool = False) -> dict:
    """Fold the signed-in logins + fresh rate limits into the registry.

    The registry remembers every ChatGPT account seen on this machine —
    labels and numbers ONLY (email, plan badge, %-used snapshots), never
    anything from the token fields. Saved only when the content actually
    changed, so a quiet poll costs no write.

    The server's answer for a login (codex_live) is the truth, and the last
    one stands, with its age, while Codex cannot be asked. Rollouts are read
    only for a login it never answered for, and not from a folder that two
    homes share: a session names at most the account that created it, not the
    one that went on with it. The rest is their attribution: when the login
    changes the predecessor's numbers freeze as they stand and a cutoff
    timestamp keeps its traffic from bleeding into the new login. The cutoff
    is the moment auth.json changed on disk (_auth_changed), not its
    last_refresh: account switchers swap in saved auth files whose stamp can
    be days old, which would hand the previous account's plan-less events to
    the new login. What a Codex still signed in as the predecessor writes
    after that is told apart by its reset times (_repeats). A cold start (no
    cutoff yet) has no predecessor, so existing history belongs to the
    current login; one that finds nobody signed in sets the cutoff, since
    the history is not the next login's. Another workspace under the same
    address is a login change too. Events also carry their plan type, so a
    plan change drops the stored snapshot and a rescan keeps only matching
    events.
    """
    reg = _load_registry()
    before = json.dumps(reg, sort_keys=True)
    known = set(reg.get("accounts") or {})
    now_iso = _iso(now.timestamp())
    states = reg.get("homes") or {}
    main, *beside = _homes(states)
    try:
        live = _login_claims(main)
    except ValueError:
        return reg          # auth.json mid-rewrite: keep the last poll's view
    logins = [_note_login(reg, reg, main, live, now)]
    apart = [main]              # homes that can hold another account
    reg["homes"] = {}
    for home in beside:
        state = reg["homes"][home] = states.get(home) or {}
        try:
            live = _login_claims(home)
        except ValueError:
            apart.append(home)
            continue
        if live and live[0] in [login.get("email") for login in logins]:
            state["active"] = ""        # one account, one card
            if live[2] != reg["accounts"][live[0]].get("workspace", ""):
                apart.append(home)
            continue
        apart.append(home)
        logins.append(_note_login(reg, state, home, live, now))
    logins = [login for login in logins if login]
    entries = reg["accounts"]
    for home, state in states.items():
        if home not in reg["homes"] and state.get("active") in entries:
            entries[state["active"]]["lastSeen"] = now_iso
    if not reg["homes"]:
        del reg["homes"]
    answers = codex_live.answers(
        {login["home"]: [login["email"],
                         entries[login["email"]].get("workspace") or ""]
         for login in logins}, now, fresh)
    for login in logins:
        home, entry = login["home"], entries[login["email"]]
        shared = any(_same_file(os.path.join(home, "sessions"),
                                os.path.join(other, "sessions"))
                     for other in apart if other != home)
        if home in answers and _same_login(login, entries):
            _apply_live(entry, login, answers[home], now)
        elif entry.get("liveAt") and (codex_live.enabled() or shared):
            pass                # its last answer stands
        elif shared:
            _forget_numbers(entry)
            _set_plan(entry, login["plan"])
        else:
            _apply_rollouts(entries, login, now)
    after = json.dumps(reg, sort_keys=True)
    if after != before:
        # A removal (another process) can land while this poll scans;
        # writing back what it just forgot would undo the user's click.
        latest = _load_registry()
        if "accounts" in latest:
            for gone in known - set(latest["accounts"]) - set(_signed_in(reg)):
                reg["accounts"].pop(gone, None)
        try:
            _save_registry(reg)
        except OSError:
            pass                # a read-only cache must not break the tab
    return reg


def _same_login(login: dict, entries: dict) -> bool:
    """Whether the login is still the one the server was asked about."""
    try:
        live = _login_claims(login["home"])
    except ValueError:
        return False
    workspace = entries[login["email"]].get("workspace") or ""
    return bool(live) and live[0] == login["email"] and (
        not live[2] or live[2] == workspace)


def _span_order(key: str):
    """Sort key for extra general windows: by duration, odd keys last."""
    if re.fullmatch(r"\d+[hd]", key):
        return (0, int(key[:-1]) * (3600 if key[-1] == "h" else 86400), key)
    return (1, 0, key)


def _rows(entry: dict, active: bool, now) -> list:
    """Stored window snapshots -> ordered model.Metric rows.

    A signed-out account drops windows whose reset time has passed — that
    budget came back while nobody was watching, so the old number would be
    a lie. The live login keeps its idle rows (rate_limits already zeroed
    them) so the card still names its windows, and keeps the number of a
    window whose reset time Codex did not give.
    """
    stored = entry.get("metrics") or {}
    keys = [k for k in ("5h", "7d") if k in stored]
    keys += sorted((k for k in stored
                    if k not in ("5h", "7d") and not k.startswith("scoped:")),
                   key=_span_order)
    keys += sorted(k for k in stored if k.startswith("scoped:"))
    rows = []
    for key in keys:
        window = stored[key]
        resets_at = window.get("resets_at") or ""
        pct = float(window.get("pct") or 0.0)
        ends = _ends(window)
        if not active:
            if ends is None or ends <= now:
                continue
        elif ends is not None and ends <= now:
            # README: "a window whose reset time passes while idle reads
            # 0%". rate_limits zeroes this only while rollouts still carry
            # the event; once they age out (laptop closed over the reset)
            # the stored 61% would sit on the ACTIVE card forever.
            pct, resets_at = 0.0, ""
        rows.append(model.Metric(
            key=key, label=window.get("label") or key,
            short=window.get("short") or key,
            pct=pct, resets_at=resets_at))
    return rows


def accounts(now=None, *, fresh: bool = False) -> list:
    """[model.Account] for the OpenAI tab: the main home's login first, then
    those of other homes, then the remembered (signed-out, read-only)
    accounts by last-seen. [] when disabled, or when this machine has never
    had a ChatGPT login. `fresh` asks Codex again at once."""
    if not enabled():
        return []
    now = now or datetime.now(timezone.utc)
    reg = _sync(now, fresh)
    entries = reg.get("accounts") or {}
    active_email = reg.get("active") or ""
    signed_in = [email for email in _signed_in(reg) if email in entries]
    if active_email not in entries:
        active_email = ""
    ordered = sorted(signed_in, key=lambda e: (e != active_email, e))
    ordered += sorted((e for e in entries if e not in signed_in),
                      key=lambda e: entries[e].get("lastSeen") or "",
                      reverse=True)
    out = []
    for number, email in enumerate(ordered, 1):
        entry = entries[email]
        ok = email in signed_in
        account = model.Account(
            number=number, email=email, active=email == active_email, ok=ok,
            status="ok" if ok else "signed_out",
            metrics=_rows(entry, ok, now),
            fetched_at=entry.get("measuredAt") or "")
        account.plan = (plan_label(entry.get("planType"))
                        or entry.get("plan") or "")
        account.provider = "openai"
        until = entry.get("savedResetsUntil") or ""
        if codex_live.enabled() and (ok or until):
            # Without an end date, an old count could stand for good.
            account.saved_resets = entry.get("savedResets")
            account.saved_resets_until = until
        out.append(account)
    return out


def payload(now=None, *, fresh: bool = False) -> dict:
    """The `--openai --json` body: FINAL display data, Swift maps nothing."""
    if not enabled():
        return {"accounts": [], "disabled": True}
    accts = accounts(now, fresh=fresh)
    # No accounts means no tab, so no reason to ask the network either.
    forecast = reset_forecast.current(now) if accts else None
    return {"forecast": forecast, "accounts": [{
        "email": account.email,
        "plan": account.plan,
        "active": account.active,
        "status": account.status,
        "stateText": model.state_text(account),
        "savedResetsText": model.saved_resets_text(account, now),
        "updatedAt": account.fetched_at,
        "metrics": [{"key": m.key, "label": m.label, "short": m.short,
                     "pct": m.pct, "resetsAt": m.resets_at}
                    for m in account.metrics],
    } for account in accts]}
