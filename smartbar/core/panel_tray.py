"""What the Linux and Windows trays share.

Both are a launcher menu plus the card panel: the same menu rows, the same
panel clicks, the same layout, the same switch/update flow. PanelTray holds
that once; linux/tray.py (GTK + AppIndicator) and windows/tray.py (pystray +
tkinter) subclass it and supply only the toolkit — turning `menu_rows()`
into real menu items, the icon, notifications, opening the panel and the
thread hand-off. Toolkit-free like TrayController, so it imports nothing
that exists on one platform only.
"""
from __future__ import annotations

import importlib
import logging
import os
import subprocess
import sys
import time
from typing import Callable, NamedTuple

from smartbar import __version__
from smartbar.core import model, popover_layout, portable, tray_prefs
from smartbar.core import update as update_core
from smartbar.core.tray_controller import TrayController

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
LAUNCHER = os.path.join(REPO_ROOT, "bin", "ai-smartbar")

log = logging.getLogger("ai-smartbar")


class MenuRow(NamedTuple):
    label: str
    action: Callable[[], None] | None = None   # None: a disabled row
    primary: bool = False   # the panel launcher (default / middle-click)


SEPARATOR = None   # a menu_rows() entry that draws a separator line


class PanelTray:
    """Base of the two panel hosts; see the module docstring."""

    #: Module holding this platform's `Popover` window class.
    popover_module = ""

    def _init_shared(self):
        """The state both hosts set up the same way. Call from __init__
        once the toolkit attributes `_make_popover` may need exist."""
        self.interval = TrayController.poll_interval_from_env()
        self.controller = TrayController(self)
        self.provider = ""   # panel tab; "" auto-resolves in the layout
        self.confirm = ""    # card/row awaiting a remove/kill confirm, or ""
        self.controller._pending_update()  # seeds update_pending/blocked
        self.pinned = model.panel_pinned()
        self.popover = self._make_popover()

    def _make_popover(self):
        """The card panel, or None if this session cannot host a window
        (no display, no pycairo/PIL). Never fatal: the menu then falls back
        to plain text rows (see menu_rows)."""
        try:
            popover_cls = importlib.import_module(self.popover_module).Popover
            return popover_cls(self._popover_layout, self._on_popover_action,
                               pinned=self.pinned)
        except Exception:
            log.exception("popover unavailable; falling back to a text menu")
            return None

    def _popover_layout(self, hover=""):
        """Fresh layout for the panel — the builder the macOS popover mirrors."""
        c = self.controller
        agy_err = getattr(c.snapshot, "agy_error", "") if c.snapshot else ""
        return popover_layout.build(
            c.snapshot, version=__version__,
            pending_version=c.update_pending,
            blocked_reason=c.update_blocked,
            fetched_at=c.snapshot.fetched_at if c.snapshot else "",
            stale=bool(c.failures and c.snapshot),
            error=c.last_error if c.snapshot is None else "",
            hover=hover, provider=self.provider, confirm=self.confirm,
            action_error=c.action_error, refreshing=c.refreshing,
            stale_reason=c.last_error, system=c.system,
            agy_stale=bool(c.snapshot and getattr(c.snapshot, "agy", None)
                           and agy_err),
            agy_stale_reason=agy_err)

    def _on_popover_action(self, name):
        """Route a hit-tested click from the panel (always on the UI thread:
        the popover's own click binding)."""
        if name == "quit":
            self._quit()
            return
        if name == "refresh":
            self.controller._start_fetch()
        elif name == "update":
            self._on_update()
        elif name == "dismiss-error":
            self.controller.action_error = ""
        elif name.startswith("tab:"):
            self.provider = name.split(":", 1)[1]
            self.confirm = ""
            self.controller.set_active_tab(self.provider)
        elif name == "clean-junk":
            self.confirm = ""
            self.controller.on_kill_junk()
        elif name == "toggle-autokill":
            leftovers = (self.controller.system or {}).get("leftovers") or {}
            self.controller.on_toggle_autokill(not bool(leftovers.get("autoKill")))
        elif name.startswith("confirm-remove:"):
            self.confirm = ""
            self.controller.on_remove(name.split(":", 1)[1])
        elif name == "cancel-remove":
            self.confirm = ""
        elif name.startswith("remove:"):
            # First click of the two-step removal: arm the in-card confirm.
            self.confirm = name.split(":", 1)[1]
        elif name.startswith("confirm-kill:"):
            self.confirm = ""
            self.controller.on_kill(name.split(":", 1)[1])
        elif name == "cancel-kill":
            self.confirm = ""
        elif name.startswith("kill:"):
            # First click of the two-step kill: arm the in-row confirm.
            self.confirm = name.split(":", 1)[1]
        elif name.startswith("row:"):
            pass   # hover container — a click on a process row does nothing
        elif name.startswith("card:"):
            pass   # hover container — a click on the card body does nothing
        elif name.startswith("switch:agy:"):
            self._on_switch_agy(name.split(":", 2)[2])
        elif name.startswith("switch:"):
            self._on_switch(int(name.split(":", 1)[1]))
        if self.popover is not None:
            self.popover.refresh_layout()

    # --- the menu ---------------------------------------------------------

    def menu_rows(self):
        """The tray menu as MenuRow / SEPARATOR entries: the panel's launcher
        plus the actions. A native tray menu carries only labels and
        checkmarks, so the cards live in the panel; when the panel could not
        be created the account rows come back as text, so the tray still
        works. Actions take no arguments and may run on any thread."""
        c = self.controller
        rows = []
        if self.popover is not None:
            rows.append(MenuRow("🔎 Open AI smartbar", self._on_open,
                                primary=True))
        elif c.snapshot is None:
            rows.append(MenuRow("Loading…" if c.failures == 0
                                else "cswap error — see tray.log"))
        else:
            stale = "  (stale)" if c.failures else ""
            for acct in c.snapshot.accounts:
                label = model.menu_row(acct) + (stale if acct.active else "")
                # A dead stored credential must not be switched to: it would
                # restore a login Anthropic already rejected.
                if acct.active or model.switch_blocked(acct):
                    rows.append(MenuRow(label))
                else:
                    rows.append(MenuRow(
                        label, lambda n=acct.number: self._on_switch(n)))
            if c.snapshot.openai:
                # Read-only rows: no switcher exists for ChatGPT logins.
                rows += [SEPARATOR, MenuRow("OpenAI")]
                rows += [MenuRow(model.menu_row(a)) for a in c.snapshot.openai]
            if getattr(c.snapshot, "agy", None):
                rows += [SEPARATOR, MenuRow("Gemini")]
                for acct in c.snapshot.agy:
                    label = model.menu_row(acct)
                    if not acct.active and getattr(acct, "switchable", False):
                        rows.append(MenuRow(
                            label, lambda e=acct.email: self._on_switch_agy(e)))
                    else:
                        rows.append(MenuRow(label))
        rows.append(SEPARATOR)
        if c.update_pending:
            rows.append(MenuRow(f"⬆ Update to {c.update_pending}",
                                self._on_update))
        has_multi_ai = bool(
            c.snapshot and (getattr(c.snapshot, "openai", None)
                            or getattr(c.snapshot, "agy", None)))
        if has_multi_ai:
            sel_label = tray_prefs.status_provider_label(c.status_provider_selection())
            rows.append(MenuRow(
                f"◎ Status bar: {sel_label}",
                self._on_cycle_status_provider))
        if c.system is not None:
            leftovers = c.system.get("leftovers") or {}
            auto_on = bool(leftovers.get("autoKill"))
            rows.append(MenuRow(
                ("✓ " if auto_on else "   ") + "Auto-kill junk",
                lambda next_on=not auto_on: c.on_toggle_autokill(next_on)))
            junk_tokens = leftovers.get("junkTokens") or []
            if junk_tokens:
                rows.append(MenuRow(
                    f"🧹 Clean {len(junk_tokens)} junk",
                    c.on_kill_junk))
        rows.append(MenuRow("⟳ Refresh now", c._start_fetch))
        # Asks the REMOTE whether a release exists, which otherwise only the
        # updater's 6-hourly timer does. Hidden when this device has opted
        # out of updating, where it would promise something that cannot
        # happen.
        if update_core.enabled():
            label, clickable = c._check_row()
            rows.append(MenuRow(label,
                                c._on_check_update if clickable else None))
        rows += [MenuRow("⚙ Open cswap TUI", self._on_tui),
                 MenuRow("⏻ Quit", self._quit)]
        return rows

    def _refresh_if_stale(self):
        """Opening the menu or panel is the user looking: refetch so what
        they read is current (cswap's store paces the real network)."""
        if time.monotonic() - self.controller.last_fetch_at > 10:
            self.controller._start_fetch()

    # --- switch / update --------------------------------------------------

    def _on_cycle_status_provider(self):
        c = self.controller
        nxt = tray_prefs.next_status_provider(
            c.status_provider_selection(), c.enabled_trackers())
        c.set_status_provider(nxt)

    def _on_switch(self, number):
        """From a card's "Make Active" or a text-menu row, on any thread:
        TrayController.on_switch reaches the host only through
        call_on_ui_thread."""
        self.controller.on_switch(number, self._flip_active_optimistically)

    def _on_switch_agy(self, email):
        """From a Gemini card's "Make Active" button when a switcher is set."""
        self.controller.on_switch_agy(email, self._flip_agy_active_optimistically)

    def _flip_agy_active_optimistically(self, email):
        c = self.controller
        if c.snapshot is None:
            return
        for acct in c.snapshot.agy:
            acct.active = acct.email == email
        c.refreshing = False
        if self.popover is not None and self.popover.get_visible():
            self.popover.refresh_layout()

    def _flip_active_optimistically(self, number):
        """The ACTIVE chip, icon, title and menu move now; the refetch
        on_switch starts next confirms or corrects the guess. Repaint-only
        (the controller bumps the generation itself) and always called on
        the UI thread."""
        c = self.controller
        if c.snapshot is None:
            return
        for acct in c.snapshot.accounts:
            acct.active = acct.number == number
        c.refreshing = False
        account = c.snapshot.active_account
        self.set_icon(model.pill_states(account) if account else [],
                      bool(c.update_pending))
        self.set_title(model.title_line(account))
        self.rebuild_menu()
        if self.popover is not None and self.popover.get_visible():
            self.popover.refresh_layout()

    def _on_update(self):
        """Apply the waiting release. Detached on purpose: the updater
        restarts this very tray, so it must not be our child."""
        try:
            portable.spawn_detached([sys.executable, LAUNCHER, "--update"],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except OSError:
            log.exception("could not start the updater")

    # --- TrayHost members both hosts implement the same way ---------------

    def check_update_argv(self):
        # sys.executable, not the shebang: Windows has none.
        return [sys.executable, LAUNCHER, "--check-update", "--json"]

    @property
    def has_panel(self):
        return self.popover is not None

    def show_panel(self):
        self.popover.show_panel()

    def hide_panel(self):
        self.popover.hide_panel()

    def panel_visible(self):
        return self.popover.get_visible()

    def refresh_panel(self):
        self.popover.refresh_layout()
