"""The claude-swap version check and update."""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from smartbar.core import cswap, engine


class Venv(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def install(self, *versions, under="pipx/venvs"):
        """A tool venv that holds these claude_swap releases."""
        venv = os.path.join(self.tmp.name, *under.split("/"), "claude-swap")
        site = os.path.join(venv, "lib", "python3.14", "site-packages")
        for version in versions:
            os.makedirs(os.path.join(site, f"claude_swap-{version}.dist-info"))
        python = os.path.join(venv, "bin", "python")
        patch = mock.patch.object(cswap, "venv_python", return_value=python)
        patch.start()
        self.addCleanup(patch.stop)


class TestVersion(Venv):
    def test_old_and_new(self):
        for version, old in (("0.22.0", True), ("0.26.0", True),
                             ("1.6.9", True), ("1.7.0", False),
                             ("1.10.0", False)):
            with self.subTest(version):
                self.setUp()
                self.install(version)
                self.assertEqual(engine.version(), version)
                self.assertEqual(engine.outdated(), old)
                self.assertEqual(engine.keeps_session_tokens(), not old)
                self.assertEqual(bool(engine.notice()), old)

    def test_the_newest_of_two_leftovers_counts(self):
        self.install("0.22.0", "1.10.0", "1.9.0")
        self.assertEqual(engine.version(), "1.10.0")

    def test_unknown_is_neither_old_nor_trusted(self):
        with mock.patch.object(cswap, "venv_python", return_value=None):
            self.assertEqual(engine.version(), "")
            self.assertFalse(engine.outdated())
            self.assertFalse(engine.keeps_session_tokens())
            self.assertEqual(engine.notice(), "")


class TestUpgrade(Venv):
    def run_upgrade(self, returncode=0, stderr="", platform="linux"):
        done = subprocess.CompletedProcess([], returncode, stdout="", stderr=stderr)
        with mock.patch.object(engine.shutil, "which",
                               side_effect=lambda tool, path: f"/bin/{tool}"), \
                mock.patch.object(engine.sys, "platform", platform), \
                mock.patch.object(engine.subprocess, "run",
                                  return_value=done) as run:
            return engine.upgrade(), run

    def test_it_uses_the_tool_that_installed_it(self):
        wanted = f"claude-swap=={engine.TARGET}"
        for under, argv in (
                ("pipx/venvs", ["/bin/pipx", "install", "--force", wanted]),
                ("uv/tools", ["/bin/uv", "tool", "install", "--force", wanted])):
            with self.subTest(under):
                self.setUp()
                self.install(engine.TARGET, under=under)
                (ok, message), run = self.run_upgrade()
                self.assertTrue(ok, message)
                self.assertEqual(run.call_args[0][0], argv)

    def test_a_failed_update_says_why(self):
        self.install("0.22.0")
        (ok, message), _ = self.run_upgrade(1, "line one\nneeds Python 3.12")
        self.assertFalse(ok)
        self.assertIn("needs Python 3.12", message)

    def test_an_update_that_changed_nothing_is_a_failure(self):
        self.install("0.22.0")
        (ok, _), _ = self.run_upgrade()
        self.assertFalse(ok)

    @unittest.skipIf(sys.platform == "win32", "faked platform")
    def test_windows_gets_the_command_to_run(self):
        self.install("0.22.0")
        (ok, message), run = self.run_upgrade(platform="win32")
        self.assertFalse(ok)
        self.assertIn(f"pipx install --force claude-swap=={engine.TARGET}", message)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
