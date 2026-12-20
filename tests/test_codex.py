"""OpenAI/Codex provider semantics: claims, rate limits, registry, parity.

Everything reads fixture files under a tmp SMARTBAR_CODEX_HOME — the suite
never touches the real ~/.codex and never handles real tokens.
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from smartbar.core import codex


def _b64(obj) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(obj).encode())
    return raw.decode().rstrip("=")


def _jwt(claims) -> str:
    """A structurally valid JWT with a junk signature — claims only."""
    return f"{_b64({'alg': 'RS256'})}.{_b64(claims)}.junksig"


def _write_auth(home: Path, email="a@x.com", plan="pro", mode="chatgpt"):
    claims = {"email": email,
              "https://api.openai.com/auth": {"chatgpt_plan_type": plan}}
    body = {"auth_mode": mode, "tokens": {"id_token": _jwt(claims)}}
    (home / "auth.json").write_text(json.dumps(body))


class TestPlanLabel(unittest.TestCase):
    def test_known_plans_map_to_display_names(self):
        for raw, label in (("free", "Free"), ("plus", "Plus"), ("pro", "Pro"),
                           ("prolite", "Pro Lite"), ("team", "Team"),
                           ("enterprise", "Enterprise"), ("edu", "Edu"),
                           ("business", "Business")):
            self.assertEqual(codex.plan_label(raw), label)

    def test_unknown_plans_title_case_and_empty_means_no_badge(self):
        self.assertEqual(codex.plan_label("plusplus"), "Plusplus")
        self.assertEqual(codex.plan_label(""), "")
        self.assertEqual(codex.plan_label(None), "")


class _CodexHome(unittest.TestCase):
    """Base: tmp codex home + tmp cache (registry), wired through the seams."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "codex"
        self.cache = Path(self.tmp.name) / "cache"
        self.home.mkdir()
        patch = mock.patch.dict(os.environ, {
            "SMARTBAR_CODEX_HOME": str(self.home),
            "SMARTBAR_CACHE_DIR": str(self.cache),
            "SMARTBAR_OPENAI_FORECAST": "off"})
        patch.start()
        self.addCleanup(patch.stop)


class TestLogin(_CodexHome):
    def test_reads_email_and_plan_from_the_claims(self):
        _write_auth(self.home, "duc@x.com", "prolite")
        self.assertEqual(codex.login(), ("duc@x.com", "Pro Lite"))

    def test_apikey_mode_has_no_chatgpt_login(self):
        (self.home / "auth.json").write_text(json.dumps(
            {"auth_mode": "apikey", "OPENAI_API_KEY": "sk-test-not-real"}))
        self.assertIsNone(codex.login())

    def test_missing_or_corrupt_auth_is_none(self):
        self.assertIsNone(codex.login())
        (self.home / "auth.json").write_text("{not json")
        self.assertIsNone(codex.login())
        (self.home / "auth.json").write_text(json.dumps(
            {"tokens": {"id_token": "only.two"}}))
        self.assertIsNone(codex.login())

    def test_kill_switch(self):
        _write_auth(self.home)
        with mock.patch.dict(os.environ, {"SMARTBAR_OPENAI": "off"}):
            self.assertFalse(codex.enabled())
            self.assertEqual(codex.accounts(), [])
        self.assertTrue(codex.enabled())


FUTURE = 4102444800      # 2100-01-01: a reset that has not happened yet
PAST = 1000000           # 1970: a window long since reset


def _win(minutes, pct, resets=FUTURE):
    return {"window_minutes": minutes, "used_percent": pct,
            "resets_at": resets}


def _rl(lid="codex", primary=None, secondary=None, plan_type=None):
    limits = {"limit_id": lid, "primary": primary, "secondary": secondary}
    if plan_type is not None:
        limits["plan_type"] = plan_type
    return limits


def _write_rollout(home: Path, name, events, pad=0):
    path = home / "sessions" / "2026" / "07" / "25" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"junk": "x" * pad})] if pad else []
    for ts, rl in events:
        lines.append(json.dumps({"timestamp": ts, "payload": {
            "type": "token_count", "rate_limits": rl}}))
    path.write_text("\n".join(lines) + "\n")
    return path


class TestRateLimits(_CodexHome):
    def limits(self, cutoff=""):
        return codex.rate_limits(str(self.home), cutoff=cutoff)

    def test_general_windows_map_to_5h_and_7d(self):
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00.000Z",
             _rl(primary=_win(300, 12.5), secondary=_win(10080, 30.0)))])
        metrics, measured = self.limits()
        self.assertEqual(metrics["5h"]["pct"], 12.5)
        self.assertEqual(metrics["7d"]["pct"], 30.0)
        self.assertEqual(metrics["7d"]["label"], "7d")
        self.assertEqual(measured, "2026-07-25T10:00:00.000Z")

    def test_scoped_limit_prefers_its_weekly_window(self):
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z",
             _rl("codex_bengalfox", _win(300, 50.0), _win(10080, 75.0)))])
        metrics, _ = self.limits()
        self.assertEqual(metrics["scoped:Bengalfox"]["pct"], 75.0)
        self.assertEqual(metrics["scoped:Bengalfox"]["label"], "Bengalfox")
        self.assertNotIn("5h", metrics)

    def test_latest_per_window_survives_secondary_omission(self):
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z",
             _rl(primary=_win(300, 10.0), secondary=_win(10080, 20.0))),
            ("2026-07-25T11:00:00Z", _rl(primary=_win(10080, 25.0)))])
        metrics, measured = self.limits()
        self.assertEqual(metrics["5h"]["pct"], 10.0)   # kept from the older event
        self.assertEqual(metrics["7d"]["pct"], 25.0)   # newest wins
        self.assertEqual(measured, "2026-07-25T11:00:00Z")

    def test_expired_window_reads_as_idle_zero(self):
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 85.0, PAST)))])
        metrics, _ = self.limits()
        self.assertEqual(metrics["5h"]["pct"], 0.0)
        self.assertEqual(metrics["5h"]["resets_at"], "")

    def test_live_resets_at_round_trips_into_a_countdown(self):
        from smartbar.core.reset_countdown_format import remaining_text
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 40.0)))])
        metrics, _ = self.limits()
        resets = metrics["5h"]["resets_at"]
        self.assertTrue(resets.endswith("Z"))
        self.assertNotEqual(remaining_text(resets), "")

    def test_tail_of_a_file_bigger_than_the_window_still_parses(self):
        _write_rollout(self.home, "rollout-big.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 33.0)))],
            pad=codex.TAIL_BYTES + 50_000)
        metrics, _ = self.limits()
        self.assertEqual(metrics["5h"]["pct"], 33.0)

    def test_corrupt_lines_and_limitless_events_are_skipped(self):
        path = _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 21.0)))])
        with path.open("a") as handle:
            handle.write("{broken rate_limit json\n")
            handle.write(json.dumps({"timestamp": "2026-07-25T11:00:00Z",
                                     "payload": {"type": "token_count",
                                                 "rate_limits": _rl()}}) + "\n")
        metrics, _ = self.limits()
        self.assertEqual(metrics["5h"]["pct"], 21.0)

    def test_cutoff_excludes_older_events(self):
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 90.0))),
            ("2026-07-25T12:00:00Z", _rl(primary=_win(10080, 15.0)))])
        metrics, measured = self.limits(cutoff="2026-07-25T11:00:00Z")
        self.assertNotIn("5h", metrics)      # earlier login's traffic
        self.assertEqual(metrics["7d"]["pct"], 15.0)
        self.assertEqual(measured, "2026-07-25T12:00:00Z")

    def test_a_zero_minute_window_is_not_a_bogus_1h_row(self):
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z",
             _rl(primary=_win(0, 0.0), secondary=_win(10080, 30.0)))])
        self.assertEqual(sorted(self.limits()[0]), ["7d"])

    def test_mtime_bump_invalidates_the_scan_cache(self):
        path = _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 10.0)))])
        self.assertEqual(self.limits()[0]["5h"]["pct"], 10.0)
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:30:00Z", _rl(primary=_win(300, 60.0)))])
        os.utime(path, (os.stat(path).st_atime, os.stat(path).st_mtime + 5))
        self.assertEqual(self.limits()[0]["5h"]["pct"], 60.0)


class TestPlanFilter(_CodexHome):
    def test_only_foreign_plan_events_read_nothing(self):
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z",
             _rl(primary=_win(43200, 97.0), plan_type="free"))])
        self.assertEqual(codex.rate_limits(str(self.home), plan_type="pro"),
                         ({}, ""))

    def test_events_without_a_plan_are_accepted(self):
        _write_auth(self.home, "a@x.com", "pro")
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 42.0)))])
        self.assertEqual([m.key for m in codex.accounts()[0].metrics], ["5h"])

    def test_raw_plan_types_are_compared_not_badges(self):
        _write_auth(self.home, "a@x.com", "prolite")
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z",
             _rl(primary=_win(300, 42.0), plan_type="prolite"))])
        acct = codex.accounts()[0]
        self.assertEqual(acct.plan, "Pro Lite")
        self.assertEqual([m.key for m in acct.metrics], ["5h"])


class TestAccounts(_CodexHome):
    def test_another_plans_later_event_does_not_reach_the_card(self):
        _write_auth(self.home, "a@x.com", "pro")
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z",
             _rl(secondary=_win(10080, 30.0), plan_type="pro")),
            ("2026-07-25T11:00:00Z",
             _rl(primary=_win(43200, 97.0), plan_type="free"))])
        acct = codex.accounts()[0]
        self.assertEqual([m.key for m in acct.metrics], ["7d"])
        self.assertEqual(codex.payload()["accounts"][0]["updatedAt"],
                         "2026-07-25T10:00:00Z")

    def test_legacy_entry_without_plan_type_drops_its_stored_metrics(self):
        _write_auth(self.home, "a@x.com", "pro")
        self.cache.mkdir()
        stale = {"label": "30d", "short": "30d", "pct": 97.0,
                 "resets_at": "2100-01-01T00:00:00Z"}
        (self.cache / "openai-accounts.json").write_text(json.dumps({
            "active": "a@x.com", "cutoff": "", "accounts": {"a@x.com": {
                "lastSeen": "2026-07-25T09:00:00Z", "plan": "Pro",
                "metrics": {"30d": stale}, "measuredAt": "x"}}}))
        self.assertEqual(codex.accounts()[0].metrics, [])
        reg = json.loads((self.cache / "openai-accounts.json").read_text())
        self.assertEqual(reg["accounts"]["a@x.com"]["planType"], "pro")

    def test_plan_change_on_the_same_email_drops_old_metrics(self):
        _write_auth(self.home, "a@x.com", "plus")
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z",
             _rl(primary=_win(300, 42.0), plan_type="plus"))])
        self.assertEqual([m.key for m in codex.accounts()[0].metrics], ["5h"])
        _write_auth(self.home, "a@x.com", "pro")
        acct = codex.accounts()[0]
        self.assertEqual((acct.plan, acct.metrics), ("Pro", []))

    def test_unchanged_plan_keeps_metrics_after_events_age_out(self):
        _write_auth(self.home, "a@x.com", "pro")
        path = _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 42.0)))])
        codex.accounts()
        path.unlink()
        self.assertEqual([(m.key, m.pct) for m in codex.accounts()[0].metrics],
                         [("5h", 42.0)])

    def _rows_of(self, acct):
        return [(m.key, m.pct) for m in acct.metrics]

    def test_a_partial_scan_keeps_the_stored_windows(self):
        # A busy session can fill a rollout's tail with one limit's events;
        # the weekly bar read earlier must not vanish because of it.
        _write_auth(self.home, "a@x.com", "pro")
        weekly = _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(10080, 84.0)))])
        codex.accounts()
        weekly.unlink()
        _write_rollout(self.home, "rollout-b.jsonl", [
            ("2026-07-25T11:00:00Z", _rl("codex_bengalfox",
                                         primary=_win(10080, 1.0)))])
        self.assertEqual(self._rows_of(codex.accounts()[0]),
                         [("7d", 84.0), ("scoped:Bengalfox", 1.0)])

    def test_an_older_scanned_reading_does_not_replace_a_newer_one(self):
        _write_auth(self.home, "a@x.com", "pro")
        newer = _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T11:00:00Z", _rl(primary=_win(10080, 84.0)))])
        codex.accounts()
        newer.unlink()
        _write_rollout(self.home, "rollout-b.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(10080, 72.0)))])
        self.assertEqual(self._rows_of(codex.accounts()[0]), [("7d", 84.0)])
        self.assertEqual(codex.payload()["accounts"][0]["updatedAt"],
                         "2026-07-25T11:00:00Z")

    def test_a_reset_window_no_longer_reported_is_dropped(self):
        _write_auth(self.home, "a@x.com", "pro")
        old = _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 42.0, PAST)))])
        codex.accounts()
        old.unlink()
        _write_rollout(self.home, "rollout-b.jsonl", [
            ("2026-07-25T11:00:00Z", _rl(primary=_win(10080, 5.0)))])
        self.assertEqual(self._rows_of(codex.accounts()[0]), [("7d", 5.0)])

    def test_a_30_day_window_idle_for_weeks_still_counts(self):
        _write_auth(self.home, "a@x.com", "free")
        path = _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z",
             _rl(primary=_win(43200, 97.0), plan_type="free"))])
        weeks_ago = path.stat().st_mtime - 20 * 86400
        os.utime(path, (weeks_ago, weeks_ago))
        self.assertEqual(self._rows_of(codex.accounts()[0]), [("30d", 97.0)])

    def test_a_half_written_auth_file_keeps_the_last_poll(self):
        # Codex rewrites auth.json in place; a poll landing mid-write must
        # not sign the account out or move the attribution cutoff.
        _write_auth(self.home, "a@x.com", "pro")
        codex.accounts()
        _write_auth(self.home, "b@x.com", "plus")
        codex.accounts()
        path = self.cache / "openai-accounts.json"
        stamp = path.read_text(encoding="utf-8")
        (self.home / "auth.json").write_text('{"auth_mode": "chat')
        accts = codex.accounts()
        self.assertEqual([(a.email, a.active) for a in accts],
                         [("b@x.com", True), ("a@x.com", False)])
        self.assertEqual(path.read_text(encoding="utf-8"), stamp)

    def test_a_poll_does_not_resurrect_an_account_removed_meanwhile(self):
        _write_auth(self.home, "a@x.com", "pro")
        codex.accounts()
        _write_auth(self.home, "b@x.com", "plus")
        codex.accounts()                       # a@x.com is now remembered
        scan = codex.rate_limits

        def remove_during_scan(**kw):
            codex.remove_account("a@x.com")    # the UI's Remove, mid-poll
            return {"5h": {"label": "5h", "short": "5h", "pct": 9.0,
                           "resets_at": "2100-01-01T00:00:00Z",
                           "at": "2026-07-25T10:00:00Z"}}, ""

        with mock.patch.object(codex, "rate_limits", remove_during_scan):
            codex.accounts()
        self.assertIs(codex.rate_limits, scan)
        self.assertEqual([a.email for a in codex.accounts()], ["b@x.com"])

    def test_extra_general_windows_sort_by_duration(self):
        stored = {k: {"label": k, "short": k, "pct": 1.0,
                      "resets_at": "2100-01-01T00:00:00Z"}
                  for k in ("30d", "6h", "1d", "7d", "odd")}
        rows = codex._rows({"metrics": stored}, True,
                           codex.datetime.now(codex.timezone.utc))
        self.assertEqual([r.key for r in rows],
                         ["7d", "6h", "1d", "30d", "odd"])


    def test_cold_start_attributes_existing_history_to_the_live_login(self):
        _write_auth(self.home, "a@x.com", "pro")
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 42.0)))])
        accts = codex.accounts()
        self.assertEqual(len(accts), 1)
        acct = accts[0]
        self.assertEqual((acct.email, acct.plan, acct.active, acct.status,
                          acct.provider),
                         ("a@x.com", "Pro", True, "ok", "openai"))
        self.assertEqual([(m.key, m.pct) for m in acct.metrics],
                         [("5h", 42.0)])

    def test_login_change_freezes_the_predecessor(self):
        _write_auth(self.home, "a@x.com", "pro")
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z",
             _rl(primary=_win(300, 42.0, PAST), secondary=_win(10080, 61.0)))])
        codex.accounts()
        _write_auth(self.home, "b@x.com", "plus")
        accts = codex.accounts()
        self.assertEqual([a.email for a in accts], ["b@x.com", "a@x.com"])
        new, old = accts
        self.assertTrue(new.active)
        # Nothing after the cutoff yet: the new login has no bars.
        self.assertEqual(new.metrics, [])
        self.assertFalse(old.active)
        self.assertEqual(old.status, "signed_out")
        # The frozen card keeps only windows that have not reset since:
        # the expired 5h row is dropped, the still-running 7d row stays.
        self.assertEqual([(m.key, m.pct) for m in old.metrics],
                         [("7d", 61.0)])

    def test_plan_badge_refreshes_from_the_claim(self):
        _write_auth(self.home, "a@x.com", "pro")
        codex.accounts()
        _write_auth(self.home, "a@x.com", "prolite")
        self.assertEqual(codex.accounts()[0].plan, "Pro Lite")

    def test_registry_holds_labels_and_numbers_only(self):
        _write_auth(self.home, "a@x.com", "pro")
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 42.0)))])
        codex.accounts()
        raw = (self.cache / "openai-accounts.json").read_text(encoding="utf-8").lower()
        for needle in ("token", "refresh_", "access_", "sk-", "key"):
            self.assertNotIn(needle, raw, needle)

    def test_unchanged_state_skips_the_registry_write(self):
        _write_auth(self.home, "a@x.com", "pro")
        codex.accounts()
        path = self.cache / "openai-accounts.json"
        stamp = (path.stat().st_mtime_ns, path.read_text(encoding="utf-8"))
        codex.accounts()
        self.assertEqual((path.stat().st_mtime_ns, path.read_text(encoding="utf-8")), stamp)

    def test_remove_forgets_a_remembered_account(self):
        _write_auth(self.home, "a@x.com", "pro")
        codex.accounts()                       # a@x.com is the live login
        _write_auth(self.home, "b@x.com", "plus")
        codex.accounts()                       # a@x.com is now remembered
        codex.remove_account("a@x.com")
        self.assertEqual([a.email for a in codex.accounts()], ["b@x.com"])
        raw = (self.cache / "openai-accounts.json").read_text(encoding="utf-8")
        self.assertNotIn("a@x.com", raw)

    def test_remove_refuses_the_live_login(self):
        # _sync would re-register the live login on the next poll, so
        # removing it could only ever look like a silent failure.
        _write_auth(self.home, "a@x.com", "pro")
        codex.accounts()
        with self.assertRaises(ValueError):
            codex.remove_account("a@x.com")
        self.assertEqual([a.email for a in codex.accounts()], ["a@x.com"])

    def test_remove_unknown_email_raises(self):
        with self.assertRaises(ValueError):
            codex.remove_account("ghost@x.com")

    def test_remove_saves_atomically_leaving_no_temp_file(self):
        _write_auth(self.home, "a@x.com", "pro")
        codex.accounts()
        _write_auth(self.home, "b@x.com", "plus")
        codex.accounts()
        codex.remove_account("a@x.com")
        leftovers = [p.name for p in self.cache.iterdir()
                     if p.name != "openai-accounts.json"]
        self.assertEqual(leftovers, [])
        # and the surviving file is valid JSON with the removal applied
        reg = json.loads((self.cache / "openai-accounts.json").read_text())
        self.assertEqual(sorted(reg["accounts"]), ["b@x.com"])

    def test_payload_is_display_ready(self):
        _write_auth(self.home, "a@x.com", "prolite")
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 42.0)))])
        body = codex.payload()
        self.assertEqual(len(body["accounts"]), 1)
        acct = body["accounts"][0]
        self.assertEqual(acct["email"], "a@x.com")
        self.assertEqual(acct["plan"], "Pro Lite")
        self.assertTrue(acct["active"])
        self.assertEqual(acct["status"], "ok")
        self.assertIn("stateText", acct)
        self.assertEqual(acct["metrics"][0]["key"], "5h")
        self.assertEqual(acct["metrics"][0]["pct"], 42.0)
        self.assertTrue(acct["metrics"][0]["resetsAt"].endswith("Z"))
        self.assertEqual(acct["updatedAt"], "2026-07-25T10:00:00Z")

    def test_payload_carries_the_reset_forecast_only_with_accounts(self):
        line = {"text": "Tibo reset: 1% in 24h, 2% in 48h"}
        with mock.patch.object(codex.reset_forecast, "current",
                               return_value=line) as current:
            self.assertIsNone(codex.payload()["forecast"])
            current.assert_not_called()
            _write_auth(self.home, "a@x.com", "pro")
            self.assertEqual(codex.payload()["forecast"], line)

    def test_live_login_without_usage_says_why_its_card_is_empty(self):
        _write_auth(self.home, "a@x.com", "pro")
        acct = codex.payload()["accounts"][0]
        self.assertEqual(acct["metrics"], [])
        self.assertEqual(acct["stateText"], "No Codex usage since this sign-in yet")

    def test_payload_marks_disabled_when_smartbar_openai_is_off(self):
        with mock.patch.dict(os.environ, {"SMARTBAR_OPENAI": "off"}):
            body = codex.payload()
        self.assertTrue(body.get("disabled"))
        self.assertEqual(body["accounts"], [])


REPO = Path(__file__).resolve().parent.parent


class TestOpenAICli(_CodexHome):
    def test_openai_json_prints_the_display_ready_payload(self):
        _write_auth(self.home, "a@x.com", "prolite")
        _write_rollout(self.home, "rollout-a.jsonl", [
            ("2026-07-25T10:00:00Z", _rl(primary=_win(300, 42.0)))])
        proc = subprocess.run(
            [sys.executable, str(REPO / "bin" / "ai-smartbar"),
             "--openai", "--json"],
            capture_output=True, text=True, env=dict(os.environ), timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = json.loads(proc.stdout)
        self.assertEqual(body["accounts"][0]["email"], "a@x.com")
        self.assertEqual(body["accounts"][0]["plan"], "Pro Lite")
        self.assertEqual(body["accounts"][0]["metrics"][0]["pct"], 42.0)


SWIFT_DIR = REPO / "macos-swift" / "Sources" / "AISmartbar"


class TestOpenAIParity(unittest.TestCase):
    """Pin the decisions that exist in both languages (source-scrape, runs
    on Linux without a Swift toolchain — the TestPlanParity trick)."""

    @classmethod
    def setUpClass(cls):
        cls.status = (SWIFT_DIR / "OpenAIStatus.swift").read_text(encoding="utf-8")
        cls.card = (SWIFT_DIR / "AccountCardView.swift").read_text(encoding="utf-8")
        cls.all_swift = "".join(
            p.read_text(encoding="utf-8") for p in sorted(SWIFT_DIR.glob("*.swift")))

    def test_swift_maps_nothing(self):
        # Plan strings, claim names, window arithmetic and the data sources
        # all live in core/codex.py; Swift renders the helper's JSON.
        for marker in ("chatgpt_plan_type", "id_token", "window_minutes",
                       "rollout", "prolite", "SMARTBAR_OPENAI"):
            self.assertNotIn(marker, self.all_swift,
                             f"openai policy leaked into Swift: {marker}")

    def test_swift_refresh_cadence_is_pinned(self):
        self.assertIn("refreshInterval: TimeInterval = 120", self.status)

    def test_swift_card_guards_cross_provider_lookups(self):
        # The same address can be a Claude AND a ChatGPT account; the card
        # must not borrow the Claude plan badge or device count for it.
        self.assertIn('account.provider == "openai"', self.card)

    def test_every_python_ui_stamps_openai_accounts_through_the_controller(self):
        """OpenAI stamping used to be copy-pasted into each front-end, and
        the older form of this test scraped both copies to keep them in
        step. TrayController._fetch now does it once for every Python UI, so
        the guarantee got stronger and the assertion has to move with it:
        the stamp lives in the controller, and each front-end really does
        route through the controller rather than keeping a private fetch
        path that would quietly skip it. Windows is checked here too — it
        was missing from the older two-UI form of this test."""
        ctrl = REPO / "smartbar/core/tray_controller.py"
        self.assertIn("codex.accounts", ctrl.read_text(encoding="utf-8"))
        # Linux and Windows reach the controller through core/panel_tray.py.
        for path in ("smartbar/macos/menubar.py", "smartbar/core/panel_tray.py"):
            self.assertIn("TrayController", (REPO / path).read_text(encoding="utf-8"),
                          path)
        for path in ("smartbar/linux/tray.py", "smartbar/windows/tray.py"):
            self.assertIn("class Tray(PanelTray)",
                          (REPO / path).read_text(encoding="utf-8"), path)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
