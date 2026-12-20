"""core/reset_forecast.py: the OpenAI tab's "Tibo reset" line."""
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from smartbar.core import reset_forecast as rf

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
DATA = {
    "lastResetAt": "2026-12-19T21:56:02.000Z",
    "within24h": 11, "within48h": 20.4, "confidence": "medium",
    "timeWindow": {"label": "3 AM - 6 AM", "timezone": "UTC",
                   "startHour": 3, "endHour": 6},
}


class _UtcClock(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(os.environ, {"TZ": "UTC"})
        patch.start()
        time.tzset()
        self.addCleanup(time.tzset)
        self.addCleanup(patch.stop)


class TestDisplay(_UtcClock):
    def test_odds_and_confidence_are_final_text(self):
        shown = rf.display(DATA, NOW, hour24=False)
        self.assertEqual(shown["text"], "Tibo reset: 11% in 24h, 20% in 48h")
        self.assertEqual(shown["confidence"], "Medium confidence")
        self.assertEqual(shown["url"], rf.PAGE_URL)

    def test_detail_names_the_source_last_reset_and_local_window(self):
        detail = rf.display(DATA, NOW, hour24=False)["detail"]
        self.assertIn("Unofficial forecast from tiboreset.com", detail)
        self.assertIn("Last reset 14h ago.", detail)
        self.assertIn("between 3 AM and 6 AM.", detail)
        self.assertIn("between 03:00 and 06:00.",
                      rf.display(DATA, NOW, hour24=True)["detail"])

    def test_old_resets_read_in_days(self):
        data = dict(DATA, lastResetAt="2026-12-15T12:00:00Z")
        self.assertIn("Last reset 5d ago.", rf.display(data, NOW)["detail"])

    def test_missing_confidence_or_window_just_drops_that_part(self):
        data = {"within24h": 5, "within48h": 9}
        shown = rf.display(data, NOW)
        self.assertEqual(shown["confidence"], "")
        self.assertNotIn("Last reset", shown["detail"])
        self.assertNotIn("between", shown["detail"])

    def test_no_line_without_sane_odds(self):
        self.assertIsNone(rf.display({"within24h": 5}, NOW))
        self.assertIsNone(rf.display({"within24h": "x", "within48h": 1}, NOW))
        self.assertIsNone(rf.display({"within24h": 140, "within48h": 1}, NOW))


class TestCurrent(_UtcClock):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.dict(os.environ, {"SMARTBAR_CACHE_DIR": tmp.name})
        patch.start()
        self.addCleanup(patch.stop)
        self.fetch = mock.Mock(return_value=DATA)

    def test_fetches_once_per_ttl(self):
        first = rf.current(NOW, self.fetch)
        self.assertEqual(first["text"], "Tibo reset: 11% in 24h, 20% in 48h")
        rf.current(NOW + rf.TTL - timedelta(minutes=1), self.fetch)
        self.assertEqual(self.fetch.call_count, 1)
        rf.current(NOW + rf.TTL, self.fetch)
        self.assertEqual(self.fetch.call_count, 2)

    def test_a_failed_fetch_keeps_the_last_answer_until_max_age(self):
        rf.current(NOW, self.fetch)
        self.fetch.side_effect = OSError("offline")
        later = NOW + timedelta(hours=2)
        self.assertIsNotNone(rf.current(later, self.fetch))
        # the failure counts as a try: no retry until the next TTL
        rf.current(later + timedelta(minutes=5), self.fetch)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertIsNone(rf.current(NOW + rf.MAX_AGE + timedelta(hours=1),
                                     self.fetch))

    def test_never_fetched_means_no_line(self):
        self.fetch.side_effect = ValueError("bad json")
        self.assertIsNone(rf.current(NOW, self.fetch))

    def test_off_switch_skips_the_network(self):
        with mock.patch.dict(os.environ, {"SMARTBAR_OPENAI_FORECAST": "off"}):
            self.assertIsNone(rf.current(NOW, self.fetch))
        self.fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
