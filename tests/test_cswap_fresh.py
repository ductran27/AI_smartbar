"""Tests for the cswap fresh-primer plumbing (venv resolution + fallback)."""
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from smartbar.core import cswap

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "cswap_list.json")


def write_script(directory, name, body):
    path = os.path.join(directory, name)
    with open(path, "w") as handle:
        handle.write(body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = {name: os.environ.pop(name, None)
                      for name in ("SMARTBAR_CSWAP", "SMARTBAR_CSWAP_PYTHON",
                                   "HOME", "USERPROFILE")}
        # A throwaway home: venv_python()'s last resort probes the real
        # ~/.local tool venvs, so a machine with claude-swap installed
        # failed every "no interpreter" case. Both variables, because
        # expanduser() reads HOME on POSIX and USERPROFILE on Windows.
        os.environ["HOME"] = os.environ["USERPROFILE"] = self.tmp.name
        cswap._combined_off_until = 0.0  # reset the per-process latch

    def tearDown(self):
        self.tmp.cleanup()
        cswap._combined_off_until = 0.0
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class TestVenvPython(Env):
    def test_parses_pipx_launcher_exec_line(self):
        # sys.executable stands in for the venv python: the parsed path must
        # exist, and a real interpreter always does.
        #
        # This parses a POSIX shell launcher, which is POSIX-only by
        # nature: venv_python()'s win32 branch never even looks at the
        # launcher text (Windows installs a compiled PE stub, nothing to
        # regex out of it), so this must fake a non-win32 platform to
        # deterministically hit the branch under test -- otherwise it only
        # passes when the suite happens to run on a POSIX host, and fails
        # for real on Windows CI where sys.platform is genuinely "win32".
        # A POSIX-shaped interpreter path, not sys.executable: on Windows
        # that is C:\\...\\python.exe, which the launcher regex
        # (r"'(/[^']*/bin/python[^']*)'") can never match, so this asserted
        # None and failed for a reason that has nothing to do with parsing.
        # The existence probe is stubbed for the same reason -- no Windows
        # filesystem can produce /opt/pipx/... -- and only for that exact
        # path, so a regex that matched something else would still fail.
        venv = "/opt/pipx/venvs/claude-swap/bin/python3"
        launcher = write_script(self.tmp.name, "cswap",
                                "#!/bin/sh\n"
                                f"'''exec' '{venv}' \"$0\" \"$@\"\n"
                                "' '''\n")
        os.environ["SMARTBAR_CSWAP"] = launcher
        saved_platform = cswap.sys.platform
        cswap.sys.platform = "linux"
        try:
            with mock.patch.object(cswap.os.path, "exists",
                                   side_effect=lambda p: p == venv):
                self.assertEqual(cswap.venv_python(), venv)
        finally:
            cswap.sys.platform = saved_platform

    def test_no_python_line_is_none(self):
        plain = write_script(self.tmp.name, "cswap", "#!/bin/sh\nexit 0\n")
        os.environ["SMARTBAR_CSWAP"] = plain
        self.assertIsNone(cswap.venv_python())

    def test_env_override_wins(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = "/custom/python3"
        self.assertEqual(cswap.venv_python(), "/custom/python3")

    def test_missing_binary_is_none(self):
        os.environ["SMARTBAR_CSWAP"] = os.path.join(self.tmp.name, "absent")
        self.assertIsNone(cswap.venv_python())


class TestVenvPythonWindows(Env):
    """Windows has no launcher text to parse — cswap.exe is a PE stub — so
    venv_python() probes the well-known pipx/uv tool-venv layouts instead.

    Env already points HOME *and* USERPROFILE at a throwaway tempdir, so
    the "~/.local/..." candidates resolve there rather than in the real
    user profile; this fakes sys.platform on top, the way
    tests/test_presence.py's TestPlatformInTheLabel does.
    """

    def setUp(self):
        super().setUp()
        self.saved_platform = cswap.sys.platform
        cswap.sys.platform = "win32"

    def tearDown(self):
        cswap.sys.platform = self.saved_platform
        super().tearDown()

    def plant(self, *parts):
        """An empty python.exe at tmp/<parts>/python.exe; returns its path."""
        venv_dir = os.path.join(self.tmp.name, *parts)
        os.makedirs(venv_dir)
        planted = os.path.join(venv_dir, "python.exe")
        with open(planted, "w") as handle:
            handle.write("")
        return planted

    def test_finds_a_planted_pipx_venv_python(self):
        planted = self.plant(".local", "pipx", "venvs", "claude-swap", "Scripts")
        # normpath, not a raw equality: on real Windows, expanduser()
        # splices a backslash-separated USERPROFILE onto venv_python()'s
        # hardcoded forward-slash literal, so the genuine return value is a
        # mixed-separator string that still names this exact file but never
        # string-matches `planted` (built purely through os.path.join).
        self.assertEqual(os.path.normpath(cswap.venv_python()),
                         os.path.normpath(planted))

    def test_finds_a_planted_uv_venv_python_when_pipx_is_absent(self):
        planted = self.plant(".local", "share", "uv", "tools", "claude-swap",
                             "Scripts")
        self.assertEqual(os.path.normpath(cswap.venv_python()),
                         os.path.normpath(planted))

    def test_none_when_nothing_is_planted(self):
        self.assertIsNone(cswap.venv_python())

    def test_the_env_override_still_wins_on_windows(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = r"C:\custom\python.exe"
        self.assertEqual(cswap.venv_python(), r"C:\custom\python.exe")


class TestSubprocessDecoding(Env):
    """Every subprocess.run here has to decode as UTF-8 with replacement.

    Falling through to locale.getpreferredencoding() — cp1252 on a stock
    Windows — lets a non-ASCII email or organizationName raise
    UnicodeDecodeError from inside subprocess.run itself, which is not
    somewhere _run()'s `except OSError` reaches. They must also splat
    portable.no_window(), or a GUI host flashes a console on every poll.
    """

    def test_run_decodes_as_utf8_with_replacement(self):
        # subprocess.run is stubbed rather than wrapped around a real exec of
        # a planted "#!/bin/sh" file: Windows' CreateProcess honours no
        # shebang and finds no PATHEXT match for an extensionless name, so
        # the real call raises before the kwargs this test is about can be
        # read. Those kwargs are the entire subject here -- _run()'s
        # OS-level exec mechanics are not -- so a CompletedProcess stub
        # proves the same thing on all three platforms.
        os.environ["SMARTBAR_CSWAP"] = write_script(
            self.tmp.name, "cswap", "#!/bin/sh\necho '{}'\n")
        completed = subprocess.CompletedProcess(
            args=["cswap", "list", "--json"], returncode=0, stdout="{}",
            stderr="")
        with mock.patch.object(cswap.subprocess, "run",
                               return_value=completed) as spy:
            self.assertEqual(cswap._run(["list", "--json"]), "{}")
        kwargs = spy.call_args[1]
        self.assertEqual(kwargs.get("encoding"), "utf-8")
        self.assertEqual(kwargs.get("errors"), "replace")

    def test_prime_fresh_decodes_as_utf8_with_replacement(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        with mock.patch.object(cswap, "PRIMER_CODE", "import sys; sys.exit(0)"), \
             mock.patch.object(cswap.subprocess, "run",
                               wraps=cswap.subprocess.run) as spy:
            cswap.prime_fresh()
        kwargs = spy.call_args[1]
        self.assertEqual(kwargs.get("encoding"), "utf-8")
        self.assertEqual(kwargs.get("errors"), "replace")

    def test_fetch_combined_decodes_as_utf8_with_replacement(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        with mock.patch.object(cswap, "COMBINED_CODE",
                               "import sys; sys.exit(97)"), \
             mock.patch.object(cswap.subprocess, "run",
                               wraps=cswap.subprocess.run) as spy:
            cswap.fetch_combined()
        kwargs = spy.call_args[1]
        self.assertEqual(kwargs.get("encoding"), "utf-8")
        self.assertEqual(kwargs.get("errors"), "replace")

    def test_no_window_kwargs_are_splatted_on_a_faked_windows(self):
        # A faked win32 makes portable.no_window() hand back a real
        # creationflags kwarg, which the REAL subprocess.run on this POSIX
        # host rejects outright ("creationflags is only supported on Windows
        # platforms") — so unlike the tests above, this mock must NOT wrap
        # through to it.
        saved_platform = cswap.sys.platform
        cswap.sys.platform = "win32"
        try:
            os.environ["SMARTBAR_CSWAP"] = write_script(
                self.tmp.name, "cswap", "#!/bin/sh\necho '{}'\n")
            done = subprocess.CompletedProcess(args=["cswap"], returncode=0,
                                               stdout="{}", stderr="")
            with mock.patch.object(cswap.subprocess, "run",
                                   return_value=done) as spy:
                cswap._run(["list", "--json"])
        finally:
            cswap.sys.platform = saved_platform
        self.assertIn("creationflags", spy.call_args[1])


class TestPrimer(Env):
    def test_primer_code_compiles(self):
        compile(cswap.DUE_CODE + cswap.PRIMER_CODE, "<primer>", "exec")

    def test_prime_fresh_false_without_interpreter(self):
        os.environ["SMARTBAR_CSWAP"] = write_script(self.tmp.name, "cswap",
                                                    "#!/bin/sh\nexit 0\n")
        self.assertFalse(cswap.prime_fresh())

    def test_prime_fresh_false_on_broken_interpreter(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = os.path.join(self.tmp.name, "nope")
        self.assertFalse(cswap.prime_fresh())

    def test_prime_fresh_true_on_clean_run(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        with mock.patch.object(cswap, "PRIMER_CODE", "import sys; sys.exit(0)"):
            self.assertTrue(cswap.prime_fresh())

    def test_fetch_fresh_survives_missing_primer(self):
        with open(FIXTURE, encoding="utf-8") as handle:
            payload = handle.read()
        # No SMARTBAR_CSWAP/SMARTBAR_CSWAP_PYTHON planted, so combined and
        # the primer are both skipped for lack of a venv python and fetch()
        # falls through to the binary list path. _run() is mocked directly
        # rather than exec'ing a planted shell-script stand-in for cswap:
        # a bare text file with a "#!/bin/sh" shebang has no meaning to
        # Windows' CreateProcess (no .exe, no PATHEXT match), so a real
        # subprocess call would fail there with "not a valid Win32
        # application" even though the point of this test is fetch()'s
        # fallback branching, not _run()'s OS-level exec mechanics -- that
        # part is covered on its own by TestSubprocessDecoding.
        # venv_python is pinned rather than left to the ambient machine.
        # The comment above promises "no venv python", but nothing enforced
        # it: on a box with claude-swap pipx-installed, venv_python() finds a
        # real interpreter, fetch() takes the primer path, and this fails for
        # a reason unrelated to what it tests. CI only passed because a fresh
        # runner has no cswap on it.
        with mock.patch.object(cswap, "venv_python", return_value=None), \
                mock.patch.object(cswap, "_run", return_value=payload) as run:
            snap = cswap.fetch(fresh=True)
        run.assert_called_once_with(["list", "--json"])
        self.assertTrue(snap.accounts)


class TestCombined(Env):
    def test_combined_code_compiles(self):
        compile(cswap.COMBINED_CODE, "<combined>", "exec")

    def test_fetch_fresh_uses_combined_output(self):
        # The combined program's stdout IS the snapshot: no binary list run.
        with open(FIXTURE) as handle:
            payload = handle.read()
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        os.environ["SMARTBAR_CSWAP"] = os.path.join(self.tmp.name, "absent")
        fake = ("import sys, json\n"
                f"sys.stdout.write({payload!r})\n")
        with mock.patch.object(cswap, "COMBINED_CODE", fake):
            snap = cswap.fetch(fresh=True)
        self.assertTrue(snap.accounts)  # absent binary proves no fallback ran

    def test_exit_97_latches_unsupported(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        with mock.patch.object(cswap, "COMBINED_CODE", "import sys; sys.exit(97)"):
            self.assertIsNone(cswap.fetch_combined())
        self.assertTrue(cswap._combined_off())
        # Latched: not even attempted again (a crashing program would throw
        # if it ran — the latch means we never get that far).
        with mock.patch.object(cswap, "COMBINED_CODE", "import sys; sys.exit(0)"):
            self.assertIsNone(cswap.fetch_combined())

    def test_the_latch_expires(self):
        """An update of claude-swap that is under way also exits 97."""
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        with mock.patch.object(cswap, "COMBINED_CODE", "import sys; sys.exit(97)"):
            cswap.fetch_combined()
        with mock.patch.object(cswap, "COMBINED_CODE", "print('again')"), \
                mock.patch.object(cswap, "_combined_off_until",
                                  cswap._combined_off_until - cswap.COMBINED_RETRY - 1):
            self.assertEqual(cswap.fetch_combined().strip(), "again")

    def test_a_timeout_does_not_start_a_second_list(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        with mock.patch.object(cswap.subprocess, "run", side_effect=
                               subprocess.TimeoutExpired("cswap", 1)) as run:
            with self.assertRaises(cswap.CswapTimeout):
                cswap.fetch(fresh=True)
        self.assertEqual(run.call_count, 1)

    def test_nonzero_exit_falls_back_without_latching(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        with mock.patch.object(cswap, "COMBINED_CODE", "import sys; sys.exit(1)"):
            self.assertIsNone(cswap.fetch_combined())
        self.assertFalse(cswap._combined_off())

    def test_fetch_fresh_falls_back_to_binary_on_combined_failure(self):
        with open(FIXTURE) as handle:
            payload = handle.read()
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        # Same reasoning as test_fetch_fresh_survives_missing_primer above:
        # only the fallback _run() call is mocked. fetch_combined() still
        # really execs `sys.executable -c COMBINED_CODE` -- a genuine,
        # cross-platform-launchable interpreter, unlike a planted shebang
        # script standing in for the cswap binary.
        with mock.patch.object(cswap, "COMBINED_CODE", "import sys; sys.exit(97)"), \
                mock.patch.object(cswap, "PRIMER_CODE", "import sys; sys.exit(0)"), \
                mock.patch.object(cswap, "_run", return_value=payload) as run:
            snap = cswap.fetch(fresh=True)
        run.assert_called_once_with(["list", "--json"])
        self.assertTrue(snap.accounts)


class TestLane(Env):
    """One cswap process at a time, in this process and across processes."""

    def setUp(self):
        super().setUp()
        self.cache = mock.patch.dict(os.environ,
                                     {"SMARTBAR_CACHE_DIR": self.tmp.name})
        self.cache.start()
        self.addCleanup(self.cache.stop)
        self.path = os.path.join(self.tmp.name, cswap.LANE_FILE)

    def test_the_lock_file_is_held_only_inside(self):
        with cswap.lane():
            self.assertIsNone(cswap.portable.lock(self.path))
            with cswap.lane():      # nested: the same holder
                pass
            self.assertIsNone(cswap.portable.lock(self.path))
        free = cswap.portable.lock(self.path)
        self.assertIsNotNone(free)
        free.close()

    def test_it_waits_for_another_process_and_then_gives_up(self):
        other = cswap.portable.lock(self.path)
        self.addCleanup(other.close)
        with mock.patch.object(cswap, "LANE_WAIT", 0.2):
            with self.assertRaises(cswap.CswapError):
                with cswap.lane():
                    self.fail("ran beside another cswap")

    def test_every_run_goes_through_it(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        depths = []
        done = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        with mock.patch.object(cswap.subprocess, "run", side_effect=lambda *a, **k:
                               depths.append(cswap._lane_depth) or done):
            cswap.fetch(fresh=True)
            cswap.switch(2)
            cswap.add()
            cswap.prime_fresh()
        self.assertEqual(len(depths), 4)
        self.assertTrue(all(depths))

    @unittest.skipIf(sys.platform == "win32", "no inherited locks there")
    def test_a_cswap_that_outlives_the_app_keeps_the_lane(self):
        ready = os.path.join(self.tmp.name, "ready")
        child = f"import time; open({ready!r}, 'w').close(); time.sleep(1.5)"
        app = subprocess.Popen(
            [sys.executable, "-c",
             "import sys; from smartbar.core import cswap; "
             f"cswap._exec([sys.executable, '-c', {child!r}])"],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        deadline = time.monotonic() + 30
        while not os.path.exists(ready) and time.monotonic() < deadline:
            time.sleep(0.02)
        app.kill()
        app.wait()
        self.assertIsNone(cswap.portable.lock(self.path))
        while time.monotonic() < deadline:
            free = cswap.portable.lock(self.path)
            if free is not None:
                free.close()
                return
            time.sleep(0.05)
        self.fail("the lane never opened again")

    def test_without_a_lock_file_the_app_still_works(self):
        with mock.patch.object(cswap.portable, "lock",
                               side_effect=OSError("no locks here")):
            with cswap.lane():
                pass


class TestSwitchAndAdd(Env):
    def test_switch_asks_for_json(self):
        with mock.patch.object(cswap, "_run") as run:
            cswap.switch(3)
        run.assert_called_once_with(["switch", "3", "--json"])

    def test_the_json_error_message_is_what_the_user_reads(self):
        proc = subprocess.CompletedProcess(
            [], 1, stderr="",
            stdout='{"schemaVersion": 1, "error": {"message": "slot is busy"}}')
        self.assertEqual(cswap._failure(proc), "slot is busy")

    def test_a_refused_add_says_why_and_does_not_fall_back(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        code = "import sys; sys.stderr.write('not yours'); sys.exit(3)"
        with mock.patch.object(cswap, "ADD_CODE", code), \
                mock.patch.object(cswap, "_run") as run:
            with self.assertRaisesRegex(cswap.CswapError, "not yours"):
                cswap.add()
        run.assert_not_called()

    def test_add_uses_the_plain_command_when_the_engine_changed(self):
        os.environ["SMARTBAR_CSWAP_PYTHON"] = sys.executable
        with mock.patch.object(cswap, "ADD_CODE", "import sys; sys.exit(97)"), \
                mock.patch.object(cswap, "_run") as run:
            cswap.add()
        run.assert_called_once_with(["add"])

    def test_an_override_never_reaches_the_installed_engine(self):
        installed = os.path.join(self.tmp.name, ".local", "share", "pipx",
                                 "venvs", "claude-swap", "bin")
        os.makedirs(installed)
        write_script(installed, "python", "#!/bin/sh\n")
        os.environ["SMARTBAR_CSWAP"] = write_script(
            self.tmp.name, "mock-cswap", "#!/bin/sh\nexit 0\n")
        self.assertIsNone(cswap.venv_python())


class TestKeepLogin(unittest.TestCase):
    """KEEP_CODE against a stand-in for claude_swap: whose token gets stored."""

    def run_code(self, code, *, owner="u-a", stored="old", resync=False,
                 changes=False, broken=None, stored_until=0):
        import contextlib
        import io
        import json
        import types
        calls = []

        class Switcher:
            reads = 0

            def _get_claude_config_path(self):
                Switcher.reads += 1
                if broken:
                    raise broken
                name = "u-b" if changes and Switcher.reads > 1 else "u-a"
                body = json.dumps({"oauthAccount": {
                    "accountUuid": name, "organizationUuid": "o"}})
                return types.SimpleNamespace(read_text=lambda encoding: body)

            def _read_credentials(self):
                return "live"

            def _get_current_account(self):
                return "a@x.com", "o"

            def _get_sequence_data(self):
                return {"sequence": [1]}

            def _find_account_slot(self, data, email, org):
                return "1"

            def _read_account_credentials(self, slot, email):
                return stored

            def accounts_snapshot(self, fetch):
                calls.append("poll")

            def add_account(self):
                print("noise that must not reach the JSON")
                calls.append("add")

        if resync:
            Switcher._resync_rotated_backup = (
                lambda self, *args: calls.append(("resync", *args)))
        oauth = types.ModuleType("claude_swap.oauth")
        oauth.fetch_oauth_profile = lambda token: (
            {"uuid": owner, "organizationUuid": "o"} if owner else None)
        oauth.extract_access_token = lambda creds: creds
        oauth.extract_oauth_data = lambda creds: {
            "refreshToken": creds,
            "expiresAt": 100 if creds == "live" else stored_until}
        cli = types.ModuleType("claude_swap.cli")
        cli.main = lambda: calls.append(" ".join(sys.argv[1:])) or print("{}")
        switcher = types.ModuleType("claude_swap.switcher")
        switcher.ClaudeAccountSwitcher = Switcher
        package = types.ModuleType("claude_swap")
        package.oauth, package.cli, package.switcher = oauth, cli, switcher
        out, err, status = io.StringIO(), io.StringIO(), 0
        with mock.patch.dict(sys.modules, {
                "claude_swap": package, "claude_swap.oauth": oauth,
                "claude_swap.cli": cli, "claude_swap.switcher": switcher}), \
                mock.patch.object(sys, "argv", ["x"]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                exec(compile(cswap.KEEP_CODE + cswap.DUE_CODE + code,
                             "<keep>", "exec"), {})
            except SystemExit as exc:
                status = exc.code
        return calls, status, out.getvalue(), err.getvalue()

    def test_a_rotated_token_is_stored_before_the_poll(self):
        calls, _, out, _ = self.run_code(cswap.COMBINED_CODE)
        self.assertEqual(calls, ["add", "poll", "list --json"])
        self.assertEqual(out, "{}\n")

    def test_an_account_the_server_refused_waits_for_its_plan(self):
        import time
        import types
        now = time.time()

        def due(**change):
            row = {"email": "a@x.com", "lastGood": {"x": 1},
                   "last429At": now - 600, "nextPollAt": now + 300, **change}
            store = types.SimpleNamespace(
                _read_rows=lambda: {"1": row, "9": {}})
            switcher = types.SimpleNamespace(
                _usage_store=store, _get_sequence_data=lambda: {
                    "sequence": [1, 2],
                    "accounts": {"1": {"email": "a@x.com"}}})
            space = {}
            exec(compile(cswap.DUE_CODE, "<due>", "exec"), space)
            return space["due"](switcher)

        self.assertEqual(due(), {"2"})
        for case in ({"last429At": None}, {"last429At": now - 3700},
                     {"nextPollAt": now - 1}, {"nextPollAt": None},
                     {"nextPollAt": now + 9000}, {"lastGood": None},
                     {"email": "other@x.com"}):
            with self.subTest(case):
                self.assertEqual(due(**case), {"1", "2"})

    def test_a_token_that_did_not_change_asks_nobody(self):
        calls, *_ = self.run_code(cswap.COMBINED_CODE, stored="live", owner=None)
        self.assertEqual(calls, ["poll", "list --json"])

    def test_another_accounts_token_is_never_stored(self):
        for case in ({"owner": "u-b"}, {"owner": None}, {"changes": True}):
            with self.subTest(case):
                calls, *_ = self.run_code(cswap.COMBINED_CODE, **case)
                self.assertEqual(calls, ["poll", "list --json"])
                calls, status, _, err = self.run_code(cswap.ADD_CODE, **case)
                self.assertEqual((calls, status), ([], 3))
                self.assertTrue(err)

    def test_an_engine_that_can_resync_does_it_itself(self):
        calls, *_ = self.run_code(cswap.COMBINED_CODE, resync=True)
        self.assertEqual(calls[0], ("resync", "1", "a@x.com", "o", "live"))
        self.assertNotIn("add", calls)

    def test_a_newer_stored_token_is_not_replaced(self):
        for resync in (False, True):
            calls, *_ = self.run_code(cswap.COMBINED_CODE, stored_until=200,
                                      resync=resync)
            self.assertEqual(calls, ["poll", "list --json"])

    def test_only_a_changed_engine_allows_the_unchecked_add(self):
        for broken, status in ((ValueError("half written"), 3),
                               (OSError("busy"), 3), (AttributeError("x"), 97)):
            with self.subTest(broken):
                calls, code, *_ = self.run_code(cswap.ADD_CODE, broken=broken)
                self.assertEqual((calls, code), ([], status))

    def test_add_runs_once_the_owner_is_known(self):
        calls, status, *_ = self.run_code(cswap.ADD_CODE)
        self.assertEqual((calls, status), (["add"], 0))


if __name__ == "__main__":
    unittest.main()
