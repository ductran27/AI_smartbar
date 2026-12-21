// Warmup status & controls backed by Python (`ai-smartbar --warmup-status`,
// `--warmup-paused`, `--warmup-quiet`, `--warmup-agy`, `--warmup-now`).
// Non-observed at the App level so updates never re-render MenuBarExtra.
import Foundation

@MainActor
final class WarmupStatus: ObservableObject {
    @Published private(set) var paused = false
    @Published private(set) var quiet = ""
    @Published private(set) var agyMode = "on"
    @Published private(set) var attemptsToday = 0
    @Published private(set) var lastPingAt: Date?
    @Published private(set) var summary = "Active"
    @Published private(set) var isRunningNow = false
    @Published private(set) var hasLoaded = false
    /// Outcome of the last manual warmup; see NowResult.
    @Published private(set) var nowResult: NowResult?

    private var lastStarted: Date?
    private var nowResultClear: Task<Void, Never>?
    private var generation = 0

    private struct SnapshotData {
        let paused: Bool
        let quiet: String
        let agyMode: String
        let attemptsToday: Int
        let lastPingAt: Date?
        let summary: String
    }

    var menuSummary: String {
        if isRunningNow { return "Warming idle windows…" }
        if !hasLoaded { return "Auto-warmup" }
        guard let last = lastPingAt else { return summary }
        let mins = max(0, Int(Date().timeIntervalSince(last) / 60))
        let age: String
        if mins < 1 {
            age = "just now"
        } else if mins < 60 {
            age = "\(mins)m ago"
        } else {
            age = "\(mins / 60)h ago"
        }
        return "\(summary) · last \(age)"
    }

    func refresh(ifOlderThan maxAge: TimeInterval = 0) {
        if maxAge > 0, let last = lastStarted,
           Date().timeIntervalSince(last) < maxAge { return }
        lastStarted = Date()
        generation += 1
        let current = generation
        Task.detached(priority: .utility) {
            let parsed = Self.run(["--warmup-status"])
            await MainActor.run { [weak self] in
                guard let self, current == self.generation, let parsed else { return }
                self.apply(parsed)
            }
        }
    }

    func setPaused(_ next: Bool) {
        paused = next
        summary = next ? "Paused" : "Active"
        generation += 1
        let current = generation
        let flag = next ? "on" : "off"
        Task.detached(priority: .userInitiated) {
            let parsed = Self.run(["--warmup-paused", flag])
            await MainActor.run { [weak self] in
                guard let self, current == self.generation, let parsed else { return }
                self.apply(parsed)
            }
        }
    }

    func setQuiet(_ spec: String) {
        quiet = spec
        generation += 1
        let current = generation
        let arg = spec.isEmpty ? "off" : spec
        Task.detached(priority: .userInitiated) {
            let parsed = Self.run(["--warmup-quiet", arg])
            await MainActor.run { [weak self] in
                guard let self, current == self.generation, let parsed else { return }
                self.apply(parsed)
            }
        }
    }

    func setAgyMode(_ mode: String) {
        agyMode = mode
        generation += 1
        let current = generation
        Task.detached(priority: .userInitiated) {
            let parsed = Self.run(["--warmup-agy", mode])
            await MainActor.run { [weak self] in
                guard let self, current == self.generation, let parsed else { return }
                self.apply(parsed)
            }
        }
    }

    func warmNow(onComplete: @escaping () -> Void = {}) {
        guard !isRunningNow else { return }
        isRunningNow = true
        showNowResult(nil)
        // Pings counted today before the run, so the outcome can say how
        // many this run sent. nil until the first status read.
        let attemptsBefore = hasLoaded ? attemptsToday : nil
        generation += 1
        let current = generation
        Task.detached(priority: .userInitiated) {
            let raw = Launcher.json(["--warmup-now"])
            let parsed = raw.flatMap(Self.parse)
            let ok = raw?["ok"] as? Bool == true
            await MainActor.run { [weak self] in
                guard let self else { return }
                self.isRunningNow = false
                if current == self.generation, let parsed {
                    self.apply(parsed)
                }
                self.showNowResult(Self.nowResult(
                    ran: parsed != nil, ok: ok,
                    before: attemptsBefore, after: parsed?.attemptsToday))
                onComplete()
            }
        }
    }

    /// The outcome of the last "Warm up idle windows now". The button lives
    /// in a menu that closes on click, so the popover shows this instead. A
    /// success clears itself after a few seconds; a failure stays until the
    /// popover closes, like the card actions' errors.
    struct NowResult: Equatable {
        let text: String
        let failed: Bool
    }

    private func showNowResult(_ result: NowResult?) {
        nowResultClear?.cancel()
        nowResult = result
        guard let result, !result.failed else { return }
        nowResultClear = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 6_000_000_000)
            guard !Task.isCancelled else { return }
            self?.nowResult = nil
        }
    }

    func dismissFailedNowResult() {
        if nowResult?.failed == true { showNowResult(nil) }
    }

    nonisolated static func nowResult(ran: Bool, ok: Bool,
                                      before: Int?, after: Int?) -> NowResult {
        guard ran else {
            return NowResult(text: "Couldn't start warmup", failed: true)
        }
        guard ok else {
            return NowResult(text: "Some windows didn't warm up — see warmup.log",
                             failed: true)
        }
        // A run across midnight resets the day's count; then `after` alone
        // is this run's pings.
        guard let before, let after else {
            return NowResult(text: "Warmed up idle windows", failed: false)
        }
        let sent = after >= before ? after - before : after
        switch sent {
        case 0: return NowResult(text: "No idle windows to warm up", failed: false)
        case 1: return NowResult(text: "Warmed up 1 idle window", failed: false)
        default: return NowResult(text: "Warmed up \(sent) idle windows", failed: false)
        }
    }

    private func apply(_ data: SnapshotData) {
        hasLoaded = true
        paused = data.paused
        quiet = data.quiet
        agyMode = data.agyMode
        attemptsToday = data.attemptsToday
        lastPingAt = data.lastPingAt
        summary = data.summary
    }

    nonisolated private static func run(_ args: [String]) -> SnapshotData? {
        Launcher.json(args).flatMap(parse)
    }

    nonisolated private static func parse(_ raw: [String: Any]) -> SnapshotData? {
        let paused = raw["paused"] as? Bool ?? false
        let quiet = raw["quiet"] as? String ?? ""
        let agyMode = raw["agy"] as? String ?? "on"
        let attemptsToday = (raw["attemptsToday"] as? NSNumber)?.intValue ?? 0
        let lastPingAt: Date?
        if let ts = (raw["lastPingAt"] as? NSNumber)?.doubleValue {
            lastPingAt = Date(timeIntervalSince1970: ts)
        } else {
            lastPingAt = nil
        }
        let summary = raw["summary"] as? String ?? (paused ? "Paused" : "Active")
        return SnapshotData(
            paused: paused,
            quiet: quiet,
            agyMode: agyMode,
            attemptsToday: attemptsToday,
            lastPingAt: lastPingAt,
            summary: summary
        )
    }
}
