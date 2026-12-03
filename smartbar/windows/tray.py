"""Windows system tray: pystray icon, launcher menu, and the card panel.

Everything the Linux tray shares (menu rows, panel clicks, switch/update)
lives in smartbar.core.panel_tray, the state machine in
smartbar.core.tray_controller. This class adds only the Win32 side: the
pystray icon and its menu items, tkinter's thread hand-off and timers,
balloon notifications, a console for `cswap tui`, and the Ctrl+Alt+A hotkey.

Two event loops, not one: pystray's Icon.run() runs on a background worker
thread while tkinter's root.mainloop() owns the main thread and every tk
widget. pystray dispatches menu-item callbacks on ITS thread, so anything
they do to the popover or the icon goes through `call_on_ui_thread`
(root.after_idle) — every such site is commented "thread -> UI handoff".

Dropped from the Linux design, with no Windows counterpart: the
alternating icon file names (pystray repaints on `icon.icon = image`),
middle-click-to-open (the Open row is pystray's default action instead),
the swap-on-hide menu dance and the refresh when the native menu opens
(pystray exposes no menu-show hook; a panel open still refreshes).

Tests import this module with fakes registered for pystray, tkinter, PIL
and cairo (see tests/support/stubs.py); the hotkey's message pump needs
real ctypes.windll and cannot run off win32, so only its WM_HOTKEY seam
(`_on_hotkey_message`) is tested.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import io
import logging
import os
import shutil
import subprocess
import threading

import pystray
import tkinter as tk
from PIL import Image

from smartbar import __version__, presence_client
from smartbar.core import paths, portable, presence
from smartbar.core.panel_tray import SEPARATOR, PanelTray
from smartbar.paint.tray_icon import render_pills

CACHE_DIR = paths.cache_dir()
LOG_FILE = os.path.join(CACHE_DIR, "tray.log")
# Shell_NotifyIcon's tooltip field is a WCHAR szTip[128] INCLUDING the
# terminating NUL (confirmed against pystray 0.19.5's own ctypes struct,
# _util/win32.py: `('szTip', wintypes.WCHAR * 128)`), so 128 chars of real
# text leaves no room for that NUL: ctypes itself accepts a 128-char
# assignment without complaint, but the resulting buffer only fits real
# text through index 126, i.e. 127 WCHARs is the actual safe cap --
# code units, not code points; see _fit_wchars for why those differ
# here and why slicing with [:127] is not the same measurement.
# GTK/SNI's own limit (if any) is not the same, so title text must be
# re-truncated here rather than trusting the Linux-side message[:80] slice
# as sufficient.
MAX_TITLE_LEN = 127
# Notification balloon fields have their own, smaller ctypes buffers: szInfo
# WCHAR[256] (body) and szInfoTitle WCHAR[64] (title), both NUL-inclusive
# same as szTip above, so the safe caps are one less than the buffer size.
# Unlike the tray tooltip, nothing was truncating these before this fix — an
# over-long alert.body/alert.title would make ctypes raise "string too long"
# out of pystray's own _message(), which notify already logs and swallows,
# but the user never sees the notification at all.
MAX_NOTIFY_BODY_LEN = 255
MAX_NOTIFY_TITLE_LEN = 63
# render_pills' reference geometry is a 96px-tall bitmap at scale=1.0; a
# tray that does not scale for us (Windows, unlike AppIndicator) asks for
# the pixel size it wants directly instead: scale = height / 96.
TRAY_ICON_PX = 32
TRAY_ICON_SCALE = TRAY_ICON_PX / 96
# HAS_DEFAULT_ACTION is one of pystray's four HAS_* class fields (confirmed
# against 0.19.5's _base.py, alongside HAS_MENU/HAS_MENU_RADIO/
# HAS_NOTIFICATION). getattr still guards this rather than reading the
# attribute directly, since pystray does not promise every build/backend
# defines it -- but there is no "HAS_DEFAULT" field on any version; that
# name was simply wrong and made this getattr's default the only thing
# deciding the value on every install, verified or not.
_SUPPORTS_DEFAULT = getattr(pystray.Icon, "HAS_DEFAULT_ACTION", True)

# --- open-panel hotkey (Ctrl+Alt+A) --------------------------------------
# RegisterHotKey delivers WM_HOTKEY to whichever thread registered it, and
# only while that thread is pumping messages. Neither existing thread is
# free for that: root.mainloop() (the tk thread) owns its own message loop
# nothing else can piggyback on, and pystray's Icon.run() worker thread
# owns ITS OWN loop already (TrackPopupMenuEx's blocking call lives there).
# So this gets a third, dedicated thread with nothing else on it --
# started in main(), alongside the pystray worker thread.
WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
# Vista+: one WM_HOTKEY per physical key-down, not one per OS auto-repeat
# tick while the combo is held.
MOD_NOREPEAT = 0x4000
VK_A = 0x41
HOTKEY_ID = 1
# Ctrl+Alt is a modifier pair almost nothing in Windows' own shortcuts or
# common apps' default bindings claims (unlike bare Alt or Ctrl), and
# mirrors macOS's Control+Option+A (AISmartbarApp.swift) so the same
# muscle memory works on both platforms -- see the design doc for the
# alternatives this was weighed against.

log = logging.getLogger("ai-smartbar")


def _fit_wchars(text: str, limit: int) -> str:
    """Truncate `text` to at most `limit` UTF-16 code units.

    Every buffer these strings end up in is a ctypes `wintypes.WCHAR`
    array, and one WCHAR is one UTF-16 code unit -- so a character outside
    the Basic Multilingual Plane costs two slots, not one. Slicing with
    `text[:limit]` counts code points instead, which is a different number,
    and this codebase really does carry astral characters: the status
    glyphs in smartbar/core/model.py are U+1F7E2 and friends and the search
    row is U+1F50E, every one of them a surrogate pair. A 127-code-point
    title built from those is 254 WCHARs, overflowing szTip[128] and making
    ctypes raise "string too long" inside pystray's own icon update -- the
    exact failure the MAX_* caps exist to prevent, reintroduced by
    measuring in the wrong unit. Truncation happens on a code-point
    boundary so the result can never end mid-surrogate-pair.
    """
    if len(text.encode("utf-16-le")) // 2 <= limit:
        return text
    kept, used = [], 0
    for char in text:
        cost = 2 if ord(char) > 0xFFFF else 1
        if used + cost > limit:
            break
        kept.append(char)
        used += cost
    return "".join(kept)


def _prime_dpi_awareness():
    """Import the popover module now, before any Tk widget can exist.

    smartbar.windows.popover_window sets per-monitor DPI awareness as an
    import-time side effect, because Microsoft's own docs say it must run
    before the first UI object is created and cannot be changed afterwards.
    Tray._make_popover() imports that same module lazily (mirroring Linux's
    try/except fallback so a missing pycairo/PIL degrades to a text menu
    instead of crashing), but by the time __init__ reaches that point
    `root = tk.Tk()` already exists in main() -- too late. Importing here,
    before Tk() is constructed, is what makes the timing right regardless
    of whether the popover ends up available at all; the module import
    itself is cached, so _make_popover's later import is a cheap no-op.
    """
    try:
        from smartbar.windows import popover_window  # noqa: F401
    except Exception:
        log.exception("could not prime DPI awareness before Tk() existed")


class Tray(PanelTray):
    popover_module = "smartbar.windows.popover_window"

    def __init__(self, root):
        self.root = root
        self._shutdown = False  # set once _quit has scheduled root.quit
        self._last_menu_signature = None  # last (text, enabled) rows sent to pystray
        self._init_shared()
        self.icon = pystray.Icon("ai-smartbar", title="AI smartbar",
                                 menu=self._build_menu())
        # Hollow "?" pills until the first fetch lands.
        self.set_icon([], bool(self.controller.update_pending))
        if self.pinned and self.has_panel:
            # Up before the first fetch lands; __init__ runs on the tk
            # thread (before the pystray worker starts), so no marshal.
            self.show_panel()

    # --- TrayHost: thread -> UI handoff --------------------------------

    def call_on_ui_thread(self, callback, *args):
        """Marshal `callback(*args)` onto the tk main thread. thread -> UI handoff.

        The analogue of GLib.idle_add — needed by the controller's worker
        threads and by every pystray menu callback.

        Guarded by self._shutdown: TrayController's fetch/check/switch/
        remove worker threads are plain `daemon=True` threads with nothing
        joining them, so one can still be mid-flight when the user quits
        (e.g. the 120s --check-update subprocess). Without this guard its
        late `call_on_ui_thread(...)` call reaches `root.after_idle` on a
        root that `_quit` has already told to stop -- after_idle then
        blocks in WaitForMainloop for about a second and raises
        RuntimeError, on whatever daemon thread happened to call it.
        `_quit` sets `_shutdown` only once its own root.quit() marshal is
        already queued, so that one call always still goes through.

        Residual risk, deliberately left open: this is check-then-
        act. A daemon can read the flag as False, be descheduled,
        and resume after _quit has set it and mainloop has already
        returned -- landing exactly the RuntimeError the guard
        exists to prevent. Closing it properly means joining the
        daemons with a timeout on the quit path instead of leaving
        them fire-and-forget, which is a larger change than this
        fix. The guard removes the common case (a callback
        scheduled well after quit); it does not remove the race.
        """
        if self._shutdown:
            log.info("dropped a callback scheduled after shutdown: %r", callback)
            return
        self.root.after_idle(callback, *args)

    def schedule(self, seconds, callback, *args):
        self.root.after(int(seconds * 1000), callback, *args)

    def _on_open(self):
        """pystray's default action (primary click / the Open row) or the
        hotkey — never on the tk thread, so the popover is reached through
        call_on_ui_thread."""
        if self.popover is None:
            return
        self.confirm = ""   # a fresh open never starts mid-question
        # toggle, not show: a panel that could not take the foreground
        # (Windows' focus-lock while a UWP app is frontmost) gets neither
        # Escape nor FocusOut, and a second click on the icon is the one
        # dismissal that always works.
        self.call_on_ui_thread(self.popover.toggle)  # thread -> UI handoff
        self._refresh_if_stale()   # _start_fetch is safe from any thread

    def _build_menu(self):
        """menu_rows() as a pystray.Menu. Every action fires on the pystray
        worker thread; each one marshals wherever it touches the UI."""
        items = []
        for row in self.menu_rows():
            if row is SEPARATOR:
                items.append(pystray.Menu.SEPARATOR)
            elif row.action is None:
                items.append(pystray.MenuItem(row.label, _noop, enabled=False))
            else:
                extra = {"default": True} if row.primary and _SUPPORTS_DEFAULT else {}
                items.append(pystray.MenuItem(row.label, _menu_action(row.action),
                                              **extra))
        return pystray.Menu(*items)

    # --- TrayHost: rebuild_menu -----------------------------------------

    def rebuild_menu(self):
        """Reassign the whole menu: pystray has no "menu is open, defer the
        swap" signal like GTK's show/hide. Tk thread only (every caller
        arranges that, directly or via call_on_ui_thread).

        The risk that leaves: reassigning `icon.menu` runs pystray's
        `_update_menu()`, which calls `win32.DestroyMenu` on the previous
        HMENU synchronously on THIS (tk) thread with no lock. If the user
        has just right-clicked, pystray's own `_on_notify` is showing that
        exact HMENU via a blocking `TrackPopupMenuEx` call on the pystray
        worker thread at the same time (confirmed in pystray 0.19.5's
        _win32.py: neither path takes a lock). A refresh landing in that
        window destroys the handle the popup is still displaying. pystray
        exposes no "menu is open" signal to defer on and no lock to share,
        so closing this race fully would mean monkeypatching pystray's
        private `_message_handlers`/`_on_notify`/`_update_menu` — worse, in
        the judgement of this port, than the bug: it would trade a rare,
        cosmetic popup glitch for a hard dependency on pystray internals
        that can silently change across versions.

        Mitigation actually applied: skip the reassignment (and therefore
        the DestroyMenu call) whenever the built menu's visible text/enabled
        state is identical to what was last sent, via `_last_menu_signature`.
        Most `rebuild_menu` calls come from routine polling (`_tick` ->
        `TrayController._apply_snapshot`) where nothing the menu shows has
        actually changed, so this removes most of the reassignments a user
        could collide with — it narrows the window, it does not close it. A
        refresh that DOES carry new content (an account switch, a manual
        check finishing, an update becoming available) still reassigns and
        still carries the residual race described above.
        """
        menu = self._build_menu()
        signature = tuple((item.text, item.enabled) for item in menu)
        if signature == self._last_menu_signature:
            return
        self._last_menu_signature = signature
        self.icon.menu = menu

    def _on_tui(self):
        """Open a console running the cswap TUI.

        Windows has no x-terminal-emulator, so `cmd /c start "" cswap tui` asks the
        shell to open a brand-new console window itself — the empty ""
        is `start`'s own window-title argument, required whenever the
        command that follows takes arguments of its own (otherwise `start`
        treats the first quoted string as the command, per cmd's own
        `start /?` help text).

        `start` hands the launch off and cmd.exe returns 0 regardless of
        whether it could actually find `cswap`, so the `except OSError`
        below only ever catches cmd.exe itself failing to start — it cannot
        catch a missing cswap, the actual failure this row exists to
        report. Checked with `shutil.which` up front instead, which is what
        actually reports that failure. `**portable.no_window()` is restored
        here too: without it the `cmd /c` launcher process itself flashes a
        console for an instant before `start` opens the real, visible
        window — the exact flash `no_window()` exists to suppress for a
        short-lived wrapper process (see its own docstring); the terminal
        `start` opens for `cswap tui` is unaffected, since that is a
        separate process `start` creates without CREATE_NO_WINDOW.
        """
        # The same resolution polling uses (SMARTBAR_CSWAP honoured): a
        # configured binary off PATH made this row silently do nothing.
        try:
            from smartbar.core import cswap as cswap_core
            binary = cswap_core._binary()
        except Exception:
            binary = shutil.which("cswap")
        if not binary:
            log.error("could not open the cswap TUI: cswap not found")
            # pystray's menu thread: hand the error to tk's thread (the
            # panel may also not exist — _set_action_error copes).
            self.call_on_ui_thread(
                self.controller._set_action_error,
                "cswap not found — set SMARTBAR_CSWAP in config.env")
            return
        try:
            subprocess.Popen(["cmd", "/c", "start", "", binary, "tui"],
                             **portable.no_window())
        except OSError:
            log.exception("could not open terminal")

    # --- TrayHost: notification ------------------------------------------

    def notify(self, alert, urgency="critical"):
        """pystray's Icon.notify() rather than a hand-rolled Win32 toast:
        no new Windows-specific code. Whether it renders as a balloon or an
        action-center toast is unverified on real hardware. The length limits ARE
        known (confirmed against pystray 0.19.5's ctypes struct): body and
        title are truncated to MAX_NOTIFY_BODY_LEN/MAX_NOTIFY_TITLE_LEN so
        an over-long alert degrades to a clipped notification instead of
        pystray's `_message()` raising "string too long" and this except
        swallowing the notification entirely. `urgency` has no pystray
        equivalent -- see TrayHost.notify's own docstring for why hosts
        without one are free to ignore the parameter.
        """
        try:
            self.icon.notify(
                _fit_wchars(alert.body, MAX_NOTIFY_BODY_LEN),
                _fit_wchars(alert.title, MAX_NOTIFY_TITLE_LEN))
        except Exception:
            log.exception("failed to send notification")

    # --- TrayHost: icon / title -------------------------------------------

    def set_icon(self, states, update_pending):
        """Render straight into an in-memory PIL.Image: pystray repaints on
        `icon.icon = image`, so nothing touches disk."""
        buf = io.BytesIO()
        render_pills(states, buf, update_pending=update_pending,
                     scale=TRAY_ICON_SCALE)
        buf.seek(0)
        image = Image.open(buf)
        image.load()  # decode now, while buf is still alive
        # Square canvas: pystray saves the image as .ico and Pillow makes
        # non-square frames, which LoadImage then stretches to the square
        # tray slot — three pills (46×32) or the update dot (42×32) came out
        # ~1.4× too wide and the aspect jumped whenever the badge toggled.
        size = getattr(image, "size", None)
        if isinstance(size, tuple) and len(size) == 2 and size[0] != size[1]:
            width, height = size
            side = max(width, height)
            square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
            square.paste(image, ((side - width) // 2, (side - height) // 2))
            image = square
        self.icon.icon = image

    def set_title(self, text):
        self.icon.title = _fit_wchars(text, MAX_TITLE_LEN)

    def _quit(self):
        """Deliberate quit: stop being counted before going away.

        Two event loops now, not GTK's one, so both must be told to stop.
        `icon.stop()` is the documented, normal way a pystray menu action
        ends its own Icon.run() loop (safe to call from the thread already
        running it — this is pystray's own idiom, not a marshal case).
        `root.quit()` unblocks root.mainloop() on the tk thread, which is
        NOT the thread _quit() runs on when reached via the "⏻ Quit" menu
        row (that fires on the pystray worker thread). Reached from
        _on_popover_action("quit") too, which already runs on the tk
        thread — after_idle from the tk thread just runs on the very next
        idle tick, so this is safe either way, not just from the worker
        thread.

        `_shutdown` is set only AFTER the root.quit() marshal above is
        already queued, and never before: setting it earlier would make
        call_on_ui_thread silently drop that very call. Once set, any
        callback still arriving afterwards (e.g. a --check-update
        subprocess finishing after Quit was already clicked) is a no-op
        instead of reaching after_idle on a root that is being/has been
        destroyed — see call_on_ui_thread's own docstring for the failure
        that guards against.
        """
        presence_client.leave()
        self.icon.stop()
        self.call_on_ui_thread(self.root.quit)  # thread -> UI handoff
        self._shutdown = True

    def _tick(self):
        """Recurring usage poll. tkinter's `after` has no GLib-style "return
        True to repeat", so each firing re-arms its own next one — always
        from the tk thread, since `after` callbacks run there. Re-armed in
        `finally`: an exception before the re-arm used to stop polling for
        the life of the process, silently under pythonw."""
        try:
            self.controller._tick()
        except Exception:
            log.exception("poll tick failed")
        finally:
            self.root.after(self.interval * 1000, self._tick)

    def _presence_tick(self):
        """Re-announce this device; the counts land on the next poll. Same
        self-rescheduling shape as _tick, for the same reason."""
        try:
            presence_client.beat(self.controller.snapshot)
        except Exception:
            log.exception("presence tick failed")
        finally:
            self.root.after(int(presence.interval()) * 1000,
                            self._presence_tick)

    # No System tab on Windows, so no sysmon tick is scheduled here: the
    # probe has no honest Windows sample yet (no per-process CPU column, no
    # `ps`), and the tab used to appear with fabricated zeros ("0 cores ·
    # 0 GB · load 0.0"). No tab beats a fake one. controller.system stays
    # None, which is exactly what hides the tab in popover_layout — the
    # decision lives in this host, not in the platform-agnostic controller.


def _noop(icon, item):
    """Placeholder action for a disabled/informational menu row.

    pystray's MenuItem signature documents `action` as a plain positional
    parameter, not one confirmed to tolerate None — coding around that
    uncertainty with a real, harmless callable is cheaper than finding out
    the hard way that some backend calls a None action anyway.
    """
    return None


def _menu_action(callback):
    """Adapt a no-argument action to pystray's (icon, item) signature."""
    def action(icon, item):
        callback()
    return action


def _run_icon(tray):
    """Target for the pystray worker thread — never pass tray.icon.run
    directly to Thread(target=...).

    threading.Thread hands an uncaught exception to threading.excepthook,
    whose default prints to sys.stderr — None under pythonw.exe, so it
    would vanish with nothing recorded in tray.log: the worker thread dies,
    root.mainloop() keeps running with no tray icon left, and there is no
    menu left to quit from either. Catching it here logs the failure to
    tray.log and then quits cleanly instead of leaving the app invisible
    with no way out.
    """
    try:
        tray.icon.run()
    except Exception:
        log.exception("pystray Icon.run() failed; shutting down")
        tray._quit()


def _on_hotkey_message(tray):
    """What a WM_HOTKEY message actually does -- pulled out of
    _run_hotkey_loop's message pump so it can be pinned by a test without
    real ctypes.windll (which does not exist off win32 at all; the pump
    itself genuinely cannot run in this suite -- see
    tests/test_windows_tray.py's own docstring on what this module's tests
    can and cannot reach).

    Calls tray._on_open() directly: it is the same action the Open row
    reaches from the pystray thread, and it marshals its own popover touch.
    """
    tray._on_open()


def _run_hotkey_loop(tray):
    """Target for the dedicated hotkey thread -- see the module-level
    comment above HOTKEY_ID for why this needs its own thread at all.

    Unlike _run_icon just above, an uncaught failure here does not call
    tray._quit(): losing the hotkey is a degraded feature (the tray icon
    itself still opens the panel fine), not a reason to take down an
    otherwise-healthy tray. RegisterHotKey failing outright (a return of
    0 -- most likely another application already owns Ctrl+Alt+A) is
    logged and simply exits the thread rather than raising, for the same
    reason.
    """
    user32 = ctypes.windll.user32
    if not user32.RegisterHotKey(None, HOTKEY_ID,
                                 MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_A):
        log.error("RegisterHotKey(Ctrl+Alt+A) failed (GetLastError=%d) -- "
                  "the open-panel hotkey will not work, most likely "
                  "because another application already owns that "
                  "combination", ctypes.GetLastError())
        return
    try:
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                _on_hotkey_message(tray)
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    except Exception:
        log.exception("hotkey message loop failed; the open-panel hotkey "
                      "will stop working (the tray icon itself is unaffected)")
    finally:
        user32.UnregisterHotKey(None, HOTKEY_ID)


def main():
    os.makedirs(CACHE_DIR, exist_ok=True)
    portable.setup_log(LOG_FILE)
    log.info("ai-smartbar %s starting (interval %ss)", __version__,
             os.environ.get("SMARTBAR_INTERVAL", "60"))
    # Under pythonw sys.stderr is None: Tk.report_callback_exception and
    # threading.excepthook both write there and both then vanish, so a
    # raising tk callback or a dying worker left an EMPTY tray.log behind.
    # Route both into the log instead.
    threading.excepthook = lambda args: log.error(
        "thread %s died", getattr(args.thread, "name", "?"),
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
    # Must run before the very first Tk widget — see _prime_dpi_awareness's
    # own docstring for why this cannot simply happen inside Tray.__init__.
    _prime_dpi_awareness()
    root = tk.Tk()
    root.withdraw()  # no real main window: the popover is its own Toplevel
    root.report_callback_exception = lambda exc_type, exc, tb: log.error(
        "tk callback failed", exc_info=(exc_type, exc, tb))
    tray = Tray(root)
    tray.controller._start_fetch()
    root.after(tray.interval * 1000, tray._tick)
    if presence.enabled():
        root.after(int(presence.interval()) * 1000, tray._presence_tick)
    # (no sysmon tick on Windows — see the note at the end of Tray)
    # pystray's Icon.run() is only main-thread-mandatory on macOS, so here
    # it runs on its own worker thread while root.mainloop() owns the main
    # thread and every tk widget.
    threading.Thread(target=_run_icon, args=(tray,), daemon=True).start()
    # See the module comment above HOTKEY_ID for why this needs a THIRD
    # thread rather than sharing either of the other two.
    threading.Thread(target=_run_hotkey_loop, args=(tray,), daemon=True).start()
    root.mainloop()
