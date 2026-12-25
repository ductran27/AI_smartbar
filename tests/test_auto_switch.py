"""Automatic switching: which settings claude-swap gets, and what is said."""
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from smartbar.core import auto_switch, cswap, model

NOW = datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc)


def account(number, active=False, ok=True, **windows):
    keys = {"h5": "5h", "d7": "7d", "fable": "scoped:Fable"}
    return model.Account(
        number=number, email=f"{number}@x.com", active=active, ok=ok,
        status="ok" if ok else "relogin_required",
        metrics=[model.Metric(key=keys[name], label=name, short=name, pct=pct)
                 for name, pct in windows.items()])


def poll(**windows):
    return {"event": "poll", "windowsPct": {"1": windows}}


SWITCH = {"event": "switch", "trigger": "proactive",
          "from": {"number": 1, "email": "1@x.com"},
          "to": {"number": 2, "email": "2@x.com"}}
STAY = {"event": "no-switch", "reason": "below-threshold"}


class Home(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = tmp.name
        self.events = [poll(**{"5h": 10.0}), STAY]
        for patch in (
                mock.patch.dict(os.environ, {"SMARTBAR_CACHE_DIR": tmp.name}),
                mock.patch.object(auto_switch.engine, "keeps_session_tokens",
                                  return_value=True),
                mock.patch.object(cswap, "fetch", side_effect=lambda: (
                    model.Snapshot(accounts=[account(1, True, d7=1, fable=1)])))):
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(cswap, "auto",
                                  side_effect=lambda args: self.answer())
        self.auto = patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(cswap, "config_set")
        self.config_set = patch.start()
        self.addCleanup(patch.stop)

    def answer(self):
        if isinstance(self.events, Exception):
            raise self.events
        return self.events

    def log(self):
        path = os.path.join(self.cache, "auto-switch.log")
        with open(path, encoding="utf-8") as handle:
            return handle.read().splitlines()


class TestWhichWindowsCount(unittest.TestCase):
    def counts(self, *accounts):
        return auto_switch.counts_model(model.Snapshot(accounts=list(accounts)))

    def test_fable_counts_while_some_account_can_serve_it(self):
        for accounts, expected in (
                ([account(1, True, d7=50, fable=97)], True),
                ([account(1, True, d7=50, fable=98)], False),
                ([account(1, True, d7=99, fable=50)], False),
                ([account(1, True, h5=95, d7=50, fable=50)], False),
                ([account(1, True, h5=90, d7=50, fable=50)], True),
                # The other accounts must be ones it could move to.
                ([account(1, True, d7=9, fable=99), account(2, d7=9, fable=9)], True),
                ([account(1, True, d7=9, fable=99),
                  account(2, h5=85, d7=9, fable=9)], False),
                ([account(1, True, d7=9, fable=99),
                  account(2, ok=False, d7=9, fable=9)], False),
                # No Fable window at all.
                ([account(1, True, h5=1, d7=1)], False)):
            with self.subTest(accounts):
                self.assertIs(self.counts(*accounts), expected)

    def test_the_last_reading_stands_in_for_a_missing_one(self):
        active = account(1, True, d7=50, fable=99)
        active.last_good, active.metrics = active.metrics, []
        self.assertFalse(self.counts(active))

    def test_the_arguments(self):
        snap = model.Snapshot(accounts=[account(1, True, d7=1, fable=1)])
        found = auto_switch.arguments(snap)
        self.assertEqual(found, [
            "--strategy", "weekly-first", "--threshold", "85",
            "--weekly-threshold", "98", "--model", "Fable"])
        snap.accounts[0].metrics.pop()
        self.assertEqual(auto_switch.arguments(snap), found[:-2])


class TestOnAndOff(Home):
    def test_it_is_off_until_someone_turns_it_on(self):
        self.assertFalse(auto_switch.is_on())
        self.assertFalse(auto_switch.run_once(NOW)["on"])
        self.auto.assert_not_called()

    def test_turning_it_on_lets_open_sessions_go_on(self):
        self.assertTrue(auto_switch.set_on(True)["on"])
        self.config_set.assert_called_once_with(
            "claude.disableAccountDialog", "true")
        self.assertTrue(auto_switch.is_on())
        self.assertFalse(auto_switch.set_on(False)["on"])
        self.assertFalse(auto_switch.is_on())

    def test_it_stays_off_when_the_engine_cannot(self):
        auto_switch.engine.keeps_session_tokens.return_value = False
        self.assertTrue(auto_switch.set_on(True)["error"])
        auto_switch.engine.keeps_session_tokens.return_value = True
        self.config_set.side_effect = cswap.CswapError("no")
        self.assertEqual(auto_switch.set_on(True)["error"], "no")
        self.assertFalse(auto_switch.is_on())


class TestRunOnce(Home):
    def setUp(self):
        super().setUp()
        auto_switch.set_on(True)

    def run_at(self, minutes=0):
        return auto_switch.run_once(NOW + timedelta(minutes=minutes))

    def test_nothing_to_do_says_nothing(self):
        told = self.run_at()
        self.assertEqual((told["switched"], told["title"], told["text"]),
                         (False, "", ""))

    def test_a_switch_names_both_accounts_and_the_window(self):
        self.events = [poll(**{"5h": 86.2, "7d": 40.0, "Fable": 98.0}), SWITCH]
        told = self.run_at()
        self.assertTrue(told["switched"])
        self.assertEqual(told["title"], "Switched to 2@x.com")
        self.assertEqual(told["body"], "1@x.com: 5h 86%, Fable 98%")
        self.assertIn("to 2@x.com (5h 86%, Fable 98%)", told["text"])
        # It is still what the menu shows afterwards.
        self.events = [poll(**{"5h": 1.0}), STAY]
        self.assertEqual(self.run_at(1)["text"], told["text"])

    def test_an_account_that_cannot_be_read(self):
        self.events = [poll(), {**SWITCH, "trigger": "failover"}]
        self.assertEqual(self.run_at()["body"],
                         "1@x.com: its usage could not be read")

    def test_every_account_empty_is_said_once_and_asked_less_often(self):
        self.events = [poll(**{"7d": 100.0}), {
            "event": "all-exhausted",
            "earliestResetAt": (NOW + timedelta(hours=2)).isoformat()}]
        first = self.run_at()
        self.assertIn("at its limit", first["title"])
        self.assertTrue(first["body"])
        self.run_at(5)
        self.assertEqual(self.auto.call_count, 1)
        self.assertEqual(self.run_at(11)["title"], "")
        self.assertEqual(self.auto.call_count, 2)
        # Right after the first reset, not ten minutes later.
        self.events[1]["earliestResetAt"] = (
            NOW + timedelta(minutes=24)).isoformat()
        self.run_at(22)
        self.events = [poll(**{"7d": 0.0}), STAY]
        self.assertEqual(self.run_at(25)["text"], "")
        self.assertEqual(self.auto.call_count, 4)

    def test_a_clock_set_back_does_not_stop_it(self):
        self.events = [{"event": "all-exhausted", "earliestResetAt": None}]
        self.run_at()
        self.run_at(-600)
        self.assertEqual(self.auto.call_count, 2)

    def test_only_a_lasting_failure_is_told_and_only_once(self):
        self.events = cswap.CswapError("offline")
        titles = [self.run_at(n)["title"] for n in range(25)]
        self.assertEqual([n for n, title in enumerate(titles) if title], [9])
        self.assertEqual(auto_switch.status()["text"], "Failed: offline")
        self.events = [poll(), STAY]
        self.assertEqual(self.run_at(26)["text"], "")

    def test_an_error_event_is_a_failure(self):
        self.events = [{"event": "error", "message": "lock busy"}]
        self.assertEqual(self.run_at()["text"], "Failed: lock busy")

    def test_a_dead_login_is_named(self):
        self.events = [poll(), {"event": "account-quarantined", "number": "2",
                                "email": "2@x.com", "reason": "x"}, STAY]
        told = self.run_at()
        self.assertEqual(told["title"], "Sign in again")
        self.assertIn("2@x.com", told["body"])
        self.events[2:] = [{**SWITCH, "to": {"number": 3, "email": "3@x.com"}}]
        told = self.run_at(1)
        self.assertEqual(told["title"], "Switched to 3@x.com")
        self.assertIn("Sign in again: 2@x.com", told["body"])

    def test_turned_off_during_a_look_it_stays_off(self):
        def answer(_args):
            auto_switch.set_on(False)
            return [poll(), STAY]
        self.auto.side_effect = answer
        self.assertFalse(self.run_at()["on"])
        self.assertFalse(auto_switch.is_on())

    def test_two_programs_do_not_look_at_once(self):
        held = auto_switch.portable.lock(
            os.path.join(self.cache, "auto-switch.lock"))
        self.addCleanup(held.close)
        self.assertFalse(self.run_at()["switched"])
        self.auto.assert_not_called()

    def test_the_log_keeps_what_changed(self):
        for n in range(3):
            self.run_at(n)
        self.assertEqual(len(self.log()), 2)     # "on", then one look
        self.events = [poll(**{"5h": 86.0}), SWITCH]
        self.run_at(4)
        self.assertEqual(len(self.log()), 3)
        entry = json.loads(self.log()[-1].split(" ", 1)[1])
        self.assertTrue(entry["model"])
        self.assertEqual(entry["events"][0]["windowsPct"], {"1": {"5h": 86.0}})


class TestTheCommand(unittest.TestCase):
    def ask(self, code, out="", err=""):
        import subprocess
        done = subprocess.CompletedProcess([], code, stdout=out, stderr=err)
        with mock.patch.object(cswap, "_binary", return_value="cswap"), \
                mock.patch.object(cswap, "_exec", return_value=done) as run:
            events = cswap.auto(["--threshold", "85"])
        self.assertEqual(run.call_args.args[0], [
            "cswap", "auto", "--once", "--json", "--threshold", "85"])
        return events

    def test_events_count_whatever_the_exit_code(self):
        for code in (0, 1, 2, 3):
            self.assertEqual(
                self.ask(code, 'noise\n{"event": "poll"}\n{"x": 1}\n'),
                [{"event": "poll"}])

    def test_no_events_is_an_error_with_its_reason(self):
        with self.assertRaisesRegex(cswap.CswapError, "unknown option"):
            self.ask(2, err="unknown option")


class TestParity(unittest.TestCase):
    def test_the_mac_app_looks_as_often(self):
        path = (Path(__file__).resolve().parent.parent / "macos-swift" / "Sources"
                / "AISmartbar" / "AutoSwitchStatus.swift")
        found = re.search(r"everySeconds: TimeInterval = (\d+)",
                          path.read_text(encoding="utf-8"))
        self.assertEqual(int(found.group(1)), auto_switch.EVERY_SECONDS)


if __name__ == "__main__":
    unittest.main()
