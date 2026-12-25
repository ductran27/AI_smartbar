// Observable state: adaptive refresh timer, alert fire-once/re-arm,
// account switch, credential re-capture, and the published menu-bar icon.
// Semantics ported from smartbar/core (unit-tested in Python).
import AppKit
import Combine
import Foundation

@MainActor
final class UsageStore: ObservableObject {
    @Published var snapshot: Snapshot?
    @Published var lastError: String?
    @Published var consecutiveFailures = 0
    @Published var isRefreshing = false
    @Published var icon: NSImage = MenuBarIcon.image(for: [])
    @Published var switchError: String?  // sticky until the next attempt or popover close
    @Published var removeError: String?  // sticky until the next attempt or popover close
    /// A switch or a removal is running: a second one would race it.
    @Published private(set) var switchInFlight = false
    /// Why the current login is not stored, or nil.
    @Published private(set) var captureError: String?
    /// Set while the installed claude-swap is too old.
    @Published private(set) var engineNotice: String? = Engine.notice()
    @Published private(set) var engineUpdating = false
    /// User toggle ("Trackers → Claude"): when false, stops cswap polling
    /// and presence beats completely so zero subprocesses spawn.
    @Published private(set) var trackingEnabled: Bool =
        TrackerPreference.isEnabled(TrackerPreference.trackClaudeKey)

    /// Per-account device counts. Owned here rather than beside the store
    /// because it needs every snapshot, including the ones taken while the
    /// popover is closed and no view exists to observe them.
    let presence = PresenceStatus()
    let autoSwitch = AutoSwitchStatus()

    /// Plan badges, owned here for the same reason: a new login is seen in a
    /// snapshot, and its badge must not wait for the slow timer.
    let plans = PlanStatus()

    /// When cswap was last polled. Deliberately NOT @Published: it changes
    /// on every poll and would re-render the UI even when the data didn't
    /// move; the tooltip that shows it reads the current value on hover.
    private(set) var lastRefresh: Date?

    private var timer: Timer?
    private var timerInterval: TimeInterval = 0
    private var clock: Timer?
    private var fired: [String: String] = [:]  // "acct-metricKey" -> resetsAt at fire time
    private var fetchGeneration = 0  // stamps fetches so superseded results are dropped
    private var lastAttempt: Date?   // throttles stacked refresh triggers
    // Menu-bar apps get App-Napped, which stretches the refresh timer far
    // past its interval; this activity keeps the cadence honest without
    // preventing system sleep.
    private let napActivity = ProcessInfo.processInfo.beginActivity(
        options: .userInitiatedAllowingIdleSystemSleep,
        reason: "AI smartbar periodic usage refresh")

    /// The login a switch was refused for, see saveLoginFirst.
    private var leftBehind: String?
    /// A forced refresh asked for while a poll was running: that poll may
    /// have read cswap before the change, so another one follows it.
    private var refreshQueued = false

    private var recapture = RecapturePolicy()
    private let loginWatch = LoginWatch()
    private var login: ClaudeLogin?
    private var loginTimer: Timer?

    private var wakeObserver: NSObjectProtocol?
    private(set) var isBackgroundMode = false

    /// Base cadence: 60s harvests cswap's poll plans the moment they come
    /// due (incl. the 60s urgent cadence near the limit); the store still
    /// paces the real network, so faster polling adds no API traffic.
    private let baseInterval: TimeInterval = {
        let raw = ProcessInfo.processInfo.environment["SMARTBAR_INTERVAL"] ?? ""
        // Floor at 15 s: Timer substitutes 0.1 ms for a non-positive
        // interval, so "0" pegged the main run loop with ~10k fires/s.
        guard let value = Double(raw), value.isFinite else { return 60 }
        return max(15, value)
    }()

    /// Relaxed cadence while nothing is near a limit and the last fetch
    /// succeeded — the display can lag a little when nothing is at stake,
    /// and every skipped poll is a Python process that never spawns.
    private var idleInterval: TimeInterval {
        let raw = ProcessInfo.processInfo.environment["SMARTBAR_INTERVAL_IDLE"] ?? ""
        return max(baseInterval, Double(raw) ?? 180)
    }

    var isStale: Bool { consecutiveFailures > 0 && snapshot != nil }

    var accessibilitySummary: String {
        if consecutiveFailures >= 3 { return "AI smartbar: no data" }
        guard let account = snapshot?.activeAccount else { return "AI smartbar: loading" }
        return "AI smartbar: \(account.summary)"
    }

    /// Multi-line hover tooltip pushed to the status item button's native
    /// toolTip (SwiftUI's `.help()` is a no-op on a MenuBarExtra label, so a
    /// sighted user hovering saw nothing before this). Mirrors
    /// `accessibilitySummary`'s loading / no-data guards so the two can't
    /// drift, then delegates to the active account's own richer rendering.
    var tooltipSummary: String {
        if consecutiveFailures >= 3 { return "AI smartbar: no data" }
        guard let account = snapshot?.activeAccount else { return "AI smartbar: loading" }
        return account.tooltip()
    }

    /// The optional menu-bar text label for the active account (or "" —
    /// icon only), and the status behind it for optional tinting. The
    /// mode/source come from @AppStorage; the logic is the active account's
    /// own, shared with the painted UIs through model.menu_bar_label.
    func menuBarText(mode: String, source: String) -> String {
        snapshot?.activeAccount?.menuBarLabel(mode: mode, source: source) ?? ""
    }

    func menuBarStatus(source: String) -> Status? {
        snapshot?.activeAccount?.menuBarLabelStatus(source: source)
    }

    init() {
        // The menu-bar label's reset countdown and the tooltip read the
        // clock, but the label re-renders only when this store publishes —
        // and an idle poll is three minutes apart. A minute tick keeps them
        // current even when another provider drives the menu bar.
        let clock = Timer.scheduledTimer(withTimeInterval: 60, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.objectWillChange.send() }
        }
        clock.tolerance = 5
        self.clock = clock
        // Refresh after wake when data is likely stale. Popover-open refresh
        // is driven per visible tab by PopoverView so opening onto Gemini or
        // OpenAI doesn't spawn an unneeded cswap subprocess.
        wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification, object: nil, queue: .main
        ) { [weak self] _ in
            Task { @MainActor in
                guard let self, self.trackingEnabled else { return }
                self.refresh()
            }
        }
        let loginTimer = Timer.scheduledTimer(
            withTimeInterval: LoginWatch.watchSeconds, repeats: true
        ) { [weak self] _ in
            Task { @MainActor in await self?.checkLogin() }
        }
        loginTimer.tolerance = 1
        self.loginTimer = loginTimer
        Task { @MainActor [weak self] in await self?.checkLogin() }
        autoSwitch.onSwitched = { [weak self] in self?.refresh(force: true) }
        autoSwitch.onError = { [weak self] in
            self?.switchError = "Auto switch failed: \($0)"
        }
        autoSwitch.setEnabled(trackingEnabled)
        if trackingEnabled {
            rescheduleTimer(interval: baseInterval)
            refresh()
        }
    }

    /// Fetch a new Claude login as soon as it has settled.
    private func checkLogin() async {
        guard trackingEnabled else { return }
        let found = await loginWatch.poll()
        login = found.login
        if SignIn.finished() { refresh(force: true) }
        guard found.changed else { return }
        try? await Task.sleep(
            nanoseconds: UInt64(LoginWatch.settleSeconds * 1_000_000_000))
        refresh(force: true)
    }

    /// Turn Claude tracking on or off live without restarting the app.
    func setEnabled(_ enabled: Bool) {
        guard enabled != trackingEnabled else { return }
        trackingEnabled = enabled
        presence.setEnabled(enabled)
        autoSwitch.setEnabled(enabled)
        if enabled {
            rescheduleTimer(interval: baseInterval)
            Task { @MainActor in
                login = await loginWatch.poll().login  // not watched while off
                refresh(force: true)
            }
        } else {
            timer?.invalidate()
            timer = nil
            timerInterval = 0
            fetchGeneration += 1
            isRefreshing = false
            refreshQueued = false
            snapshot = nil
            lastError = nil
            consecutiveFailures = 0
            clearActionErrors()
            icon = MenuBarIcon.image(for: [])
        }
    }

    deinit {
        if let wakeObserver {
            NSWorkspace.shared.notificationCenter.removeObserver(wakeObserver)
        }
    }

    /// Relax background polling when another provider drives the menu bar;
    /// switching to the Claude tab still refreshes lazily via `ifOlderThan`.
    func setBackgroundMode(_ background: Bool) {
        guard background != isBackgroundMode else { return }
        isBackgroundMode = background
        if trackingEnabled {
            rescheduleTimer(interval: desiredInterval())
        }
    }

    private func rescheduleTimer(interval: TimeInterval) {
        guard interval != timerInterval else { return }
        timer?.invalidate()
        timerInterval = interval
        let timer = Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.refresh() }
        }
        timer.tolerance = min(20, interval / 10)
        self.timer = timer
    }

    /// Fast cadence whenever staleness would hurt: no data yet, the last
    /// fetch failed, or the active account is close to a limit (cswap runs
    /// urgent 60s poll plans there and we want to harvest them on time).
    /// When another provider drives the status bar, relax background polling
    /// so hidden tabs don't keep spawning Python every 1-3 minutes.
    private func desiredInterval() -> TimeInterval {
        guard consecutiveFailures == 0, let snap = snapshot else { return baseInterval }
        guard let active = snap.activeAccount, active.ok else { return baseInterval }
        if isBackgroundMode {
            return max(idleInterval, 300)
        }
        return active.worstPct >= 80 ? baseInterval : idleInterval
    }

    /// Triggers stack (timer, wake, popover open): a short throttle dedupes
    /// them; `ifOlderThan` skips popover-open spawns when a fetch just ran;
    /// `force` (manual button, new login, after an action) bypasses both and
    /// waits for its turn when a poll is running.
    func refresh(force: Bool = false, ifOlderThan maxAge: TimeInterval = 0) {
        // A switch or a removal refreshes when it ends.
        guard trackingEnabled, !switchInFlight else { return }
        if isRefreshing {
            if force { refreshQueued = true }
            return
        }
        let minAge = max(3, maxAge)
        if !force, let last = lastAttempt, Date().timeIntervalSince(last) < minAge {
            return
        }
        lastAttempt = Date()
        isRefreshing = true
        refreshQueued = false
        fetchGeneration += 1
        let generation = fetchGeneration
        Task.detached(priority: .utility) {
            let result: Result<Snapshot, Error>
            do {
                result = .success(try CswapClient.fetch(fresh: true))
            } catch {
                result = .failure(error)
            }
            await MainActor.run { [weak self] in
                self?.apply(result, generation: generation)
            }
        }
    }

    func switchTo(_ number: Int) {
        // Belt for the disabled buttons: one switch at a time — two racing
        // `cswap switch` runs could leave either account active.
        guard !switchInFlight else { return }
        // Belt for the disabled button: never restore a dead credential.
        if let target = snapshot?.accounts.first(where: { $0.number == number }),
           target.switchBlocked {
            switchError = "Cannot switch: \(target.stateText)"
            return
        }
        let active = snapshot?.activeAccount
        let unsaved = active.map { $0.switchBlocked || $0.status == "capturing" }
            ?? false
        let refused = leftBehind
        // Optimistic flip: ACTIVE chip, outline and icon move immediately;
        // the follow-up fetch confirms.
        let shown = snapshot
        if var snap = snapshot {
            for index in snap.accounts.indices {
                snap.accounts[index].active = snap.accounts[index].number == number
            }
            snapshot = snap
            icon = MenuBarIcon.image(for: snap.activeAccount?.pillStates ?? [])
        }
        act { [weak self] in
            var saved = SaveResult.notNeeded
            do {
                try CswapClient.exclusively {
                    saved = Self.saveLoginFirst(shown, unsaved: unsaved)
                    if case .failed(let reason, let key?) = saved, key != refused {
                        throw CswapError.refused(
                            "this login is not saved (\(reason)). "
                                + "Switch again to leave it")
                    }
                    try CswapClient.switchTo(number)
                }
                await self?.note(saved)
            } catch {
                await self?.note(saved)
                let failure = String(describing: error)
                // After a timeout nobody knows which account is active.
                let known = (error as? CswapError)?.isTimeout != true
                await MainActor.run { [weak self] in
                    self?.switchError = "Switch failed: \(failure)"
                    if known, let shown { self?.show(shown) }
                }
            }
        }
    }

    /// Remove a non-active Claude slot (confirmed in the card). Optimistic:
    /// the card disappears now; the forced refresh afterwards is the truth
    /// and resurrects it if the removal failed. The guard mirrors core's —
    /// the active slot is the live login, auto-registration would just
    /// re-add it.
    func removeAccount(_ number: Int) {
        guard !switchInFlight,
              let target = snapshot?.accounts.first(where: { $0.number == number }),
              !target.active else { return }
        snapshot?.accounts.removeAll { $0.number == number }
        act {
            // Outside our own lane: the launcher takes it for its cswap.
            let failure = AccountRemoval.remove(provider: "claude",
                                                identifier: String(number))
            await MainActor.run { [weak self] in
                if let failure { self?.removeError = "Remove failed: \(failure)" }
            }
        }
    }

    /// Run a switch or a removal, one at a time, and refresh after it. A
    /// poll from before it must not repaint what it changed.
    private func act(_ work: @escaping @Sendable () async -> Void) {
        clearActionErrors()
        switchInFlight = true
        fetchGeneration += 1
        isRefreshing = false
        Task.detached(priority: .userInitiated) {
            await work()
            await MainActor.run { [weak self] in
                self?.switchInFlight = false
                self?.isRefreshing = false
                self?.refresh(force: true)
            }
        }
    }

    private func show(_ snap: Snapshot) {
        snapshot = snap
        icon = MenuBarIcon.image(for: snap.activeAccount?.pillStates ?? [])
    }

    private enum SaveResult {
        case notNeeded, saved
        /// `newLogin` is the key of a login that has no slot.
        case failed(String, newLogin: String?)
    }

    /// Store the login that a switch would leave behind. One without a slot
    /// would be lost, so the first switch away from it is refused when it
    /// cannot be stored; the next one goes ahead. Mirror of
    /// tray_controller._save_login_first.
    nonisolated private static func saveLoginFirst(
        _ shown: Snapshot?, unsaved: Bool
    ) -> SaveResult {
        var newLogin: String?
        if let shown, let login = LoginWatch.current(), !login.key.isEmpty,
           !shown.accounts.contains(where: { $0.holds(login) }) {
            newLogin = login.key
        }
        if ProcessInfo.processInfo.environment["SMARTBAR_AUTO_ADD"] == "off" {
            return newLogin == nil ? .notNeeded
                : .failed("automatic adding is off", newLogin: newLogin)
        }
        guard newLogin != nil || unsaved else { return .notNeeded }
        do {
            try CswapClient.add()
            return .saved
        } catch {
            return .failed(String(describing: error), newLogin: newLogin)
        }
    }

    private func note(_ result: SaveResult) {
        switch result {
        case .notNeeded: break
        case .saved: captureError = nil
        case .failed(let reason, let newLogin):
            captureError = reason
            if let newLogin { leftBehind = newLogin }
        }
    }

    /// Store the current login. Off the main actor: it waits for cswap.
    nonisolated private func capture() async {
        let failure: String?
        do {
            try CswapClient.add()
            failure = nil
        } catch {
            failure = String(describing: error)
        }
        await MainActor.run { self.captureError = failure }
    }

    /// Whether signIn can be offered: older engines have no such command.
    @Published private(set) var canSignIn = Engine.isCurrent()

    /// Sign in to a slot again, or to a new account, in Terminal. Unlike
    /// /login in Claude Code this leaves the login in use alone.
    func signIn(_ number: Int? = nil) {
        clearActionErrors()
        do {
            try SignIn.open(slot: number)
        } catch {
            switchError = "Sign-in did not open: \(error.localizedDescription)"
        }
    }

    /// Install the claude-swap release this app needs.
    func updateEngine() {
        guard !engineUpdating else { return }
        engineUpdating = true
        Task.detached(priority: .userInitiated) {
            // Longer than the update may take: ended halfway it would leave
            // no claude-swap at all.
            let answer = Launcher.json(["--update-engine"], timeout: 900)
            await MainActor.run { [weak self] in
                let message = answer?["message"] as? String
                    ?? "The claude-swap update did not run"
                Self.notify(title: "AI smartbar", body: message)
                self?.engineUpdating = false
                self?.engineNotice = Engine.notice()
                self?.refresh(force: true)
            }
        }
    }

    /// Only the latest action's outcome is worth showing: a new attempt
    /// (or closing the popover) retires the previous error.
    func clearActionErrors() {
        if switchError != nil { switchError = nil }
        if removeError != nil { removeError = nil }
    }

    private func apply(_ result: Result<Snapshot, Error>, generation: Int) {
        guard generation == fetchGeneration else { return }  // superseded
        isRefreshing = false
        defer { if refreshQueued { refresh(force: true) } }
        switch result {
        case .success(var snap):
            snap.keepLastGood(from: snapshot)
            lastRefresh = Date()
            let iconWasBlank = consecutiveFailures >= 3
            // @Published fires on every assignment, equal or not — only
            // write when the value actually moves.
            if consecutiveFailures != 0 { consecutiveFailures = 0 }
            if lastError != nil { lastError = nil }
            maybeRecapture(&snap)  // before publishing: marks what it stores
            // Publishing an identical snapshot would rebuild the icon and
            // re-render every card for nothing — most 60s polls change
            // nothing. Alerts only need to run when the data moved.
            if snap != snapshot || iconWasBlank { show(snap) }
            let notice = Engine.notice()
            if notice != engineNotice { engineNotice = notice }
            let current = Engine.isCurrent()
            if current != canSignIn { canSignIn = current }
            // Every successful apply, not only a changed one: after an
            // optimistic switch the confirming fetch usually EQUALS the
            // optimistic snapshot, so a newly active account already ≥90%
            // raised no notification. checkAlerts gates itself via `fired`.
            checkAlerts(snap)
            presence.update(from: snap)   // ditto: the beat paces itself
            plans.update(from: snap)
            rescheduleTimer(interval: desiredInterval())
        case .failure(let error):
            consecutiveFailures += 1
            lastError = String(describing: error)
            if consecutiveFailures >= 3 {
                icon = MenuBarIcon.image(for: [])
            }
            rescheduleTimer(interval: baseInterval)
        }
    }

    /// Run `cswap add` when the policy asks for it, and show the account it
    /// is storing as loading rather than as signed out.
    private func maybeRecapture(_ snap: inout Snapshot) {
        let environment = ProcessInfo.processInfo.environment
        guard recapture.action(for: snap, login: login, now: Date(),
                               environment: environment) != nil
        else {
            let reason = RecapturePolicy.idleReason(
                for: snap, login: login, environment: environment)
            if reason != nil || !(snap.activeAccount == nil || snap.needsRecapture),
               reason != captureError {
                captureError = reason
            }
            return
        }
        // Only the first try: a login that keeps failing must say so.
        if recapture.attempt == 1 { snap.markCapturing(login) }
        Task.detached(priority: .userInitiated) { [weak self] in
            await self?.capture()
            // Either way, what we show has changed.
            await self?.refresh(force: true)
        }
    }

    nonisolated static let windowTolerance: TimeInterval = 300

    /// Mirror of core/alerts.REARM_MARGIN: points below the threshold before
    /// the same window can alert again.
    nonisolated static let rearmMargin: Double = 2

    /// Mirror of core/alerts.same_window: whether two resetsAt stamps name
    /// the same usage window. The API re-stamps resetsAt with fresh
    /// sub-seconds on every real fetch, so compared as raw strings a ≥90%
    /// account re-notified every 1-3 min. nil: nothing has fired yet.
    nonisolated static func sameWindow(_ firedAt: String?, _ resetsAt: String) -> Bool {
        guard let firedAt else { return false }
        guard let first = TimeRemaining.parseISO(firedAt),
              let second = TimeRemaining.parseISO(resetsAt) else {
            return firedAt == resetsAt
        }
        return abs(first.timeIntervalSince(second)) < windowTolerance
    }

    /// One notification for each login about to end, on any slot: a dead one
    /// cannot be switched to. Mirror of the first loop of core/alerts.check.
    nonisolated static func loginAlerts(_ accounts: [Account], fired: inout [String: String],
                            now: Date = Date()) -> [(title: String, body: String)] {
        accounts.compactMap { account in
            let text = account.loginEndsText(now: now)
            guard !text.isEmpty, let ends = account.loginEnds else { return nil }
            let key = "\(account.number)-login"
            let stamp = ends.ISO8601Format()
            if sameWindow(fired[key], stamp) { return nil }
            fired[key] = stamp
            return ("Claude: \(text)", "Sign in again: \(account.email)")
        }
    }

    private func checkAlerts(_ snap: Snapshot) {
        for alert in Self.loginAlerts(snap.accounts, fired: &fired) {
            Self.notify(title: alert.title, body: alert.body)
        }
        guard let account = snap.activeAccount else { return }
        let threshold = Thresholds.red
        for metric in account.metrics {
            let key = "\(account.number)-\(metric.key)"
            if metric.pct >= threshold {
                if Self.sameWindow(fired[key], metric.resetsAt) { continue }  // held for this window
                fired[key] = metric.resetsAt
                // Same body as core/alerts._build: the live countdown from
                // resetsAt (cswap's fetch-time string as the fallback), one
                // line per part.
                var lines: [String] = []
                let countdown = metric.liveCountdown()
                if !countdown.isEmpty { lines.append("Resets in \(countdown).") }
                var title = "Claude: \(metric.label) — \(metric.usedPct)% used"
                if let best = snap.bestSwitch {
                    lines.append("Best switch: #\(best.number) \(best.email) (\(best.worstUsedPct)% used)")
                } else {
                    title += " — no accounts left"
                    lines.append("No other account available — you're on your own until this resets.")
                }
                Self.notify(title: title, body: lines.joined(separator: "\n"))
            } else if metric.pct < threshold - Self.rearmMargin {
                fired.removeValue(forKey: key)  // re-arm after reset
            }
        }
    }

    /// The one notification choke point for the app (usage alerts here,
    /// update-ready from UpdateStatus). Delegates to Notifier, which shows the
    /// app's own icon via UNUserNotificationCenter on a Developer-ID-signed
    /// build and falls back to osascript's generic-icon banner otherwise — see
    /// Notifier.swift for why the sender identity is bought with a signature.
    nonisolated static func notify(title: String, body: String) {
        Notifier.shared.post(title: title, body: body)
    }
}
