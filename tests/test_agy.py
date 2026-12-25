"""Unit, CLI, and Swift-parity tests for smartbar.core.agy (Antigravity CLI)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from smartbar.core import agy, model, popover_layout, warmup

REPO = Path(__file__).resolve().parent.parent
SWIFT_DIR = REPO / "macos-swift" / "Sources" / "AISmartbar"


def _sample_usage(now: datetime, *, gem_5h_rem=0.89625, gem_wk_rem=0.39395,
                  tp_5h_rem=1.0, tp_wk_rem=1.0) -> str:
    def iso(delta: timedelta) -> str:
        return (now + delta).strftime("%Y-%m-%dT%H:%M:%SZ")

    return json.dumps({
        "conversation_id": "",
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": gem_wk_rem,
                                "reset_time": iso(timedelta(hours=16, minutes=45)),
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": gem_5h_rem,
                                "reset_time": iso(timedelta(minutes=29)),
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": tp_wk_rem,
                                "reset_time": iso(timedelta(days=7)),
                            },
                            {
                                "id": "3p-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": tp_5h_rem,
                                "reset_time": iso(timedelta(hours=5)),
                            },
                        ],
                    },
                ],
            },
        },
    })


class _AgyEnv(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "cache"
        self.cache.mkdir()
        self.env = mock.patch.dict(
            os.environ,
            {"SMARTBAR_CACHE_DIR": str(self.cache),
             "SMARTBAR_AGY": "on",
             "SMARTBAR_AGY_BIN": "",
             "SMARTBAR_AGY_SWITCHER": "off"})
        self.env.start()
        self.addCleanup(self.env.stop)


class TestParsing(unittest.TestCase):
    def test_parse_login_status_extracts_email(self):
        self.assertEqual(
            agy.parse_login_status("Signed in as dev@gmail.com (Google OAuth).\n"),
            "dev@gmail.com")
        self.assertEqual(
            agy.parse_login_status("Signed in as a@corp.io."),
            "a@corp.io")
        self.assertIsNone(agy.parse_login_status("Not signed in."))
        self.assertIsNone(agy.parse_login_status(""))
        self.assertIsNone(
            agy.parse_login_status("Signed in as Gemini API key."))

    def test_parse_usage_converts_remaining_fraction_to_pct_used(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        metrics = agy.parse_usage(_sample_usage(now), now=now)
        self.assertEqual(
            sorted(metrics), ["3p:5h", "3p:7d", "gemini:5h", "gemini:7d"])
        self.assertAlmostEqual(metrics["gemini:5h"]["pct"], 10.4, places=1)
        self.assertAlmostEqual(metrics["gemini:7d"]["pct"], 60.6, places=1)
        self.assertEqual(metrics["3p:5h"]["pct"], 0.0)
        self.assertEqual(metrics["3p:7d"]["pct"], 0.0)
        self.assertEqual(metrics["gemini:5h"]["label"], "Gemini 5h")
        self.assertEqual(metrics["gemini:7d"]["label"], "Gemini 7d")
        self.assertEqual(metrics["3p:5h"]["label"], "Claude 5h")
        self.assertEqual(metrics["3p:7d"]["label"], "Claude 7d")
        self.assertIn("Claude and GPT models (5h)", metrics["3p:5h"]["detail"])
        self.assertIn("Claude Opus 5.5", metrics["3p:5h"]["detail"])
        self.assertIn("Gemini Models (5h)", metrics["gemini:5h"]["detail"])

    def test_parse_usage_zeroes_past_reset_window(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        raw = json.dumps({
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [{
                "name": "Gemini Models",
                "buckets": [{
                    "id": "gemini-5h",
                    "window": "5h",
                    "remaining_fraction": 0.2,
                    "reset_time": "2026-12-12T04:00:00Z",
                }],
            }]}},
        })
        metrics = agy.parse_usage(raw, now=now)
        self.assertEqual(metrics["gemini:5h"]["pct"], 0.0)
        self.assertEqual(metrics["gemini:5h"]["resets_at"], "")

    def test_parse_usage_rejects_error_status_or_bad_json(self):
        with self.assertRaises(agy._ProbeError):
            agy.parse_usage("not json")
        with self.assertRaises(agy._ProbeError):
            agy.parse_usage(json.dumps({"status": "ERROR"}))
        with self.assertRaises(agy._ProbeError):
            agy.parse_usage(json.dumps({"status": "SUCCESS", "command": {}}))


    NOW = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)

    def _changed(self, change) -> str:
        """The sample answer after change(groups)."""
        body = json.loads(_sample_usage(self.NOW))
        change(body["command"]["data"]["groups"])
        return json.dumps(body)

    def _error(self, text) -> str:
        with self.assertRaises(agy._ProbeError) as caught:
            agy.parse_usage(text, now=self.NOW)
        return str(caught.exception)

    def test_an_answer_without_windows_is_an_error(self):
        for change in (lambda groups: groups.clear(),
                       lambda groups: [g.update(buckets=None) for g in groups],
                       lambda groups: [b.pop("remaining_fraction")
                                       for g in groups for b in g["buckets"]]):
            self.assertEqual(self._error(self._changed(change)),
                             "no quota windows")

    def test_a_bucket_without_a_fraction_is_left_out(self):
        text = self._changed(
            lambda groups: groups[0]["buckets"][0].pop("remaining_fraction"))
        self.assertEqual(sorted(agy.parse_usage(text, now=self.NOW)),
                         ["3p:5h", "3p:7d", "gemini:5h"])

    def test_two_buckets_on_one_row_keep_the_fuller_one(self):
        extra = {"id": "gemini-extra-5h", "window": "5h",
                 "reset_time": "2026-12-12T09:00:00Z"}
        for where in (0, 1):
            for left, pct, resets in (
                    (0.05, 95.0, "2026-12-12T09:00:00Z"),
                    (1.0, 10.4, "2026-12-12T05:29:00Z")):
                bucket = dict(extra, remaining_fraction=left)
                text = self._changed(lambda groups: groups.insert(
                    where, {"name": "Gemini Extra", "buckets": [bucket]}))
                window = agy.parse_usage(text, now=self.NOW)["gemini:5h"]
                self.assertEqual((window["pct"], window["resets_at"]),
                                 (pct, resets))

    def test_a_disabled_bucket_is_left_out(self):
        text = self._changed(lambda groups: groups[0]["buckets"][1].update(
            disabled=True, remaining_fraction=0))
        self.assertNotIn("gemini:5h", agy.parse_usage(text, now=self.NOW))
        text = self._changed(
            lambda groups: groups[0]["buckets"][1].update(disabled=False))
        self.assertIn("gemini:5h", agy.parse_usage(text, now=self.NOW))

    def test_unexpected_types_are_a_probe_error(self):
        for change in (lambda groups: groups[0].update(name=5),
                       lambda groups: groups[0].update(buckets=7),
                       lambda groups: groups[0]["buckets"][0].update(
                           reset_time=1798174497),
                       lambda groups: groups[0]["buckets"][0].update(id=[1])):
            self.assertEqual(self._error(self._changed(change)),
                             "unexpected agy usage output")
        self.assertEqual(
            self._error(json.dumps({"status": "SUCCESS", "command": "usage"})),
            "unexpected agy usage output")

    def test_agys_own_error_text_is_shown(self):
        said = "Could not load quota summary:\n verify your account"
        shown = "Could not load quota summary: verify your account"
        body = json.dumps({"status": "ERROR", "error": said, "num_turns": 0})
        self.assertEqual(self._error(body), shown)

        def fetch(rc, stdout, stderr=""):
            with mock.patch.object(agy, "_run", return_value=mock.Mock(
                    returncode=rc, stdout=stdout, stderr=stderr)), \
                    self.assertRaises(agy._ProbeError) as caught:
                agy.fetch_usage("/bin/agy", now=self.NOW)
            return str(caught.exception)

        self.assertEqual(fetch(3, body), shown)
        self.assertEqual(fetch(3, json.dumps({"status": "ERROR"})),
                         "agy usage failed (rc=3)")
        self.assertEqual(fetch(3, "", "no route to host"),
                         "agy usage failed (rc=3): no route to host")
        self.assertLessEqual(
            len(fetch(3, json.dumps({"error": "x" * 900}))), 160)


class TestSyncAndRegistry(_AgyEnv):
    def test_kill_switch_hides_accounts_and_skips_binary(self):
        with mock.patch.dict(os.environ, {"SMARTBAR_AGY": "off"}), \
             mock.patch.object(agy, "_binary") as probe:
            self.assertEqual(agy.accounts(fresh=True), [])
        probe.assert_not_called()

    def test_sync_orders_metrics_and_caches_until_poll_interval(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", return_value="a@x.com") as m_login, \
             mock.patch.object(agy, "fetch_usage",
                               return_value=agy.parse_usage(_sample_usage(now), now=now)) as m_usage:
            accts = agy.accounts(now=now, fresh=False)
            self.assertEqual(len(accts), 1)
            self.assertEqual(accts[0].email, "a@x.com")
            self.assertEqual(accts[0].provider, "agy")
            self.assertTrue(accts[0].active)
            self.assertEqual(
                [m.key for m in accts[0].metrics],
                ["gemini:5h", "gemini:7d", "3p:5h", "3p:7d"])
            # Within poll interval: cached, no second CLI call.
            accts_cached = agy.accounts(now=now + timedelta(seconds=60), fresh=False)
            self.assertEqual(len(accts_cached), 1)
            # One poll reads the login before and after the usage.
            self.assertEqual(m_login.call_count, 2)
            self.assertEqual(m_usage.call_count, 1)
            # Past poll interval: re-polled.
            agy.accounts(now=now + timedelta(seconds=200), fresh=False)
            self.assertEqual(m_login.call_count, 4)
            self.assertEqual(m_usage.call_count, 2)

    def test_transient_probe_error_preserves_last_good_cache(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", return_value="a@x.com"), \
             mock.patch.object(agy, "fetch_usage",
                               return_value=agy.parse_usage(_sample_usage(now), now=now)):
            agy.accounts(now=now, fresh=True)
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", side_effect=agy._ProbeError("offline")):
            accts = agy.accounts(now=now + timedelta(minutes=10), fresh=True)
        self.assertEqual(len(accts), 1)
        self.assertEqual(accts[0].email, "a@x.com")
        self.assertTrue(accts[0].active)

    def test_sign_out_remembers_account_and_allows_removal(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", return_value="a@x.com"), \
             mock.patch.object(agy, "fetch_usage",
                               return_value=agy.parse_usage(_sample_usage(now), now=now)):
            agy.accounts(now=now, fresh=True)
        # Active account cannot be removed.
        with self.assertRaises(ValueError):
            agy.remove_account("a@x.com")
        # Sign out -> remembered read-only card.
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", return_value=None):
            accts = agy.accounts(now=now + timedelta(minutes=1), fresh=True)
        self.assertEqual(len(accts), 1)
        self.assertFalse(accts[0].active)
        self.assertEqual(accts[0].status, "signed_out")
        # Now removable.
        agy.remove_account("a@x.com")
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", return_value=None):
            self.assertEqual(agy.accounts(now=now + timedelta(minutes=2), fresh=True), [])

    def test_payload_is_display_ready(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", return_value="a@x.com"), \
             mock.patch.object(agy, "fetch_usage",
                               return_value=agy.parse_usage(_sample_usage(now), now=now)):
            body = agy.payload(now=now)
        self.assertEqual(len(body["accounts"]), 1)
        acct = body["accounts"][0]
        self.assertEqual(acct["email"], "a@x.com")
        self.assertTrue(acct["active"])
        self.assertEqual(acct["status"], "ok")
        self.assertEqual(acct["metrics"][0]["key"], "gemini:5h")
        self.assertAlmostEqual(acct["metrics"][0]["pct"], 10.4, places=1)
        self.assertTrue(acct["metrics"][0]["resetsAt"].endswith("Z"))
        self.assertEqual(acct["savedResetsText"], "")
        self.assertEqual(body["updatedAt"], acct["updatedAt"])
        self.assertTrue(body["updatedAt"].endswith("Z"))
        self.assertFalse(body["stale"])
        self.assertEqual(body["error"], "")

    def test_payload_reports_stale_and_error_when_probe_fails_with_cache(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", return_value="a@x.com"), \
             mock.patch.object(agy, "fetch_usage",
                               return_value=agy.parse_usage(_sample_usage(now), now=now)):
            good = agy.payload(now=now)
        self.assertFalse(good["stale"])
        self.assertEqual(good["error"], "")
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login",
                               side_effect=agy._ProbeError("agy timed out")):
            stale = agy.payload(now=now + timedelta(minutes=10))
        self.assertEqual(len(stale["accounts"]), 1)
        self.assertEqual(stale["updatedAt"], good["updatedAt"])
        self.assertTrue(stale["stale"])
        self.assertIn("agy timed out", stale["error"])

    def _poll(self, now, login, usage=0.5, fresh=True):
        """One poll; `login` and `usage` are a value or a side_effect."""
        def spec(value):
            return ({"side_effect": value} if callable(value)
                    or isinstance(value, (list, Exception))
                    else {"return_value": value})
        if isinstance(usage, float):
            usage = agy.parse_usage(_sample_usage(now, gem_5h_rem=1 - usage),
                                    now=now)
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", **spec(login)), \
             mock.patch.object(agy, "fetch_usage", **spec(usage)):
            return agy.accounts(now=now, fresh=fresh)

    def _five_hour(self, email):
        entry = agy._load_registry()["accounts"][email]
        return (entry.get("metrics") or {}).get("gemini:5h", {}).get("pct")

    def test_usage_read_beside_a_login_change_is_read_again(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        window = agy.parse_usage(_sample_usage(now), now=now)
        old, new = ({"gemini:5h": dict(window["gemini:5h"], pct=pct)}
                    for pct in (95.0, 10.0))
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", return_value="a@x.com"), \
             mock.patch.object(agy, "fetch_usage", return_value=old):
            agy.accounts(now=now, fresh=True)
        # The first usage had read a@x.com's login before b@x.com signed in.
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", return_value="b@x.com"), \
             mock.patch.object(agy, "fetch_usage", side_effect=[old, new]):
            accts = agy.accounts(now=now + timedelta(minutes=5), fresh=True)
        self.assertEqual([(a.email, a.active, a.metrics[0].pct) for a in accts],
                         [("b@x.com", True, 10.0), ("a@x.com", False, 95.0)])

    def test_an_api_key_signs_the_account_out(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", return_value="a@x.com"), \
             mock.patch.object(agy, "fetch_usage", return_value=agy.parse_usage(
                 _sample_usage(now), now=now)):
            agy.accounts(now=now, fresh=True)

        def run(_binary, _args, _timeout):
            return subprocess.CompletedProcess(
                [], 0, "Signed in as Gemini API key.\n", "")
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "_run", side_effect=run):
            self.assertIsNone(agy.login())
            account, = agy.accounts(now=now + timedelta(minutes=5), fresh=True)
        self.assertEqual((account.active, account.status), (False, "signed_out"))
        self.assertEqual(agy.last_error(), "")
        agy.remove_account("a@x.com")

    def test_a_login_change_during_the_poll_drops_the_usage(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        self._poll(now, "a@x.com", 0.1)
        later = now + timedelta(minutes=5)
        accts = self._poll(later, ["a@x.com", "b@x.com"], 0.95)
        self.assertEqual([(a.email, a.active) for a in accts],
                         [("b@x.com", True), ("a@x.com", False)])
        self.assertEqual(self._five_hour("a@x.com"), 10.0)
        self.assertIsNone(self._five_hour("b@x.com"))
        # The next routine poll does not wait for the interval.
        self._poll(later + timedelta(seconds=5), "b@x.com", 0.95, fresh=False)
        self.assertEqual(self._five_hour("b@x.com"), 95.0)

    def test_a_first_login_that_changes_during_the_poll_is_dropped_too(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        self._poll(now, ["a@x.com", "b@x.com"], 0.95)
        reg = agy._load_registry()
        self.assertEqual(reg["active"], "b@x.com")
        self.assertEqual(reg["accounts"], {"b@x.com": {
            "lastSeen": "2026-12-12T05:00:00Z"}})

    def test_usage_is_dropped_when_the_second_login_check_fails(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        self._poll(now, "a@x.com", 0.1)
        self._poll(now + timedelta(minutes=5),
                   ["a@x.com", agy._ProbeError("offline")], 0.95)
        self.assertEqual(self._five_hour("a@x.com"), 10.0)
        self.assertEqual(agy.last_error(), "offline")

    def test_a_slow_poll_does_not_overwrite_a_later_one(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        self._poll(now, "a@x.com", 0.1)
        slow = now + timedelta(minutes=5)

        def usage(*_args, **_kw):
            # A later poll starts and ends while this one still waits.
            reg = agy._load_registry()
            reg["accounts"]["a@x.com"]["metrics"]["gemini:5h"]["pct"] = 40.0
            reg["lastPolledAt"] = agy._iso(slow.timestamp() + 10)
            agy._save_registry(reg)
            return agy.parse_usage(_sample_usage(slow, gem_5h_rem=0.8), now=slow)

        accts = self._poll(slow, "a@x.com", usage)
        self.assertEqual(self._five_hour("a@x.com"), 40.0)
        self.assertEqual(accts[0].metrics[0].pct, 40.0)

    def test_a_slow_poll_does_not_undo_a_switch(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        self._poll(now, "b@x.com", 0.2)
        self._poll(now + timedelta(minutes=5), "a@x.com", 0.1)
        slow = now + timedelta(minutes=10)
        logins = []

        def login(*_args):
            logins.append(1)
            if len(logins) == 2:        # after the last look at the login
                with mock.patch.object(agy, "switcher_binary",
                                       return_value="/mock/sw"), \
                     mock.patch.object(agy, "_run", return_value=mock.Mock(
                         returncode=0, stdout="", stderr="")):
                    agy.switch_account("b@x.com")
            return "a@x.com"

        accts = self._poll(slow, login, 0.3)
        self.assertEqual([(a.email, a.active) for a in accts],
                         [("b@x.com", True), ("a@x.com", False)])
        self.assertNotIn("lastPolledAt", agy._load_registry())

    def test_a_clock_set_back_does_not_block_a_fresh_poll(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        self._poll(now, "a@x.com", 0.1)
        self._poll(now - timedelta(hours=1), "a@x.com", 0.6)
        self.assertEqual(self._five_hour("a@x.com"), 60.0)

    def test_an_answer_without_windows_marks_the_old_numbers_stale(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        self._poll(now, "a@x.com", 0.95)
        empty = json.loads(_sample_usage(now))
        empty["command"]["data"]["groups"] = []
        with mock.patch.object(agy, "_binary", return_value="/bin/agy"), \
             mock.patch.object(agy, "login", return_value="a@x.com"), \
             mock.patch.object(agy, "_run", return_value=mock.Mock(
                 returncode=0, stdout=json.dumps(empty), stderr="")):
            body = agy.payload(now=now + timedelta(minutes=10))
        self.assertEqual((body["stale"], body["error"]),
                         (True, "no quota windows"))
        self.assertEqual(body["accounts"][0]["updatedAt"], "2026-12-12T05:00:00Z")

    def test_a_5h_window_that_has_not_started_shows_no_reset_time(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)

        def resets(minutes, **kw):
            with mock.patch.object(agy, "_binary", return_value="/bin/agy"):
                return {m.key: m.resets_at for m in agy.accounts(
                    now + timedelta(minutes=minutes), **kw)[0].metrics}

        self._poll(now, "a@x.com", 0.1)     # Gemini in use, Claude idle
        raw = "2026-12-12T10:00:00Z"
        for minutes in (0, 2.9):            # also between two polls
            shown = resets(minutes)
            self.assertEqual(shown["3p:5h"], "")
            self.assertNotEqual(shown["gemini:5h"], "")
            self.assertNotEqual(shown["3p:7d"], "")
            self.assertEqual(resets(minutes, raw_resets=True)["3p:5h"], raw)
        self.assertEqual(agy._load_registry()["accounts"]["a@x.com"]
                         ["metrics"]["3p:5h"]["resets_at"], raw)

    def test_the_warmup_rule_decides_as_before_on_the_raw_reset_time(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        self._poll(now, "a@x.com", 0.1)
        for minutes, idle in ((0, True), (2.9, False)):
            at = now + timedelta(minutes=minutes)
            with mock.patch.object(agy, "_binary", return_value="/bin/agy"):
                account = agy.accounts(at, raw_resets=True)[0]
            self.assertEqual(warmup.agy_window_idle(account, "3p", at), idle)
            self.assertFalse(warmup.agy_window_idle(account, "gemini", at))

    def test_a_running_window_at_zero_percent_keeps_its_countdown(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        usage = agy.parse_usage(_sample_usage(now, gem_5h_rem=1.0), now=now)
        accts = self._poll(now, "a@x.com", usage)     # resets in 29 minutes
        self.assertEqual(accts[0].metrics[0].resets_at, "2026-12-12T05:29:00Z")

    def test_a_missing_agy_marks_the_remembered_accounts_stale(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        with mock.patch.object(agy, "_binary", return_value=None):
            body = agy.payload(now=now)
            self.assertEqual((body["accounts"], body["stale"], body["error"]),
                             ([], False, ""))
            self._poll(now, "a@x.com", 0.1)
        with mock.patch.object(agy, "_binary", return_value=None):
            body = agy.payload(now=now + timedelta(minutes=5))
        self.assertEqual(len(body["accounts"]), 1)
        self.assertTrue(body["stale"])
        self.assertEqual(body["error"], "agy not found")

    def test_an_older_or_newer_registry_file_still_loads(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        agy._save_registry({"accounts": {"a@x.com": {}, "b@x.com": {
            "metrics": {"gemini:5h": {}}, "someday": [1]}}, "schema": 9})
        accts = self._poll(now, "a@x.com", 0.1)
        self.assertEqual([a.email for a in accts], ["a@x.com", "b@x.com"])
        self.assertEqual(agy._load_registry()["schema"], 9)

    def test_payload_marks_disabled_when_smartbar_agy_is_off(self):
        with mock.patch.dict(os.environ, {"SMARTBAR_AGY": "off"}):
            body = agy.payload()
        self.assertTrue(body.get("disabled"))
        self.assertEqual(body["accounts"], [])


class TestAgyLayout(unittest.TestCase):
    def test_agy_tab_renders_and_card_has_no_switch_hit(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        snap = model.Snapshot(
            accounts=[model.Account(number=1, email="c@x.com", active=True)],
            agy=[model.Account(
                number=1, email="g@x.com", active=False, ok=False,
                status="signed_out", provider="agy", metrics=[
                    model.Metric(key="gemini:5h", label="Gemini 5h",
                                 short="G 5h", pct=20.0,
                                 resets_at="2026-12-12T08:00:00Z")])],
        )
        layout = popover_layout.build(snap, provider="agy", now=now)
        hit_names = {h.name for h in layout.hits}
        self.assertIn("tab:claude", hit_names)
        self.assertIn("tab:agy", hit_names)
        self.assertFalse(any(n.startswith("switch:") for n in hit_names))
        self.assertIn("card:agy:g@x.com", hit_names)

    def test_agy_tab_shows_updated_timestamp_and_stale_tooltip(self):
        now = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)
        agy_stamp = "2026-12-12T04:55:00Z"
        claude_stamp = "2026-12-12T03:00:00Z"
        snap = model.Snapshot(
            accounts=[model.Account(number=1, email="c@x.com", active=True)],
            fetched_at=claude_stamp,
            agy=[model.Account(
                number=1, email="g@x.com", active=True, ok=True,
                status="ok", provider="agy", fetched_at=agy_stamp, metrics=[
                    model.Metric(key="gemini:5h", label="Gemini 5h",
                                 short="G 5h", pct=20.0,
                                 resets_at="2026-12-12T08:00:00Z")])],
            agy_error="agy timed out",
        )
        layout = popover_layout.build(
            snap, provider="agy", now=now, fetched_at=claude_stamp,
            stale=False, agy_stale=True, agy_stale_reason="agy timed out")
        labels = [s.text for s in layout.shapes if hasattr(s, "text")]
        expected_updated = popover_layout.updated_label(agy_stamp, now)
        self.assertIn(expected_updated, labels)
        self.assertIn("stale", labels)
        stale_hit = next(h for h in layout.hits if h.name == "stale")
        self.assertEqual(stale_hit.tooltip, "agy timed out")

        # Claude tab keeps its own freshness/stale state, unaffected by AGY.
        claude_layout = popover_layout.build(
            snap, provider="claude", now=now, fetched_at=claude_stamp,
            stale=False, agy_stale=True, agy_stale_reason="agy timed out")
        claude_labels = [s.text for s in claude_layout.shapes
                         if hasattr(s, "text")]
        self.assertIn(popover_layout.updated_label(claude_stamp, now),
                      claude_labels)
        self.assertNotIn("stale", claude_labels)

    def test_switchable_agy_card_renders_make_active_button(self):
        now = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)
        active = model.Account(number=1, email="a@x.com", active=True, ok=True,
                               status="ok", provider="agy", metrics=[])
        other = model.Account(number=2, email="b@x.com", active=False, ok=True,
                              status="ok", provider="agy", switchable=True,
                              metrics=[])
        snap = model.Snapshot(agy=[active, other])
        layout = popover_layout.build(snap, provider="agy", now=now)
        labels = [s.text for s in layout.shapes if hasattr(s, "text")]
        hit_names = {h.name for h in layout.hits}
        self.assertIn("Make Active", labels)
        self.assertIn("switch:agy:b@x.com", hit_names)
        switch_hit = next(h for h in layout.hits if h.name == "switch:agy:b@x.com")
        self.assertEqual(switch_hit.tooltip, "Switch agy to b@x.com")


class TestAgySwitcher(_AgyEnv):
    def test_parse_switcher_list_accepts_object_or_array(self):
        obj = json.dumps({"accounts": [
            {"email": "a@x.com", "active": True, "plan": "Ultra"},
            {"email": "b@x.com", "active": False, "plan": "Pro"},
        ]})
        parsed = agy.parse_switcher_list(obj)
        self.assertEqual([r["email"] for r in parsed], ["a@x.com", "b@x.com"])
        self.assertEqual(parsed[0]["plan"], "Ultra")
        self.assertTrue(parsed[1]["switchable"])

        arr = json.dumps([{"email": "c@x.com", "active": False, "switchable": False}])
        parsed_arr = agy.parse_switcher_list(arr)
        self.assertEqual(parsed_arr[0]["email"], "c@x.com")
        self.assertFalse(parsed_arr[0]["switchable"])

    def test_accounts_merges_switcher_roster_with_cached_usage(self):
        now = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)
        sample = _sample_usage(now)
        sw_json = json.dumps({"accounts": [
            {"email": "a@x.com", "active": True, "plan": "Ultra"},
            {"email": "b@x.com", "active": False, "plan": "Pro"},
        ]})
        with mock.patch.object(agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(agy, "switcher_binary", return_value="/mock/sw"), \
             mock.patch.object(agy, "login", return_value="a@x.com"), \
             mock.patch.object(agy, "fetch_usage",
                               return_value=agy.parse_usage(sample, now=now)), \
             mock.patch.object(agy, "_run",
                               return_value=mock.Mock(returncode=0, stdout=sw_json, stderr="")):
            accts = agy.accounts(now, fresh=True)
        self.assertEqual([a.email for a in accts], ["a@x.com", "b@x.com"])
        self.assertTrue(accts[0].active)
        self.assertFalse(accts[0].switchable)
        self.assertEqual(accts[0].plan, "Ultra")
        self.assertEqual(len(accts[0].metrics), 4)
        self.assertFalse(accts[1].active)
        self.assertTrue(accts[1].switchable)
        self.assertEqual(accts[1].plan, "Pro")

    def _with_switcher(self, now, login, sw_active):
        """accounts() with a@x.com and b@x.com in the switcher's list."""
        listed = json.dumps([{"email": e, "active": e == sw_active}
                             for e in ("a@x.com", "b@x.com")])
        with mock.patch.object(agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(agy, "switcher_binary", return_value="/mock/sw"), \
             mock.patch.object(agy, "login", side_effect=login), \
             mock.patch.object(agy, "fetch_usage", return_value={}), \
             mock.patch.object(agy, "_run", return_value=mock.Mock(
                 returncode=0, stdout=listed, stderr="")):
            return [(a.email, a.active, a.switchable)
                    for a in agy.accounts(now, fresh=True)]

    def test_the_live_login_wins_over_the_switchers_list(self):
        now = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(
            self._with_switcher(now, lambda *_: "b@x.com", "a@x.com"),
            [("b@x.com", True, False), ("a@x.com", False, True)])
        # A login the switcher does not know is still the active one.
        self.assertEqual(
            self._with_switcher(now, lambda *_: "c@x.com", "a@x.com")[0],
            ("c@x.com", True, False))

    def test_the_switchers_flag_counts_when_the_login_is_unknown(self):
        now = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)
        self._with_switcher(now, lambda *_: "a@x.com", "a@x.com")
        self.assertEqual(
            self._with_switcher(now + timedelta(minutes=5),
                                agy._ProbeError("offline"), "b@x.com")[0],
            ("b@x.com", True, False))
        self.assertEqual(
            self._with_switcher(now + timedelta(minutes=9),
                                lambda *_: None, "b@x.com")[0],
            ("b@x.com", True, False))

    def _remove(self, email, *, login, listed, refuses=""):
        """Remove through a switcher; returns the switcher calls."""
        agy._save_registry({"active": "a@x.com", "accounts": {
            "a@x.com": {}, "b@x.com": {}, "c@x.com": {}}})
        calls = []

        def run(_binary, args, _timeout):
            calls.append(args[0])
            if args[0] == "list":
                if isinstance(listed, Exception):
                    raise listed
                return mock.Mock(returncode=0, stdout=json.dumps(listed), stderr="")
            return mock.Mock(returncode=1 if refuses else 0, stdout="",
                             stderr=refuses)

        with mock.patch.object(agy, "switcher_binary", return_value="/mock/sw"), \
             mock.patch.object(agy, "login", side_effect=login), \
             mock.patch.object(agy, "_run", side_effect=run):
            try:
                agy.remove_account(email)
            except ValueError as exc:
                return calls, str(exc)
        return calls, ""

    def test_remove_refuses_the_account_that_is_live_right_now(self):
        # The registry still says a@x.com: the sign-in happened outside.
        rows = [{"email": "b@x.com", "active": False}]
        calls, error = self._remove("b@x.com", login=lambda: "B@x.com",
                                    listed=rows)
        self.assertNotIn("remove", calls)
        self.assertIn("live agy login", error)
        rows = [{"email": "b@x.com", "active": True}]
        calls, error = self._remove("b@x.com", login=lambda: None, listed=rows)
        self.assertNotIn("remove", calls)
        self.assertIn("live agy login", error)
        self.assertIn("b@x.com", agy._load_registry()["accounts"])

    def test_remove_refuses_when_the_live_login_cannot_be_checked(self):
        rows = [{"email": "a@x.com", "active": True}]
        for login, listed in ((agy._ProbeError("offline"), rows),
                              (lambda: "a@x.com", agy._ProbeError("offline"))):
            calls, error = self._remove("b@x.com", login=login, listed=listed)
            self.assertNotIn("remove", calls)
            self.assertIn("offline", error)
            self.assertIn("b@x.com", agy._load_registry()["accounts"])

    def test_a_refused_remove_keeps_the_card_and_says_why(self):
        calls, error = self._remove(
            "b@x.com", login=lambda: "a@x.com", listed=[{"email": "b@x.com"}],
            refuses="keychain locked\n")
        self.assertEqual((calls, error), (["list", "remove"], "keychain locked"))
        self.assertIn("b@x.com", agy._load_registry()["accounts"])

    def test_a_card_the_switcher_never_saved_can_still_go(self):
        calls, error = self._remove(
            "c@x.com", login=lambda: "a@x.com", listed=[{"email": "b@x.com"}],
            refuses="unknown account")
        self.assertEqual((calls, error), (["list"], ""))
        self.assertNotIn("c@x.com", agy._load_registry()["accounts"])

    def test_remove_of_another_account_still_reaches_the_switcher(self):
        calls, error = self._remove(
            "b@x.com", login=lambda: "a@x.com",
            listed=[{"email": "a@x.com", "active": True}, {"email": "b@x.com"}])
        self.assertEqual((calls, error), (["list", "remove"], ""))
        self.assertNotIn("b@x.com", agy._load_registry()["accounts"])

    def test_switch_account_requires_switcher(self):
        with mock.patch.dict(os.environ, {"SMARTBAR_AGY_SWITCHER": "off"}):
            ok, err = agy.switch_account("b@x.com")
        self.assertFalse(ok)
        self.assertIn("SMARTBAR_AGY_SWITCHER", err)

    def test_switcher_binary_config_file_auto_discovery_and_off(self):
        cfg_bin = Path(self.tmp.name) / "my-switcher"
        cfg_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        cfg_bin.chmod(cfg_bin.stat().st_mode | stat.S_IXUSR)
        Path(agy._switcher_config_path()).write_text(
            json.dumps({"path": str(cfg_bin)}), encoding="utf-8")

        with mock.patch.dict(os.environ, {"SMARTBAR_AGY_SWITCHER": ""}, clear=False):
            self.assertEqual(agy.switcher_info(), (str(cfg_bin), "config"))

        Path(agy._switcher_config_path()).unlink()
        with mock.patch.dict(os.environ, {"SMARTBAR_AGY_SWITCHER": ""}, clear=False), \
             mock.patch.object(agy.shutil, "which",
                               side_effect=lambda name: "/usr/local/bin/agy-swap"
                               if name == "agy-swap" else None):
            self.assertEqual(agy.switcher_info(), ("/usr/local/bin/agy-swap", "auto"))

        with mock.patch.dict(os.environ, {"SMARTBAR_AGY_SWITCHER": "off"}, clear=False), \
             mock.patch.object(agy.shutil, "which",
                               return_value="/usr/local/bin/agy-swap"):
            self.assertEqual(agy.switcher_info(), (None, ""))

    def test_switch_account_invokes_switcher_and_invalidates_poll(self):
        now = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)
        agy._save_registry({
            "active": "a@x.com",
            "lastPolledAt": now.isoformat().replace("+00:00", "Z"),
            "accounts": {"a@x.com": {}, "b@x.com": {}},
        })
        seen = []

        def fake_run(binary, args, timeout):
            seen.append((binary, args))
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(agy, "switcher_binary", return_value="/mock/sw"), \
             mock.patch.object(agy, "_run", side_effect=fake_run):
            ok, err = agy.switch_account("b@x.com")
        self.assertTrue(ok, err)
        self.assertEqual(seen, [("/mock/sw", ["switch", "b@x.com"])])
        reg = agy._load_registry()
        self.assertNotIn("lastPolledAt", reg)
        self.assertEqual(reg["active"], "b@x.com")


@unittest.skipIf(os.name == "nt", "POSIX mock script test")
class TestAgyCli(_AgyEnv):
    def test_agy_json_cli_end_to_end(self):
        now = datetime.now(timezone.utc)
        usage_json = _sample_usage(now)
        mock_agy = Path(self.tmp.name) / "mock-agy"
        mock_agy.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "login" ]; then\n'
            '  echo "Signed in as mock@example.com (Google OAuth)."\n'
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "usage" ]; then\n'
            f"  printf '%s\\n' '{usage_json}'\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8")
        mock_agy.chmod(mock_agy.stat().st_mode | stat.S_IXUSR)
        env = dict(os.environ, SMARTBAR_AGY_BIN=str(mock_agy))
        proc = subprocess.run(
            [sys.executable, str(REPO / "bin" / "ai-smartbar"),
             "--agy", "--json"],
            capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = json.loads(proc.stdout)
        self.assertEqual(body["accounts"][0]["email"], "mock@example.com")
        self.assertEqual(len(body["accounts"][0]["metrics"]), 4)
        self.assertFalse(body["accounts"][0]["switchable"])

    def test_switch_agy_cli_end_to_end(self):
        mock_sw = Path(self.tmp.name) / "mock-switcher"
        mock_sw.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "switch" ] && [ "$2" = "b@example.com" ]; then\n'
            "  exit 0\n"
            "fi\n"
            'echo "unknown account" >&2\n'
            "exit 1\n",
            encoding="utf-8")
        mock_sw.chmod(mock_sw.stat().st_mode | stat.S_IXUSR)
        env = dict(os.environ, SMARTBAR_AGY_SWITCHER=str(mock_sw))
        ok_proc = subprocess.run(
            [sys.executable, str(REPO / "bin" / "ai-smartbar"),
             "--switch-agy", "b@example.com"],
            capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        self.assertEqual(json.loads(ok_proc.stdout), {"ok": True, "error": ""})

        bad_proc = subprocess.run(
            [sys.executable, str(REPO / "bin" / "ai-smartbar"),
             "--switch-agy", "missing@example.com"],
            capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(bad_proc.returncode, 1)
        body = json.loads(bad_proc.stdout)
        self.assertFalse(body["ok"])
        self.assertIn("unknown account", body["error"])


class TestAgyParity(unittest.TestCase):
    """Pin the AGY decisions that exist in both languages."""

    @classmethod
    def setUpClass(cls):
        if not SWIFT_DIR.exists():
            raise unittest.SkipTest("macos-swift/ is not in this checkout")
        cls.status = (SWIFT_DIR / "AgyStatus.swift").read_text(encoding="utf-8")
        cls.card = (SWIFT_DIR / "AccountCardView.swift").read_text(encoding="utf-8")
        cls.popover = (SWIFT_DIR / "PopoverView.swift").read_text(encoding="utf-8")
        cls.all_swift = "".join(
            p.read_text(encoding="utf-8") for p in sorted(SWIFT_DIR.glob("*.swift")))

    def test_swift_maps_nothing(self):
        for marker in ("remaining_fraction", "gemini-weekly", "3p-weekly",
                       "SMARTBAR_AGY", "Signed in as"):
            self.assertNotIn(marker, self.all_swift,
                             f"agy policy leaked into Swift: {marker}")

    def test_swift_refresh_cadence_is_pinned(self):
        self.assertIn("refreshInterval: TimeInterval = 180", self.status)

    def test_swift_agy_status_tracks_freshness_stale_busy_and_alerts(self):
        for marker in ("isRefreshing", "isStale", "dataDate", "GeminiAlertTracker",
                       "switchInFlight", "switchError", "func switchTo"):
            self.assertIn(marker, self.status)

    def test_swift_popover_surfaces_agy_header_state(self):
        for marker in ("agy.dataDate", "agy.isStale", "agy.isRefreshing",
                       "agy.switchError", "agy.switchInFlight", "agy.switchTo"):
            self.assertIn(marker, self.popover)

    def test_swift_card_guards_cross_provider_lookups(self):
        self.assertIn('account.provider == "claude" ? claudeDevices : 0', self.card)
        self.assertIn('account.provider == "claude" ? claudePlan : account.plan', self.card)

    def test_every_python_ui_stamps_agy_accounts_through_the_controller(self):
        ctrl = (REPO / "smartbar/core/tray_controller.py").read_text(encoding="utf-8")
        self.assertIn("agy.accounts", ctrl)
        self.assertIn("agy.last_error", ctrl)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
