"""Tests for smartbar.core.alerts — fire-once / re-arm state machine.

v3: alerts fire when a metric's % used climbs to the red threshold
(default 90% used); copy speaks in "% used".
"""
import os
import unittest
from datetime import datetime, timedelta, timezone

from smartbar.core import model
from smartbar.core.alerts import AlertManager


def snap(active_pct, resets="r1", other_pct=None):
    accounts = [model.Account(number=1, email="a@x.com", active=True, metrics=[
        model.Metric(key="5h", label="5h", short="5h", pct=active_pct,
                     resets_at=resets, countdown="1h 12m")])]
    if other_pct is not None:
        accounts.append(model.Account(number=2, email="b@x.com", active=False, metrics=[
            model.Metric(key="5h", label="5h", short="5h", pct=other_pct,
                         resets_at="rx", countdown="")]))
    return model.Snapshot(accounts=accounts)


class TestAlerts(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SMARTBAR_TEST_THRESHOLD", None)
        self.mgr = AlertManager()

    def tearDown(self):
        os.environ.pop("SMARTBAR_TEST_THRESHOLD", None)

    def test_fires_once_at_threshold(self):
        alerts = self.mgr.check(snap(92))
        self.assertEqual(len(alerts), 1)
        self.assertIn("5h", alerts[0].title)
        self.assertIn("92% used", alerts[0].title)
        self.assertIn("Resets in 1h 12m", alerts[0].body)
        self.assertEqual(self.mgr.check(snap(93)), [])  # held, same window

    def test_fires_when_fully_empty(self):
        alerts = self.mgr.check(snap(100))         # exhausted -> gray, still alerts
        self.assertEqual(len(alerts), 1)
        self.assertIn("100% used", alerts[0].title)

    def test_rearm_on_drop_below(self):
        self.mgr.check(snap(92))
        self.mgr.check(snap(5))          # window reset -> plenty of room again
        self.assertEqual(len(self.mgr.check(snap(91))), 1)

    def test_a_login_about_to_end_is_told_once_whatever_slot_it_is_on(self):
        current = snap(1, other_pct=1)
        now = datetime.now(timezone.utc)
        current.accounts[1].login_ends = (now + timedelta(days=9)).isoformat()
        self.assertEqual(self.mgr.check(current), [])
        current.accounts[1].login_ends = (now + timedelta(days=2)).isoformat()
        found = self.mgr.check(current)
        self.assertEqual([a.body for a in found], ["Sign in again: b@x.com"])
        self.assertTrue(found[0].title.startswith("Claude: Login ends"))
        self.assertEqual(self.mgr.check(current), [])
        # Another login of the same slot.
        current.accounts[1].login_ends = (now + timedelta(days=1)).isoformat()
        self.assertEqual(len(self.mgr.check(current)), 1)

    def test_readings_around_the_line_are_one_alert(self):
        for build in (snap, openai_snap, agy_snap):
            with self.subTest(build.__name__):
                mgr = AlertManager()
                self.assertEqual([len(mgr.check(build(pct)))
                                  for pct in (89, 90, 89, 90, 88, 91)],
                                 [0, 1, 0, 0, 0, 0])
                self.assertEqual([len(mgr.check(build(pct)))
                                  for pct in (87.9, 90)], [0, 1])
                self.assertEqual([len(mgr.check(build(pct, resets="r2")))
                                  for pct in (89, 90)], [0, 1])

    def test_rearm_on_resets_at_change(self):
        self.mgr.check(snap(92, resets="r1"))
        alerts = self.mgr.check(snap(95, resets="r2"))  # new window, still low
        self.assertEqual(len(alerts), 1)

    def test_below_threshold_never_fires(self):
        self.assertEqual(self.mgr.check(snap(89.9)), [])

    def test_suggestion_names_best_other_account_in_used(self):
        alerts = self.mgr.check(snap(92, other_pct=34))
        self.assertIn("#2 b@x.com", alerts[0].body)
        self.assertIn("34% used", alerts[0].body)

    def test_no_other_account_message(self):
        alerts = self.mgr.check(snap(92))
        self.assertIn("No other account", alerts[0].body)

    def test_no_other_account_escalates_title(self):
        alerts = self.mgr.check(snap(92))
        self.assertIn("no accounts left", alerts[0].title)

    def test_suggestion_available_does_not_escalate_title(self):
        alerts = self.mgr.check(snap(92, other_pct=34))
        self.assertNotIn("no accounts left", alerts[0].title)

    def test_countdown_recomputed_live_from_resets_at(self):
        # A parseable resetsAt wins over the frozen fetch-time countdown.
        from datetime import datetime, timedelta, timezone
        resets = (datetime.now(timezone.utc)
                  + timedelta(hours=2, minutes=30, seconds=30)).isoformat()
        alerts = self.mgr.check(snap(92, resets=resets))
        self.assertIn("Resets in 2h 30m", alerts[0].body)

    def test_respects_test_threshold_env(self):
        os.environ["SMARTBAR_TEST_THRESHOLD"] = "70"
        self.assertEqual(len(self.mgr.check(snap(75))), 1)  # 75 used >= 70

    def test_subsecond_resets_at_drift_does_not_refire(self):
        # The API re-stamps resets_at with fresh sub-second values on every
        # real fetch (observed live: .617540 → .275084 → .916220 for ONE
        # window). Keyed on the raw string, a ≥90% account notified every
        # 1-3 minutes until the window closed.
        self.mgr.check(snap(92, resets="2026-08-24T17:00:00.617540+00:00"))
        self.assertEqual(
            self.mgr.check(snap(93, resets="2026-08-24T17:00:00.275084+00:00")),
            [])
        # Even across a minute boundary within the same window.
        self.assertEqual(
            self.mgr.check(snap(94, resets="2026-08-24T16:59:59.912345+00:00")),
            [])

    def test_drift_across_a_bucket_edge_does_not_refire(self):
        self.mgr.check(snap(92, resets="2026-08-24T01:22:29+00:00"))
        self.assertEqual(
            self.mgr.check(snap(93, resets="2026-08-24T01:22:31+00:00")), [])

    def test_a_spent_account_is_not_suggested(self):
        alerts = self.mgr.check(snap(92, other_pct=100))
        self.assertIn("no accounts left", alerts[0].title)
        self.assertNotIn("#2", alerts[0].body)

    def test_a_genuinely_new_window_still_refires(self):
        self.mgr.check(snap(92, resets="2026-08-24T17:00:00+00:00"))
        alerts = self.mgr.check(snap(91, resets="2026-08-24T22:00:00+00:00"))
        self.assertEqual(len(alerts), 1)


def agy_snap(pct, resets="r1", *, active=True, ok=True,
             email="dev@example.com", key="gemini:5h", label="Gemini 5h",
             countdown="1h 12m", claude_pct=None):
    agy_accounts = [model.Account(
        number=1, email=email, active=active, ok=ok,
        status="ok" if ok else "signed_out", provider="agy",
        metrics=[model.Metric(
            key=key, label=label, short="G5", pct=pct,
            resets_at=resets, countdown=countdown,
        )],
    )]
    claude_accounts = []
    if claude_pct is not None:
        claude_accounts.append(model.Account(
            number=1, email="a@x.com", active=True,
            metrics=[model.Metric(
                key="5h", label="5h", short="5h", pct=claude_pct,
                resets_at="c1", countdown="2h 0m",
            )],
        ))
    return model.Snapshot(accounts=claude_accounts, agy=agy_accounts)


class TestGeminiAlerts(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SMARTBAR_TEST_THRESHOLD", None)
        self.mgr = AlertManager()

    def tearDown(self):
        os.environ.pop("SMARTBAR_TEST_THRESHOLD", None)

    def test_fires_once_at_threshold(self):
        alerts = self.mgr.check(agy_snap(92))
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].title, "Gemini: Gemini 5h — 92% used")
        self.assertEqual(
            alerts[0].body, "Resets in 1h 12m.\nAccount: dev@example.com")
        # Held on subsequent checks within the same window.
        self.assertEqual(self.mgr.check(agy_snap(95)), [])

    def test_rearm_on_drop_below(self):
        self.assertEqual(len(self.mgr.check(agy_snap(92))), 1)
        self.assertEqual(self.mgr.check(agy_snap(10)), [])
        self.assertEqual(len(self.mgr.check(agy_snap(91))), 1)

    def test_rearm_on_new_reset_window(self):
        self.assertEqual(len(self.mgr.check(agy_snap(92, resets="r1"))), 1)
        alerts = self.mgr.check(agy_snap(94, resets="r2"))
        self.assertEqual(len(alerts), 1)

    def test_subsecond_resets_at_drift_does_not_refire(self):
        self.assertEqual(
            len(self.mgr.check(
                agy_snap(92, resets="2026-08-24T17:00:00.617540+00:00"))),
            1)
        self.assertEqual(
            self.mgr.check(
                agy_snap(93, resets="2026-08-24T17:00:00.275084+00:00")),
            [])
        # Across a minute boundary inside the same 5-minute bucket.
        self.assertEqual(
            self.mgr.check(
                agy_snap(94, resets="2026-08-24T16:59:59.912345+00:00")),
            [])
        # A genuinely new window hours later still refires.
        self.assertEqual(
            len(self.mgr.check(
                agy_snap(91, resets="2026-08-24T22:00:00+00:00"))),
            1)

    def test_ignores_signed_out_or_not_ok_accounts(self):
        self.assertEqual(self.mgr.check(agy_snap(95, active=False, ok=True)), [])
        self.assertEqual(self.mgr.check(agy_snap(95, active=True, ok=False)), [])
        self.assertEqual(self.mgr.check(agy_snap(95, active=False, ok=False)), [])

    def test_fires_independently_alongside_claude_alerts(self):
        alerts = self.mgr.check(agy_snap(92, claude_pct=93))
        self.assertEqual(len(alerts), 2)
        self.assertTrue(alerts[0].title.startswith("Claude: "))
        self.assertTrue(alerts[1].title.startswith("Gemini: "))
        # Both are held on the next poll.
        self.assertEqual(self.mgr.check(agy_snap(94, claude_pct=95)), [])
        # Dropping only Gemini re-arms Gemini without re-firing Claude.
        self.assertEqual(self.mgr.check(agy_snap(20, claude_pct=95)), [])
        again = self.mgr.check(agy_snap(91, claude_pct=95))
        self.assertEqual(len(again), 1)
        self.assertTrue(again[0].title.startswith("Gemini: "))

    def test_exact_title_and_body_formatting(self):
        from datetime import datetime, timedelta, timezone
        resets = (datetime.now(timezone.utc)
                  + timedelta(hours=2, minutes=30, seconds=30)).isoformat()
        alerts = self.mgr.check(agy_snap(
            96.4, resets=resets, email="user@acme.com",
            key="3p:7d", label="Claude 7d", countdown="stale",
        ))
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].title, "Gemini: Claude 7d — 96% used")
        self.assertEqual(
            alerts[0].body, "Resets in 2h 30m.\nAccount: user@acme.com")

        # Empty countdown and email omit those lines cleanly.
        mgr2 = AlertManager()
        bare = mgr2.check(agy_snap(90, resets="", countdown="", email=""))
        self.assertEqual(len(bare), 1)
        self.assertEqual(bare[0].title, "Gemini: Gemini 5h — 90% used")
        self.assertEqual(bare[0].body, "")

    def test_respects_test_threshold_env(self):
        os.environ["SMARTBAR_TEST_THRESHOLD"] = "70"
        alerts = self.mgr.check(agy_snap(75))
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].title, "Gemini: Gemini 5h — 75% used")

    def test_suggests_best_switchable_gemini_account(self):
        active = model.Account(
            number=1, email="a@x.com", active=True, ok=True, provider="agy",
            metrics=[model.Metric(key="gemini:5h", label="Gemini 5h",
                                  short="Gemini 5h", pct=92, resets_at="r1",
                                  countdown="1h 0m")],
        )
        alt_busy = model.Account(
            number=2, email="busy@x.com", active=False, ok=True, provider="agy",
            switchable=True,
            metrics=[model.Metric(key="gemini:5h", label="Gemini 5h",
                                  short="Gemini 5h", pct=60, resets_at="r2")],
        )
        alt_best = model.Account(
            number=3, email="free@x.com", active=False, ok=True, provider="agy",
            switchable=True,
            metrics=[model.Metric(key="gemini:5h", label="Gemini 5h",
                                  short="Gemini 5h", pct=15, resets_at="r3")],
        )
        alerts = self.mgr.check(model.Snapshot(agy=[active, alt_busy, alt_best]))
        self.assertEqual(len(alerts), 1)
        self.assertIn("Best switch: free@x.com (15% used)", alerts[0].body)


def openai_snap(pct, resets="r1", *, active=True, ok=True,
                email="codex@example.com", key="5h", label="5h",
                countdown="1h 12m", claude_pct=None):
    openai_accounts = [model.Account(
        number=1, email=email, active=active, ok=ok,
        status="ok" if ok else "signed_out", provider="openai",
        metrics=[model.Metric(
            key=key, label=label, short=key, pct=pct,
            resets_at=resets, countdown=countdown,
        )],
    )]
    claude_accounts = []
    if claude_pct is not None:
        claude_accounts.append(model.Account(
            number=1, email="a@x.com", active=True,
            metrics=[model.Metric(
                key="5h", label="5h", short="5h", pct=claude_pct,
                resets_at="c1", countdown="2h 0m",
            )],
        ))
    return model.Snapshot(accounts=claude_accounts, openai=openai_accounts)


class TestOpenAIAlerts(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SMARTBAR_TEST_THRESHOLD", None)
        self.mgr = AlertManager()

    def tearDown(self):
        os.environ.pop("SMARTBAR_TEST_THRESHOLD", None)

    def test_fires_once_at_threshold(self):
        alerts = self.mgr.check(openai_snap(92))
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].title, "OpenAI: 5h — 92% used")
        self.assertEqual(
            alerts[0].body, "Resets in 1h 12m.\nAccount: codex@example.com")
        self.assertEqual(self.mgr.check(openai_snap(95)), [])

    def test_rearm_on_drop_below_and_new_window(self):
        self.assertEqual(len(self.mgr.check(openai_snap(92, resets="r1"))), 1)
        self.assertEqual(self.mgr.check(openai_snap(10, resets="r1")), [])
        self.assertEqual(len(self.mgr.check(openai_snap(91, resets="r1"))), 1)
        self.assertEqual(len(self.mgr.check(openai_snap(93, resets="r2"))), 1)

    def test_subsecond_drift_does_not_refire(self):
        self.assertEqual(
            len(self.mgr.check(
                openai_snap(92, resets="2026-08-24T17:00:00.617540+00:00"))),
            1)
        self.assertEqual(
            self.mgr.check(
                openai_snap(94, resets="2026-08-24T16:59:59.912345+00:00")),
            [])

    def test_ignores_inactive_or_not_ok(self):
        self.assertEqual(self.mgr.check(openai_snap(95, active=False, ok=True)), [])
        self.assertEqual(self.mgr.check(openai_snap(95, active=True, ok=False)), [])

    def test_fires_independently_alongside_claude(self):
        alerts = self.mgr.check(openai_snap(92, claude_pct=93))
        self.assertEqual(len(alerts), 2)
        self.assertTrue(alerts[0].title.startswith("Claude: "))
        self.assertTrue(alerts[1].title.startswith("OpenAI: "))


if __name__ == "__main__":
    unittest.main()
