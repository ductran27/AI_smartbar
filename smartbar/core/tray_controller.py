"""Platform-neutral tray/menu-bar state machine, shared by linux/tray.py,
windows/tray.py and macos/menubar.py.

Why this exists: each front-end used to carry its own copy of the
fetch/apply/alert/recapture/check-update state machine, and copies drift
the moment one gets a fix the others don't. This pins it ONCE, with one set
of tests: whether a stale fetch can overwrite a fresh snapshot, whether a
check-update result sticks around for the right number of seconds, whether
an alert fires once per threshold window instead of every poll, whether a
switch/remove failure is reported instead of swallowed.

Toolkit-free by construction, the same discipline smartbar/paint/
popover_draw.py already follows for the painter: this module imports
nothing that only exists on one platform (no gi, no pystray, no tkinter,
no rumps, no cairo). Every place a front-end's behaviour genuinely has to
differ — how a UI touch reaches the thread that is allowed to make it, how
an icon gets repainted, whether a card panel exists at all — is a method
on the `host` object passed into TrayController, never a `sys.platform`
check in here. A host that does not have some capability (macOS's missing
card panel, today) says so through the contract itself (`has_panel`, the
optional panel triad) rather than the controller silently assuming every
host has every capability.

`TrayHost` below documents that contract. It is deliberately NOT an
abc.ABC — nothing else in this codebase pays for heavy typing machinery
(core/recapture.py, core/alerts.py and the rest are plain classes with
docstrings carrying the contract), and a host here is still duck-typed:
linux/tray.py, windows/tray.py and macos/menubar.py's own `Tray`/
`SmartBarApp` classes are free to satisfy this shape without inheriting
from it. `TrayHost` exists so the shape has ONE place to be read and
tests/support/stubs.py-style fakes have one contract to fake against.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time

from smartbar import presence_client
from smartbar.core import (
    account_removal,
    agy,
    auto_switch,
    codex,
    cswap,
    engine,
    login_watch,
    model,
    plan,
    portable,
    presence,
    reset_forecast,
    tray_prefs,
)
from smartbar.core import update as update_core
from smartbar.core.alerts import Alert, AlertManager
from smartbar.core.recapture import RecapturePolicy

# A manual check runs `git fetch`. Bounded so a stalled network leaves the row
# saying "Check failed" rather than "Checking…" for ever.
CHECK_TIMEOUT = 120
# How long a manual check's outcome sits in the menu before the row reverts.
CHECK_RESULT_SECONDS = 20

log = logging.getLogger("ai-smartbar")


# --- the host contract -----------------------------------------------------

class TrayHost:
    """Documents the shape a front-end's Tray/SmartBarApp must satisfy.

    Never instantiated or inherited from by production code — see the
    module docstring for why this stays duck-typed rather than an ABC.
    Every method below raises NotImplementedError so that a test double
    which forgets to override one fails loudly at the call site instead of
    silently doing nothing.

    `check_update_argv` and `schedule` are host methods because both differ
    per platform and the controller never branches on sys.platform: the
    check's subprocess prefix (sys.executable on Windows), and the delayed
    callback (GLib.timeout_add_seconds / root.after / threading.Timer).
    """

    #: True for a host with a real card panel (Linux, Windows). False (the
    #: default) means the panel methods below are never called.
    has_panel = False

    def set_icon(self, states: list, update_pending: bool) -> None:
        """Repaint the tray icon from pill states plus the update-pending
        badge."""
        raise NotImplementedError

    def set_title(self, text: str) -> None:
        """Update the tray tooltip / menu-bar text."""
        raise NotImplementedError

    def rebuild_menu(self) -> None:
        """Recompute and (re)install the launcher/actions menu."""
        raise NotImplementedError

    def call_on_ui_thread(self, callback, *args) -> None:
        """Marshal callback(*args) onto whichever thread may touch UI
        state. The unified thread -> UI handoff: GLib.idle_add on Linux,
        root.after_idle on Windows, a queue+timer poll on macOS. Must be
        safe to call whether or not the caller is already on that thread
        (windows/tray.py's own _to_main docstring already relies on this
        for its "quit reached from the tk thread too" case) — this is what
        lets a single controller call site work under every host's
        threading model without the controller ever needing to know which
        one it is talking to."""
        raise NotImplementedError

    def schedule(self, seconds: float, callback, *args) -> None:
        """Run callback(*args) on the UI thread after `seconds` — the
        delayed counterpart to call_on_ui_thread, for _checked's
        CHECK_RESULT_SECONDS timer."""
        raise NotImplementedError

    def notify(self, alert: Alert, urgency: str = "critical") -> None:
        """Show a native notification. `urgency` distinguishes an
        interrupting limit alert ('critical') from a user-requested
        confirmation ('normal', e.g. a manual check's result) — hosts
        whose notification API has no such concept (pystray, rumps) are
        free to ignore the parameter; the controller must not assume it
        always has an observable effect."""
        raise NotImplementedError

    def check_update_argv(self) -> list:
        """The argv for `--check-update --json` on this host. See this
        class's own docstring for why this is a host method rather than a
        controller-owned constant."""
        raise NotImplementedError

    # -- optional panel triad -------------------------------------------
    # Only ever called when has_panel is True. Hosts without a panel (the
    # default) never need to override these no-ops.

    def show_panel(self) -> None:
        pass

    def hide_panel(self) -> None:
        pass

    def panel_visible(self) -> bool:
        return False

    def refresh_panel(self) -> None:
        """Repaint the panel's current content in place (the popover's
        refresh_layout()) — what every apply does when the panel is open."""
        pass


# --- the controller ---------------------------------------------------------

class TrayController:
    """Owns the generation-guarded fetch/apply state machine, alert firing,
    recapture pacing, the manual update-check flow, and the switch/remove
    worker-thread tail — everything the tray hosts share.

    Every method that mutates host-visible state (icon, title, menu, panel,
    notifications) is reached either directly on the UI thread (because its
    caller already arrived there via host.call_on_ui_thread/host.schedule)
    or by explicitly handing off through one of those two methods first — a
    background thread in this file never touches `self.host` directly. That
    invariant is what tests/test_tray_controller.py's
    TestEveryUiTouchIsMarshalled pins.

    Deliberately NOT owned here:
      * `self.provider` / `self.confirm` (panel tab / two-step remove
        state) — these only make sense where a panel exists, and hoisting
        them into the controller's core state ahead of macOS actually
        growing a panel was explicitly called out as premature.
      * The optimistic flip's actual state mutation (moving
        account.active flags, repainting) — that is `flip_active`, a
        callable the caller supplies to `on_switch`, because it is
        exactly the set_icon/set_title/rebuild_menu/panel-refresh
        sequence every host already owns through the rest of this
        contract; the controller only owns WHEN it runs (guarded,
        marshaled) not WHAT it does.
    """

    def __init__(self, host: TrayHost, prefs: dict | None = None):
        self.host = host
        self.alerts = AlertManager()
        self.recapture = RecapturePolicy()
        self.login_watch = login_watch.LoginWatch()
        self.prefs = tray_prefs.normalize(prefs) if prefs is not None else tray_prefs.load()
        self.active_tab = "claude"

        self.snapshot = None
        self.failures = 0
        self.last_error = ""
        self.action_error = ""   # switch/remove failure; sticky until the
                                  # next attempt (mirrors UsageStore.swift)
        self.refreshing = False  # a usage fetch is in flight

        self.generation = 0      # stamps fetches so stale ones get dropped
        self._generation_lock = threading.Lock()  # see _start_fetch's own
                                  # docstring: a lock-free increment is only
                                  # safe when call_on_ui_thread is
                                  # synchronous-with-caller for every host,
                                  # which is not guaranteed (Windows is not)
        self._fetching = 0        # generation of the fetch that is running
        self._refetch = False     # another fetch was asked for meanwhile
        self.last_fetch_at = 0.0  # monotonic; guards menu-open refreshes

        # OpenAI and Gemini are read by their own worker, so a slow probe
        # never holds back the Claude cards. The epoch moves when a switch
        # or a removal makes a reading that is under way wrong.
        self._others = {"openai": [], "openai_forecast": None,
                        "openai_error": "", "agy": [], "agy_error": ""}
        self._others_running = False
        self._others_fresh = False   # the user asked: read past the cache
        self._others_epoch = 0

        self._left_behind = ""       # the login a switch was refused for
        self._auto_running = False
        self._auto_at = 0.0          # monotonic; the next look at the limits
        self.action_running = False  # a switch or a removal is under way
        self.shown_provider = "claude"  # whose usage the icon shows
        self.capture_error = ""      # why the current login is not stored
        self.engine_notice = ""      # set while claude-swap is too old
        self.engine_updating = False

        self.presence_started = False  # first beat waits for the first fetch

        self.update_pending = ""  # "" or "X.Y.Z"
        self.update_blocked = ""

        self.checking = False    # a manual update check is in flight
        self.check_result = ""   # its outcome, shown in the row for a while
        self.check_token = 0     # so a stale timer cannot clear a newer one

    # --- tracker & status-bar preferences --------------------------------

    def tracker_enabled(self, provider: str) -> bool:
        return bool(self.prefs["track"].get(provider, True))

    def enabled_trackers(self) -> set[str]:
        return {p for p in tray_prefs.PROVIDERS if self.tracker_enabled(p)}

    def status_provider_selection(self) -> str:
        return self.prefs["statusProvider"]

    def agy_scope(self) -> str:
        return self.prefs["agyScope"]

    def _active_for(self, snap, provider: str):
        if snap is None:
            return None
        if provider == "claude":
            return snap.active_account
        if provider == "openai":
            return next((a for a in (getattr(snap, "openai", None) or [])
                         if a.active), None)
        if provider == "agy":
            return next((a for a in (getattr(snap, "agy", None) or [])
                         if a.active), None)
        return None

    def _status_presentation(self, snap) -> tuple[list, str]:
        enabled = self.enabled_trackers()
        with_data: set[str] = set()
        worst_by_provider: dict[str, float] = {}
        claude_acct = self._active_for(snap, "claude") if "claude" in enabled else None
        openai_acct = self._active_for(snap, "openai") if "openai" in enabled else None
        agy_acct = self._active_for(snap, "agy") if "agy" in enabled else None
        scope = self.agy_scope()

        if claude_acct is not None:
            with_data.add("claude")
            w = model.worst(claude_acct)
            if w is not None:
                worst_by_provider["claude"] = w.pct
        if openai_acct is not None:
            with_data.add("openai")
            w = model.worst(openai_acct)
            if w is not None:
                worst_by_provider["openai"] = w.pct
        if agy_acct is not None:
            with_data.add("agy")
            pct = tray_prefs.agy_worst_pct(agy_acct, scope)
            if pct is not None:
                worst_by_provider["agy"] = pct

        provider = tray_prefs.resolve_status_provider(
            selection=self.status_provider_selection(),
            active_tab=self.active_tab,
            enabled=enabled,
            with_data=with_data,
            worst_pct_by_provider=worst_by_provider,
        )

        if provider == "agy":
            states = tray_prefs.agy_pill_states(agy_acct, scope)
        elif provider == "openai":
            states = model.pill_states(openai_acct) if openai_acct else []
        else:
            states = model.pill_states(claude_acct) if claude_acct else []

        self.shown_provider = provider
        entries = []
        if "claude" in enabled and (provider == "claude" or claude_acct is not None):
            entries.append(("claude", "Claude", model.title_line(claude_acct)))
        if "openai" in enabled and (provider == "openai" or openai_acct is not None):
            entries.append(("openai", "OpenAI", model.title_line(openai_acct)))
        if "agy" in enabled and (provider == "agy" or agy_acct is not None):
            entries.append(("agy", "Gemini", model.title_line(agy_acct)))
        title = tray_prefs.multi_provider_tooltip(provider, entries)
        return states, title

    def _repaint_status_bar(self) -> None:
        states, title = self._status_presentation(self.snapshot)
        if self.failures >= 3 and self.shown_provider == "claude":
            states = []
            title = f"AI smartbar — cswap error: {self.last_error[:80]}"
        self.host.set_icon(states, bool(self.update_pending))
        self.host.set_title(title)

    def _paint(self) -> None:
        """UI thread: icon, title, menu and an open panel, from the snapshot."""
        self._repaint_status_bar()
        self.host.rebuild_menu()
        if self.host.has_panel and self.host.panel_visible():
            self.host.refresh_panel()

    def set_tracker_enabled(self, provider: str, enabled: bool) -> bool:
        if provider not in tray_prefs.PROVIDERS:
            return False
        if not enabled and not tray_prefs.can_disable(provider, self.enabled_trackers()):
            return False
        self.prefs["track"][provider] = bool(enabled)
        self.prefs = tray_prefs.save(self.prefs)
        if not enabled and self.snapshot is not None:
            if provider == "claude":
                self.snapshot.accounts = []
            elif provider == "openai":
                self.snapshot.openai = []
            elif provider == "agy":
                self.snapshot.agy = []
        with self._generation_lock:     # what is being read now is wrong
            if provider == "claude":
                self.generation += 1
                self.refreshing = False
            else:
                self._others = {**self._others, provider: []}
                self._others_epoch += 1
        self.host.call_on_ui_thread(self._paint)
        if enabled:
            if provider == "claude":
                self.login_watch.poll()     # not watched while it was off
            self._start_fetch()
        return True

    def set_status_provider(self, selection: str) -> None:
        self.prefs = tray_prefs.save({**self.prefs, "statusProvider": selection})
        # The menus of some hosts call this from their own thread.
        self.host.call_on_ui_thread(self._paint)

    def set_agy_scope(self, scope: str) -> None:
        self.prefs = tray_prefs.save({**self.prefs, "agyScope": scope})
        self.host.call_on_ui_thread(self._paint)

    def set_active_tab(self, tab: str) -> None:
        self.active_tab = tab or "claude"
        if self.status_provider_selection() == tray_prefs.FOLLOW_TAB:
            self._repaint_status_bar()

    # --- pending-update reading -----------------------------------------

    @staticmethod
    def poll_interval_from_env(default: float = 60.0,
                               floor: float = 15.0) -> int:
        """SMARTBAR_INTERVAL as the hosts' timer period, in whole seconds.

        One parser for all three painted hosts: a bare int() crashed the
        tray at startup on "90.0" or an empty line (both accepted by
        config.env), and 0 made the GLib/tk timer fire continuously. Swift
        applies the same floor.
        """
        raw = os.environ.get("SMARTBAR_INTERVAL", "").strip()
        try:
            value = float(raw)
            if value != value or value in (float("inf"), float("-inf")):
                raise ValueError(raw)
        except (TypeError, ValueError):
            value = default
        return int(max(floor, value))

    def _pending_update(self) -> str:
        """The release the updater found waiting, or "" — never raises.

        Also records why an update is being held back (dirty checkout,
        unpushed commits) so the panel footer/menu row can say so.
        """
        # update_runner stays a LAZY import: it pulls in the lock shims and
        # the git layer, and a tray must not pay for those at import time.
        from smartbar import update_runner
        pending, self.update_blocked = update_runner.pending_for_ui()
        self.update_pending = pending
        return pending

    # --- the fetch/apply cycle -------------------------------------------

    def _start_fetch(self) -> None:
        """Fetch now, or once more after the fetch that is running.

        Safe to call from ANY thread: everything under the lock is a plain
        attribute write, then Thread.start(). A running fetch that a switch
        or a removal has made wrong (they move `generation`) does not count
        as running, and while one of those is under way nothing starts: it
        fetches when it ends."""
        self._start_others()
        with self._generation_lock:
            if self.action_running:
                return
            if self.refreshing and self._fetching == self.generation:
                self._refetch = True
                return
            self.generation += 1
            self._fetching = generation = self.generation
            self._refetch = False
            self.refreshing = True
        self.last_fetch_at = time.monotonic()
        threading.Thread(target=self._fetch, args=(generation,),
                         daemon=True).start()

    def _fetch_ended(self) -> None:
        """UI thread: the running fetch has been shown."""
        with self._generation_lock:
            self.refreshing = False
            again, self._refetch = self._refetch, False
        if again:
            self._start_fetch()

    def _tick(self) -> bool:
        """One recurring-poll firing. Return value is GLib's "repeat me"
        convention; hosts that reschedule themselves (Windows' root.after,
        macOS's rumps.Timer) simply ignore it."""
        try:
            # A fetch that is slower than the interval needs no other one
            # queued behind it. (Swift's refresh() has the same guard.)
            if not self.refreshing:
                self._start_fetch()
        except Exception:
            # A raising tick callback silently cancels a GLib timer for the
            # life of the process — polling must survive one bad tick.
            log.exception("poll tick failed")
        return True

    def _fetch(self, generation: int) -> None:
        """Worker thread: does the I/O, touches nothing on `self.host`
        directly — every outcome is handed to the UI thread instead."""
        if not self.tracker_enabled("claude"):
            self.host.call_on_ui_thread(
                self._apply_snapshot, model.Snapshot(accounts=[]), generation)
            return
        try:
            with cswap.lane():
                if generation < self.generation:
                    return   # a newer fetch is waiting behind this one
                snap = cswap.fetch(fresh=True)
        except cswap.CswapError as exc:
            log.warning("fetch failed: %s", exc)
            self.host.call_on_ui_thread(self._apply_error, str(exc), generation)
            return
        except Exception as exc:
            # Anything else — a TypeError from a newer cswap's payload
            # shape, for instance — used to kill this daemon thread
            # silently: refreshing stayed True (refresh disabled forever),
            # failures stayed 0, and nothing was logged anywhere a user
            # could find.
            log.exception("fetch failed unexpectedly")
            self.host.call_on_ui_thread(
                self._apply_error, f"{type(exc).__name__}: {exc}", generation)
            return
        try:
            presence.apply_counts(snap, presence_client.counts())
            plan.apply_plans(snap, plan.plans_by_account())
            self.engine_notice = engine.notice()
        except Exception:
            log.exception("could not add device counts or plans")
        self.host.call_on_ui_thread(self._apply_snapshot, snap, generation)

    def refresh_now(self) -> None:
        """The user pressed Refresh: Gemini is read again too, not served
        from its cache."""
        self._others_fresh = True
        self._start_fetch()

    def _start_others(self) -> None:
        """Read the OpenAI and Gemini accounts on their own worker."""
        with self._generation_lock:
            if self._others_running:
                return
            self._others_running = True
            fresh, self._others_fresh = self._others_fresh, False
            epoch = self._others_epoch
        threading.Thread(target=self._fetch_others, args=(epoch, fresh),
                         daemon=True).start()

    def _fetch_others(self, epoch: int, fresh: bool = False) -> None:
        """Worker thread. A provider that cannot be read keeps its last
        accounts. Both keep an answer for a while, so routine ticks do not
        ask again; `fresh` does."""
        found = dict(self._others)
        try:
            on = self.tracker_enabled("openai")
            found["openai"] = codex.accounts(fresh=fresh) if on else []
            found["openai_forecast"] = (reset_forecast.current()
                                        if found["openai"] else None)
            found["openai_error"] = ""
        except Exception as exc:
            found["openai_error"] = str(exc) or type(exc).__name__
            log.exception("could not read the ChatGPT accounts")
        try:
            on = self.tracker_enabled("agy")
            found["agy"] = agy.accounts(fresh=fresh) if on else []
            found["agy_error"] = agy.last_error() if on else ""
        except Exception as exc:
            found["agy_error"] = str(exc) or type(exc).__name__
            log.exception("could not read the AGY accounts")
        self.host.call_on_ui_thread(self._apply_others, found, epoch)

    def _apply_others(self, found: dict, epoch: int) -> None:
        """UI thread."""
        with self._generation_lock:
            self._others_running = False
            stale = epoch != self._others_epoch
            again = self._others_fresh      # asked for while this one ran
        if stale:
            self._start_others()
            return
        self._others = found
        if self.snapshot is None:
            if not (found["openai"] or found["agy"]):
                return      # nothing to show yet: keep the loading state
            self.snapshot = model.Snapshot(accounts=[])
        self._add_others(self.snapshot)
        self._paint()
        self._notify_alerts(self.snapshot)
        if again:
            self._start_others()

    def _add_others(self, snap) -> None:
        for name, value in self._others.items():
            setattr(snap, name, value)

    def _notify_alerts(self, snap) -> None:
        for alert in self.alerts.check(snap):
            self.host.notify(alert)

    def _apply_snapshot(self, snap, generation: int) -> None:
        """Runs on the UI thread — reached only via host.call_on_ui_thread
        from _fetch's worker, so every host touch below is safe.

        Order: generation guard -> counters reset -> snapshot swap (already
        decorated by _fetch) -> first-snapshot presence beat -> schema-
        warning log -> recapture -> update_pending -> set_icon -> set_title
        -> rebuild_menu -> panel refresh (if any) -> alerts. Recapture comes
        before the painting because it marks the account it is storing.
        """
        if generation != self.generation:
            return  # superseded (e.g. a pre-switch fetch landing late)
        try:
            self._show_snapshot(snap)
        finally:
            self._fetch_ended()     # a failed repaint must not end the polling

    def _show_snapshot(self, snap) -> None:
        self.failures = 0
        self.last_error = ""
        self._add_others(snap)
        model.keep_last_good(snap, self.snapshot)
        self.snapshot = snap
        if self.tracker_enabled("claude"):
            if not self.presence_started:
                # First real snapshot: announce this device now rather than
                # after a whole interval, and do it with accounts already in
                # hand so the beat costs no cswap call.
                self.presence_started = True
                presence_client.beat(snap)
            if snap.schema_warning:
                log.warning("%s", snap.schema_warning)
            self._maybe_recapture(snap)
        # Cheap local file read; keeps the badge and the menu row in step
        # with whatever the update agent last decided.
        self._pending_update()
        self._paint()
        self._notify_alerts(snap)

    def _apply_error(self, message: str, generation: int) -> None:
        """Runs on the UI thread — see _apply_snapshot's docstring."""
        if generation != self.generation:
            return  # superseded
        self.failures += 1
        self.last_error = message
        # A broken cswap must not hide a WAITING update: the 6-hourly agent
        # writes releases into the state file regardless, and the badge/row
        # only appeared on a successful fetch before this.
        try:
            self._pending_update()
            self._paint()
        finally:
            self._fetch_ended()

    def _maybe_recapture(self, snap) -> None:
        # `cswap add` keeps stored credentials alive: it registers an
        # unregistered /login and heals an active slot whose backup died
        # (relogin_required). The policy paces both (and says why there is
        # no routine re-capture); SMARTBAR_AUTO_ADD/SMARTBAR_RECAPTURE=off
        # disable them.
        if self.action_running:
            return      # the live login is about to change
        login = self.login_watch.login
        action = self.recapture.action(snap, time.monotonic(), login)
        if action is None:
            reason = self.recapture.idle_reason(snap, login)
            if reason or not (model.needs_registration(snap)
                              or model.needs_recapture(snap)):
                self.capture_error = reason
            return
        if self.recapture.attempt == 1:
            # Only the first try: a login that keeps failing must say so.
            model.mark_capturing(snap, login)

        def run():
            self._capture(action)
            self._start_fetch()  # either way, what we show has changed
        threading.Thread(target=run, daemon=True).start()

    def _capture(self, action: str) -> None:
        """Worker thread: store the current login."""
        try:
            cswap.add()
            self.capture_error = ""
            log.info("cswap add ran (%s): current login stored", action)
        except cswap.CswapError as exc:
            self.capture_error = str(exc)
            log.info("cswap add (%s) skipped: %s", action, exc)

    def check_login(self) -> bool:
        """One look at the Claude login, on the UI thread: a new one is
        fetched as soon as it has settled. Hosts run this from their own
        timer every login_watch.WATCH_SECONDS; True is GLib's "repeat me"."""
        try:
            if self.tracker_enabled("claude") and self.login_watch.poll():
                log.info("a new Claude login was found; refetching")
                self.host.schedule(login_watch.SETTLE_SECONDS,
                                   self._start_fetch)
            self._watch_limits()
        except Exception:
            log.exception("login check failed")
        return True

    # --- automatic switching ----------------------------------------------

    def _watch_limits(self) -> None:
        """Once a minute while it is on: switch before a limit is reached."""
        if (self._auto_running or time.monotonic() < self._auto_at
                or not self.tracker_enabled("claude")
                or not auto_switch.is_on()):
            return
        self._auto_running = True
        self._auto_at = time.monotonic() + auto_switch.EVERY_SECONDS

        def run():
            try:
                told = auto_switch.run_once()
                if told["title"]:
                    self.host.call_on_ui_thread(
                        self.host.notify, Alert(told["title"], told["body"]))
                if told["switched"]:
                    self._start_fetch()
            except Exception:
                log.exception("automatic switching failed")
            finally:
                self._auto_running = False
        threading.Thread(target=run, daemon=True).start()

    def toggle_auto_switch(self) -> None:
        def run():
            answer = auto_switch.set_on(not auto_switch.is_on())
            if answer.get("error"):
                self.host.call_on_ui_thread(
                    self._set_action_error,
                    f"Auto switch failed: {answer['error']}")
            self._auto_at = 0.0
            self.host.call_on_ui_thread(self.host.rebuild_menu)
        threading.Thread(target=run, daemon=True).start()

    # --- switch / remove worker-thread tail -------------------------------

    def on_switch(self, number: int, flip_active) -> None:
        """Switch to a slot: the host's optimistic flip now, `cswap switch`
        on a worker, then a refetch (see _act).

        The blocked check is made here for every host, because a caller
        without the menu's disabled rows (a card click, say) must not switch
        to a dead credential either."""
        account = None
        if self.snapshot is not None:
            account = next((a for a in self.snapshot.accounts
                            if a.number == number), None)
        if account is not None and model.switch_blocked(account):
            self.host.call_on_ui_thread(
                self._set_action_error,
                f"Cannot switch: {model.state_text(account)}")
            return
        active = self.snapshot and self.snapshot.active_account
        unsaved = bool(active) and (model.switch_blocked(active)
                                    or active.status == "capturing")

        def switch():
            with cswap.lane():
                self._save_login_first(unsaved)
                cswap.switch(number)
        self._act("Switch", switch, lambda: flip_active(number))

    def _save_login_first(self, unsaved: bool) -> None:
        """Worker thread: store the login that a switch would leave behind.

        One without a slot would be lost, so the first switch away from it
        is refused when it cannot be stored; the next one goes ahead."""
        login = login_watch.current()
        slots = self.snapshot.accounts if self.snapshot is not None else None
        new = bool(slots is not None and login and login.key) and not any(
            a.number > 0 and a.email == login.email
            and (a.org_uuid == login.org_uuid
                 or not (a.org_uuid and login.org_uuid)) for a in slots)
        if os.environ.get("SMARTBAR_AUTO_ADD") == "off":
            if new:
                self.capture_error = "automatic adding is off"
        elif new or unsaved:
            self._capture("before a switch")
        if new and self.capture_error and self._left_behind != login.key:
            self._left_behind = login.key
            raise cswap.CswapError(
                f"this login is not saved ({self.capture_error}). "
                "Switch again to leave it")

    def on_switch_agy(self, email: str, flip_active) -> None:
        """Optimistic ACTIVE flip for a switchable Gemini/agy card, followed by
        `agy.switch_account(email)` on a worker thread and a fresh fetch."""
        def switch():
            ok, error = agy.switch_account(email)
            if not ok:
                raise ValueError(error)
        self._act("Switch", switch, lambda: flip_active(email))

    def on_remove(self, token: str) -> None:
        """Confirmed removal ("<provider>:<id>"): drop the card now, remove
        in the background through the ONE core function per provider, then
        refetch — the truth that resurrects the card if the removal failed.
        The Python macOS fallback has no removal UI, so only the panel
        hosts call this.

        Does NOT touch a host's own `confirm` (two-step-remove) state — see
        this class's own docstring for why that field stays host-owned;
        callers clear it themselves before/after calling this.
        """
        provider, _, ident = token.partition(":")

        def remove():
            ok, error = account_removal.remove(token)
            if not ok:
                raise ValueError(error)

        def drop_card():
            snap = self.snapshot
            if snap is None:
                return
            if provider == "claude":
                snap.accounts = [a for a in snap.accounts
                                 if str(a.number) != ident]
            elif provider in ("openai", "agy"):
                kept = [a for a in getattr(snap, provider) if a.email != ident]
                setattr(snap, provider, kept)
                self._others = {**self._others, provider: kept}
        self._act("Remove", remove, None, before=drop_card)

    def _act(self, what: str, work, flip, before=None) -> None:
        """Run a switch or a removal on a worker, one at a time.

        `flip` is the host's optimistic repaint. It is REPAINT-ONLY and
        always goes through host.call_on_ui_thread, because pystray calls
        this from its own menu thread. The generation moves HERE, under the
        controller's lock and before any thread exists, so that no host can
        forget it: a fetch from before the action must not repaint after it.
        """
        with self._generation_lock:
            if self.action_running:
                return      # two at once could leave either account active
            self.action_running = True
            self.generation += 1
            self._others_epoch += 1
        self.action_error = ""
        if before is not None:
            before()
        shown = self._active_flags()
        if flip is not None:
            self.host.call_on_ui_thread(flip)

        def run():
            try:
                work()
            except Exception as exc:      # any failure must reach the user
                log.exception("%s failed", what.lower())
                if not isinstance(exc, cswap.CswapTimeout):
                    self.host.call_on_ui_thread(self._restore_active, shown)
                self.host.call_on_ui_thread(
                    self._set_action_error, f"{what} failed: {exc}")
            with self._generation_lock:
                # What was read while this ran may be from before it.
                self._others_epoch += 1
                self.action_running = False
            self._start_fetch()
        threading.Thread(target=run, daemon=True).start()

    def _active_flags(self) -> list:
        snap = self.snapshot
        if snap is None:
            return []
        return [(account, account.active)
                for account in [*snap.accounts, *snap.agy]]

    def _restore_active(self, shown: list) -> None:
        """UI thread: take back the flip of a switch that failed. The next
        fetch would do it too, unless cswap itself is what is broken."""
        for account, active in shown:
            account.active = active
        self._paint()

    def update_engine(self) -> None:
        """Install the claude-swap release this app needs."""
        if self.engine_updating:
            return
        self.engine_updating = True
        self._paint()

        def run():
            ok, message = engine.upgrade()
            log.info("claude-swap update: %s", message)
            self.engine_updating = False
            self.engine_notice = engine.notice()
            self.host.call_on_ui_thread(
                self.host.notify, Alert("AI smartbar", message))
            self._start_fetch()
        threading.Thread(target=run, daemon=True).start()

    def _set_action_error(self, message: str) -> None:
        """host.call_on_ui_thread target: a worker thread must never poke
        host state directly, so a switch/remove failure lands here."""
        self.action_error = message
        if self.host.has_panel and self.host.panel_visible():
            self.host.refresh_panel()
        else:
            # The banner lives in the panel; with it closed (a switch from
            # the tray MENU, say) the failure was invisible — the optimistic
            # flip just silently reverted on the next fetch.
            self.host.rebuild_menu()
            self.host.notify(Alert("AI smartbar", message), urgency="normal")

    # --- the manual "check for updates" row -------------------------------

    def _check_row(self):
        """(label, clickable) for the manual update-check row. Two-tuple,
        not three: every host already knows its idle-state callback is
        `_on_check_update`, so the only fact this needs to hand over is whether the row should
        be wired up at all — the same shape macOS's rumps row already
        used, generalized to all three."""
        if self.checking:
            return "⇅ Checking for updates…", False
        if self.check_result:
            return self.check_result, False
        return "⇅ Check for updates", True

    def _on_check_update(self) -> None:
        if self.checking:
            return
        self.checking = True
        self.check_result = ""
        self.check_token += 1
        self.host.call_on_ui_thread(self.host.rebuild_menu)
        threading.Thread(target=self._check_update, args=(self.check_token,),
                         daemon=True).start()

    def _check_update(self, token: int) -> None:
        """Worker thread — this does a network fetch (`--check-update
        --json` runs `git fetch`). `--check-update --json` reports only;
        it decides what to SAY, so no front-end's wording can drift from
        another's."""
        try:
            done = subprocess.run(self.host.check_update_argv(),
                                  capture_output=True, text=True,
                                  timeout=CHECK_TIMEOUT, **portable.no_window())
            answer = json.loads(done.stdout)
        except Exception:
            log.exception("update check could not run")
            answer = None
        self.host.call_on_ui_thread(self._checked, token, answer)

    def _checked(self, token: int, answer) -> None:
        if token != self.check_token:
            return  # superseded by a newer check
        self.checking = False
        self._pending_update()   # also sets update_blocked
        if not isinstance(answer, dict) or not answer.get("label"):
            failure = update_core.check_outcome(failed=True)
            answer = {"label": failure.label, "title": failure.title,
                      "body": failure.body}
        self.check_result = answer["label"]
        # The clear is scheduled BEFORE any host call: if set_icon or
        # rebuild_menu raises, the result row must not stay stuck (and
        # non-clickable) for the life of the process.
        self.host.schedule(CHECK_RESULT_SECONDS, self._clear_check_result, token)
        try:
            # Clicking a row closes the menu, so the label alone would be
            # invisible until the user opened it again — the notification
            # is the real feedback.
            self.host.notify(Alert(title=answer.get("title", "AI smartbar"),
                                   body=answer.get("body", "")),
                             urgency="normal")
            # Repaint: the update-pending badge is driven by update_pending,
            # so a check that just found a release has to make it appear.
            self._repaint_status_bar()
            self.host.rebuild_menu()
        except Exception:
            log.exception("host repaint after the update check failed")

    def _clear_check_result(self, token: int) -> None:
        if token == self.check_token and self.check_result:
            self.check_result = ""
            self.host.rebuild_menu()
