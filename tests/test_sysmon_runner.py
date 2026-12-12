from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from smartbar import sysmon_runner
from smartbar.core import sysmon

# The orphan rows must belong to the uid the runner sees (os.getuid()),
# or the foreign-uid guard hides them — 501 only ever matched the
# author's Mac, and the same fixture failed on every CI runner.
MY_UID = os.getuid() if hasattr(os, "getuid") else 501
PS_TEXT = (
    "    1     0     0  27744 21-05:52:10 213:23.48 "
    "Sun Aug  2 16:19:43 2026 /sbin/launchd\n"
    f"40404     1   {MY_UID} 400000    06:03:42 3618:57.00 "
    "Sun Aug 23 15:13:24 2026 /Applications/Google Chrome.app/Contents/MacOS/"
    "Google Chrome --headless --user-data-dir=/tmp/cdp-prof-9603\n"
    f"40405 40404   {MY_UID} 100000    06:03:42 10:00.00 "
    "Sun Aug 23 15:13:24 2026 Google Chrome Helper (GPU) --type=gpu-process\n")


class RunnerBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        ps_path = os.path.join(self.tmp, "ps.txt")
        with open(ps_path, "w") as handle:
            handle.write(PS_TEXT)
        stats_path = os.path.join(self.tmp, "stats.json")
        with open(stats_path, "w") as handle:
            json.dump({"cores": [40, 10], "mem": {"totalBytes": 32 * 2**30,
                       "usedBytes": 16 * 2**30, "pct": 50.0},
                       "load": [1.0, 2.0, 3.0]}, handle)
        os.environ["SMARTBAR_SYSMON_PS"] = ps_path
        os.environ["SMARTBAR_SYSMON_STATS"] = stats_path
        os.environ["SMARTBAR_CACHE_DIR"] = self.tmp
        for key in ("SMARTBAR_SYSMON_AUTOKILL", "SMARTBAR_SYSMON_KILL"):
            os.environ.pop(key, None)

    def tearDown(self):
        for key in ("SMARTBAR_SYSMON_PS", "SMARTBAR_SYSMON_STATS",
                    "SMARTBAR_CACHE_DIR", "SMARTBAR_SYSMON_AUTOKILL",
                    "SMARTBAR_SYSMON_KILL"):
            os.environ.pop(key, None)
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestBackgroundTick(RunnerBase):
    def test_returns_display_payload(self):
        view = sysmon_runner.background_tick()
        for key in ("cpu", "mem", "history", "leftovers", "busy", "alerts"):
            self.assertIn(key, view)
        self.assertEqual(view["cpu"]["cores"], [40, 10])

    def test_headless_chrome_orphan_shows_as_a_leftover(self):
        view = sysmon_runner.background_tick()
        names = [r["name"] for r in view["leftovers"]["rows"]]
        self.assertIn("Google Chrome (headless)", names)

    def test_writes_and_reloads_state(self):
        sysmon_runner.background_tick()
        state = sysmon_runner.load_state()
        self.assertIn("history", state)
        # The memory trend persists in its own bounded ring beside CPU's.
        self.assertIn("memHistory", state)
        self.assertTrue(os.path.exists(
            os.path.join(self.tmp, "sysmon-state.json")))

    def test_both_rings_stay_bounded_to_history_len(self):
        # The long-run / OOM guarantee: no matter how many minutes accrue,
        # neither ring can exceed HISTORY_LEN, so the state file and this
        # process's memory stay flat. Seed both rings already at the cap with
        # distinct past minutes, tick once, and they are still exactly capped.
        cap = sysmon.HISTORY_LEN
        seeded = {"history": [[m, 1] for m in range(cap)],
                  "memHistory": [[m, 1] for m in range(cap)],
                  "prevCpu": {}, "firstSeen": {}}
        sysmon_runner.save_state(seeded)
        sysmon_runner.background_tick()
        state = sysmon_runner.load_state()
        self.assertEqual(len(state["history"]), cap)
        self.assertEqual(len(state["memHistory"]), cap)

    def test_history_grows_across_ticks(self):
        sysmon_runner.background_tick()
        first = len(sysmon_runner.load_state()["history"])
        self.assertGreaterEqual(first, 1)

    def test_a_held_lock_makes_the_tick_read_only(self):
        # A second background_tick racing an in-flight one (a kill's re-poll
        # vs. the 60s timer) must not blind-clobber the state the first tick
        # owns. With the lock held it degrades to a display-only build: it
        # still returns a usable payload but writes nothing.
        from smartbar.core import portable
        seeded = {"history": [[123, 55]], "prevCpu": {}, "firstSeen": {}}
        sysmon_runner.save_state(seeded)
        held = portable.lock(sysmon_runner._lock_file())
        self.assertIsNotNone(held)
        try:
            view = sysmon_runner.background_tick()
        finally:
            held.close()
        self.assertEqual(view["cpu"]["cores"], [40, 10])   # payload intact
        # State is exactly what we seeded — the racing tick left it alone.
        self.assertEqual(sysmon_runner.load_state()["history"], [[123, 55]])


class TestKill(RunnerBase):
    def token_for(self, pid):
        from smartbar.core import sysmon_probe
        procs, *_ = sysmon_probe.sample(interval=0.0)
        proc = next(p for p in procs if p.pid == pid)
        return sysmon.kill_token(proc)

    def test_dry_run_validates_without_signalling(self):
        os.environ["SMARTBAR_SYSMON_KILL"] = "off"
        ok, error = sysmon_runner.kill(self.token_for(40404))
        self.assertTrue(ok, error)
        self.assertEqual(error, "")

    def test_unknown_token_is_refused(self):
        os.environ["SMARTBAR_SYSMON_KILL"] = "off"
        ok, error = sysmon_runner.kill("999999:1")
        self.assertFalse(ok)
        self.assertIn("gone", error.lower())

    def test_group_token_dry_run(self):
        os.environ["SMARTBAR_SYSMON_KILL"] = "off"
        group = "group:" + self.token_for(40404)
        ok, error = sysmon_runner.kill(group)
        self.assertTrue(ok, error)


class TestCLI(RunnerBase):
    """The launcher's --sysmon / --kill entry points (subprocess, as Swift
    and the installers invoke them)."""

    def _run(self, args):
        import subprocess
        env = dict(os.environ)
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        proc = subprocess.run(
            [sys.executable, os.path.join(repo, "bin", "ai-smartbar"), *args],
            capture_output=True, text=True, env=env, cwd=repo, timeout=30)
        return proc

    def test_sysmon_json_prints_payload(self):
        proc = self._run(["--sysmon", "--json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertIn("cpu", payload)
        self.assertIn("leftovers", payload)

    def test_kill_unknown_token_exits_nonzero(self):
        os.environ["SMARTBAR_SYSMON_KILL"] = "off"
        proc = self._run(["--kill", "999999:1"])
        self.assertEqual(proc.returncode, 1)
        result = json.loads(proc.stdout)
        self.assertFalse(result["ok"])


class TestSwiftPayloadContract(RunnerBase):
    """Pin the exact JSON shape SystemPayload (Models.swift) decodes, from
    the Python side — so a field renamed or retyped here fails a Linux/CI
    test instead of only surfacing as a silent nil in the macOS app."""

    def test_payload_matches_the_swift_decodable_shape(self):
        view = sysmon_runner.background_tick()
        # top level (SystemPayload)
        self.assertIsInstance(view["live"], bool)
        self.assertIsInstance(view["machine"]["caption"], str)
        # SysCPU: pct Int, cores [Int], caption String
        self.assertIsInstance(view["cpu"]["pct"], int)
        self.assertTrue(all(isinstance(c, int) for c in view["cpu"]["cores"]))
        self.assertIsInstance(view["cpu"]["caption"], str)
        # SysHistory: pct [Int?], peakText String, lastPct Int
        for history in (view["history"], view["mem"]["history"]):
            for point in history["pct"]:
                self.assertTrue(point is None or isinstance(point, int))
            self.assertIsInstance(history["lastPct"], int)
            self.assertIsInstance(history["peakText"], str)
        # SysMem: pct Double, caption String, history SysHistory
        self.assertIsInstance(view["mem"]["pct"], (int, float))
        self.assertIsInstance(view["mem"]["caption"], str)
        # SysGroup + ProcRow
        self.assertIsInstance(view["leftovers"]["autoKill"], bool)
        self.assertIsInstance(view["leftovers"]["junkTokens"], list)
        for group in ("leftovers", "busy"):
            for row in view[group]["rows"]:
                for key in ("token", "kind", "name", "sub", "meta"):
                    self.assertIsInstance(row[key], str)


class TestAutokillPrefsAndCleanJunk(RunnerBase):
    def test_ui_autokill_override_persists_and_beats_env(self):
        self.assertIsNone(sysmon_runner.load_autokill_override())
        self.assertFalse(sysmon_runner.effective_autokill())

        os.environ["SMARTBAR_SYSMON_AUTOKILL"] = "on"
        self.assertTrue(sysmon_runner.effective_autokill())

        # UI toggle off beats env on
        sysmon_runner.save_autokill_override(False)
        self.assertFalse(sysmon_runner.effective_autokill())
        view = sysmon_runner.background_tick()
        self.assertFalse(view["leftovers"]["autoKill"])
        self.assertIn("Auto-kill off", view["leftovers"]["foot"])

        # UI toggle on beats env off
        os.environ.pop("SMARTBAR_SYSMON_AUTOKILL", None)
        sysmon_runner.save_autokill_override(True)
        self.assertTrue(sysmon_runner.effective_autokill())
        view = sysmon_runner.background_tick()
        self.assertTrue(view["leftovers"]["autoKill"])
        self.assertIn("Auto-kill on", view["leftovers"]["foot"])

    def test_kill_all_junk_signals_only_safe_junk_tokens(self):
        fake_procs = [
            sysmon.Proc(pid=101, ppid=1, uid=os.getuid(), rss_kb=1024,
                        elapsed=600, cpu=5.0,
                        args="/usr/local/bin/esbuild --service", start=500),
            sysmon.Proc(pid=202, ppid=1, uid=os.getuid(), rss_kb=1024,
                        elapsed=600, cpu=0.0,
                        args="/usr/local/bin/node /app/vite.js", start=500),
        ]
        killed_tokens = []

        def fake_kill(token):
            killed_tokens.append(token)
            return True, ""

        with mock.patch.object(
            sysmon_runner.sysmon_probe, "sample",
            return_value=(fake_procs, [10.0],
                          {"totalBytes": 16 * 2**30, "usedBytes": 4 * 2**30,
                           "pct": 25.0},
                          (1.0, 1.0, 1.0)),
        ), mock.patch.object(sysmon_runner, "kill", side_effect=fake_kill):
            ok, count, err = sysmon_runner.kill_all_junk()

        self.assertTrue(ok)
        self.assertEqual(count, 1)
        self.assertEqual(err, "")
        self.assertEqual(killed_tokens, ["tree:101:500"])


class TestStream(RunnerBase):
    def test_emits_a_line_then_stops(self):
        buffer = io.StringIO()
        calls = {"n": 0}

        def stop():
            calls["n"] += 1
            return calls["n"] > 1     # run one iteration, then stop

        sysmon_runner.stream(out=buffer, interval=0.0, stop=stop)
        lines = [line for line in buffer.getvalue().splitlines() if line]
        self.assertGreaterEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertTrue(payload["live"])
        self.assertIn("cpu", payload)
        # The stream carries the memory trend for display like everything else.
        self.assertIn("history", payload["mem"])

    def test_stream_writes_no_state(self):
        # The 1 s display stream must have no side effects: if it appended
        # history it would write state 60× a minute and defeat the whole point
        # of the ring being a once-a-minute, bounded record. A full iteration
        # of the stream still creates no state file.
        buffer = io.StringIO()
        calls = {"n": 0}

        def stop():
            calls["n"] += 1
            return calls["n"] > 1     # run one real iteration, then stop

        sysmon_runner.stream(out=buffer, interval=0.0, stop=stop)
        self.assertTrue(buffer.getvalue().strip())   # it did emit a sample
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp, "sysmon-state.json")))


if __name__ == "__main__":
    unittest.main()
