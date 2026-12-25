// Plan badges: Account.identity -> "20x" / "5x" / "Pro" / "Free", computed by Python
// (`ai-smartbar --plans --json`). ONE SHARED ANSWER, NOT A SWIFT PORT:
// Swift renders the labels verbatim and maps nothing — the tier strings
// and the kill switch live entirely in core/plan.py (a disabled helper
// prints {}, which blanks every badge here too).
import Foundation

@MainActor
final class PlanStatus: ObservableObject {
    @Published private(set) var plans: [String: String] = [:]

    /// Plans change ~never (a tier change requires a fresh login), so a
    /// slow cadence is deliberate. Pinned by tests/test_plan.py.
    static let refreshInterval: TimeInterval = 900

    private var timer: Timer?
    private var lastLogins: [String]?
    private var trackingEnabled: Bool =
        TrackerPreference.isEnabled(TrackerPreference.trackClaudeKey)

    init() {
        if trackingEnabled {
            startTimer()
            refresh()
        }
    }

    private func startTimer() {
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: Self.refreshInterval,
                                     repeats: true) { [weak self] _ in
            Task { @MainActor in self?.refresh() }
        }
        timer?.tolerance = Self.refreshInterval / 10   // lets macOS coalesce wakeups
    }

    func setEnabled(_ enabled: Bool) {
        guard enabled != trackingEnabled else { return }
        trackingEnabled = enabled
        if enabled {
            startTimer()
            refresh()
        } else {
            timer?.invalidate()
            timer = nil
            if !plans.isEmpty { plans = [:] }
        }
    }

    /// Read the badges again when a login was added, stored or made active.
    func update(from snapshot: Snapshot) {
        let logins = snapshot.accounts.map {
            "\($0.number)|\($0.identity)|\($0.active)|\($0.status == "capturing")"
        }
        defer { lastLogins = logins }
        if let lastLogins, lastLogins != logins { refresh() }
    }

    func refresh() {
        guard trackingEnabled else { return }
        Task.detached(priority: .utility) {
            let fetched = Self.fetchPlans()
            await MainActor.run { [weak self] in
                guard let self, self.trackingEnabled, let fetched else { return }
                if fetched != self.plans { self.plans = fetched }
            }
        }
    }

    /// nil = helper unavailable (missing checkout, bad JSON); keep the
    /// last-good map rather than blanking every badge on a hiccup.
    nonisolated private static func fetchPlans() -> [String: String]? {
        Launcher.json(["--plans", "--json"])?["plans"] as? [String: String]
    }
}
