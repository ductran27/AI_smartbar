"""Tests for smartbar.core.recapture — `cswap add` pacing, pure logic."""
import os
import re
import unittest

import smartbar
from smartbar.core import model, recapture
from smartbar.core.login_watch import Login

SWIFT_SOURCE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(smartbar.__file__))),
    "macos-swift", "Sources", "AISmartbar", "RecapturePolicy.swift")


def snap(active=True, status="ok", accounts_extra=None):
    accounts = []
    if active is not None:
        metrics = [model.Metric(key="5h", label="5h", short="5h", pct=10.0)] \
            if status == "ok" else []
        accounts.append(model.Account(number=1, email="a@x.com", active=active,
                                      ok=status == "ok", status=status,
                                      metrics=metrics))
    accounts.extend(accounts_extra or [])
    return model.Snapshot(accounts=accounts)


class Env(unittest.TestCase):
    def setUp(self):
        for var in ("SMARTBAR_AUTO_ADD", "SMARTBAR_RECAPTURE"):
            os.environ.pop(var, None)
        self.policy = recapture.RecapturePolicy()

    tearDown = setUp


class TestRegister(Env):
    def test_unregistered_login_registers_with_cooldown(self):
        no_active = snap(active=False)
        self.assertEqual(self.policy.action(no_active, 0.0), "register")
        self.assertIsNone(self.policy.action(no_active, 10.0))  # cooldown holds
        self.assertEqual(
            self.policy.action(no_active, recapture.RETRY_AFTER[0] + 1.0),
            "register")

    def test_a_second_new_account_does_not_wait_for_the_first(self):
        # Two new accounts signed in one after the other: a shared 600 s
        # cooldown left the second one without a card for ten minutes.
        nobody = snap(active=False)
        self.assertEqual(
            self.policy.action(nobody, 0.0, Login("a", "a@x.com")), "register")
        self.assertEqual(
            self.policy.action(nobody, 5.0, Login("b", "b@x.com")), "register")

    def test_a_signed_out_claude_code_is_never_registered(self):
        nobody = snap(active=False)
        self.assertIsNone(self.policy.action(nobody, 0.0, Login()))
        # Unreadable is not signed out: fall back to asking cswap.
        self.assertEqual(self.policy.action(nobody, 0.0, None), "register")

    def test_auto_add_off_disables_everything(self):
        os.environ["SMARTBAR_AUTO_ADD"] = "off"
        self.assertIsNone(self.policy.action(snap(active=False), 0.0))
        self.assertIsNone(self.policy.action(snap(), 0.0))


class TestHeal(Env):
    def test_dead_active_backup_heals_promptly(self):
        dead = snap(status="relogin_required")
        self.assertEqual(self.policy.action(dead, 0.0), "heal")
        self.assertIsNone(self.policy.action(dead, 10.0))  # retry pacing
        self.assertEqual(
            self.policy.action(dead, recapture.RETRY_AFTER[0] + 1.0), "heal")

    def test_healing_one_account_does_not_delay_the_next(self):
        # 25 Dec 2026: slot 3 healed at 13:54:34, slot 16 signed in a minute
        # later and showed "Re-login required" until 13:57:08.
        def dead(number, email):
            return model.Snapshot(accounts=[model.Account(
                number=number, email=email, active=True, ok=False,
                status="relogin_required")])
        self.assertEqual(self.policy.action(
            dead(3, "c@x.com"), 0.0, Login("c", "c@x.com")), "heal")
        self.assertEqual(self.policy.action(
            dead(16, "d@x.com"), 60.0, Login("d", "d@x.com")), "heal")

    def test_signing_in_again_retries_at_once(self):
        dead = snap(status="relogin_required")
        self.assertEqual(
            self.policy.action(dead, 0.0, Login("a|1", "a@x.com")), "heal")
        self.assertEqual(
            self.policy.action(dead, 3.0, Login("a|2", "a@x.com")), "heal")

    def test_a_login_that_cannot_be_captured_is_tried_less_and_less(self):
        dead = snap(status="relogin_required")
        login = Login("a", "a@x.com")
        tried = [now for now in range(0, 3600)
                 if self.policy.action(dead, float(now), login)]
        self.assertEqual(tried, [0, 20, 80, 380, 980, 1580, 2180, 2780, 3380])
        self.assertEqual(self.policy.attempt, 9)


class TestNoRoutineRecapture(Env):
    def test_a_healthy_login_never_runs_add(self):
        # cswap resyncs a rotated live token itself, once the server says
        # whose it is. A blind periodic add fails that check open offline
        # and once stored one account's token under another's slot.
        for now in (0.0, 900.0, 3600.0, 86400.0):
            self.assertIsNone(self.policy.action(snap(), now))

    def test_registration_not_chased_by_a_second_add(self):
        # /login gets registered; the very next healthy snapshot must NOT
        # immediately run a second add (this was caught by e2e-autoadd).
        self.assertEqual(self.policy.action(snap(active=False), 0.0), "register")
        self.assertIsNone(self.policy.action(snap(), 1.0))

    def test_recapture_off_keeps_registration_only(self):
        os.environ["SMARTBAR_RECAPTURE"] = "off"
        self.assertIsNone(self.policy.action(snap(), 0.0))
        self.assertIsNone(self.policy.action(snap(status="relogin_required"), 0.0))
        self.assertEqual(self.policy.action(snap(active=False), 0.0), "register")


class TestSwiftPacingParity(unittest.TestCase):
    """The pacing exists twice, in two languages. Pin the copies together:
    too short and the Mac hammers `cswap add`, too long and a login stays
    without its bars. Source text, so no Swift toolchain is needed."""

    _LADDER = re.compile(
        r"static let retryAfter: \[TimeInterval\] = \[([^\]]+)\]")

    def test_the_retry_steps_match(self):
        if not os.path.exists(SWIFT_SOURCE):
            self.skipTest("macos-swift/ is not in this checkout")
        with open(SWIFT_SOURCE, encoding="utf-8") as handle:
            found = self._LADDER.search(handle.read())
        self.assertIsNotNone(found, "retryAfter not found in Swift")
        self.assertEqual(
            tuple(float(v) for v in found.group(1).split(",")),
            recapture.RETRY_AFTER)


if __name__ == "__main__":
    unittest.main()
