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
    /// A `cswap switch` is running: a second one would race it.
    @Published private(set) var switchInFlight = false
    /// User toggle ("Trackers → Claude"): when false, stops cswap polling
    /// and presence beats completely so zero subprocesses spawn.
    @Published private(set) var trackingEnabled: Bool =
        TrackerPreference.isEnabled(TrackerPreference.trackClaudeKey)

    /// Per-account device counts. Owned here rather than beside the store
    /// because it needs every snapshot, including the ones taken while the
    /// popover is closed and no view exists to observe them.
    let presence = PresenceStatus()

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

    // `cswap add` pacing (mirror of smartbar/core/recapture.py): register
    // an unregistered /login and heal a dead active backup. No routine
    // re-capture — recapture.py says why.
    private var lastRegister: Date?
    private var lastHeal: Date?
    private static let registerCooldown: TimeInterval = 600
    private static let healCooldown: TimeInterval = 120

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
        if trackingEnabled {
            rescheduleTimer(interval: baseInterval)
            refresh()
        }
    }

    /// Turn Claude tracking on or off live without restarting the app.
    func setEnabled(_ enabled: Bool) {
        guard enabled != trackingEnabled else { return }
        trackingEnabled = enabled
        presence.setEnabled(enabled)
        if enabled {
            rescheduleTimer(interval: baseInterval)
            refresh(force: true)
        } else {
            timer?.invalidate()
            timer = nil
            timerInterval = 0
            fetchGeneration += 1
            isRefreshing = false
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
    /// `force` (manual button, post-switch) bypasses both.
    func refresh(force: Bool = false, ifOlderThan maxAge: TimeInterval = 0) {
        guard trackingEnabled, !isRefreshing else { return }
        let minAge = max(3, maxAge)
        if !force, let last = lastAttempt, Date().timeIntervalSince(last) < minAge {
            return
        }
        lastAttempt = Date()
        isRefreshing = true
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
        // Optimistic flip: ACTIVE chip, outline and icon move immediately;
        // the follow-up fetch confirms (or reverts and surfaces the error).
        clearActionErrors()
        switchInFlight = true
        if var snap = snapshot {
            for index in snap.accounts.indices {
                snap.accounts[index].active = snap.accounts[index].number == number
            }
            snapshot = snap
            icon = MenuBarIcon.image(for: snap.activeAccount?.pillStates ?? [])
        }
        fetchGeneration += 1  // any in-flight pre-switch fetch is now stale
        isRefreshing = false
        Task.detached(priority: .userInitiated) {
            let failure: String?
            do {
                try CswapClient.switchTo(number)
                failure = nil
            } catch {
                failure = String(describing: error)
            }
            await MainActor.run { [weak self] in
                if let failure {
                    self?.switchError = "Switch failed: \(failure)"
                }
                self?.switchInFlight = false
                self?.isRefreshing = false
                self?.refresh(force: true)
            }
        }
    }

    /// Remove a non-active Claude slot (confirmed in the card). Optimistic:
    /// the card disappears now; the forced refresh afterwards is the truth
    /// and resurrects it if the removal failed. The guard mirrors core's —
    /// the active slot is the live login, auto-registration would just
    /// re-add it.
    func removeAccount(_ number: Int) {
        guard let target = snapshot?.accounts.first(where: { $0.number == number }),
              !target.active else { return }
        clearActionErrors()
        snapshot?.accounts.removeAll { $0.number == number }
        fetchGeneration += 1  // any in-flight pre-removal fetch is now stale
        isRefreshing = false
        Task.detached(priority: .userInitiated) {
            let failure = AccountRemoval.remove(provider: "claude",
                                                identifier: String(number))
            await MainActor.run { [weak self] in
                if let failure { self?.removeError = "Remove failed: \(failure)" }
                // A poll that started meanwhile read cswap BEFORE the
                // removal; without this its isRefreshing made the forced
                // refresh a no-op and that stale read resurrected the card.
                self?.isRefreshing = false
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
        switch result {
        case .success(let snap):
            lastRefresh = Date()
            // @Published fires on every assignment, equal or not — only
            // write when the value actually moves.
            if consecutiveFailures != 0 { consecutiveFailures = 0 }
            if lastError != nil { lastError = nil }
            // Publishing an identical snapshot would rebuild the icon and
            // re-render every card for nothing — most 60s polls change
            // nothing. Alerts only need to run when the data moved.
            if snap != snapshot {
                snapshot = snap
                icon = MenuBarIcon.image(for: snap.activeAccount?.pillStates ?? [])
            }
            // Every successful apply, not only a changed one: after an
            // optimistic switch the confirming fetch usually EQUALS the
            // optimistic snapshot, so a newly active account already ≥90%
            // raised no notification. checkAlerts gates itself via `fired`.
            checkAlerts(snap)
            maybeRecapture(snap)  // paces itself; must run even when unchanged
            presence.update(from: snap)   // ditto: the beat paces itself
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

    /// `cswap add` is the one lever that keeps stored credentials alive:
    /// it registers an unregistered /login (no slot active) and re-captures
    /// a live login whose backup died (active slot relogin_required).
    /// Mirror of smartbar/core/recapture.py.
    private func maybeRecapture(_ snap: Snapshot) {
        let env = ProcessInfo.processInfo.environment
        guard env["SMARTBAR_AUTO_ADD"] != "off" else { return }
        let now = Date()
        if snap.activeAccount == nil {
            guard due(lastRegister, Self.registerCooldown, now) else { return }
            lastRegister = now
        } else {
            guard env["SMARTBAR_RECAPTURE"] != "off", snap.needsRecapture,
                  due(lastHeal, Self.healCooldown, now) else { return }
            lastHeal = now
        }
        Task.detached(priority: .utility) {
            let succeeded = (try? CswapClient.add()) != nil
            await MainActor.run { [weak self] in
                // Registration/heal changes what we show.
                if succeeded { self?.refresh(force: true) }
            }
        }
    }

    private func due(_ last: Date?, _ interval: TimeInterval, _ now: Date) -> Bool {
        guard let last else { return true }
        return now.timeIntervalSince(last) >= interval
    }

    /// Mirror of core/alerts.window_identity: the usage window a resetsAt
    /// names, as a 5-minute bucket of the parsed timestamp. The API
    /// re-stamps resetsAt with fresh sub-seconds on every real fetch, so
    /// keyed on the raw string a ≥90% account re-notified every 1-3 min.
    nonisolated static func windowIdentity(_ resetsAt: String) -> String {
        guard let date = TimeRemaining.parseISO(resetsAt) else { return resetsAt }
        return String(Int((date.timeIntervalSince1970 / 300).rounded()))
    }

    private func checkAlerts(_ snap: Snapshot) {
        guard let account = snap.activeAccount else { return }
        let threshold = Thresholds.red
        for metric in account.metrics {
            let key = "\(account.number)-\(metric.key)"
            if metric.pct >= threshold {
                let window = Self.windowIdentity(metric.resetsAt)
                if fired[key] == window { continue }  // held for this window
                fired[key] = window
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
            } else {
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
