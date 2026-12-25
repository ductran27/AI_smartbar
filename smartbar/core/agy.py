"""Antigravity CLI (agy) accounts for the AGY tab, read via the official CLI.

Uses only documented `agy` subcommands — no token files or private IPC are
read directly:
  * `agy login --status` reports the live signed-in email.
  * `agy usage --json` reports per-group quota buckets (Gemini Models,
    Claude and GPT models) with remaining_fraction and ISO reset_time.

Because `agy usage --json` is a network-backed CLI call (~2s), results are
cached in `<cache>/agy-accounts.json` with a configurable poll interval
(SMARTBAR_AGY_INTERVAL, default 180s). Background tray loops serve the cache
between polls; `--agy --json` (macOS Swift) and manual refreshes fetch fresh.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

from smartbar.core import model, portable, warmup
from smartbar.core.reset_countdown_format import parse_iso

DEFAULT_POLL_INTERVAL = 180.0
MIN_POLL_INTERVAL = 30.0
LOGIN_TIMEOUT = 10
USAGE_TIMEOUT = 25
SWITCHER_TIMEOUT = 15
SWITCH_TIMEOUT = 25

_SHELL_REPARSED_EXTS = (".bat", ".cmd")
# `Signed in as user@example.com (Google OAuth).`
_LOGIN_EMAIL_RE = re.compile(r"Signed in as\s+([^\s()]+)")


class _ProbeError(Exception):
    """Transient CLI/network/parse failure — keep the last-good cache."""


_last_error: str = ""


def last_error() -> str:
    """Last transient probe error from `agy`, or "" when the last poll succeeded."""
    return _last_error


def enabled() -> bool:
    """False when SMARTBAR_AGY=off — hides the tab and skips all calls."""
    return os.environ.get("SMARTBAR_AGY", "").strip().lower() != "off"


def poll_interval() -> float:
    """Minimum seconds between live `agy` polls on routine cache checks."""
    raw = os.environ.get("SMARTBAR_AGY_INTERVAL", "").strip()
    try:
        value = float(raw)
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(raw)
    except (TypeError, ValueError):
        value = DEFAULT_POLL_INTERVAL
    return max(MIN_POLL_INTERVAL, value)


def _reject_shell_reparse(path: str) -> str | None:
    ext = os.path.splitext(path)[1].lower()
    if sys.platform == "win32" and ext in _SHELL_REPARSED_EXTS:
        return None
    return path


def _binary() -> str | None:
    """Resolved path to the `agy` binary, or None when not installed."""
    override = os.environ.get("SMARTBAR_AGY_BIN", "").strip()
    if override:
        path = os.path.expanduser(override)
        return _reject_shell_reparse(path) if os.path.exists(path) else None
    found = shutil.which("agy")
    if found:
        return _reject_shell_reparse(found)
    for candidate in ("~/.local/bin/agy", "~/.local/bin/agy.exe"):
        path = os.path.expanduser(candidate)
        if os.path.exists(path):
            return _reject_shell_reparse(path)
    return None


_AUTO_SWITCHERS = ("agy-swap", "agy-switch")


def _switcher_config_path() -> str:
    cache = (os.environ.get("SMARTBAR_CACHE_DIR")
             or os.path.expanduser("~/.cache/ai-smartbar"))
    return os.path.join(cache, "agy-switcher.json")


def _resolve_switcher_path(raw: str) -> str | None:
    expanded = os.path.expanduser(raw.strip())
    if not expanded:
        return None
    if os.path.sep in expanded or (os.altsep and os.altsep in expanded):
        return _reject_shell_reparse(expanded) if os.path.exists(expanded) else None
    found = shutil.which(expanded)
    return _reject_shell_reparse(found) if found else None


def switcher_info() -> tuple[str | None, str]:
    """Return `(resolved_binary_path, source)` for the companion switcher.

    AI smartbar itself stays credential-free: switching Gemini/agy accounts is
    delegated to a user-configured companion CLI implementing `list --json`,
    `switch <email>`, and `remove <email>`.

    Resolution order:
      1. SMARTBAR_AGY_SWITCHER env var ("off"/"none" disables discovery).
      2. Saved `<cache>/agy-switcher.json` (set via the in-app picker).
      3. Conventional companion CLIs on PATH or ~/.local/bin (agy-swap, agy-switch).
    """
    raw = os.environ.get("SMARTBAR_AGY_SWITCHER", "").strip()
    if raw:
        if raw.lower() in ("off", "none", "0", "false"):
            return None, ""
        return _resolve_switcher_path(raw), "env"
    cfg = portable.read_json_dict(_switcher_config_path()) or {}
    saved = str(cfg.get("path") or "").strip()
    if saved:
        resolved = _resolve_switcher_path(saved)
        if resolved:
            return resolved, "config"
    for name in _AUTO_SWITCHERS:
        found = shutil.which(name)
        if found:
            return _reject_shell_reparse(found), "auto"
        for suffix in ("", ".exe"):
            candidate = os.path.expanduser(f"~/.local/bin/{name}{suffix}")
            if os.path.exists(candidate):
                return _reject_shell_reparse(candidate), "auto"
    return None, ""


def switcher_binary() -> str | None:
    """Optional external switcher CLI path, or None when unconfigured."""
    return switcher_info()[0]


def parse_switcher_list(text: str) -> list[dict]:
    """Parse `<switcher> list --json` into normalized account dicts."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise _ProbeError(f"invalid JSON from agy switcher: {exc}") from exc
    if isinstance(data, dict):
        raw_rows = data.get("accounts")
    elif isinstance(data, list):
        raw_rows = data
    else:
        raw_rows = None
    if not isinstance(raw_rows, list):
        raise _ProbeError("unexpected JSON shape from agy switcher")
    seen: set[str] = set()
    out: list[dict] = []
    for item in raw_rows:
        if not isinstance(item, dict):
            continue
        email = str(item.get("email") or "").strip()
        if not email or email in seen:
            continue
        seen.add(email)
        status = str(item.get("status") or "ok").strip() or "ok"
        out.append({
            "email": email,
            "active": bool(item.get("active", False)),
            "plan": str(item.get("plan") or "").strip(),
            "switchable": bool(item.get("switchable", True)),
            "status": status,
            "updated_at": str(item.get("updatedAt")
                              or item.get("updated_at") or "").strip(),
        })
    return out


def switcher_accounts(binary: str | None = None) -> list[dict] | None:
    """Run `<switcher> list --json`, or return None when no switcher is set."""
    exe = binary or switcher_binary()
    if not exe:
        return None
    proc = _run(exe, ["list", "--json"], SWITCHER_TIMEOUT)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        detail = (proc.stderr or proc.stdout or "").strip()[:160]
        raise _ProbeError(f"agy switcher list failed (rc={proc.returncode}): {detail}")
    return parse_switcher_list(proc.stdout)


def switch_account(email: str) -> tuple[bool, str]:
    """Activate another Gemini/agy account through SMARTBAR_AGY_SWITCHER."""
    target = (email or "").strip()
    if not target:
        return False, "agy switch wants an email"
    exe = switcher_binary()
    if not exe:
        return False, "no agy switcher configured (set SMARTBAR_AGY_SWITCHER)"
    try:
        proc = _run(exe, ["switch", target], SWITCH_TIMEOUT)
    except _ProbeError as exc:
        return False, str(exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:160]
        return False, detail or f"switcher exited rc={proc.returncode}"
    # Clear lastPolledAt so the next poll immediately fetches live usage for
    # the newly active account instead of serving the previous account's TTL.
    reg = _load_registry()
    if reg:
        reg.pop("lastPolledAt", None)
        if target in (reg.get("accounts") or {}):
            reg["active"] = target
        try:
            _save_registry(reg)
        except OSError:
            pass
    return True, ""


def _iso(epoch: float) -> str:
    stamp = datetime.fromtimestamp(epoch, timezone.utc)
    return stamp.isoformat().replace("+00:00", "Z")


def _run(binary: str, args: list, timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [binary, *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            **portable.no_window())
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise _ProbeError(str(exc)) from exc


def parse_login_status(text: str) -> str | None:
    """Email from `agy login --status` stdout, or None if unrecognized."""
    match = _LOGIN_EMAIL_RE.search(text or "")
    if not match or "@" not in match.group(1):
        return None
    return match.group(1).rstrip(".,;:")


def login(binary: str | None = None) -> str | None:
    """Live signed-in AGY email, or None when signed out / not installed.

    Raises `_ProbeError` on timeout, OS error, or unexpected CLI failure so
    callers keep their last-good state instead of falsely signing the card out.
    """
    exe = binary or _binary()
    if not exe:
        return None
    proc = _run(exe, ["login", "--status"], LOGIN_TIMEOUT)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode == 0:
        email = parse_login_status(combined)
        if email or "signed in as" in combined.lower():
            return email    # "Signed in as Gemini API key." is no account
        raise _ProbeError("could not parse email from agy login --status")
    # Exit code 1 with a sign-out message means genuinely logged out; any
    # other failure (broken installation, sandbox/permission error) is a probe
    # error so cached data is preserved.
    low = combined.lower()
    if proc.returncode == 1 and ("not signed in" in low or "signed out" in low
                                 or "logged out" in low or "sign in" in low):
        return None
    raise _ProbeError(
        f"agy login --status failed (rc={proc.returncode}): "
        f"{combined.strip()[:160]}")


def _group_meta(group_name: str, bucket_id: str) -> tuple:
    """(key_prefix, label_prefix, short_prefix) for a quota group."""
    bid = (bucket_id or "").strip().lower()
    gname = (group_name or "").strip()
    glow = gname.lower()
    if bid.startswith("gemini-") or glow.startswith("gemini"):
        return ("gemini", "Gemini", "Gemini")
    if bid.startswith("3p-") or "claude" in glow or "gpt" in glow:
        return ("3p", "Claude", "Claude")
    slug = re.sub(r"[^a-z0-9]+", "-", glow).strip("-") or "other"
    head = (gname.split() or [slug])[0][:6]
    return (slug, head, head)


def _window_span(window: str, bucket_id: str = "") -> str:
    """Normalize agy's bucket window ('5h', 'weekly', '<n>h', '<n>d') -> span."""
    raw = (window or "").strip().lower()
    if raw in ("weekly", "week", "7d"):
        return "7d"
    if re.fullmatch(r"\d+[hd]", raw):
        return raw
    # Fall back to bucket id suffix (e.g. "gemini-5h", "3p-weekly")
    tail = (bucket_id or "").strip().lower().rsplit("-", 1)[-1]
    if tail in ("weekly", "week", "7d"):
        return "7d"
    if re.fullmatch(r"\d+[hd]", tail):
        return tail
    return raw or tail or "quota"


def _short(text: str) -> str:
    return " ".join(text.split())[:160]


def _reported_error(data) -> str:
    """The `error` text agy put in its JSON answer, or ""."""
    error = data.get("error") if isinstance(data, dict) else None
    return _short(error) if isinstance(error, str) else ""


def parse_usage(text: str, now=None) -> dict:
    """Parse `agy usage --json` stdout into {metric_key: window_dict}.

    Converts agy's `remaining_fraction` (0..1 remaining) into AI smartbar's
    v3 `% used` scale (0..100 used). Windows whose reset time has already
    passed read 0% with no countdown. Raises _ProbeError for an answer that
    holds no window, so the caller never takes it for news.
    """
    now = now or datetime.now(timezone.utc)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise _ProbeError(f"invalid JSON from agy usage: {exc}") from exc
    if not isinstance(data, dict):
        raise _ProbeError("unexpected JSON root from agy usage")
    status = str(data.get("status") or "").upper()
    if status and status != "SUCCESS":
        raise _ProbeError(_reported_error(data) or f"agy usage status={status}")
    try:
        metrics = _parse_groups(data, now)
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise _ProbeError("unexpected agy usage output") from exc
    if not metrics:
        raise _ProbeError(_reported_error(data) or "no quota windows")
    return metrics


def _parse_groups(data: dict, now) -> dict:
    groups = ((data.get("command") or {}).get("data") or {}).get("groups")
    if not isinstance(groups, list):
        raise _ProbeError(_reported_error(data) or
                          "missing command.data.groups in agy usage output")

    now_iso = _iso(now.timestamp())
    metrics: dict = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = (group.get("name") or "").strip()
        group_desc = (group.get("description") or "").strip()
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict) or bucket.get("disabled"):
                continue
            rem = bucket.get("remaining_fraction")
            if not isinstance(rem, (int, float)):
                continue
            bucket_id = bucket.get("id") or ""
            prefix, label_prefix, short_prefix = _group_meta(
                group_name, bucket_id)
            span = _window_span(bucket.get("window") or "", bucket_id)
            key = f"{prefix}:{span}"
            label = f"{label_prefix} {span}"
            short = f"{short_prefix} {span}"
            title = f"{group_name} ({span})" if group_name else label
            detail = f"{title}\n{group_desc}" if group_desc else title
            pct = round(max(0.0, min(100.0, (1.0 - float(rem)) * 100.0)), 1)
            raw_reset = (bucket.get("reset_time") or "").strip()
            resets = parse_iso(raw_reset)
            if resets is not None and resets > now:
                resets_at = raw_reset
            elif resets is not None:
                # Reset time already passed: budget is back.
                pct, resets_at = 0.0, ""
            else:
                resets_at = ""
            if key in metrics and metrics[key]["pct"] >= pct:
                continue    # two buckets on one row: the fuller one counts
            metrics[key] = {
                "label": label,
                "short": short,
                "detail": detail,
                "pct": pct,
                "resets_at": resets_at,
                "at": now_iso,
            }
    return metrics


def fetch_usage(binary: str | None = None, now=None) -> dict:
    """Run `agy usage --json` and return parsed window metrics."""
    exe = binary or _binary()
    if not exe:
        return {}
    proc = _run(exe, ["usage", "--json"], USAGE_TIMEOUT)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        try:
            data, plain = json.loads(proc.stdout or ""), ""
        except ValueError:
            data, plain = None, proc.stdout or ""
        detail = _short(proc.stderr or plain)
        raise _ProbeError(
            _reported_error(data) or f"agy usage failed (rc={proc.returncode})"
            + (f": {detail}" if detail else ""))
    return parse_usage(proc.stdout, now=now)


def _registry_path() -> str:
    cache = (os.environ.get("SMARTBAR_CACHE_DIR")
             or os.path.expanduser("~/.cache/ai-smartbar"))
    return os.path.join(cache, "agy-accounts.json")


def _load_registry() -> dict:
    return portable.read_json_dict(_registry_path()) or {}


def _save_registry(reg: dict) -> None:
    portable.write_json_atomic(_registry_path(), reg, sort_keys=True)


def remove_account(email: str) -> None:
    """Forget a remembered or switcher-saved AGY account.

    Refuses the live signed-in login because the next sync would immediately
    re-register it (same rule as core/codex.py). When SMARTBAR_AGY_SWITCHER
    is configured, also asks the switcher to remove an entry it saved, and
    keeps the card when it refuses. That deletes a credential, so the live
    login is asked for again first: the registry can be a poll behind.
    """
    live_error = ("this is the live agy login — run `agy logout` "
                  "first, then remove the card it leaves")
    reg = _load_registry()
    accounts_map = reg.get("accounts") or {}
    if (reg.get("active") or "") == email:
        raise ValueError(live_error)
    removed = False
    sw = switcher_binary()
    if sw:
        try:
            live = login() or ""
            saved = next((item for item in switcher_accounts(sw) or []
                          if item["email"].casefold() == email.casefold()), None)
        except _ProbeError as exc:
            raise ValueError(f"cannot check the live agy login: {exc}") from exc
        if (live.casefold() == email.casefold()
                or (saved is not None and saved["active"])):
            raise ValueError(live_error)
        if saved is not None:
            try:
                proc = _run(sw, ["remove", saved["email"]], SWITCHER_TIMEOUT)
            except _ProbeError as exc:
                raise ValueError(f"switcher remove failed: {exc}") from exc
            if proc.returncode != 0:
                raise ValueError(
                    _short(proc.stderr or proc.stdout or "")
                    or f"switcher remove failed (rc={proc.returncode})")
            removed = True
    if email in accounts_map:
        del accounts_map[email]
        _save_registry(reg)
        removed = True
    if not removed:
        raise ValueError(f"no remembered AGY account {email!r}")


def _poll_due(reg: dict, now, fresh: bool) -> bool:
    if fresh:
        return True
    last = parse_iso(reg.get("lastPolledAt") or "")
    if last is None:
        return True
    return (now - last).total_seconds() >= poll_interval()


def _poll_state(reg: dict) -> tuple:
    return reg.get("active"), reg.get("lastPolledAt")


def _superseded(loaded: tuple, latest: dict, now) -> bool:
    """Whether a later poll or an account switch wrote the registry while
    this poll ran; `loaded` is the _poll_state it started from."""
    if not latest or _poll_state(latest) == loaded:
        return False
    polled = parse_iso(latest.get("lastPolledAt") or "")
    return polled is None or polled > now


def _sync_with_status(now, *, fresh: bool = False) -> tuple[dict, str, bool]:
    """Fold the live `agy` login + quota usage into the local registry.

    Returns `(reg, error, login_known)`; login_known is False when this poll
    could not ask `agy` who is signed in. On any transient probe error
    (offline, timeout, CLI error), preserves the last-good registry untouched
    so the tab does not flash empty on a hiccup, and surfaces the error for
    stale indicators.
    """
    global _last_error
    reg = _load_registry()
    if not _poll_due(reg, now, fresh):
        return reg, _last_error, True
    exe = _binary()
    if not exe:
        _last_error = "agy not found" if reg.get("accounts") else ""
        return reg, _last_error, False

    before = json.dumps(reg, sort_keys=True)
    loaded = _poll_state(reg)
    known = set(reg.get("accounts") or {})
    now_iso = _iso(now.timestamp())
    probe_error = ""

    # When an account is already known to be active, probe login status and
    # usage concurrently to save ~1s of wall time per poll. When signed out,
    # check login first so we don't spawn `agy usage` unnecessarily.
    usage_result = None
    usage_error = None

    def _probe_usage():
        try:
            return fetch_usage(exe, now=now), None
        except _ProbeError as exc:
            return None, exc

    if reg.get("active"):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            login_fut = pool.submit(login, exe)
            usage_fut = pool.submit(_probe_usage)
            try:
                email = login_fut.result()
            except _ProbeError as exc:
                usage_fut.result()  # drain before returning
                _last_error = str(exc)
                return reg, _last_error, False
            usage_result, usage_error = usage_fut.result()
        if email and email != reg["active"]:
            # The usage was asked for while the login changed, so it can
            # still be the previous account's.
            usage_result, usage_error = _probe_usage()
    else:
        try:
            email = login(exe)
        except _ProbeError as exc:
            _last_error = str(exc)
            return reg, _last_error, False
        if email:
            usage_result, usage_error = _probe_usage()

    login_moved = False
    if email and usage_error is None:
        # Usage names no account, so it is this login's only if the login is
        # still the same once it has been read.
        try:
            after_usage = login(exe)
            login_moved = after_usage != email
            email = after_usage
        except _ProbeError as exc:
            usage_error = exc

    if email:
        if reg.get("active") != email:
            previous = reg.get("active") or ""
            if previous in (reg.get("accounts") or {}):
                reg["accounts"][previous]["lastSeen"] = now_iso
            reg["active"] = email
        entry = reg.setdefault("accounts", {}).setdefault(
            email, {"lastSeen": now_iso})
        if login_moved:
            reg.pop("lastPolledAt", None)   # read the new login's usage next
        elif usage_error is not None:
            # Login succeeded even if usage failed — keep existing metrics
            # if any, and don't stamp lastPolledAt so the next poll retries.
            probe_error = str(usage_error)
        else:
            if usage_result:
                entry["metrics"] = usage_result
                entry["measuredAt"] = now_iso
            reg["lastPolledAt"] = now_iso
    else:
        if reg.get("active"):
            previous = reg["active"]
            if previous in (reg.get("accounts") or {}):
                reg["accounts"][previous]["lastSeen"] = now_iso
            reg["active"] = ""
        reg["lastPolledAt"] = now_iso

    after = json.dumps(reg, sort_keys=True)
    if after != before:
        latest = _load_registry()
        if _superseded(loaded, latest, now):
            _last_error = ""
            return latest, "", True
        if "accounts" in latest:
            for gone in known - set(latest["accounts"]) - {reg.get("active")}:
                reg["accounts"].pop(gone, None)
        try:
            _save_registry(reg)
        except OSError:
            pass
    _last_error = probe_error
    return reg, probe_error, True


def _sync(now, *, fresh: bool = False) -> dict:
    """Fold the live `agy` login + quota usage into the local registry."""
    return _sync_with_status(now, fresh=fresh)[0]


_GROUP_RANK = {"gemini": 0, "3p": 1}


def _metric_order(key: str) -> tuple:
    prefix, _, span = key.partition(":")
    if not span:
        prefix, span = "", key
    group_rank = _GROUP_RANK.get(prefix, 2)
    span_sec = model.window_seconds(span)
    if span_sec is not None:
        return (group_rank, prefix, 0, span_sec, key)
    return (group_rank, prefix, 1, 0.0, key)


def _not_started(key: str, window: dict, resets) -> bool:
    """A 5h window nobody has used yet. agy gives it a reset time of five
    hours from the moment it is asked, so a countdown to it never runs down.
    The rule of warmup.agy_window_idle, at the time of the reading."""
    measured = parse_iso(window.get("at") or "")
    if not key.endswith(":5h") or measured is None or resets is None:
        return False
    full = timedelta(hours=5, minutes=-warmup.AGY_WINDOW_SLACK_MINUTES)
    return float(window.get("pct") or 0.0) <= 0 and resets - measured >= full


def _rows(entry: dict, active: bool, now, raw_resets: bool = False) -> list:
    """Stored window snapshots -> ordered model.Metric rows."""
    stored = entry.get("metrics") or {}
    rows = []
    for key in sorted(stored, key=_metric_order):
        window = stored[key]
        resets_at = window.get("resets_at") or ""
        pct = float(window.get("pct") or 0.0)
        resets = parse_iso(resets_at)
        if not active:
            if resets is None or resets <= now:
                continue
        elif resets is not None and resets <= now:
            pct, resets_at = 0.0, ""
        if not raw_resets and _not_started(key, window, resets):
            resets_at = ""
        rows.append(model.Metric(
            key=key,
            label=window.get("label") or key,
            short=window.get("short") or key,
            pct=pct,
            resets_at=resets_at,
            detail=window.get("detail") or ""))
    return rows


def accounts(now=None, *, fresh: bool = False,
             raw_resets: bool = False) -> list:
    """[model.Account] for the AGY tab: live login first, then remembered
    (signed-out, read-only) accounts by last-seen. [] when disabled or when
    this machine has never seen an agy login.

    A 5h window that has not started carries no reset time; `raw_resets`
    keeps the one agy reported, for the warm-up rule."""
    global _last_error
    if not enabled():
        _last_error = ""
        return []
    now = now or datetime.now(timezone.utc)
    reg, probe_err, login_known = _sync_with_status(now, fresh=fresh)
    entries = reg.get("accounts") or {}
    active_email = reg.get("active") or ""

    sw_items = None
    sw = switcher_binary()
    if sw:
        try:
            sw_items = switcher_accounts(sw)
        except _ProbeError as exc:
            if not probe_err:
                _last_error = str(exc)

    if sw_items:
        sw_by_email = {item["email"]: item for item in sw_items}
        sw_active = next((item["email"] for item in sw_items if item["active"]), "")
        # The login agy itself reports wins; the switcher's list can lag it.
        if sw_active and not (login_known and active_email):
            active_email = sw_active
        ordered = []
        seen: set[str] = set()
        if active_email and (active_email in sw_by_email or active_email in entries):
            ordered.append((active_email, True))
            seen.add(active_email)
        for item in sw_items:
            if item["email"] not in seen:
                ordered.append((item["email"], False))
                seen.add(item["email"])
        for email in sorted((e for e in entries if e not in seen),
                            key=lambda e: entries[e].get("lastSeen") or "",
                            reverse=True):
            ordered.append((email, False))
            seen.add(email)
        out = []
        for number, (email, is_active) in enumerate(ordered, 1):
            entry = entries.get(email) or {}
            sw_item = sw_by_email.get(email)
            if sw_item is not None:
                status = sw_item["status"]
                ok = status == "ok"
                plan = sw_item["plan"] or entry.get("plan") or ""
                switchable = (not is_active) and sw_item["switchable"]
                fetched_at = entry.get("measuredAt") or sw_item["updated_at"] or ""
            else:
                status = "ok" if is_active else "signed_out"
                ok = is_active
                plan = entry.get("plan") or ""
                switchable = False
                fetched_at = entry.get("measuredAt") or ""
            account = model.Account(
                number=number, email=email, active=is_active, ok=ok,
                status=status, metrics=_rows(entry, is_active, now, raw_resets),
                fetched_at=fetched_at, switchable=switchable)
            account.plan = plan
            account.provider = "agy"
            out.append(account)
        return out

    ordered = [(active_email, True)] if active_email in entries else []
    ordered += [(email, False) for email in
                sorted((e for e in entries if e != active_email),
                       key=lambda e: entries[e].get("lastSeen") or "",
                       reverse=True)]
    out = []
    for number, (email, is_active) in enumerate(ordered, 1):
        entry = entries[email]
        account = model.Account(
            number=number, email=email, active=is_active, ok=is_active,
            status="ok" if is_active else "signed_out",
            metrics=_rows(entry, is_active, now, raw_resets),
            fetched_at=entry.get("measuredAt") or "")
        account.plan = entry.get("plan") or ""
        account.provider = "agy"
        out.append(account)
    return out


def payload(now=None, *, fresh: bool = True) -> dict:
    """The `--agy --json` body: FINAL display data, Swift maps nothing."""
    if not enabled():
        return {
            "accounts": [],
            "updatedAt": "",
            "stale": False,
            "error": "",
            "disabled": True,
        }
    accts = accounts(now, fresh=fresh)
    err = last_error()
    active = next((a for a in accts if a.active and a.fetched_at), None)
    first_dated = next((a for a in accts if a.fetched_at), None)
    updated_at = (active.fetched_at if active
                  else first_dated.fetched_at if first_dated else "")
    sw_path, sw_source = switcher_info()
    return {
        "accounts": [{
            "email": account.email,
            "plan": account.plan,
            "active": account.active,
            "switchable": bool(account.switchable),
            "status": account.status,
            "stateText": model.state_text(account),
            # agy keeps saved resets out of `usage --json`, so none are known.
            "savedResetsText": model.saved_resets_text(account, now),
            "updatedAt": account.fetched_at,
            "metrics": [{"key": m.key, "label": m.label, "short": m.short,
                         "detail": m.detail, "pct": m.pct, "resetsAt": m.resets_at}
                        for m in account.metrics],
        } for account in accts],
        "updatedAt": updated_at,
        "stale": bool(err and accts),
        "error": err,
        "switcher": sw_path or "",
        "switcherSource": sw_source,
    }
