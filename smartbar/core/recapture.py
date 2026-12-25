"""Decides when to run `cswap add` so stored credentials never rot.

Why this exists: Anthropic rotates OAuth refresh tokens. Claude Code keeps
the LIVE login's grant current, but cswap's per-slot backup only holds
whatever was captured at `add` time — once the live grant rotates past it,
the backup dies with invalid_grant and the slot turns `relogin_required`
("the account is gone"). `cswap add` on an already-registered account
re-captures the live credential in place (local-only: keychain + config
read, backup write, dead-token state cleared), so running it the moment
the active slot reports a dead backup heals that slot, and running it on
a login with no slot registers it.

No routine re-capture of a healthy login here: a token that Claude Code has
rotated is copied to its slot by cswap.KEEP_CODE during every poll, after the
server has said whose token it is.

Pure decision logic (monotonic clock in, action out) so it is unit-testable
and can be mirrored 1:1 by the Swift app. Callers execute the returned
action by running `cswap add` in the background.
"""
from __future__ import annotations

import os

from . import model

# Seconds to wait after the 1st, 2nd, 3rd... attempt for one login before
# trying it again. The first steps are short because the usual failure is a
# /login caught halfway; the last one keeps a login that cannot be captured
# from being tried on every poll.
RETRY_AFTER = (20.0, 60.0, 300.0, 600.0)

ACTION_REGISTER = "register"    # live login has no slot -> add registers it
ACTION_HEAL = "heal"            # active slot's stored credential is dead -> add re-captures


class RecapturePolicy:
    """Stateful pacing for the two `cswap add` triggers, per login.

    Per login, not per action: with one shared cooldown, healing one account
    made the next account that signed in wait for minutes.
    """

    def __init__(self):
        self._tries = {}    # (action, login) -> (attempts, time of the last)
        self.attempt = 0    # which try the last returned action is, from 1

    def action(self, snapshot, now: float, login=None):
        """Action to take for this (successful) snapshot, or None.

        `now` is a monotonic timestamp. `login` is the login_watch.Login in
        place, or None when it could not be read. Attempts are counted at
        decision time, so a failing `cswap add` cannot retry any faster.
        """
        if os.environ.get("SMARTBAR_AUTO_ADD") == "off":
            return None
        key = login.key if login is not None else ""
        if model.needs_registration(snapshot):
            if login is not None and not key:
                return None     # signed out: there is nothing to register
            return self._claim(ACTION_REGISTER, key, now)
        if os.environ.get("SMARTBAR_RECAPTURE") == "off":
            return None
        if model.needs_recapture(snapshot):
            active = snapshot.active_account
            slot = model.account_identity(active.email, active.org_uuid)
            return self._claim(ACTION_HEAL, f"{slot}#{key}", now)
        return None

    @staticmethod
    def idle_reason(snapshot, login=None) -> str:
        """Why the login in place is not being added, or "" when it is."""
        if not model.needs_registration(snapshot):
            return ""
        if login is not None and not login.key:
            return "No Claude login is active"
        if os.environ.get("SMARTBAR_AUTO_ADD") == "off":
            return "This login is not added. Run: cswap add"
        return ""

    def _claim(self, action: str, key: str, now: float):
        attempts, last = self._tries.get((action, key), (0, None))
        if last is not None:
            wait = RETRY_AFTER[min(attempts, len(RETRY_AFTER)) - 1]
            if now - last < wait:
                return None
        self._tries[(action, key)] = (attempts + 1, now)
        self.attempt = attempts + 1
        return action
