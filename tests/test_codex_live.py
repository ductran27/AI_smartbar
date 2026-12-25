"""Limits asked from Codex itself (core/codex_live.py) and several homes.

No test starts the real `codex`: a stub speaks its protocol, or the question
itself is replaced.
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from smartbar.core import codex, codex_live
from tests.test_codex import _rl, _win, _write_auth, _write_rollout

NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)

# Answers as the file `answer` in its CODEX_HOME says and notes every line it
# was sent in `asked`. Without that file it hangs, together with a child that
# holds its output open.
STUB = '''#!%s
import json, os, subprocess, sys, time
home = os.environ["CODEX_HOME"]
def say(message): print(json.dumps(message), flush=True)
if not os.path.exists(home + "/answer"):
    child = subprocess.Popen(["sleep", "60"])
    open(home + "/pids", "w").write("%%d %%d" %% (os.getpid(), child.pid))
    time.sleep(60)
for line in sys.stdin:
    open(home + "/asked", "a").write(line)
    message = json.loads(line)
    if message["method"] == "initialize":
        say({"method": "remoteControl/status/changed", "params": {}})
        say({"id": message["id"], "result": {"userAgent": "stub"}})
    elif "id" in message:
        print("not json", flush=True)
        say({"method": "account/rateLimits/updated", "params": {}})
        say({"method": "item/tool/call", "id": message["id"], "params": {}})
        say(dict(json.load(open(home + "/answer")), id=message["id"]))
''' % sys.executable


def _answer(pct, resets, plan="pro", account="", **more):
    window = {"usedPercent": pct, "windowDurationMins": 10080,
              "resetsAt": int(resets)}
    limits = {"limitId": "codex", "limitName": None, "primary": window,
              "secondary": None, "planType": plan}
    return {"rateLimits": limits, "rateLimitsByLimitId": {"codex": limits},
            "accountId": account, **more}


@unittest.skipIf(os.name == "nt", "the stub is a script")
class TestAsking(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "codex"
        self.home.mkdir()
        stub = Path(tmp.name) / "stub"
        stub.write_text(STUB)
        stub.chmod(0o755)
        patch = mock.patch.dict(os.environ, {
            "SMARTBAR_OPENAI_LIVE": "on", "SMARTBAR_CODEX_BIN": str(stub),
            "SMARTBAR_CACHE_DIR": str(Path(tmp.name) / "cache")})
        patch.start()
        self.addCleanup(patch.stop)

    def reply(self, message):
        (self.home / "answer").write_text(json.dumps(message))

    def ask(self, seconds=0, login=("a@x.com", "acct-a"), **kwargs):
        return codex_live.answers({str(self.home): list(login)},
                                  NOW + timedelta(seconds=seconds),
                                  **kwargs).get(str(self.home))

    def asked(self):
        path = self.home / "asked"
        return ([json.loads(line) for line in path.read_text().splitlines()]
                if path.exists() else [])

    def test_only_the_reading_method_is_ever_sent(self):
        self.reply({"result": _answer(98, 1798434279, account="acct-a")})
        answer = self.ask()
        self.assertEqual([m["method"] for m in self.asked()],
                         ["initialize", "initialized", "account/rateLimits/read"])
        self.assertEqual(answer["limits"], [{
            "limit_id": "codex", "limit_name": None, "plan_type": "pro",
            "primary": {"used_percent": 98, "window_minutes": 10080,
                        "resets_at": 1798434279}, "secondary": None}])
        # The method that spends a saved reset is not even named.
        self.assertNotIn("consume", Path(codex_live.__file__).read_text())

    def test_an_answer_is_kept_for_three_minutes(self):
        self.reply({"result": _answer(10, 1798434279)})
        self.ask()
        self.reply({"result": _answer(20, 1798434279)})

        def pct(*args, **kwargs):
            return self.ask(*args, **kwargs)["limits"][0]["primary"]["used_percent"]
        self.assertEqual(pct(179), 10)
        self.assertEqual(pct(180), 20)
        self.reply({"result": _answer(30, 1798434279)})
        self.assertEqual(pct(181, fresh=True), 30)
        self.reply({"result": _answer(40, 1798434279)})
        self.assertEqual(pct(182, login=("b@x.com", "")), 40)

    def test_a_failure_is_no_answer_and_waits_like_one(self):
        self.reply({"result": _answer(10, 1798434279)})
        self.ask()
        self.reply({"error": {"code": -32000, "message": "not signed in"}})
        self.assertIsNone(self.ask(200))
        count = len(self.asked())
        self.assertIsNone(self.ask(260))
        self.assertEqual(len(self.asked()), count)

    def test_an_answer_for_another_account_is_refused(self):
        self.reply({"result": _answer(10, 1798434279, account="acct-b")})
        self.assertIsNone(self.ask())

    def test_an_answer_without_limits_is_refused(self):
        self.reply({"result": {"rateLimits": None}})
        self.assertIsNone(self.ask())

    def test_a_silent_codex_is_stopped_with_its_children(self):
        with mock.patch.object(codex_live, "TIMEOUT_S", 2):
            start = time.monotonic()
            self.assertIsNone(self.ask())
        self.assertLess(time.monotonic() - start, 30)
        for pid in map(int, (self.home / "pids").read_text().split()):
            for _ in range(50):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                self.fail(f"{pid} is still running")

    def test_off_never_starts_codex(self):
        os.environ["SMARTBAR_OPENAI_LIVE"] = "off"
        with mock.patch.object(codex_live.subprocess, "Popen") as popen:
            self.assertIsNone(self.ask())
        popen.assert_not_called()

    def test_a_missing_binary_is_no_answer(self):
        os.environ["SMARTBAR_CODEX_BIN"] = str(self.home / "nothing")
        self.assertIsNone(self.ask())


class TestFinding(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.user = Path(tmp.name)
        for patch in (
                mock.patch.dict(os.environ, {
                    "HOME": tmp.name, "USERPROFILE": tmp.name,
                    "SMARTBAR_CODEX_BIN": "", "PATH": tmp.name}),
                mock.patch.object(codex_live, "_USUAL_DIRS",
                                  ("~/.npm-global/bin",))):
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, name, age=0):
        path = self.user / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        path.chmod(0o755)
        os.utime(path, (1000 - age, 1000 - age))
        return str(path)

    @unittest.skipIf(os.name == "nt", "PATHEXT")
    def test_where_codex_is_looked_for(self):
        self.assertIsNone(codex_live._binary())
        releases = ".codex/packages/app-server-daemon/releases/%s/bin/codex"
        self.put(releases % "0.9.0", age=5)
        newest = self.put(releases % "0.10.0")
        self.assertEqual(codex_live._binary(), newest)
        for name in (".npm-global/bin/codex", "codex"):
            path = self.put(name)
            self.assertEqual(codex_live._binary(), path)

    def test_the_child_finds_node_and_its_home(self):
        env = codex_live._environment("/opt/x/bin/codex", "/h/.codex-2")
        self.assertEqual(env["CODEX_HOME"], "/h/.codex-2")
        folders = env["PATH"].split(os.pathsep)
        self.assertEqual(folders[:2], ["/opt/x/bin", str(self.user)])
        self.assertIn(os.path.expanduser("~/.npm-global/bin"), folders)


class TestSavedResets(unittest.TestCase):
    def test_the_count_is_the_servers_and_the_date_the_first_to_end(self):
        later, first = NOW.timestamp() + 9000, NOW.timestamp() + 5000
        rows = [{"status": "available", "expiresAt": later},
                {"status": "available", "expiresAt": first},
                {"status": "redeemed", "expiresAt": first - 100},
                {"status": "available", "expiresAt": NOW.timestamp() - 1},
                {"status": "available", "expiresAt": None}, "?"]
        for saved, expected in (
                (None, (None, "")), ({}, (None, "")),
                ({"availableCount": True}, (None, "")),
                ({"availableCount": 0, "credits": []}, (0, "")),
                ({"availableCount": 2, "credits": None}, (2, "")),
                ({"availableCount": 7, "credits": rows},
                 (7, codex._iso(first)))):
            self.assertEqual(
                codex_live._saved({"rateLimitResetCredits": saved}, NOW),
                expected)


class TestHomes(unittest.TestCase):
    """Two Codex homes, each with its own login. The clock is the real one,
    as auth.json carries its change time."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.one = Path(tmp.name) / "codex"
        self.two = Path(tmp.name) / "codex-2"
        self.cache = Path(tmp.name) / "cache"
        self.one.mkdir()
        self.two.mkdir()
        self.now = datetime.now(timezone.utc)
        self.reset_a = int((self.now + timedelta(days=3)).timestamp())
        self.reset_b = int((self.now + timedelta(days=6)).timestamp())
        self.replies = {}       # home name -> answer, or None when it fails
        self.asked = []

        def ask(_binary, home):
            self.asked.append(os.path.basename(home))
            reply = self.replies.get(os.path.basename(home))
            if reply is None:
                raise codex_live._NoAnswer("offline")
            return reply
        for patch in (
                mock.patch.dict(os.environ, {
                    "SMARTBAR_CODEX_HOME": str(self.one),
                    "SMARTBAR_CACHE_DIR": str(self.cache),
                    "SMARTBAR_OPENAI_FORECAST": "off",
                    "SMARTBAR_OPENAI_LIVE": "on"}),
                mock.patch.object(codex_live, "_binary", return_value="codex"),
                mock.patch.object(codex_live, "_ask", side_effect=ask)):
            patch.start()
            self.addCleanup(patch.stop)
        codex._scan_cache.clear()

    def at(self, minutes):
        return self.now + timedelta(minutes=minutes)

    def share_sessions(self):
        (self.one / "sessions").mkdir()
        try:
            (self.two / "sessions").symlink_to(self.one / "sessions")
        except OSError:
            self.skipTest("no links here")

    def two_logins(self, plan_b="pro"):
        _write_auth(self.one, "a@x.com", "pro", workspace="acct-a")
        _write_auth(self.two, "b@x.com", plan_b, workspace="acct-b")

    def both_answer(self, a=98, b=34):
        self.replies = {
            "codex": _answer(a, self.reset_a, account="acct-a"),
            "codex-2": _answer(b, self.reset_b, account="acct-b")}

    def write(self, *events, home=None):
        """(minutes, % used, reset) or (minutes, % used, reset, plan)."""
        _write_rollout(home or self.one, "rollout-1.jsonl", [
            (codex._iso(self.at(event[0]).timestamp()),
             _rl(primary=_win(10080, event[1], event[2]),
                 plan_type=event[3] if len(event) > 3 else "pro"))
            for event in events])
        codex._scan_cache.clear()

    def poll(self, minutes=0, **kwargs):
        return [(a.email, a.active, a.status, {m.key: m.pct for m in a.metrics})
                for a in codex.accounts(self.at(minutes), **kwargs)]

    def test_two_logins_in_one_folder_keep_their_own_numbers(self):
        self.share_sessions()
        self.two_logins()
        self.write((-9, 97, self.reset_a), (-5, 33, self.reset_b))
        self.both_answer()
        self.assertEqual(self.poll(), [
            ("a@x.com", True, "ok", {"7d": 98}),
            ("b@x.com", False, "ok", {"7d": 34})])
        self.assertEqual([a.fetched_at for a in codex.accounts(self.at(1))],
                         [codex._iso(self.now.timestamp())] * 2)

    def test_the_last_answer_stands_with_its_age(self):
        for shared in (False, True):
            with self.subTest(shared=shared):
                if shared:
                    self.share_sessions()
                self.two_logins()
                self.both_answer()
                self.poll(fresh=True)
                self.replies = {}
                self.write((4, 99, self.reset_a), (5, 36, self.reset_b))
                self.assertEqual(self.poll(6), [
                    ("a@x.com", True, "ok", {"7d": 98}),
                    ("b@x.com", False, "ok", {"7d": 34})])
                self.assertEqual(codex.accounts(self.at(7))[0].fetched_at,
                                 codex._iso(self.now.timestamp()))
                # Its window over, the budget is back.
                self.assertEqual(self.poll(4 * 1440)[0][3], {"7d": 0})
                shutil.rmtree(self.one / "sessions")

    def test_a_shared_folder_gives_no_numbers_to_either_login(self):
        self.share_sessions()
        self.write((-9, 97, self.reset_a), (-5, 33, self.reset_b, "plus"))
        self.two_logins(plan_b="plus")
        self.assertEqual([row[3] for row in self.poll()], [{}, {}])
        self.assertEqual([a.plan for a in codex.accounts(self.at(1))],
                         ["Pro (More)", "Plus"])

    def test_a_guess_of_an_earlier_version_goes(self):
        self.share_sessions()
        self.two_logins()
        self.cache.mkdir()
        window = {"label": "7d", "short": "7d", "pct": 33.0,
                  "resets_at": codex._iso(self.reset_b),
                  "at": codex._iso(self.now.timestamp())}
        (self.cache / "openai-accounts.json").write_text(json.dumps({
            "active": "a@x.com", "cutoff": "", "accounts": {"a@x.com": {
                "plan": "Pro", "planType": "pro", "metrics": {"7d": window}}}}))
        self.assertEqual(self.poll()[0][3], {})

    def test_one_account_in_two_homes_can_share_its_folder(self):
        self.share_sessions()
        for home in (self.one, self.two):
            _write_auth(home, "a@x.com", "pro", workspace="acct-a")
        self.write((-9, 97, self.reset_a))
        self.assertEqual(self.poll(), [("a@x.com", True, "ok", {"7d": 97})])

    def test_an_unreadable_second_login_still_shares_the_folder(self):
        self.share_sessions()
        _write_auth(self.one, "a@x.com", "pro", workspace="acct-a")
        (self.two / "auth.json").write_text("{half")
        self.write((-9, 97, self.reset_a))
        self.assertEqual(self.poll(), [("a@x.com", True, "ok", {})])

    def test_switched_off_the_session_files_count_again(self):
        _write_auth(self.one, "a@x.com", "pro", workspace="acct-a")
        self.both_answer()
        self.poll()
        self.write((4, 99, self.reset_a))
        with mock.patch.dict(os.environ, {"SMARTBAR_OPENAI_LIVE": "off"}):
            self.assertEqual(self.poll(6)[0][3], {"7d": 99})

    def test_homes_with_their_own_folders_need_no_answer(self):
        self.two_logins()
        self.write((-9, 97, self.reset_a))
        self.write((-5, 33, self.reset_b), home=self.two)
        self.assertEqual([row[3] for row in self.poll()],
                         [{"7d": 97}, {"7d": 33}])

    def test_one_account_in_two_homes_is_one_card_asked_once(self):
        _write_auth(self.one, "a@x.com", "pro", workspace="acct-a")
        _write_auth(self.two, "a@x.com", "pro", workspace="acct-a")
        self.both_answer()
        self.assertEqual(self.poll(), [("a@x.com", True, "ok", {"7d": 98})])
        self.assertEqual(self.asked, ["codex"])

    def test_the_home_codex_is_started_with_is_the_main_one(self):
        user = self.one.parent
        for name in (".codex", ".codex-2"):
            (user / name).mkdir()
            _write_auth(user / name)
        (user / ".codex-notes").mkdir()
        with mock.patch.dict(os.environ, {
                "HOME": str(user), "USERPROFILE": str(user),
                "SMARTBAR_CODEX_HOME": "", "CODEX_HOME": str(user / ".codex-2")}):
            self.assertEqual([os.path.basename(home) for home in codex._homes()],
                             [".codex-2", ".codex"])

    def test_an_old_copy_of_a_login_is_not_used(self):
        self.two_logins()
        backup = self.one.parent / "codex-backup"
        backup.mkdir()
        _write_auth(backup, "b@x.com", "pro", workspace="acct-b")
        os.utime(backup / "auth.json", (1000, 1000))
        self.both_answer()
        self.poll()
        self.assertEqual(sorted(self.asked), ["codex", "codex-2"])

    def test_a_second_login_goes_once_it_signs_out(self):
        self.two_logins()
        self.both_answer()
        self.poll()
        with self.assertRaisesRegex(ValueError, "sign out"):
            codex.remove_account("b@x.com")
        (self.two / "auth.json").unlink()
        self.assertEqual(self.poll(1)[1],
                         ("b@x.com", False, "signed_out", {"7d": 34}))
        codex.remove_account("b@x.com")
        self.assertEqual([row[0] for row in self.poll(2)], ["a@x.com"])

    def test_a_new_login_of_the_second_home_starts_clean(self):
        self.two_logins()
        self.write((-5, 33, self.reset_b), home=self.two)
        self.poll()
        (self.two / "auth.json").unlink()
        self.poll(1)
        _write_auth(self.two, "c@x.com", "pro", workspace="acct-c")
        self.assertEqual(self.poll(2)[1], ("c@x.com", False, "ok", {}))

    def test_the_answer_replaces_the_plan_and_the_windows(self):
        _write_auth(self.one, "a@x.com", "plus", workspace="acct-a")
        self.write((-5, 80, self.reset_a, "plus"))
        self.assertEqual(self.poll()[0][3], {"7d": 80})
        self.replies = {"codex": _answer(5, self.reset_b, plan="pro")}
        self.replies["codex"]["rateLimitsByLimitId"]["codex"]["primary"][
            "windowDurationMins"] = 300
        self.assertEqual(self.poll(4)[0][3], {"5h": 5})
        self.assertEqual(codex.accounts(self.at(4))[0].plan, "Pro (More)")
        # Offline again, the plan the server named still counts.
        self.replies = {}
        self.assertEqual(self.poll(8)[0][3], {"5h": 5})

    def test_a_login_that_changes_during_the_question_is_not_answered(self):
        _write_auth(self.one, "a@x.com", "pro", workspace="acct-a")

        def ask(_binary, _home):
            _write_auth(self.one, "b@x.com", "pro", workspace="acct-b")
            return _answer(98, self.reset_a)
        with mock.patch.object(codex_live, "_ask", side_effect=ask):
            self.assertEqual(self.poll()[0][3], {})
        self.both_answer(a=7)
        self.replies["codex"]["accountId"] = "acct-b"
        self.assertEqual(self.poll(1)[0], ("b@x.com", True, "ok", {"7d": 7}))

    def test_saved_resets_reach_the_card_and_the_mac(self):
        self.two_logins()
        self.both_answer()
        ends = int((self.now + timedelta(days=2)).timestamp())
        self.replies["codex"]["rateLimitResetCredits"] = {
            "availableCount": 1, "credits": [{"expiresAt": ends}]}
        self.replies["codex-2"]["rateLimitResetCredits"] = {
            "availableCount": 2, "credits": None}
        a, b = codex.accounts(self.now)
        self.assertEqual((a.saved_resets, a.saved_resets_until),
                         (1, codex._iso(ends)))
        self.assertEqual((b.saved_resets, b.saved_resets_until), (2, ""))
        texts = [row["savedResetsText"]
                 for row in codex.payload(self.now)["accounts"]]
        self.assertRegex(texts[0], "^1 saved reset, use by ")
        self.assertEqual(texts[1], "2 saved resets")
        # Signed out, a count without an end date could stand for good.
        (self.two / "auth.json").unlink()
        self.assertIsNone(codex.accounts(self.at(1))[1].saved_resets)

    def test_a_refresh_asks_again_at_once(self):
        _write_auth(self.one, "a@x.com", "pro", workspace="acct-a")
        self.both_answer(a=10)
        self.poll()
        self.both_answer(a=20)
        self.assertEqual(self.poll(1)[0][3], {"7d": 10})
        self.assertEqual(self.poll(1, fresh=True)[0][3], {"7d": 20})


if __name__ == "__main__":
    unittest.main()
