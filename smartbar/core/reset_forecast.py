"""The OpenAI tab's "Tibo reset" line: odds of an early Codex limit reset.

Tibo (@thsottiaux) runs Codex at OpenAI and now and then resets everyone's
Codex usage limits by hand. tiboreset.com (a fan site, unofficial) models
when the next one is likely; this module reads its public forecast and turns
it into FINAL display text, so the Swift app and the painted panels show the
same words (Swift only decodes it, like the rest of `--openai --json`).

The OpenAI tab is otherwise read entirely from local Codex files; this is its
only network call: a plain GET with no account data, at most once an hour
(the site's CDN caches the answer for 4h anyway). A failed fetch keeps the
last good answer for up to MAX_AGE, then the line disappears rather than
showing old odds. `SMARTBAR_OPENAI_FORECAST=off` turns it off.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import urllib.request
from datetime import datetime, timedelta, timezone

from smartbar.core import paths, portable
from smartbar.core.reset_countdown_format import parse_iso, prefers_24_hour_clock

log = logging.getLogger(__name__)

API_URL = "https://tiboreset.com/api/forecast"
PAGE_URL = "https://tiboreset.com/forecast"
TTL = timedelta(hours=1)
MAX_AGE = timedelta(hours=12)
TIMEOUT = 4.0       # per socket operation
DEADLINE = 5.0      # for the whole request
MAX_BYTES = 65536


def enabled() -> bool:
    return os.environ.get("SMARTBAR_OPENAI_FORECAST", "").strip().lower() != "off"


def _cache_path() -> str:
    return os.path.join(paths.cache_dir(), "openai-reset-forecast.json")


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _download() -> dict:
    """The forecast's `data` object; raises on any network or shape problem."""
    request = urllib.request.Request(
        API_URL, headers={"Accept": "application/json",
                          "User-Agent": "ai-smartbar"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
        body = json.loads(resp.read(MAX_BYTES).decode("utf-8", "replace"))
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise ValueError("forecast response has no data object")
    return data


def _within_deadline(fetch) -> dict:
    """fetch()'s result, or TimeoutError once DEADLINE has passed.

    A socket timeout restarts with every byte, so a slow server could hold
    the caller for minutes. The thread is a daemon: one still waiting must
    not keep the process alive."""
    done: dict = {}

    def run():
        try:
            done["data"] = fetch()
        except Exception as exc:
            done["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(DEADLINE)
    if "error" in done:
        raise done["error"]
    if "data" not in done:
        raise TimeoutError("no answer in time")
    return done["data"]


def _save(path: str, cache: dict) -> None:
    try:
        portable.write_json_atomic(path, cache)
    except OSError:
        pass  # a read-only cache just means fetching every time


def _cached_data(now: datetime, fetch) -> dict | None:
    """The forecast data, re-fetched once TTL has passed since the last try."""
    path = _cache_path()
    cache = portable.read_json_dict(path) or {}
    checked = parse_iso(str(cache.get("checkedAt") or ""))
    if checked is None or not timedelta(0) <= now - checked < TTL:
        # Saved before asking: a try that gets this process killed counts too.
        cache["checkedAt"] = _iso(now)
        _save(path, cache)
        try:
            cache["data"] = _within_deadline(fetch)
            cache["fetchedAt"] = _iso(now)
            _save(path, cache)
        except Exception as exc:  # offline, too slow, changed shape
            log.info("reset forecast unavailable: %s", exc)
    fetched = parse_iso(str(cache.get("fetchedAt") or ""))
    if fetched is None or now - fetched > MAX_AGE:
        return None
    data = cache.get("data")
    return data if isinstance(data, dict) else None


def _ago(then: datetime, now: datetime) -> str:
    hours = max(0, int((now - then).total_seconds() // 3600))
    if hours < 1:
        return "less than an hour"
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24}d"


def _clock(hour_utc: int, now: datetime, hour24: bool) -> str:
    local = now.replace(hour=hour_utc % 24, minute=0, second=0,
                        microsecond=0).astimezone()
    if hour24:
        return local.strftime("%H:%M")
    return local.strftime("%I:%M %p" if local.minute else "%I %p").lstrip("0")


def display(data: dict, now: datetime, hour24: bool | None = None) -> dict | None:
    """{"text", "confidence", "detail", "url"} for the tab, or None when the
    data lacks the odds themselves."""
    try:
        day = round(float(data["within24h"]))
        two_days = round(float(data["within48h"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not (0 <= day <= 100 and 0 <= two_days <= 100):
        return None
    level = str(data.get("confidence") or "").strip().lower()
    detail = ["Unofficial forecast from tiboreset.com of an early Codex "
              "limit reset by Tibo (@thsottiaux)."]
    last = parse_iso(str(data.get("lastResetAt") or ""))
    if last is not None:
        detail.append(f"Last reset {_ago(last, now)} ago.")
    window = data.get("timeWindow")
    if isinstance(window, dict) and str(window.get("timezone")) == "UTC":
        try:
            start, end = int(window["startHour"]), int(window["endHour"])
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
        else:
            if hour24 is None:
                hour24 = prefers_24_hour_clock()
            detail.append("Most resets land between "
                          f"{_clock(start, now, hour24)} and "
                          f"{_clock(end, now, hour24)}.")
    return {
        "text": f"Tibo reset: {day}% in 24h, {two_days}% in 48h",
        "confidence": f"{level.capitalize()} confidence" if level else "",
        "detail": " ".join(detail),
        "url": PAGE_URL,
    }


def current(now: datetime | None = None, fetch=None) -> dict | None:
    """The display-ready forecast, or None (off, never fetched, too old).

    Never raises: an odd answer from the site must not cost the caller its
    account list."""
    if not enabled():
        return None
    now = now or datetime.now(timezone.utc)
    try:
        data = _cached_data(now, fetch or _download)
        return display(data, now) if data is not None else None
    except Exception as exc:
        log.warning("reset forecast failed: %r", exc)
        return None
