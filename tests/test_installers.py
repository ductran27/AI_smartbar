"""The POSIX installers, run for real against stubs and a temporary HOME.

Every tool that could reach the tester's machine (launchctl, systemctl,
crontab, pkill, git, cswap …) is a stub that comes first on PATH, and HOME is
a temporary folder. macos-swift.sh and macos.sh build and register an app, so
only their last part, after the app is in place, is run here.
"""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL = os.path.join(REPO, "install")
WORKFLOW = os.path.join(REPO, ".github", "workflows", "release-dmg.yml")


def read(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def step_script(name: str) -> str:
    """The shell body of one step of the release workflow."""
    step = read(WORKFLOW).split(f"- name: {name}\n")[1].split("\n      - ")[0]
    body = step.split("run: |\n")[1]
    return re.sub(r"^ {10}", "", body, flags=re.M)


@unittest.skipIf(sys.platform == "win32" or shutil.which("bash") is None,
                 "needs bash")
class ShellTest(unittest.TestCase):
    STUBS = ("launchctl", "systemctl", "pkill", "pgrep", "setsid", "nohup",
             "crontab", "sleep", "git", "gtk-update-icon-cache")

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        self.bin = os.path.join(self.home, ".local", "bin")
        self.calls = os.path.join(self.tmp, "calls")
        os.makedirs(self.bin)
        for tool in self.STUBS:
            self.stub(tool, "exit 0")
        self.stub("python3", f'exec "{sys.executable}" "$@"')
        # System folders only, so that the tester's own cswap is not found.
        self.env = {"HOME": self.home, "CALLS": self.calls,
                    "PATH": self.bin + ":/usr/bin:/bin:/usr/sbin:/sbin",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "SMARTBAR_CONFIG_DIR": os.path.join(self.tmp, "config")}

    def stub(self, tool, body):
        path = os.path.join(self.bin, tool)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write('#!/bin/sh\necho "%s $*" >> "%s"\n%s\n'
                         % (tool, self.calls, body))
        os.chmod(path, 0o755)

    def engine(self, version):
        """A cswap whose own venv holds claude-swap `version`."""
        venv = os.path.join(self.tmp, "venv")
        os.makedirs(os.path.join(venv, "lib", "python3.12", "site-packages",
                                 f"claude_swap-{version}.dist-info"))
        python = os.path.join(venv, "bin", "python")
        os.makedirs(os.path.dirname(python))
        open(python, "w").close()
        with open(os.path.join(self.bin, "cswap"), "w") as handle:
            handle.write(f"#!{python}\n")
        os.chmod(os.path.join(self.bin, "cswap"), 0o755)

    def run_script(self, argv, **env):
        if os.path.exists(self.calls):
            os.unlink(self.calls)
        return subprocess.run(argv, env={**self.env, **env}, text=True,
                              capture_output=True, stdin=subprocess.DEVNULL,
                              timeout=60)

    def called(self):
        return read(self.calls) if os.path.exists(self.calls) else ""


class TestTheUpdateAgentInstaller(ShellTest):
    def setUp(self):
        super().setUp()
        self.plist = os.path.join(self.home, "Library", "LaunchAgents",
                                  "com.ductran.ai-smartbar.update.plist")

    def install(self, *args, **env):
        done = self.run_script([os.path.join(INSTALL, "macos-update.sh"),
                                "--channel", "release", *args], **env)
        self.assertEqual(done.returncode, 0, done.stderr)
        return self.called()

    def test_a_reload_an_update_deferred_happens_on_the_next_manual_run(self):
        self.assertIn("launchctl load", self.install())
        self.assertNotIn("launchctl load", self.install())      # current
        changed = {"SMARTBAR_UPDATE_INTERVAL": "1800"}
        self.assertNotIn("launchctl", self.install(SMARTBAR_UPDATE_APPLY="1",
                                                   **changed))
        self.assertIn("launchctl load", self.install(**changed))
        self.assertNotIn("launchctl load", self.install(**changed))

    @unittest.skipIf(sys.platform != "darwin", "the plist is for launchd")
    def test_the_plist_is_valid_and_leaves_its_children_alone(self):
        self.install()
        with open(self.plist, "rb") as handle:
            self.assertTrue(plistlib.load(handle)["AbandonProcessGroup"])


class TestARestartLeavesTheEngineAlone(unittest.TestCase):
    def test_the_app_agents_do_not_take_their_children_down(self):
        for name in ("macos-swift.sh", "macos.sh"):
            with self.subTest(script=name):
                body = read(os.path.join(INSTALL, name))
                plist = body[body.index('cat > "$PLIST" <<EOF\n'):]
                plist = plist[plist.index("<?xml"):plist.index("\nEOF\n")]
                plist = re.sub(r"\$\{\w+\}", "", plist)
                self.assertTrue(plistlib.loads(plist.encode("utf-8"))
                                ["AbandonProcessGroup"])


class TestOptingOutOfUpdates(ShellTest):
    """--no-auto-update on a device that already has the update agent."""

    def tail(self, name, auto_update="0", **env):
        """Run `name` from the point where the app is installed."""
        script = read(os.path.join(INSTALL, name))
        tail = script[script.index("\n# An old claude-swap"):]
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(repo, "install"), exist_ok=True)
        update = os.path.join(repo, "install", "macos-update.sh")
        with open(update, "w", encoding="utf-8") as handle:
            handle.write('#!/bin/sh\necho "macos-update.sh $*" >> "$CALLS"\n')
        os.chmod(update, 0o755)
        if not os.path.lexists(os.path.join(repo, "smartbar")):
            os.symlink(os.path.join(REPO, "smartbar"),
                       os.path.join(repo, "smartbar"))
        return self.run_script(
            ["bash", "-c", "set -euo pipefail; CHANNEL_ARG=()\n" + tail],
            REPO=repo, AUTO_UPDATE=auto_update, **env)

    def test_macos_removes_the_agent(self):
        for name in ("macos-swift.sh", "macos.sh"):
            with self.subTest(script=name):
                self.assertEqual(self.tail(name).returncode, 0)
                self.assertIn("macos-update.sh --uninstall", self.called())

    def test_macos_keeps_the_agent_that_is_running_the_update(self):
        for name in ("macos-swift.sh", "macos.sh"):
            with self.subTest(script=name):
                done = self.tail(name, SMARTBAR_UPDATE_APPLY="1")
                self.assertEqual(done.returncode, 0)
                self.assertNotIn("macos-update.sh", self.called())

    def test_macos_still_installs_the_agent_by_default(self):
        for name in ("macos-swift.sh", "macos.sh"):
            with self.subTest(script=name):
                self.tail(name, auto_update="1")
                self.assertIn("macos-update.sh \n", self.called())

    def test_linux_removes_the_timer_only_outside_an_update(self):
        script = os.path.join(INSTALL, "linux.sh")
        timer = os.path.join(self.home, ".config", "systemd", "user",
                             "ai-smartbar-update.timer")
        os.makedirs(os.path.dirname(timer))
        open(timer, "w").close()
        self.run_script([script, "--no-auto-update"], SMARTBAR_UPDATE_APPLY="1")
        self.assertTrue(os.path.exists(timer))
        done = self.run_script([script, "--no-auto-update"])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(os.path.exists(timer))
        self.assertIn("disable --now ai-smartbar-update.timer", self.called())

    # An engine warning must never fail an installer: the updater would roll
    # the release back.
    def test_an_old_engine_is_named_and_does_not_fail_the_installer(self):
        self.engine("0.22.0")
        runs = [self.tail("macos-swift.sh"), self.tail("macos.sh"),
                self.run_script([os.path.join(INSTALL, "linux.sh")],
                                SMARTBAR_UPDATE_APPLY="1")]
        for done in runs:
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stderr.count("--update-engine"), 1)
            self.assertIn("claude-swap 0.22.0", done.stderr)

    def test_a_current_or_unknown_engine_is_not_mentioned(self):
        self.assertNotIn("claude-swap", self.tail("macos-swift.sh").stderr)
        self.engine("1.8.0")
        self.assertNotIn("claude-swap", self.tail("macos-swift.sh").stderr)


class TestTheReleaseBecomesLatestLast(ShellTest):
    """The DMG updater reads its feed from the latest release, so a release
    without its appcast must not be the latest one."""

    def attach(self, latest):
        """Run the step with `latest` as the tag `gh release view` answers."""
        self.stub("gh", 'case "$*" in "release view --json"*) echo "%s" ;;\n'
                        '  "release view"*) exit 1 ;; esac' % latest)
        done = self.run_script(["bash", "-c", step_script(
            "Attach the DMG and appcast to the release")], TAG="v1.4.10")
        self.assertEqual(done.returncode, 0, done.stderr)
        return [line for line in self.called().splitlines()
                if "release view" not in line]

    def test_the_workflow_marks_it_latest_after_the_upload(self):
        for latest in ("", "v1.4.9", "v1.4.10"):
            with self.subTest(latest=latest):
                create, upload, edit = self.attach(latest)
                self.assertIn("--latest=false", create)
                self.assertIn("appcast.xml", upload)
                self.assertEqual(edit, "gh release edit v1.4.10 --latest")

    def test_a_rerun_for_an_older_tag_leaves_a_newer_feed_alone(self):
        self.assertNotIn("--latest", self.attach("v1.5.0")[-1])

    def test_release_sh_does_not_mark_it_latest(self):
        script = read(os.path.join(INSTALL, "release.sh"))
        create = script[script.index('gh release create "v$NEW"'):]
        self.assertIn("--latest=false", create.split("|| echo")[0])


class TestTheNotaryPreflight(ShellTest):
    STEP = "Check the notary account"

    def check(self, body):
        self.stub("xcrun", body)
        return self.run_script(["bash", "-c", step_script(self.STEP)],
                               AC_API_KEY_PATH="k", AC_API_KEY_ID="i",
                               AC_API_ISSUER_ID="s")

    def test_a_missing_agreement_stops_the_job_with_apples_words(self):
        done = self.check('echo "403 agreement is missing" >&2; exit 69')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("agreement is missing", done.stdout)

    def test_a_working_account_passes_and_prints_no_history(self):
        done = self.check('echo "submission history"')
        self.assertEqual((done.returncode, done.stdout), (0, ""))

    def test_it_runs_before_the_build(self):
        workflow = read(WORKFLOW)
        self.assertLess(workflow.index(self.STEP),
                        workflow.index("./install/package-dmg.sh"))


if __name__ == "__main__":
    unittest.main()
