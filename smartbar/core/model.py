"""Data model and presentation logic shared by all AI_smartbar UIs.

Every user-visible string (icon text, hover title, menu rows, macOS
menu-bar title) is produced here so both platform UIs render identically.

v3 semantics: every number a user sees is "% used" — the same scale as
Claude Code's /usage — and pills/bars FILL as tokens are spent.
Thresholds are used-based: a metric is yellow at or above SMARTBAR_YELLOW
% used, "low" (light red) at or above SMARTBAR_LOW, "critical" (dark red,
fires the switch alert) at or above SMARTBAR_RED, and purple ("full") once
exhausted at 100%. Gray is NOT part of that ramp: it means no measurement.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from smartbar.core.reset_countdown_format import (
    parse_iso,
    prefers_24_hour_clock,
    remaining_text,
)

DEFAULT_YELLOW_USED = 50.0
DEFAULT_LOW_USED = 75.0
DEFAULT_RED_USED = 90.0

# Glyphs and RGB for every status `color()` can return: the 5-step used ramp
# (green → yellow → low → critical → full) plus the off-ramp "gray", which
# means "no measurement at all" and nothing else. Renderers must not keep
# their own copy — a missing key here is a runtime crash in a UI we may not
# be able to run (tests/test_model.py asserts parity).
DOT = {"green": "🟢", "yellow": "🟡", "low": "🟠", "critical": "🔴",
       "full": "🟣", "gray": "⚪"}
RGB = {"green": (0.239, 0.745, 0.545), "yellow": (0.847, 0.651, 0.290),
       "low": (0.867, 0.478, 0.271), "critical": (0.851, 0.325, 0.310),
       "full": (0.486, 0.420, 0.910), "gray": (0.361, 0.400, 0.447)}
# The same ramp retuned for a LIGHT ground. Not a computed darkening of RGB
# and not optional: those values were picked against a near-black panel, and
# on white the green and the yellow drop under the 3:1 a filled bar needs to
# stay legible — the two most common states on the panel, washing out
# exactly when a user glances at them. Same six keys, same meanings, same
# order along the ramp; only the ground they are read against changes.
RGB_LIGHT = {"green": (0.086, 0.580, 0.396), "yellow": (0.706, 0.463, 0.043),
             "low": (0.749, 0.310, 0.106), "critical": (0.769, 0.176, 0.153),
             "full": (0.353, 0.278, 0.827), "gray": (0.545, 0.588, 0.639)}

# cswap usageStatus values other than "ok", mapped to the short explanation
# UIs put on the account's card/row (instead of a bare "No usage data").
STATE_TEXT = {
    # Set by the app, not by cswap: a login was just noticed and `cswap add`
    # is storing it.
    "capturing": "Signed in. Loading usage…",
    "relogin_required": "Re-login required — sign in as this account in Claude Code once",
    "token_expired": "Token expired — Claude Code refreshes it on next use",
    "keychain_unavailable": "Keychain locked — credentials unreadable",
    "no_credentials": "No stored credentials",
    "api_key": "API-key account — no subscription usage",
    # The usage read failed; state_text adds why and when it is tried again.
    "unavailable": "Usage not available",
    "foreign_credential": "Claude Code is using another account's login",
    # OpenAI provider only (core/codex.py): a remembered ChatGPT login that
    # is no longer the live one. Its numbers are read-only leftovers.
    "signed_out": "Signed out — usage from its last session",
}

# Slots whose STORED credential is dead. Switching to one would restore a
# credential Anthropic already rejected (the "my account suddenly logged
# out" trap), so UIs disable their switch action until it is re-captured.
DEAD_CREDENTIAL_STATUSES = frozenset({"relogin_required", "no_credentials"})


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def _threshold(name: str, default: float) -> float:
    if "SMARTBAR_TEST_THRESHOLD" in os.environ:
        return _env_float("SMARTBAR_TEST_THRESHOLD", default)
    return _env_float(name, default)


def yellow_threshold() -> float:
    return _threshold("SMARTBAR_YELLOW", DEFAULT_YELLOW_USED)


def low_threshold() -> float:
    return _threshold("SMARTBAR_LOW", DEFAULT_LOW_USED)


def red_threshold() -> float:
    return _threshold("SMARTBAR_RED", DEFAULT_RED_USED)


def panel_pinned() -> bool:
    """True when the panel should stay on screen instead of popping over.

    `SMARTBAR_PANEL=always` turns the Linux panel into a permanent desktop
    readout: shown at startup, never auto-hidden, anchored to a corner. It
    exists because StatusNotifier hosts vary in what a click can do — XFCE's
    systray, for one, implements no `Activate` method at all, so left-click
    can never be routed to the app and the panel would otherwise always cost
    a gesture. Anything else (unset, "popover") keeps the popover behaviour.
    """
    return os.environ.get("SMARTBAR_PANEL", "").strip().lower() == "always"


@dataclass
class Metric:
    key: str            # "5h", "7d", "spend", or "scoped:<Name>"
    label: str          # "5h", "7d", "Spend", "Fable"
    short: str          # "5h", "7d", "$", "F"
    pct: float          # % used, as reported by cswap (same scale as /usage)
    resets_at: str = ""
    countdown: str = ""  # preformatted by cswap, e.g. "4h 3m"
    detail: str = ""    # optional hover tooltip (e.g. AGY model group list)


@dataclass
class Account:
    number: int
    email: str
    org: str = ""
    org_uuid: str = ""    # cswap organizationUuid; see account_identity()
    active: bool = False
    ok: bool = True       # usageStatus == "ok" and usage data present
    status: str = "ok"    # raw cswap usageStatus (see STATE_TEXT)
    metrics: list = field(default_factory=list)
    # How many devices currently have THIS account as their live slot —
    # stamped by core/presence.apply_counts, 0 when nobody is on it or the
    # other devices could not be seen. cswap never reports it.
    devices: int = 0
    # Subscription plan badge ("20x", "5x", "Pro", "Free") — stamped by
    # core/plan.apply_plans from local label files; "" means unknown tier
    # and renders no badge.
    plan: str = ""
    # "claude" (cswap slots), "openai" (core/codex.py), or "agy" (core/agy.py).
    provider: str = "claude"
    # True when an external switcher can activate this inactive account
    # (e.g. SMARTBAR_AGY_SWITCHER for Gemini cards). Claude uses cswap directly.
    switchable: bool = False
    # cswap's usageFetchedAt for THIS account: when its usage was actually
    # measured at the API. Per-account on purpose — cswap refreshes each
    # slot on its own plan, so an alternate parked on a long plan can be
    # arbitrarily older than the active one in the very same payload.
    # Anything asking "how old is this reading" (warmup's staleness gate)
    # must use the account's own stamp, never a snapshot-wide one.
    fetched_at: str = ""
    # The last reading of an account whose newest usage read failed, and when
    # it was taken. Kept apart from `metrics` so that only the card shows it:
    # alerts, best switch, the icon and warm-up must not act on old figures.
    last_good: list = field(default_factory=list)
    last_good_at: str = ""
    usage_error: str = ""    # why the read failed ("http-429", "timeout")
    retry_at: str = ""       # when cswap reads the usage again
    disabled: bool = False   # held out of rotation in cswap
    warning: str = ""        # cswap thinks two slots hold one login
    login_ends: str = ""     # when this login has to be renewed; "" unknown
    # Limit resets the provider lets the user keep for later (None: unknown),
    # and when the first of them ends.
    saved_resets: int | None = None
    saved_resets_until: str = ""


@dataclass
class Snapshot:
    accounts: list = field(default_factory=list)
    # The one stamp the popover's "Updated" line shows. It is the ACTIVE
    # account's measurement time (see cswap.snapshot_stamp), because that is
    # the account /usage describes too — NOT an arbitrary account's. It is a
    # display aggregate and nothing else: per-account freshness lives on
    # Account.fetched_at, and anything gating on age must read that instead.
    fetched_at: str = ""
    schema_warning: str = ""
    # OpenAI/ChatGPT and AGY accounts ride SEPARATE lists, never merged into
    # `accounts`: the same address can be a Claude, ChatGPT, and AGY account,
    # and a merged list would let plan/presence stamping bleed across providers
    # and a second active=True upend active_account, registration, best_switch
    # and the icon. UIs compose the tabs.
    openai: list = field(default_factory=list)
    # The OpenAI tab's "Tibo reset" line (core/reset_forecast.display), or None.
    openai_forecast: dict | None = None
    openai_error: str = ""        # why the last read of these accounts failed
    agy: list = field(default_factory=list)
    agy_error: str = ""

    @property
    def active_account(self):
        for acct in self.accounts:
            if acct.active:
                return acct
        return None


def worst(account):
    """The metric closest to its limit, or None without data."""
    if account is None or not account.metrics:
        return None
    return max(account.metrics, key=lambda m: m.pct)


def color(pct: float) -> str:
    """Status name for a used-% value."""
    used = max(0.0, pct)
    if used >= 100:
        return "full"   # purple: the limit is spent, not merely critical
    if used >= red_threshold():
        return "critical"
    if used >= low_threshold():
        return "low"
    if used >= yellow_threshold():
        return "yellow"
    return "green"


# "<n>h" / "<n>d" — cswap's own 5h/7d buckets, every window key
# core/codex.py._window_key can emit, and group-prefixed AGY windows like
# "gemini:5h" / "3p:7d". One regex covers every provider instead of a table
# that would drift the moment a provider reports a new window or group.
_WINDOW_KEY = re.compile(r"(?:[a-z0-9_-]+:)?(\d+)([hd])")


def window_seconds(key: str) -> float | None:
    """Length of the reset window a metric KEY names, in seconds, or None.

    Only "<n>h"/"<n>d" keys (Claude Code's "5h"/"7d", Codex's rate-limit
    windows, and AGY's group-prefixed "<group>:<n>h"/"<group>:<n>d" buckets)
    have a stated length. "spend" and every "scoped:<Name>" per-model bucket
    carry a reset TIME (resets_at) but no window LENGTH cswap tells us —
    there is no "the Fable bucket is N days wide" number anywhere in the
    payload — so they get None here rather than a guessed length
    pace_fraction() could silently be wrong about.
    """
    match = _WINDOW_KEY.fullmatch(key)
    if not match:
        return None
    amount, unit = match.groups()
    return float(amount) * (86400.0 if unit == "d" else 3600.0)


def pace_fraction(metric, now=None) -> float | None:
    """How far through its reset window `metric` is, 0..1, or None.

    None when window_seconds(metric.key) says the window has no stated
    length, when metric.resets_at is empty or unparseable, or when the
    reset has already passed (a window that's already over has nothing left
    to pace against). Otherwise `1 - (time left) / (window length)`, clamped
    to 0..1 — 0 right after a reset, 1 right before the next one, so the
    caret reads as "how far through this window are we", independent of how
    much of the budget is actually spent (that's the fill).
    """
    window = window_seconds(metric.key)
    if window is None:
        return None
    resets = parse_iso(metric.resets_at)
    if resets is None:
        return None
    now = now or datetime.now(timezone.utc)
    remaining = (resets - now).total_seconds()
    if remaining <= 0:
        return None
    return min(max(1.0 - remaining / window, 0.0), 1.0)


def general_worst(account):
    """Worst non-scoped metric (5h/7d/spend) — the account-wide limits."""
    if account is None:
        return None
    general = [m for m in account.metrics if not m.key.startswith("scoped:")]
    if not general:
        return None
    return max(general, key=lambda m: m.pct)


def scoped_worst(account):
    """Worst per-model (scoped) metric, e.g. the Fable weekly bucket."""
    if account is None:
        return None
    scoped = [m for m in account.metrics if m.key.startswith("scoped:")]
    if not scoped:
        return None
    return max(scoped, key=lambda m: m.pct)


def used_pct(pct) -> int:
    """The one rounding rule for displayed percentages, on every platform.

    Half AWAY from zero (12.5 → 13), clamped at 0 — matching Swift's
    .rounded(). Python's round() is half-to-even, so the same payload
    printed "12%" on Linux and "13%" on macOS; and a probe glitch's -3%
    rendered literally.
    """
    return int(max(0.0, float(pct)) + 0.5)


def icon_rows(account):
    """Rows for text-based badges: [(text, color)], 1 or 2 rows, % used.

    Row 1 is the general all-models limit, row 2 the per-model bucket;
    each row carries its own threshold color.
    """
    rows = []
    for m in (general_worst(account), scoped_worst(account)):
        if m is not None:
            rows.append((f"{m.short}{used_pct(m.pct)}", color(m.pct)))
    if not rows:
        rows.append(("?", "gray"))
    return rows


def pill_states(account):
    """States for the twin-pill icon: [(fraction_used, color)].

    General all-models pill first (or one pill per non-scoped prefix group
    when a provider exposes grouped buckets like `gemini:*` and `3p:*`),
    then one pill per scoped (per-model) metric in order. Pills FILL as
    tokens are spent (nearly full = nearly at the limit). Empty list when
    there is no data — renderers draw the hollow "?" state.
    """
    states = []
    if account is None:
        return states
    unprefixed = []
    grouped: dict[str, list] = {}
    scoped = []
    for m in account.metrics:
        if m.key.startswith("scoped:"):
            scoped.append(m)
        elif ":" in m.key:
            prefix = m.key.split(":", 1)[0]
            grouped.setdefault(prefix, []).append(m)
        else:
            unprefixed.append(m)
    if unprefixed:
        general = max(unprefixed, key=lambda m: m.pct)
        states.append((min(general.pct, 100.0) / 100.0, color(general.pct)))
    for group_metrics in grouped.values():
        worst_group = max(group_metrics, key=lambda m: m.pct)
        states.append((min(worst_group.pct, 100.0) / 100.0,
                       color(worst_group.pct)))
    for m in scoped:
        states.append((min(m.pct, 100.0) / 100.0, color(m.pct)))
    return states


def clock_text(stamp: str, hour24=None) -> str:
    """"2:02 PM" (or "14:02") in local time from an ISO stamp, or ""."""
    parsed = parse_iso(stamp)
    if parsed is None:
        return ""
    local = parsed.astimezone()
    if hour24 is None:
        hour24 = prefers_24_hour_clock()
    if hour24:
        return local.strftime("%H:%M")
    return local.strftime("%I:%M %p").lstrip("0")


def saved_resets_text(account, now=None) -> str:
    """"1 saved reset, use by 3 Jan", or "" without any. Once that date has
    passed the count is an old one, so nothing is said."""
    count = account.saved_resets or 0
    if count < 1:
        return ""
    text = "1 saved reset" if count == 1 else f"{count} saved resets"
    until = parse_iso(account.saved_resets_until)
    if until is None:
        return text
    if until <= (now or datetime.now(timezone.utc)):
        return ""
    local = until.astimezone()
    return (f"{text}, {'use by' if count == 1 else 'first ends'} "
            f"{local.day} {local:%b}")


# How long before a login ends its card and one notification say so.
LOGIN_WARN_DAYS = 3


def login_ends_text(account, now=None) -> str:
    """"Login ends 26 Dec, 4:26 PM" during its last days, else "". A slot
    whose login is already dead says so by itself."""
    ends = parse_iso(account.login_ends)
    now = now or datetime.now(timezone.utc)
    if (ends is None or switch_blocked(account)
            or ends - now > timedelta(days=LOGIN_WARN_DAYS)):
        return ""
    if ends <= now:
        return "Login has ended"
    local = ends.astimezone()
    return f"Login ends {local.day} {local:%b}, {clock_text(account.login_ends)}"


OPENAI_IDLE_TEXT = "No Codex limits reported yet"
AGY_IDLE_TEXT = "No Gemini usage data yet"


def state_text(account) -> str:
    """Explanation shown when an account has no usable usage data."""
    if account.ok:
        if account.metrics:
            return ""
        # The live ChatGPT login before its first Codex request since
        # sign-in (codex.py rightly hides older, possibly another account's,
        # traffic), or a plan that reports no windows at all.
        if account.provider == "openai":
            return OPENAI_IDLE_TEXT
        if account.provider == "agy":
            return AGY_IDLE_TEXT
        return "No usage data"
    if account.status == "signed_out" and not account.metrics:
        # Every window it had has reset (or it never used Codex here), so
        # "usage from its last session" would point at nothing.
        return "Signed out — no usage left to show"
    text = STATE_TEXT.get(account.status, "No usage data")
    if account.status == "unavailable":
        if account.usage_error == "http-429":
            text = "Rate limited"
        retry = clock_text(account.retry_at)
        if retry:
            text += f". Retry at {retry}"
    return text


def old_metrics(account, now=None) -> list:
    """The last reading to draw on a card that has no current one.

    Without the windows that have reset since: their figure is wrong now,
    not only old.
    """
    if account.metrics:
        return []
    now = now or datetime.now(timezone.utc)
    rows = []
    for metric in account.last_good:
        resets = parse_iso(metric.resets_at)
        if resets is None or resets > now:
            rows.append(metric)
    return rows


def signed_out(account) -> bool:
    """True for a remembered login that can only be looked at. Its card says
    so in a chip, where the active card says ACTIVE."""
    return (account.status == "signed_out" and not account.active
            and not account.switchable)


def read_age(read_at: str, now=None) -> str:
    """"Read 3h 5m ago", or "" for an unknown time."""
    then = parse_iso(read_at)
    if then is None:
        return ""
    now = now or datetime.now(timezone.utc)
    return f"Read {remaining_text(now.isoformat(), then)} ago"


def card_text(account, now=None, capture_error="") -> str:
    """The line on a card without a current reading: its state, and the age
    of the old bars under it. `capture_error` is why the login in use could
    not be stored; it replaces "sign in again" on the card of that login,
    where the user has just signed in."""
    if capture_error and account.active and switch_blocked(account):
        text = f"Login not saved: {capture_error}"
    elif signed_out(account):
        text = "No usage left to show"
    else:
        text = state_text(account) or "No usage data"
    age = read_age(account.last_good_at, now)
    if age and old_metrics(account, now):
        end = "" if text.endswith(("…", ".")) else "."
        text += f"{end} {age}"
    return text


def keep_last_good(snapshot, previous) -> None:
    """Give each account without a reading the last one it had.

    Newer engines send it themselves (lastGoodUsage); this covers the older
    ones, for as long as the app runs.
    """
    if previous is None:
        return
    before = {account_identity(a.email, a.org_uuid): a
              for a in previous.accounts}
    for account in snapshot.accounts:
        old = before.get(account_identity(account.email, account.org_uuid))
        if old is None or account.metrics or account.last_good:
            continue
        if old.metrics and old.fetched_at:
            account.last_good, account.last_good_at = old.metrics, old.fetched_at
        else:
            account.last_good = old.last_good
            account.last_good_at = old.last_good_at


def dot_style(account) -> str:
    """"solid" or "hollow" for an account's status dot.

    Hollow means there is NO usable measurement behind the dot (see
    state_text); solid means the color is a real reading. Together with the
    purple "full" status this keeps the three states apart: purple = the
    limit is spent, hollow gray = we don't know, red = nearly there.
    """
    return "hollow" if worst(account) is None else "solid"


def dot_color(account) -> str:
    """Status color name for an account's dot — the worst metric's color.

    "gray" when there is nothing to measure, which is exactly when
    dot_style() says to draw the dot hollow.
    """
    metric = worst(account)
    return "gray" if metric is None else color(metric.pct)


def switch_blocked(account) -> bool:
    """True when activating this slot would restore a dead credential."""
    return account.status in DEAD_CREDENTIAL_STATUSES


def needs_restore(account) -> bool:
    """True when Claude Code holds another account's login under this one's
    name. Switching to this same slot puts its own login back."""
    return account.active and account.status == "foreign_credential"


def needs_registration(snapshot) -> bool:
    """True when cswap answered but no slot matches the live login.

    Covers both a fresh /login with an unregistered account (all slots
    active=false) and a fresh install (no accounts at all) — in both cases
    `cswap add` registers the current login. Callers must only pass
    snapshots from a successful fetch.
    """
    return snapshot.active_account is None


def needs_recapture(snapshot) -> bool:
    """True when the live login's own slot reports a dead stored credential.

    Claude Code itself is signed in and working (the slot is active) while
    cswap's backup of it is dead — exactly the state `cswap add` heals by
    re-capturing the live credential.
    """
    account = snapshot.active_account
    return account is not None and switch_blocked(account)


def mark_capturing(snapshot, login=None) -> None:
    """Show the login that `cswap add` is about to store as loading.

    Without it the panel tells a user who has just signed in to sign in
    again (a dead stored copy), or shows nothing at all (no slot yet).
    `login` is the login_watch.Login in place, when it could be read.
    """
    account = snapshot.active_account
    if account is not None:
        account.status = "capturing"
    elif login is not None and login.email:
        snapshot.accounts.append(Account(
            number=0, email=login.email, org_uuid=login.org_uuid,
            active=True, ok=False, status="capturing"))
        snapshot.fetched_at = ""    # it has no reading; the others' is not its


def best_switch(snapshot):
    """Among non-active accounts with data, the one with most headroom, or
    None when each of them is used up or held out of rotation."""
    limit = red_threshold()
    candidates = [a for a in snapshot.accounts
                  if not a.active and a.ok and a.metrics and not a.disabled
                  and not switch_blocked(a) and worst(a).pct < limit]
    if not candidates:
        return None
    return min(candidates, key=lambda a: worst(a).pct)


def metrics_text(account) -> str:
    return " · ".join(f"{m.short} {used_pct(m.pct)}%"
                      for m in account.metrics)


def account_address(account) -> str:
    """The bare email, with no plan badge riding on it."""
    return account.email


IDENTITY_SEP = "|"


def account_identity(email: str, org_uuid: str = "") -> str:
    """The key for anything stored per account (plan badge, device count,
    warmup state).

    The address alone is not an account: one email can hold a slot in two
    orgs — an Enterprise seat and a personal Max org — with different plans
    and usage, and cswap keeps them apart by (email, organizationUuid). With
    no org (OpenAI cards, token slots) the key is the bare address.
    Models.swift Account.identity mirrors this — pinned by
    tests/test_model_parity.py.
    """
    return f"{email}{IDENTITY_SEP}{org_uuid}" if org_uuid else email


# Consumer freemail domains carry no identity — nearly every personal inbox
# lives on one of a handful of them — so the card header drops them and
# shows the local part alone ("duc.dut.wr@gmail.com" -> "duc.dut.wr"). A
# domain that is NOT one of these is kept in full: a work or school address
# ("nguyen@dut.edu.vn") is exactly what tells two accounts apart, so hiding
# it would be the opposite of helpful. Lower-case, compared case-folded.
# AccountCardView.swift mirrors this list — pinned by
# tests/test_account_card_parity.py.
FREEMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com",
    "outlook.com", "hotmail.com", "live.com", "msn.com",
    "yahoo.com", "ymail.com",
    "icloud.com", "me.com", "mac.com",
    "proton.me", "protonmail.com",
    "aol.com",
})


def account_display(account) -> str:
    """The address as the card header shows it: the local part alone when
    the domain is a generic freemail host (FREEMAIL_DOMAINS), the full
    address otherwise.

    This is a DISPLAY shortening for the one line that runs tight against
    the badge and switch button, not a new identity. account_address()/
    account_label() still carry the whole email everywhere being sure of the
    account matters — the remove confirmation, alerts, the tray title — and
    the full address is always one hover away in the card's tooltip, so
    nothing is ever truly hidden.
    """
    email = account.email
    local, sep, domain = email.rpartition("@")
    if sep and local and domain.lower() in FREEMAIL_DOMAINS:
        return local
    return email


def account_badge(account) -> str:
    """The plan suffix alone: "20x", "Pro", or "" when there is nothing to
    say (unknown tier, managed API-key account, or SMARTBAR_PLANS=off — see
    core/plan.py). account_label composes this with account_address, so the
    two representations can never drift apart.
    """
    return getattr(account, "plan", "") or ""


def account_label(account) -> str:
    """The address and plan badge: "a@b.com · 20x".

    Every UI names an account through here so the badges appear in all of
    them at once (mirrored by the Swift card header — pinned by
    TestPlanParity). Composed from account_address()/account_badge() rather
    than repeating their logic, so the three can never say different things
    about the same account.

    Appending rather than prefixing is deliberate: both the cairo painter
    and SwiftUI truncate a long address in the MIDDLE, so the badge
    survives even on a card too narrow to show the address itself.
    """
    address = account_address(account)
    badge = account_badge(account)
    return f"{address} · {badge}" if badge else address


def title_line(account) -> str:
    if account is None:
        return "AI smartbar — no active account"
    if not account.metrics:
        return f"{account_label(account)} — {state_text(account) or 'no usage data'}"
    return f"{account_label(account)} — {metrics_text(account)} used"


def menu_row(account) -> str:
    dot = "●" if account.active else "○"
    body = metrics_text(account) if account.metrics else (state_text(account) or "no data")
    return f"{dot} {account.number} {account_label(account)}   {body}"


def icon_text(account) -> str:
    m = worst(account)
    if m is None:
        return "?"
    return f"{m.short}{used_pct(m.pct)}"


def macos_title(account) -> str:
    """Menu-bar text mirroring the tray badge: one dotted segment per row."""
    return " · ".join(f"{DOT[row_color]} {text}"
                      for text, row_color in icon_rows(account))


# The stored @AppStorage values a user picks for the optional macOS menu-bar
# text label. These literals ARE the cross-language protocol: the Swift side
# stores exactly these strings, so this function and Account.menuBarLabel
# stay pinned identical (tests/test_menubar_label_parity.py). Sources are the
# metric KEYS the label reads — "5h" and the "7d" weekly window.
MENU_LABEL_OFF = "off"
MENU_LABEL_PERCENT_LEFT = "percentLeft"
MENU_LABEL_RESET = "reset"


def _menu_bar_metric(account, source: str):
    """Resolve the metric a menu-bar readout (`5h` / `7d`) reads.

    Prefers an exact key match (`5h`, `7d` — Claude and OpenAI), and falls
    back to the first non-scoped grouped key ending in `:<source>` (e.g.
    `gemini:5h`, `gemini:7d` for Gemini/AGY). An account without a 5 hour
    window reads its weekly one instead.
    """
    exact = next((m for m in account.metrics if m.key == source), None)
    if exact is not None:
        return exact
    suffix = f":{source}"
    grouped = next(
        (m for m in account.metrics
         if not m.key.startswith("scoped:") and m.key.endswith(suffix)),
        None,
    )
    if grouped is None and source == "5h":
        return _menu_bar_metric(account, "7d")
    return grouped


def menu_bar_label(account, mode: str, source: str, now=None) -> str:
    """The optional text beside the twin-pill menu-bar icon, or "".

    OFF by default: the feature only shows text when the user opts in, and
    even then this returns "" (draw the icon alone) whenever there is nothing
    honest to show — no active account, or an account without any window to
    read (see _menu_bar_metric).

    `mode` says WHAT to show — the budget still left ("percentLeft", e.g.
    "58%") or how long until the window refills ("reset", e.g. "1h 47m").
    `source` says WHICH window to read it from — the "5h" rolling limit or
    the "7d" weekly one. The reset text reuses the same live countdown the
    hover tooltip does (stale fetch-time string as the fallback), so the two
    never disagree about the wait.
    """
    if account is None or mode == MENU_LABEL_OFF:
        return ""
    metric = _menu_bar_metric(account, source)
    if metric is None:
        return ""
    if mode == MENU_LABEL_PERCENT_LEFT:
        return f"{max(0, 100 - used_pct(metric.pct))}%"
    if mode == MENU_LABEL_RESET:
        return remaining_text(metric.resets_at, now) or metric.countdown
    return ""
