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

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone

from smartbar.core import model, portable
from smartbar.core.reset_countdown_format import parse_iso

DEFAULT_POLL_INTERVAL = 180.0
MIN_POLL_INTERVAL = 30.0
LOGIN_TIMEOUT = 10
USAGE_TIMEOUT = 25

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
    if not match:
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
        if email:
            return email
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


def parse_usage(text: str, now=None) -> dict:
    """Parse `agy usage --json` stdout into {metric_key: window_dict}.

    Converts agy's `remaining_fraction` (0..1 remaining) into AI smartbar's
    v3 `% used` scale (0..100 used). Windows whose reset time has already
    passed read 0% with no countdown.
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
        raise _ProbeError(f"agy usage status={status}")
    groups = ((data.get("command") or {}).get("data") or {}).get("groups")
    if not isinstance(groups, list):
        raise _ProbeError("missing command.data.groups in agy usage output")

    now_iso = _iso(now.timestamp())
    metrics: dict = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = (group.get("name") or "").strip()
        group_desc = (group.get("description") or "").strip()
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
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
        detail = (proc.stderr or proc.stdout or "").strip()[:160]
        raise _ProbeError(f"agy usage failed (rc={proc.returncode}): {detail}")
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
    """Forget a remembered AGY account — registry entry only.

    Refuses the live signed-in login because the next sync would immediately
    re-register it (same rule as core/codex.py).
    """
    reg = _load_registry()
    accounts_map = reg.get("accounts") or {}
    if email not in accounts_map:
        raise ValueError(f"no remembered AGY account {email!r}")
    if (reg.get("active") or "") == email:
        raise ValueError("this is the live agy login — run `agy logout` "
                         "first, then remove the card it leaves")
    del accounts_map[email]
    _save_registry(reg)


def _poll_due(reg: dict, now, fresh: bool) -> bool:
    if fresh:
        return True
    last = parse_iso(reg.get("lastPolledAt") or "")
    if last is None:
        return True
    return (now - last).total_seconds() >= poll_interval()


def _sync_with_status(now, *, fresh: bool = False) -> tuple[dict, str]:
    """Fold the live `agy` login + quota usage into the local registry.

    Returns `(reg, error)`. On any transient probe error (offline, timeout,
    CLI error), preserves the last-good registry untouched so the tab does not
    flash empty on a hiccup, and surfaces the error for stale indicators.
    """
    global _last_error
    reg = _load_registry()
    if not _poll_due(reg, now, fresh):
        return reg, _last_error
    exe = _binary()
    if not exe:
        _last_error = ""
        return reg, ""

    before = json.dumps(reg, sort_keys=True)
    known = set(reg.get("accounts") or {})
    now_iso = _iso(now.timestamp())
    probe_error = ""

    try:
        email = login(exe)
    except _ProbeError as exc:
        _last_error = str(exc)
        return reg, _last_error

    if email:
        if reg.get("active") != email:
            previous = reg.get("active") or ""
            if previous in (reg.get("accounts") or {}):
                reg["accounts"][previous]["lastSeen"] = now_iso
            reg["active"] = email
        entry = reg.setdefault("accounts", {}).setdefault(
            email, {"lastSeen": now_iso})
        try:
            metrics = fetch_usage(exe, now=now)
        except _ProbeError as exc:
            # Login succeeded even if usage failed — keep existing metrics
            # if any, and don't stamp lastPolledAt so the next poll retries.
            probe_error = str(exc)
        else:
            if metrics:
                entry["metrics"] = metrics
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
        if "accounts" in latest:
            for gone in known - set(latest["accounts"]) - {reg.get("active")}:
                reg["accounts"].pop(gone, None)
        try:
            _save_registry(reg)
        except OSError:
            pass
    _last_error = probe_error
    return reg, probe_error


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


def _rows(entry: dict, active: bool, now) -> list:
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
        rows.append(model.Metric(
            key=key,
            label=window.get("label") or key,
            short=window.get("short") or key,
            pct=pct,
            resets_at=resets_at,
            detail=window.get("detail") or ""))
    return rows


def accounts(now=None, *, fresh: bool = False) -> list:
    """[model.Account] for the AGY tab: live login first, then remembered
    (signed-out, read-only) accounts by last-seen. [] when disabled or when
    this machine has never seen an agy login."""
    if not enabled():
        global _last_error
        _last_error = ""
        return []
    now = now or datetime.now(timezone.utc)
    reg, _ = _sync_with_status(now, fresh=fresh)
    entries = reg.get("accounts") or {}
    active_email = reg.get("active") or ""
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
            metrics=_rows(entry, is_active, now),
            fetched_at=entry.get("measuredAt") or "")
        account.plan = entry.get("plan") or ""
        account.provider = "agy"
        out.append(account)
    return out


def payload(now=None, *, fresh: bool = True) -> dict:
    """The `--agy --json` body: FINAL display data, Swift maps nothing."""
    accts = accounts(now, fresh=fresh)
    err = last_error()
    active = next((a for a in accts if a.active and a.fetched_at), None)
    first_dated = next((a for a in accts if a.fetched_at), None)
    updated_at = (active.fetched_at if active
                  else first_dated.fetched_at if first_dated else "")
    return {
        "accounts": [{
            "email": account.email,
            "plan": account.plan,
            "active": account.active,
            "status": account.status,
            "stateText": model.state_text(account),
            "updatedAt": account.fetched_at,
            "metrics": [{"key": m.key, "label": m.label, "short": m.short,
                         "detail": m.detail, "pct": m.pct, "resetsAt": m.resets_at}
                        for m in account.metrics],
        } for account in accts],
        "updatedAt": updated_at,
        "stale": bool(err and accts),
        "error": err,
    }
