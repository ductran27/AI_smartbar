"""Lockout-alert escalation: source-scrape parity.

smartbar/core/alerts.py::AlertManager._build appends " — no accounts left"
to the notification title (and a fuller "you're on your own" body line)
when best_switch(snapshot) is None — i.e. every account is at/above the
red threshold, so there's nowhere left to switch to. UsageStore.swift's
checkAlerts is a hand-port of the same logic (macOS has no shared
TrayController/AlertManager path — see UsageStore.swift's own notify()
docstring). Pin that both sides keep the same escalation wording so a
future edit to one can't silently drift from the other.

Same technique as tests/test_plan.py::TestPlanParity and
tests/test_menubar_hover_parity.py: read the Swift as source text, so
this runs with no Swift toolchain.
"""
from __future__ import annotations

import os
import re
import unittest

import smartbar
from smartbar.core import alerts, model

REPO = os.path.dirname(os.path.dirname(os.path.abspath(smartbar.__file__)))
SWIFT_DIR = os.path.join(REPO, "macos-swift", "Sources", "AISmartbar")
USAGE_STORE_SOURCE = os.path.join(SWIFT_DIR, "UsageStore.swift")
GEMINI_ALERTS_SOURCE = os.path.join(SWIFT_DIR, "GeminiAlerts.swift")
OPENAI_ALERTS_SOURCE = os.path.join(SWIFT_DIR, "OpenAIAlerts.swift")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class SwiftPresent(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.path.exists(USAGE_STORE_SOURCE):
            raise unittest.SkipTest("macos-swift/ is not in this checkout")


class TestLockoutAlertEscalationParity(SwiftPresent):
    def test_check_alerts_escalates_title_when_no_switch_available(self):
        text = _read(USAGE_STORE_SOURCE)
        self.assertIn("func checkAlerts", text,
                       "expected checkAlerts(_:) to still exist")
        body_start = text.index("func checkAlerts")
        body = text[body_start:body_start + 2000]
        self.assertIn("no accounts left", body,
                       "macOS's hand-ported alert lost the lockout title "
                       "escalation that smartbar/core/alerts.py has")

    def test_check_alerts_still_falls_back_to_no_other_account_body(self):
        text = _read(USAGE_STORE_SOURCE)
        body_start = text.index("func checkAlerts")
        body = text[body_start:body_start + 2000]
        self.assertIn("No other account available", body)


class TestWindowParity(SwiftPresent):
    def test_both_allow_the_same_drift_of_a_reset_time(self):
        text = _read(USAGE_STORE_SOURCE)
        match = re.search(r"windowTolerance: TimeInterval = (\d+)", text)
        self.assertIsNotNone(match, "could not find the tolerance")
        self.assertEqual(int(match.group(1)), alerts.WINDOW_TOLERANCE_S)
        self.assertIn("< windowTolerance", text)


class TestLoginParity(SwiftPresent):
    def test_both_warn_as_early(self):
        models = _read(os.path.join(os.path.dirname(USAGE_STORE_SOURCE),
                                    "Models.swift"))
        match = re.search(r"loginWarnDays: Double = (\d+)", models)
        self.assertIsNotNone(match, "could not find the days")
        self.assertEqual(int(match.group(1)), model.LOGIN_WARN_DAYS)


class TestRearmParity(SwiftPresent):
    def test_all_three_re_arm_at_the_same_distance(self):
        store = _read(USAGE_STORE_SOURCE)
        match = re.search(r"rearmMargin: Double = ([\d.]+)", store)
        self.assertIsNotNone(match, "could not find the margin")
        self.assertEqual(float(match.group(1)), alerts.REARM_MARGIN)
        for source in (USAGE_STORE_SOURCE, OPENAI_ALERTS_SOURCE,
                       GEMINI_ALERTS_SOURCE):
            self.assertRegex(
                _read(source),
                r"else if metric\.pct < threshold - \w+\.rearmMargin \{\s*"
                r"fired\.removeValue", source)


class TestGeminiAlertsParity(SwiftPresent):
    def test_gemini_alerts_file_exists(self):
        self.assertTrue(
            os.path.exists(GEMINI_ALERTS_SOURCE),
            "expected GeminiAlerts.swift to exist beside UsageStore.swift",
        )

    def test_gemini_alerts_shares_the_window_check(self):
        text = _read(GEMINI_ALERTS_SOURCE)
        self.assertIn("UsageStore.sameWindow(", text)

    def test_gemini_alerts_matches_title_and_body_wording(self):
        text = _read(GEMINI_ALERTS_SOURCE)
        self.assertIn('"Gemini: ', text)
        self.assertIn('"Account: ', text)


class TestOpenAIAlertsParity(SwiftPresent):
    def test_openai_alerts_file_exists(self):
        self.assertTrue(
            os.path.exists(OPENAI_ALERTS_SOURCE),
            "expected OpenAIAlerts.swift to exist beside UsageStore.swift",
        )

    def test_openai_alerts_shares_the_window_check(self):
        text = _read(OPENAI_ALERTS_SOURCE)
        self.assertIn("UsageStore.sameWindow(", text)

    def test_openai_alerts_matches_title_and_body_wording(self):
        text = _read(OPENAI_ALERTS_SOURCE)
        self.assertIn('"OpenAI: ', text)
        self.assertIn('"Account: ', text)


if __name__ == "__main__":
    unittest.main()
