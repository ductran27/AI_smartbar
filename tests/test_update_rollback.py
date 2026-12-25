"""Tests for the macOS bundle rollback arm of update_runner.run_once().

Why this file exists: this is the code whose stated job is that a bad release
"must never leave a device with no menu bar at all", and nothing exercised it.
tests/e2e-update.sh pins SMARTBAR_UPDATE_TARGETS=linux, so `bundled` is always
False in the one end-to-end test that drives a real failing-installer cycle;
test_runner_portability.py's own docstring disclaims run_once()'s business
logic; and backup_bundle/restore_bundle/BUNDLE_BACKUP appeared nowhere under
tests/ at all. Two real defects lived there because of it — restore_bundle()
throwing away its own failure, and kickstart() being the only subprocess call
in the module with no try/except.

Nothing here touches a real bundle, launchctl or notifier.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from smartbar import update_runner
from smartbar.core import update


class Env(unittest.TestCase):
    """Snapshot the environment: update.enabled() and the notify kill switch
    are both read straight off os.environ at call time."""

    def setUp(self):
        self._env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self._env)))
        os.environ.pop("SMARTBAR_UPDATE", None)
        os.environ.pop("SMARTBAR_UPDATE_NOTIFY", None)


class BundleHome(Env):
    """APP_BUNDLE and BUNDLE_BACKUP are module constants bound to $HOME at
    import time, so they are patched rather than re-derived."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        # addCleanup, not tearDown: unittest runs tearDown BEFORE the cleanups
        # a test registers, and on Windows a still-open handle blocks the
        # delete with WinError 32.
        self.addCleanup(tmp.cleanup)
        self.bundle = os.path.join(tmp.name, "AI_smartbar.app")
        self.backup = self.bundle + ".prev"
        patcher = mock.patch.multiple(update_runner, APP_BUNDLE=self.bundle,
                                      BUNDLE_BACKUP=self.backup)
        patcher.start()
        self.addCleanup(patcher.stop)

    def plant(self, marker):
        binary = os.path.join(self.bundle, "Contents", "MacOS", "AISmartbar")
        os.makedirs(os.path.dirname(binary), exist_ok=True)
        with open(binary, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n")
        os.chmod(binary, 0o755)
        with open(os.path.join(self.bundle, "Contents", "marker"), "w",
                  encoding="utf-8") as handle:
            handle.write(marker)

    def marker(self):
        with open(os.path.join(self.bundle, "Contents", "marker"),
                  encoding="utf-8") as handle:
            return handle.read()


class TestBundleBackupAndRestore(BundleHome):
    def test_restore_puts_the_previous_bundle_back(self):
        self.plant("known-good")
        self.assertTrue(update_runner.backup_bundle())
        self.plant("bad-release")
        self.assertTrue(update_runner.restore_bundle())
        self.assertEqual(self.marker(), "known-good")

    def test_backup_says_no_when_there_is_no_bundle_yet(self):
        self.assertFalse(update_runner.backup_bundle())

    def test_restore_says_no_when_nothing_was_ever_backed_up(self):
        self.assertFalse(update_runner.restore_bundle())

    def test_a_failed_restore_reports_it_and_leaves_no_bundle_at_all(self):
        """The hazard that makes the bool return necessary.

        restore_bundle() takes APP_BUNDLE away before it moves the backup
        into place, so a move that fails leaves the device with nothing. It used to
        return None either way, and the caller kickstarted the LaunchAgent
        regardless — respawning a job whose program had just been deleted.
        """
        self.plant("known-good")
        self.assertTrue(update_runner.backup_bundle())
        with mock.patch.object(update_runner.shutil, "move",
                               side_effect=OSError("no space left on device")):
            self.assertFalse(update_runner.restore_bundle())
        self.assertFalse(os.path.isdir(self.bundle))

    def test_a_bad_bundle_that_cannot_be_deleted_is_not_restored_into(self):
        # The move used to land INSIDE a folder that rmtree had to leave
        # behind, and still counted as a success.
        self.plant("known-good")
        self.assertTrue(update_runner.backup_bundle())
        self.plant("bad-release")
        with mock.patch.object(update_runner.shutil, "rmtree"):
            self.assertTrue(update_runner.restore_bundle())
        self.assertEqual(self.marker(), "known-good")

    def test_a_second_rollback_works_while_the_first_one_is_stuck(self):
        for _ in range(2):
            self.plant("known-good")
            self.assertTrue(update_runner.backup_bundle())
            self.plant("bad-release")
            with mock.patch.object(update_runner.shutil, "rmtree"):
                self.assertTrue(update_runner.restore_bundle())
            self.assertEqual(self.marker(), "known-good")

    @unittest.skipIf(sys.platform == "win32", "no executable bit there")
    def test_a_restored_bundle_without_its_binary_is_not_a_success(self):
        self.plant("known-good")
        self.assertTrue(update_runner.backup_bundle())
        os.unlink(os.path.join(self.backup, "Contents", "MacOS", "AISmartbar"))
        self.assertFalse(update_runner.restore_bundle())


class FakeLaunchd:
    """agent_status/agent_loaded/bootstrap over a scripted list of answers."""

    def __init__(self, statuses, loaded=True, bootstrap_works=False):
        self.statuses, self.loaded = list(statuses), loaded
        self.bootstrap_works, self.bootstraps, self.slept = bootstrap_works, 0, []

    def status(self, label):
        if not self.loaded:
            return None, None
        return (self.statuses.pop(0) if len(self.statuses) > 1
                else self.statuses[0])

    def bootstrap(self, label):
        self.bootstraps += 1
        self.loaded = self.bootstrap_works

    def app_down(self, **kwargs):
        with mock.patch.multiple(
                update_runner, agent_status=self.status,
                agent_loaded=lambda label: self.loaded,
                bootstrap=self.bootstrap), \
             mock.patch.object(update_runner.time, "sleep", self.slept.append):
            return update_runner.app_down(**kwargs)


class TestAnUpdateThatLeavesTheAppStoppedIsAFailure(Env):
    def test_an_app_that_stays_up_is_healthy(self):
        launchd = FakeLaunchd([(41, 0)])
        self.assertEqual(launchd.app_down(), "")
        self.assertIn(update_runner.SETTLE, launchd.slept)

    def test_an_app_that_crashes_seconds_after_launch_is_down(self):
        self.assertIn("exited", FakeLaunchd([(41, 0), (None, 11)]).app_down())

    def test_an_agent_that_will_not_load_is_down_after_one_attempt(self):
        launchd = FakeLaunchd([(41, 0)], loaded=False)
        self.assertIn("not loaded", launchd.app_down())
        self.assertEqual(launchd.bootstraps, 1)

    def test_an_agent_that_was_not_loaded_before_either_is_no_failure(self):
        launchd = FakeLaunchd([(41, 0)], loaded=False)
        self.assertEqual(launchd.app_down(was_loaded=False), "")
        self.assertEqual(launchd.bootstraps, 0)

    def test_a_crash_still_counts_when_it_was_not_loaded_before(self):
        launchd = FakeLaunchd([(41, 0), (None, 11)])
        self.assertIn("exited", launchd.app_down(was_loaded=False))

    def test_an_agent_the_bootstrap_brings_back_is_healthy(self):
        launchd = FakeLaunchd([(41, 0)], loaded=False, bootstrap_works=True)
        self.assertEqual(launchd.app_down(), "")

    def test_a_loaded_job_without_pid_or_failure_is_tolerated(self):
        launchd = FakeLaunchd([(None, 0)])
        self.assertEqual(launchd.app_down(), "")
        self.assertEqual(launchd.bootstraps, 0)


@unittest.skipIf(sys.platform == "win32", "launchctl and getuid are POSIX")
class TestAskingLaunchdWhetherAJobIsLoaded(Env):
    def loaded(self, **run):
        with mock.patch.object(update_runner.subprocess, "run", **run):
            return update_runner.agent_loaded("com.example.app")

    def test_only_an_answer_from_launchd_counts_as_not_loaded(self):
        self.assertTrue(self.loaded(return_value=mock.Mock(returncode=0)))
        self.assertFalse(self.loaded(return_value=mock.Mock(returncode=113)))
        self.assertTrue(self.loaded(
            side_effect=subprocess.TimeoutExpired("launchctl", 10)))


class TestRollbackOnlyRestartsWhatIsThere(Env):
    """run_once()'s failure arm, with git and the installers stubbed out."""

    def drive(self, *, restored, down=""):
        """Run one failing update whose targets include the Swift bundle."""
        plan = update.UpdatePlan(action=update.UPDATE, target_ref="v9.9.9",
                                 target_version="9.9.9", reason="test")
        repo = mock.Mock(head="a" * 40, branch="main", version="9.9.8",
                         dirty=False)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patches = [
            mock.patch.object(update_runner, "CACHE_DIR", tmp.name),
            mock.patch.object(update_runner, "LOG_FILE",
                              os.path.join(tmp.name, "update.log")),
            # run_once() calls logging.basicConfig(filename=LOG_FILE), which
            # opens that file and KEEPS the handle open for the life of the
            # process. POSIX deletes an open file happily; Windows refuses
            # with WinError 32, so the TemporaryDirectory cleanup above blew
            # up on the runner. Logging setup is not what this class is
            # about, so it is stubbed rather than redirected.
            mock.patch.object(update_runner.logging, "basicConfig"),
            mock.patch.object(update_runner, "load_state", return_value={}),
            mock.patch.object(update_runner, "save_state"),
            mock.patch.object(update_runner.portable, "lock",
                              return_value=mock.Mock()),
            mock.patch.object(update_runner.update_git, "fetch"),
            mock.patch.object(update_runner.update_git, "repo_state",
                              return_value=repo),
            mock.patch.object(update_runner.update_git, "checkout",
                              return_value=""),
            mock.patch.object(update_runner.update_git, "restore"),
            mock.patch.object(update_runner.update_git, "version_in_checkout",
                              return_value="9.9.8"),
            mock.patch.object(update_runner, "_plan", return_value=plan),
            mock.patch.object(update_runner, "present_installers",
                              return_value={"macos_swift": True}),
            # The installer failing is what sends run_once() down the arm
            # this whole class is about.
            mock.patch.object(update_runner, "run_installer",
                              return_value="build failed"),
            mock.patch.object(update_runner, "backup_bundle", return_value=True),
            mock.patch.object(update_runner, "agent_loaded", return_value=True),
            mock.patch.object(update_runner, "restore_bundle",
                              return_value=restored),
            mock.patch.object(update_runner, "kickstart"),
            mock.patch.object(update_runner, "app_down", return_value=down),
            mock.patch.object(update_runner, "notify"),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        code = update_runner.run_once()
        return code, update_runner.kickstart, update_runner.notify

    def test_a_restored_bundle_is_restarted(self):
        code, kickstart, notify = self.drive(restored=True)
        self.assertEqual(code, 1)
        kickstart.assert_called_once_with(update_runner.APP_LABEL)
        # One ping before the install attempt, one for the failure.
        self.assertEqual(notify.call_count, 2)
        self.assertIn("failed", notify.call_args_list[-1].args[0])

    def test_a_restored_app_that_does_not_run_is_said_so(self):
        _, _, notify = self.drive(restored=True, down="app agent is not loaded")
        self.assertIn("app not running", notify.call_args_list[-1].args[1])

    def test_a_bundle_that_could_not_be_restored_is_never_restarted(self):
        """The defect: kickstarting an agent whose program was just deleted.

        launchd would respawn it, find nothing to exec, and the user would be
        left with no menu bar — the exact outcome the backup exists to avoid.
        Failing loudly in the log and leaving the agent down is recoverable;
        a respawn loop against a missing binary is not obviously anything.
        """
        code, kickstart, notify = self.drive(restored=False)
        self.assertEqual(code, 1)
        kickstart.assert_not_called()
        # The failure is still recorded and still announced either way,
        # on top of the pre-install ping.
        self.assertEqual(notify.call_count, 2)
        self.assertIn("failed", notify.call_args_list[-1].args[0])


class TestCheckoutFailureAnnouncesToo(Env):
    """The GitError arm of run_once() must behave like every other failure
    arm: notify the user and refresh state, not just log and return.

    Before this, a checkout failure logged and returned 1 with no notify()
    call at all — leaving the pre-apply "Updating to X…" ping as the last
    thing the user ever heard about it.
    """

    def drive(self):
        plan = update.UpdatePlan(action=update.UPDATE, target_ref="v9.9.9",
                                 target_version="9.9.9", reason="test")
        repo = mock.Mock(head="a" * 40, branch="main", version="9.9.8",
                         dirty=False)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patches = [
            mock.patch.object(update_runner, "CACHE_DIR", tmp.name),
            mock.patch.object(update_runner, "LOG_FILE",
                              os.path.join(tmp.name, "update.log")),
            mock.patch.object(update_runner.logging, "basicConfig"),
            mock.patch.object(update_runner, "load_state", return_value={}),
            mock.patch.object(update_runner, "save_state"),
            mock.patch.object(update_runner.portable, "lock",
                              return_value=mock.Mock()),
            mock.patch.object(update_runner.update_git, "fetch"),
            mock.patch.object(update_runner.update_git, "repo_state",
                              return_value=repo),
            mock.patch.object(
                update_runner.update_git, "checkout",
                side_effect=update_runner.update_git.GitError("ff-only failed")),
            mock.patch.object(update_runner.update_git, "version_in_checkout",
                              return_value="9.9.8"),
            mock.patch.object(update_runner, "_plan", return_value=plan),
            mock.patch.object(update_runner, "present_installers",
                              return_value={"macos_swift": True}),
            mock.patch.object(update_runner, "backup_bundle", return_value=True),
            mock.patch.object(update_runner, "agent_loaded", return_value=True),
            mock.patch.object(update_runner, "notify"),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        code = update_runner.run_once()
        return code, update_runner.notify

    def test_a_failed_checkout_is_announced(self):
        code, notify = self.drive()
        self.assertEqual(code, 1)
        # One ping before the checkout attempt, one for the failure.
        self.assertEqual(notify.call_count, 2)
        self.assertIn("failed", notify.call_args_list[-1].args[0])


@unittest.skipIf(sys.platform == "win32",
                 "kickstart() returns before the subprocess on win32, and "
                 "os.getuid() does not exist there; the win32 arm has its "
                 "own coverage in test_runner_portability.py")
class TestKickstartNeverEscapes(Env):
    """kickstart() runs inside run_once()'s rollback arm, above the
    record_failure/save_state/notify that report the failed update. An
    exception escaping it loses all three."""

    def test_a_hung_launchctl_is_swallowed(self):
        with mock.patch.object(
                update_runner.subprocess, "run",
                side_effect=subprocess.TimeoutExpired("launchctl", 60)) as run:
            update_runner.kickstart("com.example.app")  # must not raise
        run.assert_called_once()

    def test_a_missing_launchctl_is_swallowed(self):
        with mock.patch.object(update_runner.subprocess, "run",
                               side_effect=OSError("no such file")) as run:
            update_runner.kickstart("com.example.app")
        run.assert_called_once()

    def test_a_job_launchd_does_not_have_is_loaded_instead(self):
        # `launchctl kickstart` cannot start one, so a rollback left the
        # restored app down.
        with mock.patch.object(update_runner.subprocess, "run",
                               return_value=mock.Mock(returncode=113)) as run:
            update_runner.kickstart("com.example.app")
        self.assertEqual([call.args[0][1] for call in run.call_args_list],
                         ["kickstart", "bootstrap"])
        self.assertTrue(run.call_args.args[0][-1].endswith(
            "com.example.app.plist"))


class TestNotifiersSurviveAHang(Env):
    """TimeoutExpired is a SubprocessError, NOT an OSError.

    Every notifier branch in both runners passes timeout=, so a hang is
    reachable; the bare `except OSError` these tests pin could only catch a
    notifier that failed to START.
    """

    @unittest.skipIf(sys.platform == "win32",
                     "the win32 arm has its own broad `except Exception` "
                     "inside _win32_notify, so the outer handler under test "
                     "is unreachable there")
    def test_update_notify_survives_a_hung_notifier(self):
        with mock.patch.object(
                update_runner.subprocess, "run",
                side_effect=subprocess.TimeoutExpired("osascript", 10)) as run:
            update_runner.notify("title", "body")  # must not raise
        run.assert_called_once()

    def test_warmup_notify_failure_survives_a_hung_notifier(self):
        """No skip needed: warmup_runner's win32 branch shares the one try,
        so this holds on all three platforms."""
        from smartbar import warmup_runner
        with mock.patch.object(
                warmup_runner.subprocess, "run",
                side_effect=subprocess.TimeoutExpired("notify-send", 10)) as run:
            warmup_runner.notify_failure("title", "body")
        run.assert_called_once()


@unittest.skipIf(sys.platform != "darwin",
                 "exercises notify()'s osascript branch specifically")
class TestNotifyEscapesBackslashesBeforeQuotes(Env):
    """A body/title ending in "\\" must not escape our own closing quote.

    Escaping `"` before `\\` left a trailing backslash free to swallow the
    quote that follows it, splicing whatever comes next into the AppleScript
    string instead of keeping it a literal character.
    """

    def test_a_trailing_backslash_does_not_escape_the_closing_quote(self):
        with mock.patch.object(update_runner.subprocess, "run") as run:
            update_runner.notify("title", "a bad path C:\\")
        script = run.call_args.args[0][2]
        # The string argument to `display notification` must close before
        # ` with title `, not swallow it as part of the notification body.
        self.assertIn('display notification "a bad path C:\\\\" with title',
                      script)


class TestTheChannelSurvivesTheProcessBoundary(Env):
    """run_once() must resolve the channel from the state file when its own
    environment carries none.

    The channel is baked into the update AGENT — device_config.RESERVED keeps
    it deliberately out of config.env — so only that agent's process inherits
    it. Every other caller starts with nothing: the popover's
    `--check-update`, a hand-run in a terminal. Each silently assumed
    `release`, and then SAVED that plan into the state file the agent reads.
    A main-channel device therefore answered "0.11.0 available" to its own
    popover and "already up to date" to its own log, in the same minute, from
    the same checkout — and the popover's answer was the one that persisted.
    """

    def setUp(self):
        super().setUp()
        os.environ.pop("SMARTBAR_UPDATE_CHANNEL", None)

    def drive(self, stored):
        """One check-only run against a state file holding `stored`."""
        repo = mock.Mock(head="a" * 40, branch="main", version="9.9.8",
                         dirty=False, unpushed=0)
        plan = update.UpdatePlan(action=update.CURRENT, target_ref="v9.9.8",
                                 target_version="9.9.8", reason="test")
        saved = {}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patches = [
            mock.patch.object(update_runner, "CACHE_DIR", tmp.name),
            mock.patch.object(update_runner.logging, "basicConfig"),
            mock.patch.object(update_runner, "load_state",
                              return_value=dict(stored)),
            mock.patch.object(update_runner, "save_state",
                              side_effect=saved.update),
            mock.patch.object(update_runner.portable, "lock",
                              return_value=mock.Mock()),
            mock.patch.object(update_runner.update_git, "fetch"),
            mock.patch.object(update_runner.update_git, "repo_state",
                              return_value=repo),
            mock.patch.object(update_runner, "_plan", return_value=plan),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        # check_only prints its one-line verdict to stdout; this class is
        # about the channel that produced it, not the line.
        with contextlib.redirect_stdout(io.StringIO()):
            update_runner.run_once(check_only=True)
        return update_runner._plan, saved

    def test_the_channel_the_last_run_recorded_is_the_one_planned_on(self):
        planner, _ = self.drive({"channel": "main"})
        self.assertEqual(planner.call_args.args[2], update.CHANNEL_MAIN)

    def test_a_state_file_without_one_still_reaches_the_default(self):
        planner, _ = self.drive({})
        self.assertEqual(planner.call_args.args[2], update.CHANNEL_RELEASE)

    def test_an_explicit_variable_still_beats_the_recorded_channel(self):
        # How --channel and the agent's own plist keep overriding it.
        os.environ["SMARTBAR_UPDATE_CHANNEL"] = "release"
        planner, _ = self.drive({"channel": "main"})
        self.assertEqual(planner.call_args.args[2], update.CHANNEL_RELEASE)

    def test_the_resolved_channel_is_written_back_for_the_next_run(self):
        """Without the write-back the inheritance never starts: a device
        whose agent has the variable would never record it, so the callers
        that lack it would go on guessing forever.

        Driven from the ENVIRONMENT against an EMPTY state file on purpose.
        Seeding the state with the channel would pass whether or not
        ui_state wrote anything, because run_once mutates that same dict —
        which is precisely how this test first failed to notice the fix
        being reverted.
        """
        os.environ["SMARTBAR_UPDATE_CHANNEL"] = "main"
        _, saved = self.drive({})
        self.assertEqual(saved.get("channel"), update.CHANNEL_MAIN)


class TestTheManualCheckNeverAnnouncesANoOp(Env):
    """check_now() must tell check_outcome which version this checkout is.

    Every front-end refuses to draw an upgrade to the version it is already
    running. When the planner named that version anyway, the button was
    silently suppressed while the footer and the notification still announced
    the release — so the user was told to pick a control that had
    deliberately not been drawn, and clicking the announcement did nothing
    because it was never a control at all.
    """

    def drive(self, after):
        # load_state is called twice: once for the checkedAt baseline that
        # proves a check really ran, once for the result.
        with mock.patch.object(update_runner, "run_once", return_value=0), \
             mock.patch.object(update_runner, "load_state",
                               side_effect=[{"checkedAt": "before"}, after]):
            return update_runner.check_now()

    def test_a_pending_version_equal_to_this_checkout_is_not_announced(self):
        outcome = self.drive({"checkedAt": "after", "action": "update",
                              "pendingVersion": "0.11.0",
                              "currentVersion": "0.11.0"})
        self.assertFalse(outcome.found)
        self.assertNotIn("available", outcome.label)

    def test_a_genuinely_newer_pending_version_is_still_announced(self):
        outcome = self.drive({"checkedAt": "after", "action": "update",
                              "pendingVersion": "0.12.0",
                              "currentVersion": "0.11.0"})
        self.assertTrue(outcome.found)
        self.assertIn("0.12.0", outcome.label)


class TestGithubRepoFromUrl(Env):
    """Port of install/release.sh's github_repo_from_url: the updater runs
    this same derivation on every device, not just the release machine."""

    def test_handles_https_ssh_and_scp_style_remotes(self):
        f = update_runner._github_repo_from_url
        self.assertEqual(f("https://github.com/ductran27/AI_smartbar"),
                         "ductran27/AI_smartbar")
        self.assertEqual(f("https://github.com/ductran27/AI_smartbar.git"),
                         "ductran27/AI_smartbar")
        self.assertEqual(f("git@github.com:ductran27/AI_smartbar.git"),
                         "ductran27/AI_smartbar")
        self.assertEqual(f("ssh://git@github.com/ductran27/AI_smartbar.git"),
                         "ductran27/AI_smartbar")

    def test_rejects_non_github_or_malformed_remotes(self):
        f = update_runner._github_repo_from_url
        self.assertEqual(f("https://gitlab.com/ductran27/AI_smartbar.git"), "")
        self.assertEqual(f(""), "")
        self.assertEqual(f("not a url at all"), "")


class TestReleaseNotesFetch(Env):
    """_fetch_release_notes() / _release_notes(): the network call is
    strictly best-effort, and channel routing decides whether it happens
    at all.
    """

    def _urlopen_returning(self, payload: dict):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(payload).encode("utf-8")
        return response

    def test_a_successful_fetch_returns_the_release_body(self):
        with mock.patch.object(update_runner.update_git, "git",
                               return_value="https://github.com/o/r.git"), \
             mock.patch.object(
                 update_runner.urllib.request, "urlopen",
                 return_value=self._urlopen_returning(
                     {"body": "Fixed the thing that broke."})) as urlopen:
            notes = update_runner._fetch_release_notes("v1.2.3")
        self.assertEqual(notes, "Fixed the thing that broke.")
        # The tag is part of the request, not a query the server has to
        # disambiguate itself.
        self.assertIn("v1.2.3", urlopen.call_args.args[0].full_url)

    def test_an_unreachable_github_falls_back_to_empty_without_raising(self):
        with mock.patch.object(update_runner.update_git, "git",
                               return_value="https://github.com/o/r.git"), \
             mock.patch.object(update_runner.urllib.request, "urlopen",
                               side_effect=OSError("rate limited")):
            notes = update_runner._fetch_release_notes("v1.2.3")  # must not raise
        self.assertEqual(notes, "")

    def test_a_non_github_remote_never_makes_a_network_call(self):
        with mock.patch.object(update_runner.update_git, "git",
                               return_value="https://example.com/o/r.git"), \
             mock.patch.object(update_runner.urllib.request,
                               "urlopen") as urlopen:
            notes = update_runner._fetch_release_notes("v1.2.3")
        self.assertEqual(notes, "")
        urlopen.assert_not_called()

    def test_release_channel_routes_through_the_github_fetch(self):
        plan = update.UpdatePlan(action=update.UPDATE, target_ref="v1.2.3",
                                 target_version="1.2.3")
        with mock.patch.object(update_runner, "_fetch_release_notes",
                               return_value="Fixed the thing.") as fetch, \
             mock.patch.object(update_runner, "_git_log_summary") as gitlog:
            notes = update_runner._release_notes(plan, update.CHANNEL_RELEASE,
                                                  "a" * 40, "b" * 40)
        self.assertEqual(notes, "Fixed the thing.")
        fetch.assert_called_once_with("v1.2.3")
        gitlog.assert_not_called()

    def test_main_channel_uses_the_git_log_fallback_with_no_network_call(self):
        plan = update.UpdatePlan(action=update.UPDATE,
                                 target_ref="b" * 40, target_version="")
        with mock.patch.object(update_runner.update_git, "git",
                               return_value="abc1234 fix the thing") as git, \
             mock.patch.object(update_runner.urllib.request,
                               "urlopen") as urlopen:
            notes = update_runner._release_notes(plan, update.CHANNEL_MAIN,
                                                  "a" * 40, "b" * 40)
        self.assertEqual(notes, "abc1234 fix the thing")
        git.assert_called_once_with("log", "--oneline", "a" * 40 + ".." + "b" * 40,
                                    check=False)
        urlopen.assert_not_called()

    def test_notes_are_truncated_for_a_desktop_notification(self):
        plan = update.UpdatePlan(action=update.UPDATE, target_ref="v1.2.3",
                                 target_version="1.2.3")
        long_notes = "x" * 500
        with mock.patch.object(update_runner, "_fetch_release_notes",
                               return_value=long_notes):
            notes = update_runner._release_notes(plan, update.CHANNEL_RELEASE,
                                                  "a" * 40, "b" * 40)
        self.assertLessEqual(len(notes), update_runner.RELEASE_NOTES_MAX_CHARS)
        self.assertTrue(notes.endswith("…"))


class TestTheAgentStateBeforeTheUpdateDecides(Env):
    """run_once() with an app agent that is not loaded after the update."""

    def drive(self, *, loaded_before):
        plan = update.UpdatePlan(action=update.UPDATE, target_ref="v9.9.9",
                                 target_version="9.9.9", reason="test")
        repo = mock.Mock(head="a" * 40, branch="main", version="9.9.8",
                         dirty=False)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = {"loaded": loaded_before}

        def install(key, **_):
            state["loaded"] = False     # unloaded, and the load did not take
            return ""

        patches = [
            mock.patch.object(update_runner, "CACHE_DIR", tmp.name),
            mock.patch.object(update_runner.logging, "basicConfig"),
            mock.patch.object(update_runner, "load_state", return_value={}),
            mock.patch.object(update_runner, "save_state"),
            mock.patch.object(update_runner.portable, "lock",
                              return_value=mock.Mock()),
            mock.patch.object(update_runner.update_git, "fetch"),
            mock.patch.object(update_runner.update_git, "repo_state",
                              return_value=repo),
            mock.patch.object(update_runner.update_git, "checkout",
                              return_value=("", "")),
            mock.patch.object(update_runner.update_git, "restore"),
            mock.patch.object(update_runner.update_git, "version_in_checkout",
                              return_value="9.9.9"),
            mock.patch.object(update_runner, "_plan", return_value=plan),
            mock.patch.object(update_runner, "present_installers",
                              return_value={"macos_swift": True}),
            mock.patch.object(update_runner, "run_installer",
                              side_effect=install),
            mock.patch.object(update_runner, "backup_bundle", return_value=True),
            mock.patch.object(update_runner, "restore_bundle", return_value=True),
            mock.patch.object(update_runner, "drop_backup"),
            mock.patch.object(update_runner, "kickstart"),
            mock.patch.object(update_runner, "bootstrap"),
            mock.patch.object(update_runner, "agent_status",
                              return_value=(None, None)),
            mock.patch.object(update_runner, "agent_loaded",
                              side_effect=lambda label: state["loaded"]),
            # verify()'s launcher and binary checks are not the subject here.
            mock.patch.object(update_runner.subprocess, "run",
                              return_value=mock.Mock(returncode=0)),
            mock.patch.object(update_runner.os, "access", return_value=True),
            mock.patch.object(update_runner.time, "sleep"),
            mock.patch.object(update_runner, "_release_notes", return_value=""),
            mock.patch.object(update_runner, "notify"),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return update_runner.run_once()

    def test_an_agent_loaded_before_the_update_must_be_loaded_after_it(self):
        self.assertEqual(self.drive(loaded_before=True), 1)
        update_runner.update_git.restore.assert_called_once()
        update_runner.restore_bundle.assert_called_once()

    def test_an_agent_switched_off_before_the_update_rolls_nothing_back(self):
        self.assertEqual(self.drive(loaded_before=False), 0)
        update_runner.update_git.restore.assert_not_called()
        update_runner.restore_bundle.assert_not_called()
        update_runner.bootstrap.assert_not_called()


class TestTheAppliedNotificationIncludesReleaseNotes(Env):
    """run_once()'s success arm: _release_notes()'s result must reach the
    notification body, called with the previous HEAD run_once already
    captured for rollback -- not re-derived -- and the new one it landed on.
    """

    def drive(self, *, notes, present=None, install=""):
        plan = update.UpdatePlan(action=update.UPDATE, target_ref="v1.2.3",
                                 target_version="1.2.3", reason="test")
        old_repo = mock.Mock(head="a" * 40, branch="main", version="1.2.2",
                             dirty=False)
        new_repo = mock.Mock(head="b" * 40, branch="main", version="1.2.3",
                             dirty=False)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patches = [
            mock.patch.object(update_runner, "CACHE_DIR", tmp.name),
            mock.patch.object(update_runner, "LOG_FILE",
                              os.path.join(tmp.name, "update.log")),
            mock.patch.object(update_runner.logging, "basicConfig"),
            mock.patch.object(update_runner, "load_state", return_value={}),
            mock.patch.object(update_runner, "save_state"),
            mock.patch.object(update_runner.portable, "lock",
                              return_value=mock.Mock()),
            mock.patch.object(update_runner.update_git, "fetch"),
            mock.patch.object(update_runner.update_git, "repo_state",
                              side_effect=[old_repo, new_repo]),
            mock.patch.object(update_runner.update_git, "checkout",
                              return_value=""),
            mock.patch.object(update_runner.update_git, "version_in_checkout",
                              return_value="1.2.3"),
            mock.patch.object(update_runner, "_plan", return_value=plan),
            mock.patch.object(update_runner, "present_installers",
                              return_value=present or {}),
            mock.patch.object(update_runner, "backup_bundle", return_value=True),
            mock.patch.object(update_runner, "agent_loaded", return_value=True),
            mock.patch.object(update_runner.update_git, "restore"),
            mock.patch.object(
                update_runner, "run_installer",
                side_effect=lambda key, **_: install if key != "macos_swift" else ""),
            mock.patch.object(update_runner, "verify", return_value=""),
            mock.patch.object(update_runner, "drop_backup"),
            mock.patch.object(update_runner, "_release_notes",
                              return_value=notes),
            mock.patch.object(update_runner, "notify"),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        code = update_runner.run_once()
        return code, update_runner.notify, update_runner._release_notes

    def test_a_linux_device_that_opted_out_stays_that_way(self):
        for timer in (True, False):
            with self.subTest(timer), \
                    mock.patch.object(update_runner.sys, "platform", "linux"), \
                    mock.patch.object(update_runner, "linux_timer",
                                      return_value=timer):
                self.drive(notes="", present={"linux": True})
                for call in update_runner.run_installer.call_args_list:
                    self.assertEqual(call.kwargs["no_auto_update"], not timer)
                self.assertTrue(update_runner.run_installer.called)

    def test_the_timer_and_the_cron_line_both_count(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home}), \
                mock.patch.object(update_runner.subprocess, "run") as run:
            for line, answer in (("", False), ("5 * * * * ai-smartbar --update",
                                               True)):
                run.return_value.stdout = line
                self.assertEqual(update_runner.linux_timer(), answer)
            run.side_effect = OSError("no crontab here")
            self.assertFalse(update_runner.linux_timer())
            unit = os.path.join(home, ".config/systemd/user")
            os.makedirs(unit)
            open(os.path.join(unit, "ai-smartbar-update.timer"), "w").close()
            self.assertTrue(update_runner.linux_timer())

    def test_notes_are_appended_to_the_success_notification(self):
        code, notify, release_notes = self.drive(notes="Fixed the thing.")
        self.assertEqual(code, 0)
        body = notify.call_args_list[-1].args[1]
        self.assertIn("Now on 1.2.3", body)
        self.assertIn("Fixed the thing.", body)
        release_notes.assert_called_once_with(mock.ANY, mock.ANY,
                                              "a" * 40, "b" * 40)

    def test_a_failed_side_agent_keeps_the_app_update_and_is_named(self):
        # claude installed through nvm makes the warm-up installer fail under
        # launchd; that rolled every app update back, for ever.
        for agent in ("warmup", "update_agent"):
            with self.subTest(agent=agent):
                code, notify, _ = self.drive(
                    notes="", present={"macos_swift": True, agent: True},
                    install="install/x.sh exited 1: no claude")
                self.assertEqual(code, 0)
                update_runner.update_git.restore.assert_not_called()
                update_runner.verify.assert_called_once()
                self.assertIn("install/x.sh exited 1",
                              notify.call_args_list[-1].args[1])

    def test_no_notes_leaves_the_original_body_unchanged(self):
        code, notify, _ = self.drive(notes="")
        self.assertEqual(code, 0)
        body = notify.call_args_list[-1].args[1]
        self.assertEqual(body, "Now on 1.2.3 — app restarted")


@unittest.skipIf(sys.platform != "darwin",
                 "exercises notify()'s osascript branch specifically")
class TestReleaseNotesBodyEscapesSafelyThroughNotify(Env):
    """Release notes are fetched text -- exactly the untrusted input
    notify()'s AppleScript-escaping comment warns about. This does not
    duplicate that escaping; it pins that a body shaped like real release
    notes (a quote and a trailing backslash) still comes out safe when
    handed to the existing notify() path unchanged.
    """

    def test_a_quote_and_backslash_in_the_notes_do_not_break_out(self):
        body = ('Now on 1.2.3 — app restarted\n'
                'Fixed the "quoting" bug in C:\\')
        with mock.patch.object(update_runner.subprocess, "run") as run:
            update_runner.notify("AI smartbar updated", body)
        script = run.call_args.args[0][2]
        self.assertIn(
            'display notification "Now on 1.2.3 — app restarted\n'
            'Fixed the \\"quoting\\" bug in C:\\\\" with title '
            '"AI smartbar updated"',
            script)


if __name__ == "__main__":
    unittest.main()
