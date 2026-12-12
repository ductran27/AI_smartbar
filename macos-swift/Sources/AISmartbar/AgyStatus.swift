// Antigravity CLI (agy) accounts for the AGY tab, computed by Python
// (`ai-smartbar --agy --json`). ONE SHARED ANSWER, NOT A SWIFT PORT:
// the helper's JSON is final display data — bar labels, percentages, state
// wording — and Swift only decodes it. Every mapping and CLI invocation lives
// in core/agy.py (a disabled or absent helper prints an empty list, which
// hides the tab here too).
import Foundation

@MainActor
final class AgyStatus: ObservableObject {
    @Published private(set) var accounts: [Account] = []
    @Published var removeError: String?  // sticky until the next attempt

    /// Network-backed CLI poll, so stay conservative; the popover also
    /// refreshes on open (throttled by ifOlderThan). Pinned by tests/test_agy.py.
    static let refreshInterval: TimeInterval = 180

    private var timer: Timer?
    private var generation = 0  // stamps fetches; a removal supersedes them
    private var lastStarted: Date?

    init() {
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: Self.refreshInterval,
                                     repeats: true) { [weak self] _ in
            Task { @MainActor in self?.refresh() }
        }
        timer?.tolerance = Self.refreshInterval / 10
    }

    func refresh(ifOlderThan maxAge: TimeInterval = 0) {
        if maxAge > 0, let last = lastStarted,
           Date().timeIntervalSince(last) < maxAge { return }
        lastStarted = Date()
        generation += 1
        let current = generation
        Task.detached(priority: .utility) {
            let fetched = Self.fetchAccounts()
            await MainActor.run { [weak self] in
                guard let self, let fetched,
                      current == self.generation else { return }
                if fetched != self.accounts { self.accounts = fetched }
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
        Task.detached(priority: .userInitiated) {
            let failure = AccountRemoval.remove(provider: "agy",
                                                identifier: email)
            await MainActor.run { [weak self] in
                if let failure { self?.removeError = "Remove failed: \(failure)" }
                self?.refresh()
            }
        }
    }

    /// nil = helper unavailable (missing checkout, bad JSON); keep the
    /// last-good list rather than blanking the tab on a hiccup.
    nonisolated private static func fetchAccounts() -> [Account]? {
        guard let raw = Launcher.json(["--agy", "--json"]),
              let rows = raw["accounts"] as? [[String: Any]]
        else { return nil }
        return rows.enumerated().map { index, row in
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
            return account
        }
    }
}
