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

from smartbar import presence_client, sysmon_runner
from smartbar.core import (
    agy,
    codex,
    cswap,
    model,
    plan,
    portable,
    presence,
    sysmon,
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
        self.prefs = tray_prefs.normalize(prefs) if prefs is not None else tray_prefs.load()
        self.active_tab = "claude"
        self.last_ai_tab = "claude"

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
        self.last_fetch_at = 0.0  # monotonic; guards menu-open refreshes

        self.presence_started = False  # first beat waits for the first fetch

        self.update_pending = ""  # "" or "X.Y.Z"
        self.update_blocked = ""

        self.checking = False    # a manual update check is in flight
        self.check_result = ""   # its outcome, shown in the row for a while
        self.check_token = 0     # so a stale timer cannot clear a newer one

        self.system = None       # latest System-tab payload, or None (off)
        self._sysmon_fired = set()   # alert keys already notified (fire-once)
        self._sysmon_busy = False    # a sysmon sample is in flight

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
            last_ai_tab=self.last_ai_tab,
            enabled=enabled,
            with_data=with_data,
            worst_pct_by_provider=worst_by_provider,
        )

        if provider == "system":
            return [], "AI smartbar · System monitor"
        if provider == "agy":
            states = tray_prefs.agy_pill_states(agy_acct, scope)
        elif provider == "openai":
            states = model.pill_states(openai_acct) if openai_acct else []
        else:
            states = model.pill_states(claude_acct) if claude_acct else []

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
        self.host.set_icon(states, bool(self.update_pending))
        self.host.set_title(title)

    def set_tracker_enabled(self, provider: str, enabled: bool) -> bool:
        if provider not in tray_prefs.PROVIDERS:
            return False
        if not enabled and not tray_prefs.can_disable(provider, self.enabled_trackers()):
            return False
        self.prefs["track"][provider] = bool(enabled)
        self.prefs = tray_prefs.save(self.prefs)
        if not enabled:
            if provider == "system":
                self.system = None
            elif self.snapshot is not None:
                if provider == "claude":
                    self.snapshot.accounts = []
                elif provider == "openai":
                    self.snapshot.openai = []
                elif provider == "agy":
                    self.snapshot.agy = []
        self._repaint_status_bar()
        self.host.rebuild_menu()
        if self.host.has_panel and self.host.panel_visible():
            self.host.refresh_panel()
        if enabled:
            if provider == "system":
                self.sysmon_tick()
            else:
                self._start_fetch()
        return True

    def set_status_provider(self, selection: str) -> None:
        self.prefs = tray_prefs.save({**self.prefs, "statusProvider": selection})
        self._repaint_status_bar()
        self.host.rebuild_menu()

    def set_agy_scope(self, scope: str) -> None:
        self.prefs = tray_prefs.save({**self.prefs, "agyScope": scope})
        self._repaint_status_bar()
        self.host.rebuild_menu()

    def set_active_tab(self, tab: str) -> None:
        self.active_tab = tab or "claude"
        if self.active_tab in tray_prefs.AI_PROVIDERS:
            self.last_ai_tab = self.active_tab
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
        """Bump the generation, spawn the worker. Safe to call from ANY
        thread: everything below the lock is a plain attribute write plus
        Thread.start() — mirrors windows/tray.py's own justification for
        calling this straight from a worker thread (the end of a switch's
        or a recapture's run()) with no marshal. The lock scopes strictly
        to the increment-and-capture, per this class's own risk note on
        self.generation above."""
        with self._generation_lock:
            self.generation += 1
            generation = self.generation
        self.last_fetch_at = time.monotonic()
        self.refreshing = True
        threading.Thread(target=self._fetch, args=(generation,),
                         daemon=True).start()

    def _tick(self) -> bool:
        """One recurring-poll firing. Return value is GLib's "repeat me"
        convention; hosts that reschedule themselves (Windows' root.after,
        macOS's rumps.Timer) simply ignore it."""
        try:
            # A fetch still in flight means a new one would only supersede
            # it: every tick bumped the generation, so a fetch slower than
            # the poll interval ALWAYS landed stale — the snapshot never
            # advanced, `refreshing` stuck True, and cswap workers piled
            # up. (Swift's refresh() has the same guard.)
            if self.refreshing:
                return True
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
            snap = model.Snapshot(accounts=[])
            self._decorate(snap)
            self.host.call_on_ui_thread(self._apply_snapshot, snap, generation)
            return
        try:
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
        self._decorate(snap)
        self.host.call_on_ui_thread(self._apply_snapshot, snap, generation)

    def _decorate(self, snap) -> None:
        """Stamp device counts and plan badges onto the accounts (the menu
        rows and the panel name accounts through model.account_label) and
        read the ChatGPT/AGY accounts onto the snapshot's separate lists. All
        I/O runs on the fetch worker; AGY is TTL-cached so routine 60s ticks
        do not re-run `agy usage` every minute. A failure here must never
        cost the Claude rows: logged and skipped."""
        try:
            if self.tracker_enabled("claude"):
                presence.apply_counts(snap, presence_client.counts())
                plan.apply_plans(snap, plan.plans_by_account())
            snap.openai = codex.accounts() if self.tracker_enabled("openai") else []
        except Exception:
            log.exception("could not add device counts, plans or ChatGPT accounts")
        try:
            if self.tracker_enabled("agy"):
                snap.agy = agy.accounts()
                snap.agy_error = agy.last_error()
            else:
                snap.agy = []
                snap.agy_error = ""
        except Exception:
            log.exception("could not add AGY accounts")

    def _apply_snapshot(self, snap, generation: int) -> None:
        """Runs on the UI thread — reached only via host.call_on_ui_thread
        from _fetch's worker, so every host touch below is safe.

        Order: generation guard -> counters reset -> snapshot swap (already
        decorated by _fetch) -> first-snapshot presence beat -> schema-
        warning log -> update_pending -> set_icon -> set_title ->
        rebuild_menu -> panel refresh (if any) -> alerts -> recapture.
        """
        if generation != self.generation:
            return  # superseded (e.g. a pre-switch fetch landing late)
        self.refreshing = False
        self.failures = 0
        self.last_error = ""
        self.snapshot = snap
        if not self.presence_started:
            # First real snapshot: announce this device now rather than
            # after a whole interval, and do it with accounts already in
            # hand so the beat costs no cswap call.
            self.presence_started = True
            presence_client.beat(snap)
        if snap.schema_warning:
            log.warning("%s", snap.schema_warning)
        # Cheap local file read; keeps the badge and the menu row in step
        # with whatever the update agent last decided.
        self._pending_update()
        states, title = self._status_presentation(snap)
        self.host.set_icon(states, bool(self.update_pending))
        self.host.set_title(title)
        self.host.rebuild_menu()
        if self.host.has_panel and self.host.panel_visible():
            self.host.refresh_panel()
        for alert in self.alerts.check(snap):
            self.host.notify(alert)
        self._maybe_recapture(snap)

    def _apply_error(self, message: str, generation: int) -> None:
        """Runs on the UI thread — see _apply_snapshot's docstring."""
        if generation != self.generation:
            return  # superseded
        self.refreshing = False
        self.failures += 1
        self.last_error = message
        # A broken cswap must not hide a WAITING update: the 6-hourly agent
        # writes releases into the state file regardless, and the badge/row
        # only appeared on a successful fetch before this.
        self._pending_update()
        if self.failures >= 3:
            self.host.set_icon([], bool(self.update_pending))
            self.host.set_title(f"AI smartbar — cswap error: {message[:80]}")
        self.host.rebuild_menu()
        if self.host.has_panel and self.host.panel_visible():
            self.host.refresh_panel()

    def _maybe_recapture(self, snap) -> None:
        # `cswap add` keeps stored credentials alive: it registers an
        # unregistered /login and heals an active slot whose backup died
        # (relogin_required). The policy paces both (and says why there is
        # no routine re-capture); SMARTBAR_AUTO_ADD/SMARTBAR_RECAPTURE=off
        # disable them.
        action = self.recapture.action(snap, time.monotonic())
        if action is None:
            return

        def run():
            try:
                cswap.add()
            except cswap.CswapError as exc:
                log.info("cswap add (%s) skipped: %s", action, exc)
                return
            log.info("cswap add ran (%s): current login re-captured", action)
            self._start_fetch()  # registration/heal changes what we show
        threading.Thread(target=run, daemon=True).start()

    # --- switch / remove worker-thread tail -------------------------------

    def on_switch(self, number: int, flip_active) -> None:
        """Optimistic ACTIVE flip plus the switch's worker-thread tail. The
        tail (cswap switch, error hand-off, refetch) is shared; the flip's
        repaint is host-specific (pystray dispatches account-row clicks on
        its own worker thread, GTK on the UI thread), so it is supplied as
        `flip_active(number)` and always routed through
        host.call_on_ui_thread, which is required (see TrayHost.
        call_on_ui_thread's docstring) to work whether or not the caller
        is already on the UI thread.

        flip_active is REPAINT-ONLY: the generation bump that makes a
        pre-switch fetch get dropped is done here, under the controller's
        own lock, so that no host can forget it or guard it differently.
        See the comment on that bump below for the race this closed.

        The switch_blocked re-check that only windows/tray.py's
        _begin_switch used to perform is promoted here for every host — a
        strictly safer superset, since a caller that reaches this point
        without the menu's own disabled-row protection (a popover card
        click, say) must not be allowed to try switching to a dead
        credential.
        """
        account = None
        if self.snapshot is not None:
            account = next((a for a in self.snapshot.accounts
                            if a.number == number), None)
        if account is not None and model.switch_blocked(account):
            self.host.call_on_ui_thread(
                self._set_action_error,
                f"Cannot switch: {model.state_text(account)}")
            return
        self.action_error = ""
        # The generation bump lives HERE, not inside the host's flip_active.
        # It is controller state guarded by a controller-private lock, and
        # leaving it to each host reproduced exactly the drift this module
        # exists to prevent: linux/tray.py bumped it with a bare `+=`,
        # windows/tray.py bumped it under _generation_lock, macos/menubar.py
        # never bumped it at all. The unguarded one was a real race, because
        # flip_active is marshalled and GLib.idle_add ALWAYS defers: the flip
        # could land on the GTK main loop while the worker below was already
        # inside _start_fetch's own locked increment, so one of the two
        # updates was lost -- and a lost update lets a stale pre-switch fetch
        # match self.generation again and overwrite the fresh post-switch
        # snapshot. Bumping synchronously here, before any thread exists to
        # race it, also restores the ordering this had before the extraction.
        with self._generation_lock:
            self.generation += 1
        self.host.call_on_ui_thread(flip_active, number)

        def run():
            try:
                cswap.switch(number)
            except Exception as exc:      # any failure must reach the user
                log.exception("switch failed")
                self.host.call_on_ui_thread(
                    self._set_action_error, f"Switch failed: {exc}")
            self._start_fetch()
        threading.Thread(target=run, daemon=True).start()

    def on_switch_agy(self, email: str, flip_active) -> None:
        """Optimistic ACTIVE flip for a switchable Gemini/agy card, followed by
        `agy.switch_account(email)` on a worker thread and a fresh fetch."""
        self.action_error = ""
        with self._generation_lock:
            self.generation += 1
        self.host.call_on_ui_thread(flip_active, email)

        def run():
            try:
                ok, err = agy.switch_account(email)
            except Exception as exc:
                log.exception("agy switch failed")
                ok, err = False, str(exc)
            if not ok:
                self.host.call_on_ui_thread(
                    self._set_action_error, f"Switch failed: {err}")
            self._start_fetch()
        threading.Thread(target=run, daemon=True).start()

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
        self.action_error = ""
        # Same synchronous bump as on_switch, same reason: an in-flight
        # pre-remove fetch otherwise lands with a matching generation and
        # resurrects the removed card (with a live Make Active button)
        # until the removal worker's own refetch drops it again. The Swift
        # twin (UsageStore.removeAccount) already did this.
        with self._generation_lock:
            self.generation += 1
        if self.snapshot is not None:
            if provider == "claude":
                self.snapshot.accounts = [
                    a for a in self.snapshot.accounts
                    if str(a.number) != ident]
            elif provider == "agy":
                self.snapshot.agy = [
                    a for a in self.snapshot.agy if a.email != ident]
            else:
                self.snapshot.openai = [
                    a for a in self.snapshot.openai if a.email != ident]

        def run():
            try:
                if provider == "claude":
                    cswap.remove_account(int(ident))
                elif provider == "agy":
                    agy.remove_account(ident)
                else:
                    codex.remove_account(ident)
            except Exception as exc:      # any failure must reach the user
                log.exception("remove failed")
                self.host.call_on_ui_thread(
                    self._set_action_error, f"Remove failed: {exc}")
            self._start_fetch()
        threading.Thread(target=run, daemon=True).start()

    # --- System tab -----------------------------------------------------

    def sysmon_tick(self) -> None:
        """One System-tab poll, scheduled by the host on its own timer.
        Samples in a worker (the sample sleeps ~0.5 s, which must never
        block the UI thread) and marshals the payload back."""
        # Which hosts poll at all is the HOST's call (Windows has no honest
        # sample yet — no per-process CPU column, no `ps` — so
        # windows/tray.py simply never schedules this; see its note). A
        # `sys.platform` check here broke this module's own rule and made
        # every core test that drives a tick fail on the Windows CI leg.
        if not sysmon.enabled() or not self.tracker_enabled("system"):
            self.system = None
            return
        if self._sysmon_busy:
            # A kill's re-tick can overlap the timer's tick; two concurrent
            # background_tick() calls raced each other's state file.
            return
        self._sysmon_busy = True
        threading.Thread(target=self._sysmon_fetch, daemon=True).start()

    def _sysmon_fetch(self) -> None:
        try:
            payload = sysmon_runner.background_tick()
        except Exception:                       # a probe hiccup is not fatal
            log.exception("sysmon tick failed")
            self._sysmon_busy = False
            return
        self._sysmon_busy = False
        self.host.call_on_ui_thread(self._apply_system, payload)

    def _apply_system(self, payload) -> None:
        """UI thread: store the payload, fire any leftover notifications
        (once per alert key, re-armed when the key disappears), and repaint
        the panel if it is open on the System tab."""
        self.system = payload
        alerts = payload.get("alerts", [])
        current = {a.get("key", a["title"]) for a in alerts}
        for alert in alerts:
            key = alert.get("key", alert["title"])
            if key in self._sysmon_fired:
                continue    # already notified for this exact situation
            self._sysmon_fired.add(key)
            self.host.notify(Alert(alert["title"], alert["body"]))
        self._sysmon_fired &= current   # re-arm what cleared
        if self.host.has_panel and self.host.panel_visible():
            self.host.refresh_panel()

    def on_kill(self, token: str) -> None:
        """Confirmed kill: drop the row now (optimistic), signal in the
        background through the one guarded runner, then re-tick — the truth
        that restores the row if the kill was refused or failed. Mirrors
        on_remove's shape."""
        self.action_error = ""
        if self.system is not None:
            for group in ("leftovers", "busy"):
                block = self.system.get(group)
                if block:
                    block["rows"] = [row for row in block["rows"]
                                     if row.get("token") != token]
        if self.host.has_panel and self.host.panel_visible():
            self.host.refresh_panel()

        def run():
            try:
                ok, error = sysmon_runner.kill(token)
            except Exception as exc:
                # A runner exception (a probe hiccup, a platform gap) used
                # to kill this thread silently: no error shown, the row
                # optimistically gone while the process lived, no re-tick.
                log.exception("kill failed unexpectedly")
                ok, error = False, f"{type(exc).__name__}: {exc}"
            if not ok:
                self.host.call_on_ui_thread(self._set_action_error,
                                            f"Kill failed: {error}")
            self.host.call_on_ui_thread(self.sysmon_tick)
        threading.Thread(target=run, daemon=True).start()

    def on_kill_junk(self) -> None:
        """Kill all safe orphaned junk trees in the System tab, optimistically
        removing them and re-ticking afterwards."""
        self.action_error = ""
        if self.system is not None:
            leftovers = self.system.get("leftovers")
            if leftovers:
                safe = set(leftovers.get("junkTokens") or [])
                if safe:
                    leftovers["rows"] = [row for row in leftovers.get("rows", [])
                                         if row.get("token") not in safe]
                    leftovers["junkTokens"] = []
        if self.host.has_panel and self.host.panel_visible():
            self.host.refresh_panel()

        def run():
            try:
                ok, _killed, error = sysmon_runner.kill_all_junk()
            except Exception as exc:
                log.exception("kill junk failed unexpectedly")
                ok, error = False, f"{type(exc).__name__}: {exc}"
            if not ok:
                self.host.call_on_ui_thread(self._set_action_error,
                                            f"Clean failed: {error}")
            self.host.call_on_ui_thread(self.sysmon_tick)
        threading.Thread(target=run, daemon=True).start()

    def on_toggle_autokill(self, enabled: bool) -> None:
        """Persist the System tab auto-kill toggle and update local state."""
        self.action_error = ""
        if self.system is not None:
            leftovers = self.system.get("leftovers")
            if leftovers is not None:
                leftovers["autoKill"] = bool(enabled)
        self.host.rebuild_menu()
        if self.host.has_panel and self.host.panel_visible():
            self.host.refresh_panel()

        def run():
            try:
                sysmon_runner.save_autokill_override(bool(enabled))
            except Exception as exc:
                log.exception("auto-kill toggle failed")
                self.host.call_on_ui_thread(self._set_action_error,
                                            f"Auto-kill toggle failed: {exc}")
            self.host.call_on_ui_thread(self.sysmon_tick)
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
            states, _ = self._status_presentation(self.snapshot)
            self.host.set_icon(states, bool(self.update_pending))
            self.host.rebuild_menu()
        except Exception:
            log.exception("host repaint after the update check failed")

    def _clear_check_result(self, token: int) -> None:
        if token == self.check_token and self.check_result:
            self.check_result = ""
            self.host.rebuild_menu()
