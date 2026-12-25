"""Tests for Gemini / Antigravity CLI (agy) auto window-starter warmup."""
from __future__ import annotations

import os
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from smartbar import warmup_runner
from smartbar.core import model, warmup
from smartbar.core.cswap import CswapError

NOW = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def agy_account(
    email: str = "dev@x.com",
    *,
    active: bool = True,
    ok: bool = True,
    status: str = "ok",
    fetched_at: str | None = None,
    gemini_pct: float | None = 0.0,
    gemini_resets: str | None = None,
    p3_pct: float | None = 0.0,
    p3_resets: str | None = None,
    week: tuple | None = None,
    now: datetime = NOW,
) -> model.Account:
    metrics = []
    if week is not None:
        metrics.append(model.Metric(
            key="gemini:7d", label="Gemini 7d", short="Gemini 7d",
            pct=week[0], resets_at=week[1]))
    if gemini_pct is not None:
        resets = iso(now + timedelta(hours=5)) if gemini_resets is None else gemini_resets
        metrics.append(model.Metric(
            key="gemini:5h", label="Gemini 5h", short="Gemini 5h",
            pct=gemini_pct, resets_at=resets))
    if p3_pct is not None:
        resets = iso(now + timedelta(hours=5)) if p3_resets is None else p3_resets
        metrics.append(model.Metric(
            key="3p:5h", label="Claude 5h", short="Claude 5h",
            pct=p3_pct, resets_at=resets))
    acct = model.Account(
        number=1, email=email, active=active, ok=ok, status=status,
        metrics=metrics,
        fetched_at=iso(now) if fetched_at is None else fetched_at,
    )
    acct.provider = "agy"
    return acct


class _EnvGuard(unittest.TestCase):
    VARS = (
        "SMARTBAR_AGY",
        "SMARTBAR_WARMUP_AGY",
        "SMARTBAR_WARMUP_AGY_GEMINI_MODEL",
        "SMARTBAR_WARMUP_AGY_3P_MODEL",
        "SMARTBAR_WARMUP_DAILY_CAP",
        "SMARTBAR_WARMUP_QUIET",
        "SMARTBAR_WARMUP_NOTIFY",
    )

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in self.VARS}
        for k in self.VARS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestAgyWarmupGroups(_EnvGuard):
    def test_default_when_unset_is_both_groups(self):
        self.assertEqual(warmup.agy_warmup_groups(), ("gemini", "3p"))

    def test_truthy_and_empty_values_return_both(self):
        for val in ("", "  ", "on", "ON", "all", "true", "1"):
            os.environ["SMARTBAR_WARMUP_AGY"] = val
            self.assertEqual(warmup.agy_warmup_groups(), ("gemini", "3p"), val)

    def test_off_values_disable(self):
        for val in ("off", "OFF", " 0 ", "false", "none"):
            os.environ["SMARTBAR_WARMUP_AGY"] = val
            self.assertEqual(warmup.agy_warmup_groups(), (), val)

    def test_csv_and_claude_alias_deduplicate_preserving_order(self):
        os.environ["SMARTBAR_WARMUP_AGY"] = "gemini"
        self.assertEqual(warmup.agy_warmup_groups(), ("gemini",))
        os.environ["SMARTBAR_WARMUP_AGY"] = "claude"
        self.assertEqual(warmup.agy_warmup_groups(), ("3p",))
        os.environ["SMARTBAR_WARMUP_AGY"] = "claude, gemini, 3p, unknown, gemini"
        self.assertEqual(warmup.agy_warmup_groups(), ("3p", "gemini"))
        os.environ["SMARTBAR_WARMUP_AGY"] = "unknown"
        self.assertEqual(warmup.agy_warmup_groups(), ())


class TestAgyIdentityAndMetric(_EnvGuard):
    def test_identity_format(self):
        self.assertEqual(
            warmup.agy_identity("dev@x.com", "gemini"), "agy:dev@x.com:gemini")
        self.assertEqual(
            warmup.agy_identity("dev@x.com", "3p"), "agy:dev@x.com:3p")

    def test_five_hour_metric_requires_active_and_ok(self):
        acct = agy_account()
        self.assertEqual(warmup.agy_five_hour_metric(acct, "gemini").key, "gemini:5h")
        self.assertEqual(warmup.agy_five_hour_metric(acct, "3p").key, "3p:5h")
        self.assertIsNone(warmup.agy_five_hour_metric(acct, "other"))
        self.assertIsNone(warmup.agy_five_hour_metric(None, "gemini"))
        self.assertIsNone(
            warmup.agy_five_hour_metric(agy_account(active=False), "gemini"))
        self.assertIsNone(
            warmup.agy_five_hour_metric(agy_account(ok=False), "gemini"))


class TestAgyWindowIdle(_EnvGuard):
    def test_empty_resets_at_is_idle(self):
        acct = agy_account(gemini_resets="")
        self.assertTrue(warmup.agy_window_idle(acct, "gemini", NOW))

    def test_past_or_equal_resets_at_is_idle_even_with_pct(self):
        past = iso(NOW - timedelta(minutes=5))
        acct = agy_account(gemini_pct=40.0, gemini_resets=past)
        self.assertTrue(warmup.agy_window_idle(acct, "gemini", NOW))
        exact = agy_account(gemini_pct=40.0, gemini_resets=iso(NOW))
        self.assertTrue(warmup.agy_window_idle(exact, "gemini", NOW))

    def test_unparseable_resets_at_is_conservative_false(self):
        acct = agy_account(gemini_resets="not-a-timestamp")
        self.assertFalse(warmup.agy_window_idle(acct, "gemini", NOW))

    def test_floating_five_hour_sentinel_at_zero_pct_is_idle(self):
        # Exact now + 5h
        acct = agy_account(gemini_pct=0.0, gemini_resets=iso(NOW + timedelta(hours=5)))
        self.assertTrue(warmup.agy_window_idle(acct, "gemini", NOW))
        # Within 2-minute slack (4h58m remaining)
        boundary = iso(NOW + timedelta(hours=5) - timedelta(
            minutes=warmup.AGY_WINDOW_SLACK_MINUTES))
        acct2 = agy_account(gemini_pct=0.0, gemini_resets=boundary)
        self.assertTrue(warmup.agy_window_idle(acct2, "gemini", NOW))

    def test_counted_down_window_is_running(self):
        just_below = iso(
            NOW + timedelta(hours=5)
            - timedelta(minutes=warmup.AGY_WINDOW_SLACK_MINUTES, seconds=1))
        acct = agy_account(gemini_pct=0.0, gemini_resets=just_below)
        self.assertFalse(warmup.agy_window_idle(acct, "gemini", NOW))

    def test_nonzero_pct_is_running_even_at_five_hours(self):
        acct = agy_account(gemini_pct=1.0, gemini_resets=iso(NOW + timedelta(hours=5)))
        self.assertFalse(warmup.agy_window_idle(acct, "gemini", NOW))

    def test_missing_metric_or_inactive_is_false(self):
        self.assertFalse(
            warmup.agy_window_idle(agy_account(gemini_pct=None), "gemini", NOW))
        self.assertFalse(
            warmup.agy_window_idle(agy_account(active=False), "gemini", NOW))


class TestShouldWarmAgy(_EnvGuard):
    def test_idle_fresh_passes(self):
        ok, reason = warmup.should_warm_agy(agy_account(), "gemini", NOW, {}, NOW)
        self.assertTrue(ok, reason)
        self.assertIn("passed", reason)

    def test_quiet_hours_skips(self):
        os.environ["SMARTBAR_WARMUP_QUIET"] = "0-24"
        ok, reason = warmup.should_warm_agy(agy_account(), "gemini", NOW, {}, NOW)
        self.assertFalse(ok)
        self.assertIn("quiet", reason)

    def test_missing_metric_and_inactive_reasons(self):
        ok, reason = warmup.should_warm_agy(
            agy_account(gemini_pct=None), "gemini", NOW, {}, NOW)
        self.assertFalse(ok)
        self.assertIn("no gemini:5h", reason)

        ok, reason = warmup.should_warm_agy(
            agy_account(active=False, ok=False, status="signed_out"),
            "gemini", NOW, {}, NOW)
        self.assertFalse(ok)
        self.assertIn("signed_out", reason)

        ok, reason = warmup.should_warm_agy(
            agy_account(active=False, ok=True, status="ok"),
            "gemini", NOW, {}, NOW)
        self.assertFalse(ok)
        self.assertIn("not active", reason)

        ok, reason = warmup.should_warm_agy(None, "3p", NOW, {}, NOW)
        self.assertFalse(ok)
        self.assertIn("no 3p:5h", reason)

    def test_stale_or_none_fetched_at_skips(self):
        stale = NOW - timedelta(minutes=warmup.MAX_SNAPSHOT_AGE_MINUTES + 1)
        ok, reason = warmup.should_warm_agy(agy_account(), "gemini", NOW, {}, stale)
        self.assertFalse(ok)
        self.assertIn("stale", reason)

        ok, reason = warmup.should_warm_agy(agy_account(), "gemini", NOW, {}, None)
        self.assertFalse(ok)
        self.assertIn("stale", reason)

    def test_running_window_skips(self):
        acct = agy_account(gemini_pct=15.0, gemini_resets=iso(NOW + timedelta(hours=3)))
        ok, reason = warmup.should_warm_agy(acct, "gemini", NOW, {}, NOW)
        self.assertFalse(ok)
        self.assertIn("running", reason)

    def test_a_spent_week_skips_its_own_group_until_it_resets(self):
        spent = agy_account(week=(100.0, iso(NOW + timedelta(days=3))))
        ok, reason = warmup.should_warm_agy(spent, "gemini", NOW, {}, NOW)
        self.assertFalse(ok)
        self.assertEqual(reason, "weekly limit reached")
        ok, reason = warmup.should_warm_agy(spent, "3p", NOW, {}, NOW)
        self.assertTrue(ok, reason)
        for week in ((100.0, iso(NOW - timedelta(minutes=1))), (99.0, iso(
                NOW + timedelta(days=3)))):
            ok, reason = warmup.should_warm_agy(
                agy_account(week=week), "gemini", NOW, {}, NOW)
            self.assertTrue(ok, reason)

    def test_streak_cooldown_and_cap_are_per_group(self):
        acct = agy_account()
        st: dict = {}
        gemini_id = warmup.agy_identity(acct.email, "gemini")

        # Cooldown on gemini does not block 3p
        warmup.record_attempt(st, gemini_id, NOW - timedelta(minutes=5))
        ok_g, reason_g = warmup.should_warm_agy(acct, "gemini", NOW, st, NOW)
        ok_3p, _ = warmup.should_warm_agy(acct, "3p", NOW, st, NOW)
        self.assertFalse(ok_g)
        self.assertIn("cooldown", reason_g)
        self.assertTrue(ok_3p)

        # Daily cap override
        os.environ["SMARTBAR_WARMUP_DAILY_CAP"] = "1"
        later = NOW + timedelta(minutes=warmup.COOLDOWN_MINUTES + 5)
        acct_later = agy_account(now=later)
        ok_g, reason_g = warmup.should_warm_agy(
            acct_later, "gemini", later, st, later)
        self.assertFalse(ok_g)
        self.assertIn("cap", reason_g)

        # Failure streak pauses until tomorrow
        os.environ.pop("SMARTBAR_WARMUP_DAILY_CAP", None)
        st2: dict = {}
        for _ in range(warmup.MAX_CONSECUTIVE_FAILURES):
            warmup.record_failure(st2, gemini_id, NOW)
        ok_g, reason_g = warmup.should_warm_agy(acct, "gemini", NOW, st2, NOW)
        self.assertFalse(ok_g)
        self.assertIn("paused", reason_g)
        tomorrow = NOW + timedelta(days=1)
        ok_tmrw, _ = warmup.should_warm_agy(
            agy_account(now=tomorrow), "gemini", tomorrow, st2, tomorrow)
        self.assertTrue(ok_tmrw)


class TestAgyModelsAndArgv(_EnvGuard):
    def test_default_models_and_env_overrides(self):
        self.assertEqual(
            warmup_runner.agy_models_for_group("gemini"),
            ("gemini-4-hydrogen-low", "gemini-4-carbon-low", ""),
        )
        self.assertEqual(
            warmup_runner.agy_models_for_group("3p"),
            ("claude-sonnet-5-5-low",),
        )
        self.assertEqual(warmup_runner.agy_models_for_group("other"), ("",))

        os.environ["SMARTBAR_WARMUP_AGY_GEMINI_MODEL"] = "gemini-custom"
        os.environ["SMARTBAR_WARMUP_AGY_3P_MODEL"] = "claude-custom"
        self.assertEqual(
            warmup_runner.agy_models_for_group("gemini"), ("gemini-custom",))
        self.assertEqual(
            warmup_runner.agy_models_for_group("3p"), ("claude-custom",))

    def test_agy_ping_argv_with_and_without_model(self):
        self.assertEqual(
            warmup_runner.agy_ping_argv("/usr/local/bin/agy", "gemini-4-hydrogen-low"),
            [
                "/usr/local/bin/agy",
                "--model", "gemini-4-hydrogen-low",
                "--effort", "low",
                "--disable-slash-commands",
                "--print-timeout", f"{warmup_runner.PING_TIMEOUT}s",
                "--output-format", "text",
                "-p", ".",
            ],
        )
        plain = warmup_runner.agy_ping_argv("/usr/local/bin/agy", "")
        self.assertNotIn("--model", plain)
        self.assertEqual(plain[0], "/usr/local/bin/agy")
        self.assertEqual(plain[-2:], ["-p", "."])


class TestPingAgy(_EnvGuard):
    def test_succeeds_on_first_model_and_uses_empty_cwd_and_no_window(self):
        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = argv
            seen["kwargs"] = kwargs
            return mock.Mock(returncode=0, stdout="ok", stderr="")

        with mock.patch.object(warmup_runner.portable, "no_window",
                               return_value={"creationflags": 0x08000000}), \
             mock.patch.object(warmup_runner.subprocess, "run", fake_run):
            ok, detail = warmup_runner.ping_agy("gemini", "/mock/agy")

        self.assertTrue(ok)
        self.assertEqual(detail, "ok (gemini-4-hydrogen-low)")
        self.assertEqual(seen["argv"][:3], ["/mock/agy", "--model", "gemini-4-hydrogen-low"])
        self.assertEqual(seen["kwargs"]["encoding"], "utf-8")
        self.assertEqual(seen["kwargs"]["errors"], "replace")
        self.assertEqual(seen["kwargs"]["creationflags"], 0x08000000)
        self.assertTrue((seen["kwargs"]["cwd"] or "").endswith("warmup-cwd"))

    def test_falls_back_through_models_and_logs_warning(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            if len(calls) < 3:
                return mock.Mock(returncode=1, stdout="", stderr="model unavailable")
            return mock.Mock(returncode=0, stdout="hi", stderr="")

        with mock.patch.object(warmup_runner.subprocess, "run", fake_run), \
             self.assertLogs(warmup_runner.log, level="WARNING") as logs:
            ok, detail = warmup_runner.ping_agy("gemini", "/mock/agy")

        self.assertTrue(ok)
        self.assertEqual(detail, "ok")
        self.assertEqual(len(calls), 3)
        self.assertIn("gemini-4-hydrogen-low", calls[0])
        self.assertIn("gemini-4-carbon-low", calls[1])
        self.assertNotIn("--model", calls[2])
        self.assertEqual(len(logs.output), 2)

    def test_all_models_fail_returns_last_exit_code(self):
        done = mock.Mock(returncode=2, stdout="", stderr="quota backend error")
        with mock.patch.object(warmup_runner.subprocess, "run", return_value=done):
            ok, detail = warmup_runner.ping_agy("3p", "/mock/agy")
        self.assertFalse(ok)
        self.assertIn("agy exited rc=2", detail)
        self.assertIn("quota backend error", detail)

    def test_timeout_and_oserror(self):
        with mock.patch.object(
            warmup_runner.subprocess, "run",
            side_effect=subprocess.TimeoutExpired(cmd="agy", timeout=120),
        ) as run:
            ok, detail = warmup_runner.ping_agy("gemini", "/mock/agy")
        self.assertFalse(ok)
        self.assertIn("timed out", detail)
        self.assertEqual(run.call_count, 1)

        with mock.patch.object(
            warmup_runner.subprocess, "run", side_effect=OSError("no exec"),
        ):
            ok, detail = warmup_runner.ping_agy("gemini", "/mock/agy")
        self.assertFalse(ok)
        self.assertIn("could not run ping", detail)


class TestRunAgyWarmup(_EnvGuard):
    def test_skips_when_disabled_or_missing_binary(self):
        os.environ["SMARTBAR_WARMUP_AGY"] = "off"
        with mock.patch.object(warmup_runner.agy, "accounts") as accts:
            self.assertEqual(warmup_runner._run_agy_warmup({}, NOW), (0, []))
        accts.assert_not_called()

        os.environ["SMARTBAR_WARMUP_AGY"] = "on"
        os.environ["SMARTBAR_AGY"] = "off"
        with mock.patch.object(warmup_runner.agy, "accounts") as accts:
            self.assertEqual(warmup_runner._run_agy_warmup({}, NOW), (0, []))
        accts.assert_not_called()

        os.environ.pop("SMARTBAR_AGY", None)
        with mock.patch.object(warmup_runner.agy, "_binary", return_value=None), \
             mock.patch.object(warmup_runner.agy, "accounts") as accts:
            self.assertEqual(warmup_runner._run_agy_warmup({}, NOW), (0, []))
        accts.assert_not_called()

    def test_handles_fetch_exception_and_no_active_account(self):
        with mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(warmup_runner.agy, "accounts",
                               side_effect=RuntimeError("boom")):
            self.assertEqual(warmup_runner._run_agy_warmup({}, NOW), (0, []))

        signed_out = agy_account(active=False, ok=False, status="signed_out")
        with mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(warmup_runner.agy, "accounts", return_value=[signed_out]):
            self.assertEqual(warmup_runner._run_agy_warmup({}, NOW), (0, []))

    def test_warms_idle_and_skips_running_group(self):
        acct = agy_account(
            gemini_pct=0.0,
            gemini_resets=iso(NOW + timedelta(hours=5)),
            p3_pct=25.0,
            p3_resets=iso(NOW + timedelta(hours=3)),
        )
        state: dict = {}
        pinged = []
        with mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(warmup_runner.agy, "accounts", return_value=[acct]), \
             mock.patch.object(warmup_runner, "save_state"), \
             mock.patch.object(
                 warmup_runner, "ping_agy",
                 side_effect=lambda group, binary: (
                     pinged.append((group, binary)), (True, f"ok ({group})"))[1]):
            failures, idents = warmup_runner._run_agy_warmup(state, NOW)

        self.assertEqual(failures, 0)
        self.assertEqual(idents, ["agy:dev@x.com:gemini", "agy:dev@x.com:3p"])
        self.assertEqual(pinged, [("gemini", "/mock/agy")])
        self.assertEqual(
            warmup.attempts_today(state, "agy:dev@x.com:gemini", NOW), 1)
        self.assertEqual(
            warmup.attempts_today(state, "agy:dev@x.com:3p", NOW), 0)

    def _skips(self, state, now, acct):
        """The skip lines one run writes for the Gemini group."""
        os.environ["SMARTBAR_WARMUP_AGY"] = "gemini"
        lines = []
        with mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(warmup_runner.agy, "accounts", return_value=[acct]), \
             mock.patch.object(warmup_runner.agy, "last_error", return_value=""), \
             mock.patch.object(warmup_runner, "save_state"), \
             mock.patch.object(warmup_runner.log, "info",
                               side_effect=lambda msg, *a: lines.append(msg % a)):
            warmup_runner._run_agy_warmup(state, now)
        return lines

    def test_a_skip_line_carries_the_reading(self):
        reset = iso(NOW + timedelta(hours=3))
        lines = self._skips({}, NOW, agy_account(
            gemini_pct=1.5, gemini_resets=reset))
        self.assertEqual(len(lines), 1)
        self.assertIn("window running", lines[0])
        self.assertIn("1.5% used", lines[0])
        self.assertIn(reset, lines[0])

    def test_the_idle_rule_gets_the_reset_time_agy_sent(self):
        with mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(warmup_runner.agy, "accounts",
                               return_value=[]) as accts:
            warmup_runner._run_agy_warmup({}, NOW)
        self.assertIs(accts.call_args.kwargs.get("raw_resets"), True)

    def test_a_window_that_outlasts_its_five_hours_is_logged_every_run(self):
        state: dict = {}
        warmup.record_attempt(state, "agy:dev@x.com:gemini", NOW)
        logged = {}
        for minutes in (10, 20, 290, 301, 311, 415, 425, 435):
            now = NOW + timedelta(minutes=minutes)
            logged[minutes] = len(self._skips(state, now, agy_account(
                gemini_pct=0.4, now=now)))
        self.assertEqual(logged, {10: 1, 20: 0, 290: 0, 301: 1, 311: 1,
                                  415: 1, 425: 0, 435: 0})

    def test_a_failed_read_says_why_once(self):
        state: dict = {}
        warnings = []
        with mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(warmup_runner.agy, "accounts", return_value=[]), \
             mock.patch.object(warmup_runner.agy, "last_error",
                               side_effect=["timed out", "timed out", "",
                                            "timed out"]), \
             mock.patch.object(warmup_runner, "save_state"), \
             mock.patch.object(warmup_runner.log, "warning",
                               side_effect=lambda msg, *a: warnings.append(msg % a)):
            report = warmup_runner._new_report()
            warmup_runner._run_agy_warmup(state, NOW, report=report)
            for _ in range(3):
                warmup_runner._run_agy_warmup(state, NOW)
        self.assertEqual(len(warnings), 2, warnings)
        self.assertIn("timed out", warnings[0])
        self.assertEqual(report["held"], "no usage data")

    def test_the_brakes_survive_a_run_as_another_account(self):
        state: dict = {}
        for _ in range(3):
            warmup.record_attempt(state, "agy:a@x.com:gemini", NOW)
            warmup.record_failure(state, "agy:a@x.com:gemini", NOW)
        warmup.record_attempt(state, "gone@x.com", NOW)
        warmup.prune_state(state, ["agy:b@x.com:gemini"], NOW)
        self.assertEqual(
            warmup.attempts_today(state, "agy:a@x.com:gemini", NOW), 3)
        self.assertEqual(
            warmup.consecutive_failures(state, "agy:a@x.com:gemini", NOW), 3)
        self.assertEqual(state["last"], {"agy:a@x.com:gemini": NOW.timestamp()})
        tomorrow = NOW + timedelta(days=1, minutes=1)
        warmup.prune_state(state, ["agy:b@x.com:gemini"], tomorrow)
        self.assertEqual(state["last"], {})
        self.assertEqual(state["fail"], {})
        self.assertEqual([d for d in state["days"].values() if d], [])

    def test_the_report_counts_pings_and_names_a_brake(self):
        state: dict = {}
        report = warmup_runner._new_report()
        with mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(warmup_runner.agy, "accounts",
                               return_value=[agy_account()]), \
             mock.patch.object(warmup_runner, "save_state"), \
             mock.patch.object(warmup_runner, "notify_failure"), \
             mock.patch.object(warmup_runner, "ping_agy",
                               side_effect=[(True, "ok"), (False, "no")]):
            warmup_runner._run_agy_warmup(state, NOW, report=report)
            self.assertEqual((report["sent"], report["failed"], report["held"]),
                             (1, 1, ""))
            report = warmup_runner._new_report()
            warmup_runner._run_agy_warmup(state, NOW, report=report)
        self.assertEqual(report["sent"], 0)
        self.assertIn("cooldown", report["held"])

    def test_failure_streak_notifies_on_first_and_pause_only(self):
        os.environ["SMARTBAR_WARMUP_AGY"] = "gemini"
        state: dict = {}
        notifs = []
        with mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(warmup_runner, "save_state"), \
             mock.patch.object(warmup_runner, "ping_agy",
                               return_value=(False, "agy exited rc=1: err")), \
             mock.patch.object(warmup_runner, "notify_failure",
                               side_effect=lambda t, b: notifs.append((t, b))):
            for i in range(4):
                t = NOW + timedelta(minutes=i * (warmup.COOLDOWN_MINUTES + 5))
                acct = agy_account(now=t)
                with mock.patch.object(
                    warmup_runner.agy, "accounts", return_value=[acct]
                ):
                    failures, _ = warmup_runner._run_agy_warmup(state, t)
                # First 3 fail and bump streak; 4th is paused by the gate.
                self.assertEqual(failures, 1 if i < 3 else 0)

        self.assertEqual(len(notifs), 2)
        self.assertIn("failed", notifs[0][0])
        self.assertIn("paused", notifs[1][0])


class TestRunOnceWithAgy(_EnvGuard):
    def _claude_acct(self, email: str, now: datetime, running: bool = False):
        resets = iso(now + timedelta(hours=2)) if running else ""
        return model.Account(
            number=1, email=email, active=True, ok=True, status="ok",
            fetched_at=iso(now),
            metrics=[model.Metric(
                key="5h", label="5h", short="5h", pct=0.0, resets_at=resets)],
        )

    def test_run_once_warms_both_and_prunes_both_namespaces(self):
        now = datetime.now(timezone.utc)
        day = now.astimezone().strftime("%Y-%m-%d")
        state = {
            "days": {
                day: {
                    "stale-claude@x.com": 1,
                    "agy:stale@x.com:gemini": 1,
                }
            },
            "last": {
                "stale-claude@x.com": 1.0,
                "agy:stale@x.com:gemini": 1.0,
            },
            "fail": {},
        }
        claude_pinged = []
        agy_pinged = []

        with mock.patch.object(warmup_runner.portable, "lock",
                               return_value=mock.Mock()), \
             mock.patch.object(warmup_runner, "load_state", return_value=state), \
             mock.patch.object(warmup_runner, "save_state"), \
             mock.patch.object(warmup_runner, "claude_binary",
                               return_value="/mock/claude"), \
             mock.patch.object(
                 warmup_runner.cswap, "fetch",
                 return_value=model.Snapshot(
                     accounts=[self._claude_acct("c@x.com", now)])), \
             mock.patch.object(
                 warmup_runner, "ping",
                 side_effect=lambda n, _c: (claude_pinged.append(n), (True, "ok"))[1]), \
             mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(
                 warmup_runner.agy, "accounts",
                 return_value=[agy_account("g@x.com", now=now)]), \
             mock.patch.object(
                 warmup_runner, "ping_agy",
                 side_effect=lambda grp, _b: (
                     agy_pinged.append(grp), (True, "ok"))[1]):
            rc = warmup_runner.run_once()

        self.assertEqual(rc, 0)
        self.assertEqual(claude_pinged, [1])
        self.assertEqual(agy_pinged, ["gemini", "3p"])
        self.assertNotIn("stale-claude@x.com", state["last"])
        self.assertNotIn("agy:stale@x.com:gemini", state["last"])
        self.assertIn("c@x.com", state["last"])
        self.assertIn("agy:g@x.com:gemini", state["last"])
        self.assertIn("agy:g@x.com:3p", state["last"])

    def test_run_once_still_warms_agy_when_claude_missing_and_returns_1(self):
        now = datetime.now(timezone.utc)
        day = now.astimezone().strftime("%Y-%m-%d")
        state = {
            "claudeMissingNotified": True,
            "days": {day: {"keep-claude@x.com": 1}},
            "last": {"keep-claude@x.com": 1.0},
            "fail": {},
        }
        agy_pinged = []
        with mock.patch.object(warmup_runner.portable, "lock",
                               return_value=mock.Mock()), \
             mock.patch.object(warmup_runner, "load_state", return_value=state), \
             mock.patch.object(warmup_runner, "save_state"), \
             mock.patch.object(warmup_runner, "claude_binary", return_value=None), \
             mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(
                 warmup_runner.agy, "accounts",
                 return_value=[agy_account("g@x.com", now=now)]), \
             mock.patch.object(
                 warmup_runner, "ping_agy",
                 side_effect=lambda grp, _b: (
                     agy_pinged.append(grp), (True, "ok"))[1]):
            rc = warmup_runner.run_once()

        self.assertEqual(rc, 1)
        self.assertEqual(agy_pinged, ["gemini", "3p"])
        self.assertIn("keep-claude@x.com", state["last"])
        self.assertIn("agy:g@x.com:gemini", state["last"])

    def test_run_once_still_warms_agy_when_cswap_fails_and_returns_1(self):
        now = datetime.now(timezone.utc)
        state = {"days": {}, "last": {"keep-claude@x.com": 1.0}, "fail": {}}
        agy_pinged = []
        with mock.patch.object(warmup_runner.portable, "lock",
                               return_value=mock.Mock()), \
             mock.patch.object(warmup_runner, "load_state", return_value=state), \
             mock.patch.object(warmup_runner, "save_state"), \
             mock.patch.object(warmup_runner, "claude_binary",
                               return_value="/mock/claude"), \
             mock.patch.object(warmup_runner.cswap, "fetch",
                               side_effect=CswapError("offline")), \
             mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(
                 warmup_runner.agy, "accounts",
                 return_value=[agy_account("g@x.com", now=now)]), \
             mock.patch.object(
                 warmup_runner, "ping_agy",
                 side_effect=lambda grp, _b: (
                     agy_pinged.append(grp), (True, "ok"))[1]):
            rc = warmup_runner.run_once()

        self.assertEqual(rc, 1)
        self.assertEqual(agy_pinged, ["gemini", "3p"])
        self.assertIn("keep-claude@x.com", state["last"])

    def test_run_once_preserves_agy_state_when_agy_warmup_is_off(self):
        os.environ["SMARTBAR_WARMUP_AGY"] = "off"
        now = datetime.now(timezone.utc)
        state = {
            "days": {},
            "last": {
                "stale-claude@x.com": 1.0,
                "agy:g@x.com:gemini": 100.0,
            },
            "fail": {},
        }
        with mock.patch.object(warmup_runner.portable, "lock",
                               return_value=mock.Mock()), \
             mock.patch.object(warmup_runner, "load_state", return_value=state), \
             mock.patch.object(warmup_runner, "save_state"), \
             mock.patch.object(warmup_runner, "claude_binary",
                               return_value="/mock/claude"), \
             mock.patch.object(
                 warmup_runner.cswap, "fetch",
                 return_value=model.Snapshot(
                     accounts=[self._claude_acct("c@x.com", now, running=True)])):
            rc = warmup_runner.run_once()

        self.assertEqual(rc, 0)
        self.assertNotIn("stale-claude@x.com", state["last"])
        self.assertIn("agy:g@x.com:gemini", state["last"])

    def test_run_once_returns_1_on_agy_ping_failure(self):
        now = datetime.now(timezone.utc)
        os.environ["SMARTBAR_WARMUP_AGY"] = "gemini"
        with mock.patch.object(warmup_runner.portable, "lock",
                               return_value=mock.Mock()), \
             mock.patch.object(warmup_runner, "load_state", return_value={}), \
             mock.patch.object(warmup_runner, "save_state"), \
             mock.patch.object(warmup_runner, "notify_failure"), \
             mock.patch.object(warmup_runner, "claude_binary",
                               return_value="/mock/claude"), \
             mock.patch.object(
                 warmup_runner.cswap, "fetch",
                 return_value=model.Snapshot(
                     accounts=[self._claude_acct("c@x.com", now, running=True)])), \
             mock.patch.object(warmup_runner.agy, "_binary", return_value="/mock/agy"), \
             mock.patch.object(
                 warmup_runner.agy, "accounts",
                 return_value=[agy_account("g@x.com", now=now)]), \
             mock.patch.object(warmup_runner, "ping_agy",
                               return_value=(False, "agy exited rc=1: fail")):
            rc = warmup_runner.run_once()

        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
