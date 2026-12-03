"""Linux system tray: AppIndicator icon, launcher menu, and the card panel.

The visible UI is the popover window (smartbar/linux/popover_window.py),
which is the same design as the macOS popover. The menu here is its launcher
plus the actions, because an AppIndicator menu is serialised to the panel as
dbusmenu and can carry nothing but labels, icons and checkmarks — never the
cards and filled bars. If the window cannot be created the menu falls back to
the old text rows so the tray still works.

The state machine lives in smartbar.core.tray_controller and everything the
Windows tray shares (menu rows, panel clicks, switch/update) in
smartbar.core.panel_tray. This class adds only the GTK side: the indicator
and its icon, Gtk.MenuItem objects and the swap-on-hide dance, libnotify, the
terminal for `cswap tui`, and GLib's thread hand-off and timers.

Also owns the open-panel hotkey's Linux half: no cross-desktop system-wide
hotkey API exists here without a new dependency this repo doesn't carry, so
`main()` writes this process's PID to PID_FILE and answers SIGUSR1 (via
GLib.unix_signal_add, not a raw signal.signal handler — see
_on_open_panel_signal's own docstring for why) by opening the panel exactly
as a click would. `bin/ai-smartbar --open-panel` is the sender; the actual
key binding lives in the user's own desktop environment's keyboard
settings. See docs/superpowers/specs/2026-08-16-open-panel-hotkey-design.md.
"""
# Must stay the first statement after the docstring — above even the
# gi.require_version dance below, which is what Python requires of any
# __future__ import. Present for the same reason every other module in this
# package has it: the repo floor is 3.9 (pyproject target-version), where
# `str | None` in an annotation is a runtime TypeError without it. ruff's
# FA102 enforces that, but a front-end this file's size should not be one
# `X | Y` away from failing to import on the oldest Mac we support.
from __future__ import annotations

import os

# Prefer X11 (XWayland, on a Wayland desktop) over the native Wayland
# backend. Wayland gives a client no say in where its window opens — GNOME
# just centers the panel — no way to move an undecorated window, and no way
# to read where a drag ended, so neither the default corner nor the
# remembered position (see popover_window) can exist there. Under XWayland
# all three work. The environment variable, not gdk_set_allowed_backends:
# from Python that call comes too late (the display manager is already up
# once gi.repository.Gdk is importable — verified: it is silently ignored),
# while GDK reads GDK_BACKEND with the same ordered-fallback semantics, so
# a session with no X server still falls through to Wayland and keeps
# compositor placement. setdefault: an explicit GDK_BACKEND always wins.
_GDK_BACKEND_ORIGINAL = os.environ.get("GDK_BACKEND")   # for child processes
os.environ.setdefault("GDK_BACKEND", "x11,wayland")

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")

import logging
import signal
import subprocess

from gi.repository import AyatanaAppIndicator3 as AppIndicator
from gi.repository import GLib, Gtk

from smartbar import __version__, presence_client
from smartbar.core import cswap, paths, portable, presence, sysmon
from smartbar.core.panel_tray import SEPARATOR, PanelTray
from smartbar.paint.tray_icon import render_pills

CACHE_DIR = paths.cache_dir()
ICON_DIR = os.path.join(CACHE_DIR, "icons")
LOG_FILE = os.path.join(CACHE_DIR, "tray.log")
# See paths.tray_pid_file()'s own docstring for why this lives under
# CACHE_DIR and what reads it (bin/ai-smartbar's --open-panel, the CLI half
# of the open-panel hotkey feature — GNOME/KDE/etc. have no portable
# system-wide hotkey API this repo can hook without a new dependency, so the
# actual key binding is the user's own DE keyboard settings running this
# command; see the README's Linux panel section and the design doc).
PID_FILE = paths.tray_pid_file()

log = logging.getLogger("ai-smartbar")


def _write_pid_file():
    """Best-effort: lets `ai-smartbar --open-panel` find this process.

    Never fatal — a tray that can't write its PID still works from the
    tray icon itself, it just can't be reached by the CLI hotkey helper.
    """
    try:
        with open(PID_FILE, "w") as handle:
            handle.write(str(os.getpid()))
    except OSError:
        log.exception("could not write PID file at %s", PID_FILE)


def _remove_pid_file():
    """Undo _write_pid_file() on a clean quit, so --open-panel fails loudly
    ("no running tray") instead of signalling a PID a new, unrelated
    process might have been assigned in the meantime."""
    try:
        os.remove(PID_FILE)
    except OSError:
        pass


class Tray(PanelTray):
    popover_module = "smartbar.linux.popover_window"

    def __init__(self):
        os.makedirs(ICON_DIR, exist_ok=True)
        self.flip = False
        self.icon_key = None   # (states, update_pending) last painted
        self.menu = None
        self.pending_menu = None  # rebuilt while open; swapped in on hide
        self.open_item = None
        self._init_shared()
        self.indicator = AppIndicator.Indicator.new(
            "ai-smartbar", "dialog-information",
            AppIndicator.IndicatorCategory.APPLICATION_STATUS)
        self.indicator.set_icon_theme_path(ICON_DIR)
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        # Hollow "?" pills until the first fetch lands.
        self.set_icon([], bool(self.controller.update_pending))
        self._install_menu(self._build_menu())
        self._init_notify()
        if self.pinned and self.has_panel:
            # Up before the first fetch lands: the panel renders its own
            # loading/error state and refreshes in place once data arrives.
            self.show_panel()

    def _on_open(self):
        """Menu row, middle-click or hotkey — all on the GTK loop."""
        if self.popover is None:
            return
        self.confirm = ""   # a fresh open never starts mid-question
        self.popover.show_panel()
        self._refresh_if_stale()

    def _on_open_panel_signal(self):
        """GLib.unix_signal_add callback for SIGUSR1 — the open-panel
        hotkey's CLI half (see bin/ai-smartbar's open_panel() and PID_FILE
        above). Unlike a raw `signal.signal` handler, GLib dispatches this
        on the main loop itself rather than inside actual POSIX signal
        context, so calling straight into _on_open (same action a menu
        click or middle-click reaches) is exactly as safe as any other GTK
        callback in this file — nothing async-signal-unsafe here.

        Must return True: a GLib source callback that returns False is
        REMOVED, so returning anything falsy would make this fire once and
        then silently stop working for the rest of the process's life.
        """
        log.info("SIGUSR1 received: showing the panel")
        self._on_open()
        return True

    def _init_notify(self):
        self._libnotify = None
        try:
            gi.require_version("Notify", "0.7")
            from gi.repository import Notify
            # init() returns False (no D-Bus) without raising; treating that
            # as success left every show() raising and the notify-send
            # fallback never used.
            if not Notify.init("AI smartbar"):
                raise RuntimeError("Notify.init returned False")
            self._libnotify = Notify
        except Exception:
            log.warning("libnotify unavailable; will fall back to notify-send")

    # --- TrayHost: notification -------------------------------------------

    def notify(self, alert, urgency="critical"):
        """Show a native notification. See TrayHost.notify's docstring for
        why `urgency` is the only signal this gets — the icon name is
        derived from it here rather than threaded through as its own
        parameter, exactly reproducing the two icons the old _send_alert
        callers picked by hand (dialog-warning for a limit alert, dialog-
        information for a check-result confirmation)."""
        icon = "dialog-information" if urgency == "normal" else "dialog-warning"
        try:
            if self._libnotify is not None:
                self._libnotify.Notification.new(alert.title, alert.body,
                                                 icon).show()
            else:
                # Fire-and-forget: this runs on the GTK loop, and a
                # notification daemon being activated (or hung) blocked
                # the whole UI for up to the timeout.
                subprocess.Popen(["notify-send", "-u", urgency,
                                  alert.title, alert.body],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        except Exception:
            log.exception("failed to send notification")

    # --- TrayHost: icon / title --------------------------------------------

    def set_icon(self, states, update_pending):
        # Most polls change nothing; repainting would still write a PNG and
        # swap the icon over D-Bus every minute for the same pixels.
        key = (tuple(states), bool(update_pending))
        if key == self.icon_key:
            return
        # Alternate two icon names: AppIndicator ignores a set_icon_full call
        # with the current name, so a single name would never repaint.
        self.flip = not self.flip
        name = f"state-{'a' if self.flip else 'b'}"
        # Per call: the cache dir is documented as safe to delete while the
        # tray runs, and a missing ICON_DIR made every poll's set_icon raise
        # (stranding the controller mid-apply).
        os.makedirs(ICON_DIR, exist_ok=True)
        render_pills(states, os.path.join(ICON_DIR, name + ".png"),
                     update_pending=update_pending)
        self.indicator.set_icon_full(name, "AI smartbar usage")
        self.icon_key = key  # only once painted, so a failed write retries

    def set_title(self, text):
        self.indicator.set_title(text)

    # --- menu construction (platform-specific: Gtk.Menu/Gtk.MenuItem) -----

    def _build_menu(self):
        """menu_rows() as a Gtk.Menu (dbusmenu: labels only)."""
        menu = Gtk.Menu()
        self.open_item = None
        for row in self.menu_rows():
            if row is SEPARATOR:
                menu.append(Gtk.SeparatorMenuItem())
                continue
            item = Gtk.MenuItem(label=row.label)
            if row.action is None:
                item.set_sensitive(False)
            else:
                item.connect("activate", lambda _item, act=row.action: act())
            if row.primary:
                self.open_item = item
            menu.append(item)
        menu.connect("show", self._on_menu_show)
        menu.connect("hide", self._on_menu_hide)
        menu.show_all()
        return menu

    def _install_menu(self, menu):
        old = self.menu
        self.menu = menu
        self.pending_menu = None
        self.indicator.set_menu(menu)
        # A GtkMenu owns its own popup toplevel, which GTK keeps until the
        # widget is destroyed; rebuilding one per poll (≥1440/day) without
        # destroying the previous one grew the tray's RSS for weeks.
        if old is not None and old is not menu:
            try:
                old.destroy()
            except Exception:
                log.debug("could not destroy the previous menu")
        # StatusNotifier gives no left-click callback — left-click always
        # shows the menu — so middle-click is the one-gesture way in.
        if self.open_item is not None:
            try:
                self.indicator.set_secondary_activate_target(self.open_item)
            except Exception:
                log.debug("middle-click activation unsupported here")

    # --- TrayHost: rebuild_menu ---------------------------------------------

    def rebuild_menu(self):
        new_menu = self._build_menu()
        if self.menu is not None and self.menu.get_mapped():
            # Swapping the menu out from under the pointer closes it on
            # some shells — hold the rebuild until this open menu hides.
            # A rebuild that supersedes a still-pending one must destroy
            # the superseded menu too, or it leaks like the old ones did.
            if self.pending_menu is not None and self.pending_menu is not new_menu:
                try:
                    self.pending_menu.destroy()
                except Exception:
                    log.debug("could not destroy the superseded pending menu")
            self.pending_menu = new_menu
        else:
            self._install_menu(new_menu)

    def _on_menu_show(self, _menu):
        self._refresh_if_stale()

    def _on_menu_hide(self, _menu):
        if self.pending_menu is not None:
            self._install_menu(self.pending_menu)

    def _on_tui(self):
        """Open `cswap tui` in a terminal. x-terminal-emulator is Debian's
        alternatives name only; Fedora/Arch/openSUSE boxes silently did
        nothing. Try the user's own $TERMINAL first, then the common ones.
        The child gets the ORIGINAL GDK_BACKEND (the tray forces x11 first
        for AppIndicator's sake; a GTK terminal inheriting that runs under
        XWayland — blurry with fractional scaling, wrong input methods)."""
        try:
            binary = cswap._binary()
        except Exception:
            binary = "cswap"
        env = dict(os.environ)
        if _GDK_BACKEND_ORIGINAL is None:
            env.pop("GDK_BACKEND", None)
        else:
            env["GDK_BACKEND"] = _GDK_BACKEND_ORIGINAL
        candidates = []
        user_terminal = os.environ.get("TERMINAL", "").strip()
        if user_terminal:
            candidates.append([user_terminal, "-e", binary, "tui"])
        candidates += [
            ["x-terminal-emulator", "-e", binary, "tui"],
            ["gnome-terminal", "--", binary, "tui"],
            ["konsole", "-e", binary, "tui"],
            ["xfce4-terminal", "-e", f"{binary} tui"],
            ["xterm", "-e", binary, "tui"],
        ]
        for argv in candidates:
            try:
                # start_new_session: the terminal is its own process group
                # and is reaped by init, never a zombie of this tray.
                subprocess.Popen(argv, env=env, start_new_session=True,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
                return
            except OSError:
                continue
        log.error("no terminal emulator found for `cswap tui`")
        # A menu callback, so already on the GTK thread. Shown in the panel
        # when it is open, else as a notification.
        self.controller._set_action_error(
            "No terminal emulator found — run `cswap tui` in a shell")

    def _quit(self):
        """Deliberate quit: stop being counted before going away."""
        presence_client.leave()
        _remove_pid_file()
        Gtk.main_quit()

    # --- TrayHost: thread -> UI handoff ---------------------------------------

    def call_on_ui_thread(self, callback, *args):
        GLib.idle_add(callback, *args)

    def schedule(self, seconds, callback, *args):
        def _fire():
            callback(*args)
            return False  # never repeat: this is a one-shot delayed call
        GLib.timeout_add_seconds(int(seconds), _fire)

    def _presence_tick(self):
        """Re-announce this device; the counts land on the next poll."""
        presence_client.beat(self.controller.snapshot)
        return True


def main():
    os.makedirs(CACHE_DIR, exist_ok=True)
    portable.setup_log(LOG_FILE)
    log.info("ai-smartbar %s starting (interval %ss)", __version__,
             os.environ.get("SMARTBAR_INTERVAL", "60"))
    try:
        tray = Tray()
        # GLib.unix_signal_add, not signal.signal: the latter only runs its
        # handler between bytecode instructions on the MAIN thread and
        # would have to somehow poke the GTK loop awake itself;
        # unix_signal_add integrates the signal into the same main loop
        # everything else here already runs on (self-pipe under the hood),
        # which is also why the handler is safe to touch GTK/self.popover
        # directly. Installed BEFORE the PID file is written: SIGUSR1's
        # default disposition is TERMINATE, so a hotkey press in the gap
        # between the two used to kill the tray it was meant to open.
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1,
                             tray._on_open_panel_signal)
        _write_pid_file()
        tray.controller._start_fetch()
        GLib.timeout_add_seconds(tray.interval, tray.controller._tick)
        if presence.enabled():
            GLib.timeout_add_seconds(int(presence.interval()),
                                     tray._presence_tick)
        if sysmon.enabled():
            # Machine vitals + leftover processes on their own cadence; the
            # tick samples in a worker so it never blocks the GTK loop.
            tray.controller.sysmon_tick()

            def _sysmon_tick():
                try:
                    tray.controller.sysmon_tick()
                except Exception:
                    # A raising GLib callback cancels its timer for good.
                    log.exception("sysmon tick failed")
                return True
            GLib.timeout_add_seconds(sysmon.interval(), _sysmon_tick)
        Gtk.main()
    except Exception:
        # The installer starts this detached with stderr discarded; without
        # this line a missing AppIndicator typelib or an unwritable icon
        # dir died invisibly and the "check tray.log" hint pointed at an
        # empty file.
        log.exception("tray died")
        raise
