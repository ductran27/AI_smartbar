// Antigravity CLI (agy) accounts for the AGY tab, computed by Python
// (`ai-smartbar --agy --json`). ONE SHARED ANSWER, NOT A SWIFT PORT:
// the helper's JSON is final display data — bar labels, percentages, state
// wording — and Swift only decodes it. Every mapping and CLI invocation lives
// in core/agy.py (a disabled or absent helper prints an empty list, which
// hides the tab here too).
import AppKit
import Foundation

@MainActor
final class AgyStatus: ObservableObject {
    @Published private(set) var accounts: [Account] = []
    @Published private(set) var icon: NSImage = MenuBarIcon.image(for: [])
    @Published private(set) var isRefreshing = false
    @Published private(set) var hasFetched = false
    @Published private(set) var envDisabled = false
    @Published private(set) var trackingEnabled: Bool =
        TrackerPreference.isEnabled(TrackerPreference.trackAgyKey)
    @Published private(set) var switchInFlight = false
    @Published private(set) var isStale = false
    @Published private(set) var lastError: String?
    @Published private(set) var lastRefresh: Date?
    @Published private(set) var switcherPath: String = ""
    @Published private(set) var switcherSource: String = ""
    @Published var switchError: String?  // sticky until the next attempt
    @Published var removeError: String?  // sticky until the next attempt

    /// Network-backed CLI poll, so stay conservative; the popover also
    /// refreshes on open (throttled by ifOlderThan). Pinned by tests/test_agy.py.
    static let refreshInterval: TimeInterval = 180
    /// Relaxed cadence when another provider owns the status bar.
    static let backgroundInterval: TimeInterval = 480

    var activeAccount: Account? { accounts.first(where: { $0.active }) }

    /// When agy last measured usage — active account first, else first dated
    /// account (mirror of Snapshot.dataDate).
    var dataDate: Date? {
        activeAccount?.fetchedAt ?? accounts.compactMap(\.fetchedAt).first
    }

    var accessibilitySummary: String {
        guard let account = activeAccount else {
            return hasFetched ? "AI smartbar (Gemini): no data"
                              : "AI smartbar (Gemini): loading"
        }
        return "AI smartbar (Gemini): \(account.summary)"
    }

    var tooltipSummary: String {
        guard let account = activeAccount else {
            return hasFetched ? "AI smartbar (Gemini): no data"
                              : "AI smartbar (Gemini): loading"
        }
        return account.tooltip()
    }

    func menuBarText(mode: String, source: String,
                     scope: String = TrackerPreference.agyScopeWorst) -> String {
        activeAccount?.menuBarLabel(mode: mode, source: source, scope: scope) ?? ""
    }

    func menuBarStatus(source: String,
                       scope: String = TrackerPreference.agyScopeWorst) -> Status? {
        activeAccount?.menuBarLabelStatus(source: source, scope: scope)
    }

    func worstPct(scope: String = TrackerPreference.agyScopeWorst) -> Double? {
        guard let account = activeAccount, !account.metrics.isEmpty else { return nil }
        return account.worstPct(scope: scope)
    }

    private var timer: Timer?
    private var wakeObserver: NSObjectProtocol?
    private var generation = 0  // stamps fetches; a removal supersedes them
    private var lastStarted: Date?
    private let alerts = GeminiAlertTracker()
    private(set) var isBackgroundMode = false
    private(set) var menuBarScope: String = TrackerPreference.agyMenuBarScope()

    func setMenuBarScope(_ scope: String) {
        guard scope != menuBarScope else { return }
        menuBarScope = scope
        icon = MenuBarIcon.image(
            for: activeAccount?.pillStates(scope: menuBarScope) ?? [])
    }

    private struct FetchResult {
        let accounts: [Account]
        let stale: Bool
        let error: String
        let disabled: Bool
        let switcher: String
        let switcherSource: String
    }

    init() {
        // The timer stands still while the Mac sleeps.
        wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification, object: nil, queue: .main
        ) { [weak self] _ in
            Task { @MainActor in self?.refresh() }
        }
        if trackingEnabled {
            refresh()
            startTimer()
        }
    }

    deinit {
        if let wakeObserver {
            NSWorkspace.shared.notificationCenter.removeObserver(wakeObserver)
        }
    }

    private var currentInterval: TimeInterval {
        isBackgroundMode ? Self.backgroundInterval : Self.refreshInterval
    }

    private func startTimer() {
        timer?.invalidate()
        let interval = currentInterval
        timer = Timer.scheduledTimer(withTimeInterval: interval,
                                     repeats: true) { [weak self] _ in
            Task { @MainActor in self?.refresh() }
        }
        timer?.tolerance = interval / 10
    }

    func setBackgroundMode(_ background: Bool) {
        guard background != isBackgroundMode else { return }
        isBackgroundMode = background
        if trackingEnabled, !envDisabled {
            startTimer()
        }
    }

    func setEnabled(_ enabled: Bool) {
        guard enabled != trackingEnabled else { return }
        trackingEnabled = enabled
        if enabled {
            if !envDisabled {
                startTimer()
                refresh()
            }
        } else {
            timer?.invalidate()
            timer = nil
            generation += 1
            isRefreshing = false
            isStale = false
            lastError = nil
            switchError = nil
            removeError = nil
            accounts = []
            icon = MenuBarIcon.image(for: [])
        }
    }

    func refresh(ifOlderThan maxAge: TimeInterval = 0) {
        guard trackingEnabled, !envDisabled else { return }
        if maxAge > 0, let last = lastStarted,
           Date().timeIntervalSince(last) < maxAge { return }
        lastStarted = Date()
        isRefreshing = true
        generation += 1
        let current = generation
        Task.detached(priority: .utility) {
            let fetched = Self.fetchResult()
            await MainActor.run { [weak self] in
                guard let self, current == self.generation else { return }
                self.isRefreshing = false
                self.hasFetched = true
                self.lastRefresh = Date()
                guard let fetched else {
                    self.isStale = !self.accounts.isEmpty
                    self.lastError = "Could not read the Gemini accounts"
                    return
                }
                if fetched.disabled {
                    self.envDisabled = true
                    self.timer?.invalidate()
                    self.timer = nil
                    self.isStale = false
                    self.lastError = nil
                    if !self.accounts.isEmpty {
                        self.accounts = []
                        self.icon = MenuBarIcon.image(for: [])
                    }
                    return
                }
                if fetched.accounts != self.accounts {
                    self.accounts = fetched.accounts
                    self.icon = MenuBarIcon.image(
                        for: self.activeAccount?.pillStates(scope: self.menuBarScope) ?? [])
                }
                self.isStale = fetched.stale
                self.lastError = fetched.error.isEmpty ? nil : fetched.error
                self.switcherPath = fetched.switcher
                self.switcherSource = fetched.switcherSource
                for alert in self.alerts.check(self.accounts) {
                    UsageStore.notify(title: alert.title, body: alert.body)
                }
            }
        }
    }

    /// Activate a switchable AGY card via the configured companion switcher.
    /// Optimistic: ACTIVE moves now; the refresh afterwards is the truth.
    func switchTo(_ email: String) {
        guard !switchInFlight,
              let target = accounts.first(where: { $0.email == email }),
              !target.active, target.switchable else { return }
        switchError = nil
        switchInFlight = true
        accounts = accounts.map { acct in
            var copy = acct
            copy.active = (copy.email == email)
            return copy
        }
        icon = MenuBarIcon.image(
            for: activeAccount?.pillStates(scope: menuBarScope) ?? [])
        generation += 1
        isRefreshing = false
        Task.detached(priority: .userInitiated) {
            let failure = Self.runSwitch(email)
            await MainActor.run { [weak self] in
                guard let self else { return }
                self.switchInFlight = false
                if let failure { self.switchError = "Switch failed: \(failure)" }
                self.refresh()
            }
        }
    }

    /// Remove a remembered (signed-out) AGY card. Optimistic: the card
    /// disappears now; the refresh afterwards is the truth.
    func remove(_ email: String) {
        guard let target = accounts.first(where: { $0.email == email }),
              !target.active else { return }
        removeError = nil
        accounts.removeAll { $0.email == email }
        generation += 1
        isRefreshing = false
        Task.detached(priority: .userInitiated) {
            let failure = AccountRemoval.remove(provider: "agy",
                                                identifier: email)
            await MainActor.run { [weak self] in
                if let failure { self?.removeError = "Remove failed: \(failure)" }
                self?.refresh()
            }
        }
    }

    /// Persist or clear the user-selected switcher executable in
    /// `<cache>/agy-switcher.json` so Python (`core/agy.py`) resolves it on
    /// macOS and CLI alike without leaking policy into Swift.
    func saveSwitcherPath(_ path: String?) {
        let url = Launcher.cacheFile("agy-switcher.json")
        let fm = FileManager.default
        if let path, !path.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            try? fm.createDirectory(at: url.deletingLastPathComponent(),
                                    withIntermediateDirectories: true)
            if let data = try? JSONSerialization.data(
                withJSONObject: ["path": path], options: [.sortedKeys]) {
                try? data.write(to: url, options: .atomic)
            }
        } else {
            try? fm.removeItem(at: url)
        }
        switchError = nil
        refresh()
    }

    /// nil = helper unavailable (missing checkout, bad JSON); keep the
    /// last-good list rather than blanking the tab on a hiccup.
    nonisolated private static func fetchResult() -> FetchResult? {
        guard let raw = Launcher.json(["--agy", "--json"]) else { return nil }
        if raw["disabled"] as? Bool == true {
            return FetchResult(accounts: [], stale: false, error: "",
                               disabled: true, switcher: "", switcherSource: "")
        }
        guard let rows = raw["accounts"] as? [[String: Any]] else { return nil }
        let accounts = rows.enumerated().map { index, row in
            let metrics = (row["metrics"] as? [[String: Any]] ?? []).map {
                metric in
                Metric(key: metric["key"] as? String ?? "?",
                       label: metric["label"] as? String ?? "?",
                       pct: (metric["pct"] as? NSNumber)?.doubleValue ?? 0,
                       resetsAt: metric["resetsAt"] as? String ?? "",
                       countdown: "",
                       detail: metric["detail"] as? String ?? "")
            }
            var account = Account(
                number: index + 1,
                email: row["email"] as? String ?? "?",
                active: row["active"] as? Bool ?? false,
                ok: (row["status"] as? String ?? "") == "ok",
                status: row["status"] as? String ?? "",
                metrics: metrics,
                fetchedAt: TimeRemaining.parseISO(
                    row["updatedAt"] as? String ?? ""))
            account.provider = "agy"
            account.plan = row["plan"] as? String ?? ""
            account.stateTextOverride = row["stateText"] as? String ?? ""
            account.savedResetsText = row["savedResetsText"] as? String ?? ""
            account.switchable = row["switchable"] as? Bool ?? false
            return account
        }
        let stale = raw["stale"] as? Bool ?? false
        let error = raw["error"] as? String ?? ""
        let switcher = raw["switcher"] as? String ?? ""
        let switcherSource = raw["switcherSource"] as? String ?? ""
        return FetchResult(accounts: accounts, stale: stale, error: error,
                           disabled: false, switcher: switcher,
                           switcherSource: switcherSource)
    }

    nonisolated private static func runSwitch(_ email: String) -> String? {
        guard let raw = Launcher.json(["--switch-agy", email]) else {
            return "could not run switcher helper"
        }
        if raw["ok"] as? Bool == true { return nil }
        let msg = (raw["error"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return msg.isEmpty ? "switch failed" : msg
    }
}
