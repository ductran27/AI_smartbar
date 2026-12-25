// OpenAI/ChatGPT accounts for the OpenAI tab, computed by Python
// (`ai-smartbar --openai --json`). ONE SHARED ANSWER, NOT A SWIFT PORT:
// the helper's JSON is final display data — plan badges, bar labels, state
// wording — and Swift only decodes it. Every mapping and every local data
// source lives in core/codex.py (a disabled helper prints an empty list,
// which hides the tab here too).
import AppKit
import Foundation

/// The "Tibo reset" line above the OpenAI cards — display text from
/// core/reset_forecast.py, decoded as is.
struct ResetForecast: Equatable {
    let text: String
    let confidence: String
    let detail: String
    let url: URL?
}

@MainActor
final class OpenAIStatus: ObservableObject {
    @Published private(set) var accounts: [Account] = []
    @Published private(set) var forecast: ResetForecast?
    @Published private(set) var icon: NSImage = MenuBarIcon.image(for: [])
    @Published private(set) var isRefreshing = false
    @Published private(set) var hasFetched = false
    /// The last read failed, and `accounts` are from the one before it.
    @Published private(set) var isStale = false
    @Published private(set) var lastError: String?
    @Published private(set) var lastRefresh: Date?   // last read that worked
    @Published private(set) var envDisabled = false
    @Published private(set) var trackingEnabled: Bool =
        TrackerPreference.isEnabled(TrackerPreference.trackOpenAIKey)
    @Published var removeError: String?  // sticky until the next attempt

    /// These numbers move only while Codex is actually being used, so a
    /// couple of minutes of lag is invisible; the popover also refreshes
    /// on open. Pinned by tests/test_codex.py.
    static let refreshInterval: TimeInterval = 120
    /// Relaxed cadence when another provider owns the status bar.
    static let backgroundInterval: TimeInterval = 360

    var activeAccount: Account? { accounts.first(where: { $0.active }) }

    var accessibilitySummary: String {
        guard let account = activeAccount else {
            return hasFetched ? "AI smartbar (OpenAI): no data"
                              : "AI smartbar (OpenAI): loading"
        }
        return "AI smartbar (OpenAI): \(account.summary)"
    }

    var tooltipSummary: String {
        guard let account = activeAccount else {
            return hasFetched ? "AI smartbar (OpenAI): no data"
                              : "AI smartbar (OpenAI): loading"
        }
        return account.tooltip()
    }

    func menuBarText(mode: String, source: String) -> String {
        activeAccount?.menuBarLabel(mode: mode, source: source) ?? ""
    }

    func menuBarStatus(source: String) -> Status? {
        activeAccount?.menuBarLabelStatus(source: source)
    }

    private var timer: Timer?
    private var wakeObserver: NSObjectProtocol?
    private var generation = 0  // stamps fetches; a removal supersedes them
    private var lastStarted: Date?
    private let alerts = OpenAIAlertTracker()
    private(set) var isBackgroundMode = false

    private struct FetchResult {
        let accounts: [Account]
        var forecast: ResetForecast?
        let disabled: Bool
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
        timer?.tolerance = interval / 10   // lets macOS coalesce wakeups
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
            removeError = nil
            accounts = []
            forecast = nil
            icon = MenuBarIcon.image(for: [])
        }
    }

    /// `ifOlderThan` lets the popover-open path skip a spawn when a fetch
    /// just ran; timers and removals pass nothing. `fresh` (the Refresh
    /// button) asks Codex now instead of taking an answer of the last minutes.
    func refresh(ifOlderThan maxAge: TimeInterval = 0, fresh: Bool = false) {
        guard trackingEnabled, !envDisabled else { return }
        if maxAge > 0, let last = lastStarted,
           Date().timeIntervalSince(last) < maxAge { return }
        lastStarted = Date()
        isRefreshing = true
        generation += 1
        let current = generation
        Task.detached(priority: .utility) {
            let fetched = Self.fetchResult(fresh: fresh)
            await MainActor.run { [weak self] in
                guard let self, current == self.generation else { return }
                self.isRefreshing = false
                self.hasFetched = true
                guard let fetched else {
                    self.isStale = !self.accounts.isEmpty
                    self.lastError = "Could not read the OpenAI accounts"
                    return
                }
                self.isStale = false
                self.lastError = nil
                self.lastRefresh = Date()
                if fetched.disabled {
                    self.envDisabled = true
                    self.timer?.invalidate()
                    self.timer = nil
                    self.forecast = nil
                    if !self.accounts.isEmpty {
                        self.accounts = []
                        self.icon = MenuBarIcon.image(for: [])
                    }
                    return
                }
                if fetched.forecast != self.forecast {
                    self.forecast = fetched.forecast
                }
                if fetched.accounts != self.accounts {
                    self.accounts = fetched.accounts
                    self.icon = MenuBarIcon.image(
                        for: self.activeAccount?.pillStates ?? [])
                }
                for alert in self.alerts.check(self.accounts) {
                    UsageStore.notify(title: alert.title, body: alert.body)
                }
            }
        }
    }

    /// Remove a remembered (signed-out) ChatGPT card. Optimistic: the card
    /// disappears now; the refresh afterwards is the truth. The guard
    /// mirrors core's — the live login would just be re-registered by the
    /// next sync, so it is never removable.
    func remove(_ email: String) {
        guard let target = accounts.first(where: { $0.email == email }),
              !target.active else { return }
        removeError = nil
        accounts.removeAll { $0.email == email }
        generation += 1  // any in-flight pre-removal list is now stale
        Task.detached(priority: .userInitiated) {
            let failure = AccountRemoval.remove(provider: "openai",
                                                identifier: email)
            await MainActor.run { [weak self] in
                if let failure { self?.removeError = "Remove failed: \(failure)" }
                self?.refresh()
            }
        }
    }

    /// nil = helper unavailable (missing checkout, bad JSON); keep the
    /// last-good list rather than blanking the tab on a hiccup.
    nonisolated private static func fetchResult(fresh: Bool) -> FetchResult? {
        // One shared answer via the shared Launcher (was ~25 lines of
        // inlined Process setup — see Launcher.swift).
        guard let raw = Launcher.json(
            ["--openai", "--json"] + (fresh ? ["--fresh"] : [])) else { return nil }
        if raw["disabled"] as? Bool == true {
            return FetchResult(accounts: [], disabled: true)
        }
        guard let rows = raw["accounts"] as? [[String: Any]] else { return nil }
        let accounts = rows.enumerated().map { index, row in
            let metrics = (row["metrics"] as? [[String: Any]] ?? []).map {
                metric in
                Metric(key: metric["key"] as? String ?? "?",
                       label: metric["label"] as? String ?? "?",
                       pct: (metric["pct"] as? NSNumber)?.doubleValue ?? 0,
                       resetsAt: metric["resetsAt"] as? String ?? "",
                       countdown: "")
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
            account.provider = "openai"
            account.plan = row["plan"] as? String ?? ""
            account.stateTextOverride = row["stateText"] as? String ?? ""
            account.savedResetsText = row["savedResetsText"] as? String ?? ""
            return account
        }
        return FetchResult(accounts: accounts,
                           forecast: forecast(raw["forecast"]),
                           disabled: false)
    }

    nonisolated private static func forecast(_ value: Any?) -> ResetForecast? {
        guard let row = value as? [String: Any],
              let text = row["text"] as? String, !text.isEmpty else { return nil }
        return ResetForecast(text: text,
                             confidence: row["confidence"] as? String ?? "",
                             detail: row["detail"] as? String ?? "",
                             url: URL(string: row["url"] as? String ?? ""))
    }
}
