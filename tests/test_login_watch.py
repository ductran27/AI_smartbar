"""Tests for smartbar.core.login_watch: noticing a Claude Code /login."""
import json
import os
import re
import tempfile
import unittest
from unittest import mock

import smartbar
from smartbar.core import login_watch

SWIFT_SOURCE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(smartbar.__file__))),
    "macos-swift", "Sources", "AISmartbar", "LoginWatch.swift")


def config(email="a@x.com", account="acc-a", org="org-a", at=1, **extra):
    return json.dumps({"numStartups": 3, **extra, "oauthAccount": {
        "accountUuid": account, "emailAddress": email,
        "organizationUuid": org, "profileFetchedAt": at}})


class WatchCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, ".claude.json")
        self.watch = login_watch.LoginWatch(self.path)

    def write(self, text):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(text)


class TestPoll(WatchCase):
    def test_the_first_read_is_only_a_baseline(self):
        self.write(config())
        self.assertFalse(self.watch.poll())
        self.assertEqual(self.watch.login.email, "a@x.com")

    def test_another_account_is_a_new_login_once(self):
        self.write(config())
        self.watch.poll()
        self.write(config("bb@x.com", "acc-b", "org-b"))
        self.assertTrue(self.watch.poll())
        self.assertFalse(self.watch.poll())

    def test_the_same_account_signing_in_again_counts(self):
        self.write(config(at=1))
        self.watch.poll()
        self.write(config(at=22))
        self.assertTrue(self.watch.poll())

    def test_ordinary_config_writes_do_not(self):
        self.write(config())
        self.watch.poll()
        self.write(config(projects={"p": 1}))
        self.assertFalse(self.watch.poll())

    def test_signing_out_is_known_but_is_not_a_login(self):
        self.write(config())
        self.watch.poll()
        self.write(json.dumps({"numStartups": 4}))
        self.assertFalse(self.watch.poll())
        self.assertEqual(self.watch.login, login_watch.Login())
        self.write(config())
        self.assertTrue(self.watch.poll())

    def test_a_half_written_file_is_read_again(self):
        self.write(config())
        self.watch.poll()
        self.write(config("bb@x.com", "acc-b")[:40])
        self.assertFalse(self.watch.poll())
        self.assertEqual(self.watch.login.email, "a@x.com")
        self.write(config("bb@x.com", "acc-b"))
        self.assertTrue(self.watch.poll())

    def test_a_missing_file_is_unknown_not_signed_out(self):
        self.assertFalse(self.watch.poll())
        self.assertIsNone(self.watch.login)


class TestPath(unittest.TestCase):
    def test_config_dir_wins_over_home(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": folder}):
            self.assertEqual(login_watch.config_path(),
                             os.path.join(folder, ".claude.json"))


class TestSwiftParity(unittest.TestCase):
    def test_the_timings_match(self):
        if not os.path.exists(SWIFT_SOURCE):
            self.skipTest("macos-swift/ is not in this checkout")
        with open(SWIFT_SOURCE, encoding="utf-8") as handle:
            found = dict(re.findall(
                r"static let (\w+): TimeInterval = (\d+)", handle.read()))
        self.assertEqual(found, {
            "watchSeconds": str(login_watch.WATCH_SECONDS),
            "settleSeconds": str(login_watch.SETTLE_SECONDS)})


if __name__ == "__main__":
    unittest.main()
