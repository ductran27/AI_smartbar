"""Cross-platform tray preferences and status-bar provider resolution.

Python counterpart to macos-swift/Sources/AISmartbar/TrackerPreferences.swift
so Linux and Windows trays share the exact same rules for:
  * per-tracker toggles (never letting the user disable the last tracker),
  * status-bar provider selection (Claude / OpenAI / Gemini / Follow tab /
    Auto · most constrained),
  * Gemini quota scope (Worst / Gemini models / Claude 3P models),
  * multi-provider hover tooltip summary.
"""
from __future__ import annotations

import json
import os

from smartbar.core import model, paths, portable

PROVIDERS = ("claude", "openai", "agy", "system")
AI_PROVIDERS = ("claude", "openai", "agy")

FOLLOW_TAB = "follow_tab"
LOWEST_QUOTA = "lowest_quota"

AGY_SCOPE_WORST = "worst"
AGY_SCOPE_GEMINI = "gemini"
AGY_SCOPE_CLAUDE = "3p"

_VALID_STATUS_SELECTIONS = frozenset(AI_PROVIDERS + (FOLLOW_TAB, LOWEST_QUOTA))
_VALID_AGY_SCOPES = frozenset((AGY_SCOPE_WORST, AGY_SCOPE_GEMINI, AGY_SCOPE_CLAUDE))

_STATUS_LABELS = {
    "claude": "Claude",
    "openai": "OpenAI",
    "agy": "Gemini",
    FOLLOW_TAB: "Follow tab",
    LOWEST_QUOTA: "Auto (most constrained)",
}


def defaults() -> dict:
    return {
        "track": {p: True for p in PROVIDERS},
        "statusProvider": "claude",
        "agyScope": AGY_SCOPE_WORST,
    }


def _prefs_file() -> str:
    return os.path.join(paths.cache_dir(), "tray-prefs.json")


def normalize(raw) -> dict:
    base = defaults()
    if not isinstance(raw, dict):
        return base
    raw_track = raw.get("track")
    if isinstance(raw_track, dict):
        for p in PROVIDERS:
            if isinstance(raw_track.get(p), bool):
                base["track"][p] = raw_track[p]
    # Keep at least one tracker enabled.
    if not any(base["track"].values()):
        base["track"]["claude"] = True
    sel = raw.get("statusProvider")
    if isinstance(sel, str) and sel in _VALID_STATUS_SELECTIONS:
        base["statusProvider"] = sel
    scope = raw.get("agyScope")
    if isinstance(scope, str) and scope in _VALID_AGY_SCOPES:
        base["agyScope"] = scope
    return base


def load() -> dict:
    try:
        with open(_prefs_file(), encoding="utf-8") as fh:
            return normalize(json.load(fh))
    except (OSError, ValueError):
        return defaults()


def save(prefs: dict) -> dict:
    clean = normalize(prefs)
    try:
        os.makedirs(os.path.dirname(_prefs_file()), exist_ok=True)
        portable.write_json_atomic(_prefs_file(), clean)
    except OSError:
        pass
    return clean


def can_disable(provider: str, enabled) -> bool:
    enabled_set = set(enabled)
    if provider not in enabled_set:
        return True
    return len(enabled_set) > 1


def resolve_status_provider(
    selection: str,
    active_tab: str,
    last_ai_tab: str,
    enabled,
    with_data,
    worst_pct_by_provider: dict | None = None,
) -> str:
    """Resolve which provider drives the tray icon and primary tooltip.

    Exact mirror of TrackerPreference.resolveMenuBarProvider in Swift.
    """
    enabled_set = set(enabled)
    with_data_set = set(with_data)
    enabled_ai = [p for p in AI_PROVIDERS if p in enabled_set]

    if selection == FOLLOW_TAB:
        if active_tab in enabled_ai:
            return active_tab
        if last_ai_tab in enabled_ai:
            return last_ai_tab
    elif selection == LOWEST_QUOTA:
        scores = worst_pct_by_provider or {}
        best = None
        best_pct = -1.0
        for p in enabled_ai:
            pct = scores.get(p)
            if pct is not None and pct > best_pct:
                best = p
                best_pct = pct
        if best is not None:
            return best
    elif selection in enabled_ai:
        return selection

    for p in enabled_ai:
        if p in with_data_set:
            return p
    if enabled_ai:
        return enabled_ai[0]
    if "system" in enabled_set:
        return "system"
    return "claude"


def agy_scoped_metrics(account, scope: str = AGY_SCOPE_WORST) -> list:
    if account is None:
        return []
    metrics = list(account.metrics or [])
    if scope == AGY_SCOPE_GEMINI:
        return [m for m in metrics if m.key.startswith("gemini:")]
    if scope == AGY_SCOPE_CLAUDE:
        return [m for m in metrics if m.key.startswith("3p:")]
    return metrics


def agy_worst_pct(account, scope: str = AGY_SCOPE_WORST) -> float | None:
    scoped = agy_scoped_metrics(account, scope)
    if not scoped:
        return None
    return max(m.pct for m in scoped)


def agy_pill_states(account, scope: str = AGY_SCOPE_WORST) -> list:
    """Mirror of Models.swift::Account.pillStates(scope:)."""
    if account is None or not account.ok:
        return []
    if scope in (AGY_SCOPE_GEMINI, AGY_SCOPE_CLAUDE):
        scoped = agy_scoped_metrics(account, scope)
        if scoped:
            return [(min(max(m.pct, 0.0), 100.0) / 100.0, model.color(m.pct))
                    for m in scoped]
    return model.pill_states(account)


def multi_provider_tooltip(primary_provider: str, entries: list) -> str:
    """Format single- or multi-provider tooltip summary (primary first).

    `entries` is a list of `(provider, title, summary)` tuples. When only
    one provider is present, returns its raw summary untouched so existing
    single-provider tooltips stay identical.
    """
    filtered = [(p, t, s) for p, t, s in entries if s]
    if not filtered:
        return "AI smartbar"
    if len(filtered) == 1:
        return filtered[0][2]
    ordered = sorted(filtered, key=lambda e: 0 if e[0] == primary_provider else 1)
    return "\n".join(f"{title} · {summary}" for _, title, summary in ordered)


def status_provider_label(selection: str) -> str:
    return _STATUS_LABELS.get(selection, "Claude")


def next_status_provider(current: str, enabled) -> str:
    """Cycle through enabled status-bar provider options."""
    enabled_ai = [p for p in AI_PROVIDERS if p in set(enabled)]
    order = enabled_ai + [LOWEST_QUOTA, FOLLOW_TAB]
    if not order:
        return "claude"
    try:
        idx = order.index(current)
    except ValueError:
        return order[0]
    return order[(idx + 1) % len(order)]
