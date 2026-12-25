"""Fire-once threshold alerts with re-arm when the usage window resets.

State is in-memory only: after an app restart a still-red metric fires one
more notification. Accepted trade-off (documented in the spec).
"""
from __future__ import annotations

from dataclasses import dataclass

from .model import best_switch, login_ends_text, red_threshold, used_pct, worst
from .reset_countdown_format import parse_iso, remaining_text

# One usage window = one notification. The API re-stamps resets_at with
# fresh sub-second (sometimes ±1 s) values on every real fetch, so the raw
# string is NOT a stable window identity — keyed on it, a ≥90% account
# re-notified every fetch until the window closed. Stamps this close name the
# same window; real windows are hours apart.
WINDOW_TOLERANCE_S = 300

# Points below the threshold before the same window can alert again: readings
# that alternate around the line (89, 90, 89, 90) are one crossing.
REARM_MARGIN = 2


def same_window(fired_at, resets_at: str) -> bool:
    """Whether two resets_at stamps name the same usage window. `fired_at`
    is None when nothing has fired yet."""
    if fired_at is None:
        return False
    first, second = parse_iso(fired_at), parse_iso(resets_at)
    if first is None or second is None:
        return fired_at == resets_at
    return abs((first - second).total_seconds()) < WINDOW_TOLERANCE_S


@dataclass
class Alert:
    title: str
    body: str


class AlertManager:
    def __init__(self):
        self._fired = {}  # (account_number, metric_key) or (provider, email, metric_key) -> resets_at at fire time

    def check(self, snapshot):
        alerts = []
        threshold = red_threshold()
        # Every slot, not only the one in use: a dead login cannot be
        # switched to.
        for account in snapshot.accounts:
            text = login_ends_text(account)
            key = ("login", account.number)
            if text and not same_window(self._fired.get(key),
                                        account.login_ends):
                self._fired[key] = account.login_ends
                alerts.append(Alert(title=f"Claude: {text}",
                                    body=f"Sign in again: {account.email}"))
        account = snapshot.active_account
        if account is not None:
            for metric in account.metrics:
                key = (account.number, metric.key)
                if metric.pct >= threshold:
                    if same_window(self._fired.get(key), metric.resets_at):
                        continue  # already fired for this window
                    self._fired[key] = metric.resets_at
                    alerts.append(self._build(snapshot, metric))
                elif metric.pct < threshold - REARM_MARGIN:
                    self._fired.pop(key, None)  # re-arm after reset
        openai_account = next(
            (a for a in (getattr(snapshot, "openai", None) or []) if a.active and a.ok),
            None,
        )
        if openai_account is not None:
            for metric in openai_account.metrics:
                key = ("openai", openai_account.email, metric.key)
                if metric.pct >= threshold:
                    if same_window(self._fired.get(key), metric.resets_at):
                        continue  # already fired for this window
                    self._fired[key] = metric.resets_at
                    alerts.append(self._build_openai(openai_account, metric))
                elif metric.pct < threshold - REARM_MARGIN:
                    self._fired.pop(key, None)  # re-arm after reset
        agy_account = next(
            (a for a in (getattr(snapshot, "agy", None) or []) if a.active and a.ok),
            None,
        )
        if agy_account is not None:
            agy_list = list(getattr(snapshot, "agy", None) or [])
            for metric in agy_account.metrics:
                key = ("agy", agy_account.email, metric.key)
                if metric.pct >= threshold:
                    if same_window(self._fired.get(key), metric.resets_at):
                        continue  # already fired for this window
                    self._fired[key] = metric.resets_at
                    alerts.append(self._build_agy(agy_account, metric, agy_list, threshold))
                elif metric.pct < threshold - REARM_MARGIN:
                    self._fired.pop(key, None)  # re-arm after reset
        return alerts

    def _build(self, snapshot, metric):
        suggestion = best_switch(snapshot)
        title = f"Claude: {metric.label} — {used_pct(metric.pct)}% used"
        if suggestion is None:
            title += " — no accounts left"
        lines = []
        countdown = remaining_text(metric.resets_at) or metric.countdown
        if countdown:
            lines.append(f"Resets in {countdown}.")
        if suggestion is not None:
            w = worst(suggestion)
            lines.append(f"Best switch: #{suggestion.number} {suggestion.email} "
                         f"({used_pct(w.pct)}% used)")
        else:
            lines.append("No other account available — you're on your own until this resets.")
        return Alert(title=title, body="\n".join(lines))

    def _build_openai(self, account, metric):
        title = f"OpenAI: {metric.label} — {used_pct(metric.pct)}% used"
        lines = []
        countdown = remaining_text(metric.resets_at) or metric.countdown
        if countdown:
            lines.append(f"Resets in {countdown}.")
        if account.email:
            lines.append(f"Account: {account.email}")
        return Alert(title=title, body="\n".join(lines))

    @staticmethod
    def _best_agy_switch(accounts, threshold):
        candidates = []
        for acct in accounts:
            if acct.active or not acct.ok or not getattr(acct, "switchable", False):
                continue
            w = worst(acct)
            if w is None or w.pct < threshold:
                candidates.append((w.pct if w is not None else -1.0, acct, w))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        _, best, w = candidates[0]
        return best, w

    def _build_agy(self, account, metric, accounts=(), threshold=None):
        title = f"Gemini: {metric.label} — {used_pct(metric.pct)}% used"
        lines = []
        countdown = remaining_text(metric.resets_at) or metric.countdown
        if countdown:
            lines.append(f"Resets in {countdown}.")
        if account.email:
            lines.append(f"Account: {account.email}")
        if threshold is None:
            threshold = red_threshold()
        suggestion = self._best_agy_switch(accounts, threshold)
        if suggestion is not None:
            best, w = suggestion
            if w is not None:
                lines.append(f"Best switch: {best.email} ({used_pct(w.pct)}% used)")
            else:
                lines.append(f"Best switch: {best.email}")
        return Alert(title=title, body="\n".join(lines))
