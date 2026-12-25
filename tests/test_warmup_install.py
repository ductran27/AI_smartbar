"""Runs the real install/macos-warmup.sh in a throwaway HOME.

Every tool that would touch the machine is a stub in front of PATH, and
launchctl only records what it was asked to do.
"""
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "install", "macos-warmup.sh")
LABEL = "com.ductran.ai-smartbar.warmup"

LAUNCHCTL = """#!/bin/sh
echo "$1" >> "$STUB_LOG"
case "$1" in
  load) touch "$STUB_LOADED" ;;
  unload) rm -f "$STUB_LOADED" ;;
  list) [ -e "$STUB_LOADED" ] ;;
esac
"""


@unittest.skipIf(sys.platform != "darwin", "LaunchAgents are macOS only")
class TestWarmupInstaller(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        self.stub = os.path.join(self.tmp, "stub")
        self.agents = os.path.join(self.home, "Library", "LaunchAgents")
        os.makedirs(self.agents)
        self.plist = os.path.join(self.agents, LABEL + ".plist")
        self.calls = os.path.join(self.tmp, "launchctl.log")
        self.loaded = os.path.join(self.tmp, "loaded")
        self._tool("stub", "launchctl", LAUNCHCTL)
        self._tool("stub", "cswap")

    def _tool(self, folder, name, body="#!/bin/sh\nexit 0\n"):
        path = os.path.join(self.tmp, folder, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(body)
        os.chmod(path, 0o755)
        return path

    def _install(self, *path, **extra):
        """Run the installer with `path` folders on PATH; its launchctl verbs."""
        if os.path.exists(self.calls):
            os.remove(self.calls)
        env = {"HOME": self.home, "STUB_LOG": self.calls,
               "STUB_LOADED": self.loaded,
               "SMARTBAR_CONFIG_DIR": os.path.join(self.tmp, "config"),
               "SMARTBAR_CACHE_DIR": os.path.join(self.tmp, "cache"),
               "PATH": os.pathsep.join([self.stub, *path, "/usr/bin", "/bin",
                                        "/usr/sbin", "/sbin"]), **extra}
        self.done = subprocess.run([SCRIPT], env=env, capture_output=True,
                                   text=True, timeout=60)
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as handle:
            return handle.read().split()

    def _plist(self):
        with open(self.plist, "rb") as handle:
            return plistlib.load(handle)

    def _claude(self):
        return self._plist()["EnvironmentVariables"]["SMARTBAR_CLAUDE"]

    def test_an_unchanged_loaded_job_is_not_reloaded(self):
        self._tool("nvm", "claude")
        nvm = os.path.join(self.tmp, "nvm")
        self.assertIn("load", self._install(nvm))
        self.assertEqual(self.done.returncode, 0, self.done.stderr)
        self.assertEqual(self._install(nvm), ["list"])
        self.assertEqual(self.done.returncode, 0, self.done.stderr)
        os.remove(self.loaded)          # same plist, but nothing scheduled
        self.assertIn("load", self._install(nvm))

    def test_unloading_leaves_a_running_ping_alone(self):
        self._tool("nvm", "claude")
        self._install(os.path.join(self.tmp, "nvm"))
        self.assertIs(self._plist()["AbandonProcessGroup"], True)

    def test_an_update_keeps_the_claude_only_the_shell_can_find(self):
        claude = self._tool("nvm", "claude")
        self._install(os.path.join(self.tmp, "nvm"))
        self._tool("other", "claude")
        self.assertEqual(self._install(os.path.join(self.tmp, "other"),
                                       SMARTBAR_UPDATE_APPLY="1"), ["list"])
        self.assertEqual(self.done.returncode, 0, self.done.stderr)
        self.assertEqual(self._claude(), claude)

    def test_an_update_without_claude_keeps_the_agent(self):
        claude = self._tool("nvm", "claude")
        self._install(os.path.join(self.tmp, "nvm"))
        os.remove(claude)
        with open(self.plist, "rb") as handle:
            before = handle.read()
        self.assertEqual(self._install(SMARTBAR_UPDATE_APPLY="1"), [])
        self.assertEqual(self.done.returncode, 0, self.done.stderr)
        with open(self.plist, "rb") as handle:
            self.assertEqual(handle.read(), before)

    def test_a_manual_install_without_claude_fails(self):
        self.assertEqual(self._install(), [])
        self.assertEqual(self.done.returncode, 1)
        self.assertFalse(os.path.exists(self.plist))

    def test_a_manual_install_takes_the_claude_on_path(self):
        self._tool("nvm", "claude")
        self._install(os.path.join(self.tmp, "nvm"))
        newer = self._tool("other", "claude")
        self._install(os.path.join(self.tmp, "other"))
        self.assertEqual(self._claude(), newer)

    def test_an_explicit_claude_wins(self):
        self._tool("nvm", "claude")
        self._tool(os.path.join("home", "bin"), "claude-2")
        self._install(os.path.join(self.tmp, "nvm"),
                      SMARTBAR_CLAUDE="~/bin/claude-2")
        self.assertEqual(self._claude(),
                         os.path.join(self.home, "bin", "claude-2"))

    def test_a_claude_set_in_config_env_needs_no_lookup(self):
        os.makedirs(os.path.join(self.tmp, "config"))
        with open(os.path.join(self.tmp, "config", "config.env"), "w") as handle:
            handle.write("SMARTBAR_CLAUDE=/opt/my/claude\n")
        self._install()
        self.assertEqual(self.done.returncode, 0, self.done.stderr)
        self.assertEqual(self._claude(), "/opt/my/claude")


if __name__ == "__main__":
    unittest.main()
