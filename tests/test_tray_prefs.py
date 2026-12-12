"""Tests for smartbar.core.tray_prefs and TrayController v1.5.0+ parity."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from smartbar.core import model, tray_prefs
from smartbar.core import tray_controller as tc
from tests.test_tray_controller import FakeHost


def _acct(provider, email, active=True, metrics=None, number=1, switchable=False):
    return model.Account(
        number=number,
        email=email,
        active=active,
        ok=True,
        status="ok",
        provider=provider,
        switchable=switchable,
        metrics=metrics or [],
    )


class TestTrayPrefs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = os.environ.get("SMARTBAR_CACHE_DIR")
        os.environ["SMARTBAR_CACHE_DIR"] = self.tmp.name

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("SMARTBAR_CACHE_DIR", None)
        else:
            os.environ["SMARTBAR_CACHE_DIR"] = self.saved
        self.tmp.cleanup()

    def test_defaults_and_roundtrip(self):
        prefs = tray_prefs.load()
        self.assertEqual(prefs["statusProvider"], "claude")
        self.assertEqual(prefs["agyScope"], "worst")
        self.assertTrue(all(prefs["track"].values()))

        prefs["statusProvider"] = tray_prefs.LOWEST_QUOTA
        prefs["agyScope"] = tray_prefs.AGY_SCOPE_GEMINI
        prefs["track"]["openai"] = False
        tray_prefs.save(prefs)

        reloaded = tray_prefs.load()
        self.assertEqual(reloaded["statusProvider"], tray_prefs.LOWEST_QUOTA)
        self.assertEqual(reloaded["agyScope"], tray_prefs.AGY_SCOPE_GEMINI)
        self.assertFalse(reloaded["track"]["openai"])

    def test_never_disables_last_tracker(self):
        self.assertFalse(tray_prefs.can_disable("claude", {"claude"}))
        self.assertTrue(tray_prefs.can_disable("claude", {"claude", "agy"}))
        normalized = tray_prefs.normalize(
            {"track": {"claude": False, "openai": False, "agy": False, "system": False}}
        )
        self.assertTrue(normalized["track"]["claude"])

    def test_resolve_lowest_quota_and_follow_tab(self):
        enabled = {"claude", "openai", "agy", "system"}
        with_data = {"claude", "openai", "agy"}
        self.assertEqual(
            tray_prefs.resolve_status_provider(
                tray_prefs.LOWEST_QUOTA, "claude", "claude",
                enabled, with_data,
                {"claude": 40.0, "openai": 88.0, "agy": 62.0},
            ),
            "openai",
        )
        self.assertEqual(
            tray_prefs.resolve_status_provider(
                tray_prefs.FOLLOW_TAB, "system", "agy",
                enabled, with_data, {},
            ),
            "agy",
        )

    def test_agy_scope_filtering(self):
        acct = _acct("agy", "dev@x.com", metrics=[
            model.Metric(key="gemini:5h", label="Gemini 5h", short="G5", pct=20),
            model.Metric(key="gemini:7d", label="Gemini 7d", short="G7", pct=45),
            model.Metric(key="3p:5h", label="Claude 5h", short="C5", pct=92),
            model.Metric(key="3p:7d", label="Claude 7d", short="C7", pct=10),
        ])
        self.assertEqual(tray_prefs.agy_worst_pct(acct, tray_prefs.AGY_SCOPE_WORST), 92)
        self.assertEqual(tray_prefs.agy_worst_pct(acct, tray_prefs.AGY_SCOPE_GEMINI), 45)
        self.assertEqual(tray_prefs.agy_worst_pct(acct, tray_prefs.AGY_SCOPE_CLAUDE), 92)
        self.assertEqual(len(tray_prefs.agy_pill_states(acct, tray_prefs.AGY_SCOPE_GEMINI)), 2)

    def test_multi_provider_tooltip_orders_primary_first(self):
        single = tray_prefs.multi_provider_tooltip(
            "claude", [("claude", "Claude", "5h 80% left")]
        )
        self.assertEqual(single, "5h 80% left")

        multi = tray_prefs.multi_provider_tooltip(
            "agy", [
                ("claude", "Claude", "5h 80% left"),
                ("agy", "Gemini", "G5 90% left"),
            ]
        )
        self.assertEqual(multi, "Gemini · G5 90% left\nClaude · 5h 80% left")


class TestTrayControllerParity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = os.environ.get("SMARTBAR_CACHE_DIR")
        os.environ["SMARTBAR_CACHE_DIR"] = self.tmp.name
        self.host = FakeHost(has_panel=True)
        self.host._panel_visible = True
        self.ctrl = tc.TrayController(self.host)

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("SMARTBAR_CACHE_DIR", None)
        else:
            os.environ["SMARTBAR_CACHE_DIR"] = self.saved
        self.tmp.cleanup()

    def test_lowest_quota_status_bar_and_multi_provider_tooltip(self):
        snap = model.Snapshot(
            accounts=[_acct("claude", "c@x.com", metrics=[
                model.Metric(key="5h", label="5h", short="5h", pct=30),
            ])],
            agy=[_acct("agy", "g@x.com", metrics=[
                model.Metric(key="gemini:5h", label="Gemini 5h", short="G5", pct=91),
                model.Metric(key="gemini:7d", label="Gemini 7d", short="G7", pct=40),
                model.Metric(key="3p:5h", label="Claude 5h", short="C5", pct=20),
                model.Metric(key="3p:7d", label="Claude 7d", short="C7", pct=15),
            ])],
        )
        self.ctrl.snapshot = snap
        self.ctrl.set_status_provider(tray_prefs.LOWEST_QUOTA)
        states, _ = self.host.icon_calls[-1]
        self.assertEqual(len(states), 2)
        title = self.host.title_calls[-1]
        lines = title.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("Gemini · "))
        self.assertTrue(lines[1].startswith("Claude · "))

    def test_on_kill_junk_and_toggle_autokill_marshal_ui_updates(self):
        self.ctrl.system = {
            "leftovers": {
                "autoKill": False,
                "junkTokens": ["101:1", "102:2"],
                "rows": [
                    {"token": "101:1", "name": "esbuild"},
                    {"token": "102:2", "name": "chrome"},
                    {"token": "103:3", "name": "vite"},
                ],
            }
        }
        with mock.patch.object(tc.threading, "Thread",
                               side_effect=lambda target, daemon=True: mock.Mock(start=target)), \
             mock.patch.object(tc.sysmon_runner, "kill_all_junk",
                               return_value=(True, 2, "")) as kill_fn, \
             mock.patch.object(self.ctrl, "sysmon_tick") as tick_fn:
            self.ctrl.on_kill_junk()
            kill_fn.assert_called_once()
            # Remaining row is the non-junk dev server.
            self.assertEqual(
                [r["token"] for r in self.ctrl.system["leftovers"]["rows"]],
                ["103:3"],
            )
            # Re-tick is queued on UI thread, not invoked directly from worker.
            tick_fn.assert_not_called()
            self.host.drain()
            tick_fn.assert_called_once()

        with mock.patch.object(tc.threading, "Thread",
                               side_effect=lambda target, daemon=True: mock.Mock(start=target)), \
             mock.patch.object(tc.sysmon_runner, "save_autokill_override",
                               return_value=True) as save_fn, \
             mock.patch.object(self.ctrl, "sysmon_tick") as tick_fn:
            self.ctrl.on_toggle_autokill(True)
            save_fn.assert_called_once_with(True)
            self.assertTrue(self.ctrl.system["leftovers"]["autoKill"])
            tick_fn.assert_not_called()
            self.host.drain()
            tick_fn.assert_called_once()


if __name__ == "__main__":
    unittest.main()
