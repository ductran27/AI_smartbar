"""Plan badge semantics: mapping, reader, stamping, cross-language parity."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from smartbar.core import model, plan


class TestTierLabel(unittest.TestCase):
    def test_max_multipliers_come_from_the_tier_suffix(self):
        self.assertEqual(plan.tier_label("default_claude_max_20x"), "20x")
        self.assertEqual(plan.tier_label("default_claude_max_5x"), "5x")
        self.assertEqual(plan.tier_label("default_claude_max_1x"), "1x")

    def test_pro_free_team_enterprise_come_from_tier_or_org_type(self):
        self.assertEqual(plan.tier_label("default_claude_pro"), "Pro")
        self.assertEqual(plan.tier_label(None, "claude_pro"), "Pro")
        self.assertEqual(plan.tier_label("", "claude_free"), "Free")
        self.assertEqual(plan.tier_label(None, "claude_enterprise"), "Enterprise")
        self.assertEqual(plan.tier_label("team_something", None), "Team")

    def test_subscription_type_is_the_coarse_fallback(self):
        self.assertEqual(plan.tier_label(None, None, "max"), "Max")

    def test_unknown_means_no_badge(self):
        self.assertEqual(plan.tier_label(None, None, None), "")
        self.assertEqual(plan.tier_label("", "", ""), "")
        self.assertEqual(plan.tier_label("mystery_tier_x", "org?", ""), "")

    def test_a_badge_word_inside_another_word_does_not_match(self):
        # "nonprofit" contains "pro" as a substring, not a word — a future
        # Anthropic org type like this must not be misread as the Pro plan.
        # This is the general form of the bug ab575fd fixed for one string
        # (enterprise colliding with team) at a time.
        self.assertEqual(plan.tier_label(None, "claude_nonprofit"), "")
        self.assertEqual(plan.tier_label(None, "claude_nonprofit", "max"),
                         "Max")


def _write_config(directory: Path, n: int, email: str, tier: str,
                  org: str = "") -> Path:
    path = directory / "configs" / f".claude-config-{n}-{email}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    oauth = {"emailAddress": email, "organizationRateLimitTier": tier,
             "organizationType": "claude_max"}
    if org:
        oauth["organizationUuid"] = org
    path.write_text(json.dumps({"oauthAccount": oauth}))
    return path


class TestPlansByAccount(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        # Reader must never fall back to the real live file in tests.
        self.live = self.dir / "claude.json"
        self.live.write_text("{}")
        plan._cache.clear()

    def plans(self):
        return plan.plans_by_account(str(self.dir), claude_json=str(self.live))

    def test_reads_every_slot_backup(self):
        _write_config(self.dir, 1, "a@x.com", "default_claude_max_20x")
        _write_config(self.dir, 2, "b@x.com", "default_claude_max_5x")
        self.assertEqual(self.plans(), {"a@x.com": "20x", "b@x.com": "5x"})

    def test_live_claude_json_wins_for_its_own_address(self):
        _write_config(self.dir, 1, "a@x.com", "default_claude_max_5x")
        self.live.write_text(json.dumps({"oauthAccount": {
            "emailAddress": "a@x.com",
            "organizationRateLimitTier": "default_claude_max_20x",
        }}))
        self.assertEqual(self.plans(), {"a@x.com": "20x"})

    def test_one_email_in_two_orgs_keeps_two_badges(self):
        # An Enterprise seat and a personal Max org on the same address:
        # the live Enterprise login must not repaint the Max slot.
        _write_config(self.dir, 1, "a@x.com", "default_raven_enterprise",
                      org="ent")
        _write_config(self.dir, 5, "a@x.com", "default_claude_max_5x",
                      org="max")
        self.live.write_text(json.dumps({"oauthAccount": {
            "emailAddress": "a@x.com", "organizationUuid": "ent",
            "organizationType": "claude_enterprise",
        }}))
        self.assertEqual(self.plans(), {"a@x.com|ent": "Enterprise",
                                        "a@x.com|max": "5x"})

    def test_corrupt_or_tierless_files_are_skipped_silently(self):
        _write_config(self.dir, 1, "a@x.com", "default_claude_max_20x")
        bad = self.dir / "configs" / ".claude-config-2-b@x.com.json"
        bad.write_text("{not json")
        no_oauth = self.dir / "configs" / ".claude-config-3-c@x.com.json"
        no_oauth.write_text(json.dumps({"somethingElse": True}))
        self.assertEqual(self.plans(), {"a@x.com": "20x"})

    def test_kill_switch_returns_empty_and_reads_nothing(self):
        _write_config(self.dir, 1, "a@x.com", "default_claude_max_20x")
        with mock.patch.dict(os.environ, {"SMARTBAR_PLANS": "off"}):
            self.assertEqual(self.plans(), {})

    def test_mtime_bump_invalidates_the_cache(self):
        path = _write_config(self.dir, 1, "a@x.com", "default_claude_max_5x")
        self.assertEqual(self.plans()["a@x.com"], "5x")
        path.write_text(json.dumps({"oauthAccount": {
            "emailAddress": "a@x.com",
            "organizationRateLimitTier": "default_claude_max_20x",
        }}))
        os.utime(path, (os.stat(path).st_atime, os.stat(path).st_mtime + 5))
        self.assertEqual(self.plans()["a@x.com"], "20x")


class TestBackupDir(unittest.TestCase):
    """The folder rule of claude-swap's paths.get_backup_root()."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def backup_dir(self, platform, **env):
        env = dict({"HOME": str(self.home), "USERPROFILE": str(self.home),
                    "SMARTBAR_CSWAP_BACKUP_DIR": "", "XDG_DATA_HOME": ""},
                   **env)
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(plan.sys, "platform", platform):
            return Path(plan.backup_dir())

    def test_linux_uses_the_xdg_data_folder(self):
        self.assertEqual(self.backup_dir("linux"),
                         self.home / ".local" / "share" / "claude-swap")
        data = self.home / "data"
        self.assertEqual(self.backup_dir("linux", XDG_DATA_HOME=str(data)),
                         data / "claude-swap")
        self.assertEqual(self.backup_dir("linux", XDG_DATA_HOME="~/data"),
                         data / "claude-swap")

    def test_a_relative_xdg_folder_is_ignored(self):
        self.assertEqual(self.backup_dir("linux", XDG_DATA_HOME="data"),
                         self.home / ".local" / "share" / "claude-swap")

    def test_linux_keeps_an_older_folder_that_was_not_moved_yet(self):
        legacy = self.home / ".claude-swap-backup"
        legacy.mkdir()
        self.assertEqual(self.backup_dir("linux"), legacy)

    def test_macos_and_windows_use_the_home_folder(self):
        for platform in ("darwin", "win32"):
            self.assertEqual(
                self.backup_dir(platform, XDG_DATA_HOME=str(self.home / "d")),
                self.home / ".claude-swap-backup")

    def test_the_override_wins_everywhere(self):
        mine = self.home / "mine"
        for platform in ("linux", "darwin"):
            self.assertEqual(self.backup_dir(
                platform, SMARTBAR_CSWAP_BACKUP_DIR=str(mine)), mine)


def _account(email="a@x.com", plan_label="", devices=0, org_uuid=""):
    acct = model.Account(number=1, email=email, org_uuid=org_uuid)
    acct.plan = plan_label
    acct.devices = devices
    return acct


class TestLabelComposition(unittest.TestCase):
    def test_email_only(self):
        self.assertEqual(model.account_label(_account()), "a@x.com")

    def test_plan_slots_after_the_email(self):
        self.assertEqual(model.account_label(_account(plan_label="20x")),
                         "a@x.com · 20x")

    def test_devices_never_show_in_the_label(self):
        self.assertEqual(
            model.account_label(_account(plan_label="5x", devices=2)),
            "a@x.com · 5x")
        self.assertEqual(model.account_label(_account(devices=3)),
                         "a@x.com")


class TestApplyPlans(unittest.TestCase):
    def test_stamps_matching_accounts_and_blanks_the_rest(self):
        snap = mock.Mock(accounts=[_account("a@x.com"), _account("b@x.com")])
        plan.apply_plans(snap, {"a@x.com": "20x"})
        self.assertEqual(snap.accounts[0].plan, "20x")
        self.assertEqual(snap.accounts[1].plan, "")

    def test_same_email_in_two_orgs_gets_each_orgs_badge(self):
        snap = mock.Mock(accounts=[_account(org_uuid="ent"),
                                   _account(org_uuid="max")])
        plan.apply_plans(snap, {"a@x.com|ent": "Enterprise",
                                "a@x.com|max": "5x"})
        self.assertEqual([a.plan for a in snap.accounts], ["Enterprise", "5x"])

    def test_none_snapshot_is_a_no_op(self):
        plan.apply_plans(None, {"a@x.com": "20x"})  # must not raise


REPO = Path(__file__).resolve().parent.parent


class TestPlansCli(unittest.TestCase):
    def test_plans_json_prints_labels_from_the_seamed_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _write_config(tmp_path, 1, "a@x.com", "default_claude_max_20x")
            live = tmp_path / "claude.json"
            live.write_text("{}")
            env = dict(os.environ,
                       SMARTBAR_CSWAP_BACKUP_DIR=str(tmp_path),
                       SMARTBAR_CLAUDE_JSON=str(live))
            proc = subprocess.run(
                [sys.executable, str(REPO / "bin" / "ai-smartbar"),
                 "--plans", "--json"],
                capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout),
                             {"plans": {"a@x.com": "20x"}})


SWIFT_DIR = REPO / "macos-swift" / "Sources" / "AISmartbar"


class TestPlanParity(unittest.TestCase):
    """Pin the decisions that exist in both languages (source-scrape, runs
    on Linux without a Swift toolchain — same trick as
    tests/test_presence.py::TestMacAndLinuxAgree)."""

    @classmethod
    def setUpClass(cls):
        cls.card = (SWIFT_DIR / "AccountCardView.swift").read_text(encoding="utf-8")
        cls.status = (SWIFT_DIR / "PlanStatus.swift").read_text(encoding="utf-8")
        cls.all_swift = "".join(
            p.read_text(encoding="utf-8") for p in sorted(SWIFT_DIR.glob("*.swift")))

    def test_badge_composition_matches_python(self):
        # Stage 03: the plan badge moved off the header string and into its
        # own micro-chip (accountBadge / planBadge in Swift,
        # model.account_badge in Python) — pinned in full, alongside the
        # Swift literals it composes, by tests/test_account_card_parity.py.
        # account_label (the un-chipped, full-identity form the remove
        # confirmation still uses) is untouched by that move.
        self.assertIn("private var accountBadge: String", self.card)
        self.assertEqual(
            model.account_label(_account(plan_label="20x")),
            "a@x.com · 20x")

    def test_swift_maps_nothing(self):
        for marker in ("organizationRateLimitTier", "default_claude",
                       "subscriptionType", "SMARTBAR_PLANS"):
            self.assertNotIn(marker, self.all_swift,
                             f"tier policy leaked into Swift: {marker}")

    def test_swift_refresh_cadence_is_pinned(self):
        self.assertIn("refreshInterval: TimeInterval = 900", self.status)

    def test_every_python_ui_stamps_plans_through_the_controller(self):
        """Plan stamping used to be copy-pasted into each front-end, and the
        older form of this test scraped both copies to keep them in step.
        TrayController._fetch now does it once for every Python UI, so the
        guarantee got stronger and the assertion has to move with it: the
        stamp lives in the controller, and each front-end really does route
        through the controller rather than keeping a private fetch path that
        would quietly skip it. Windows is checked here too — it was missing
        from the older two-UI form of this test."""
        ctrl = REPO / "smartbar/core/tray_controller.py"
        self.assertIn("apply_plans", ctrl.read_text(encoding="utf-8"))
        # Linux and Windows reach the controller through core/panel_tray.py.
        for path in ("smartbar/macos/menubar.py", "smartbar/core/panel_tray.py"):
            self.assertIn("TrayController", (REPO / path).read_text(encoding="utf-8"),
                          path)
        for path in ("smartbar/linux/tray.py", "smartbar/windows/tray.py"):
            self.assertIn("class Tray(PanelTray)",
                          (REPO / path).read_text(encoding="utf-8"), path)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
