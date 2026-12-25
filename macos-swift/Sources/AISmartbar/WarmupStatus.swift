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
    /// False when the agent that runs the scheduled pings is not installed.
    @Published private(set) var scheduled = true
    @Published private(set) var isRunningNow = false
    @Published private(set) var hasLoaded = false
    /// Outcome of the last manual warmup; see NowResult.
    @Published private(set) var nowResult: NowResult?

    private var lastStarted: Date?
    private var nowResultClear: Task<Void, Never>?
    private var generation = 0

    /// Runs the launcher with these arguments and time limit; its JSON or nil.
    typealias Launch = @Sendable ([String], TimeInterval) -> [String: Any]?
    private let launch: Launch
    /// Setting changes and status reads run one after another, so the last
    /// click is the one that stays and a read never shows an older state.
    private let settings = DispatchQueue(label: "ai-smartbar.warmup-settings",
                                         qos: .userInitiated)
    /// Longest a manual run may take: one ping can last two minutes, and
    /// there is one per idle account.
    nonisolated private static let warmNowTimeout: TimeInterval = 1800

    init(launch: @escaping Launch = { Launcher.json($0, timeout: $1) }) {
        self.launch = launch
    }

    private struct SnapshotData {
        let paused: Bool
        let quiet: String
        let agyMode: String
        let attemptsToday: Int
        let lastPingAt: Date?
        let summary: String
        let scheduled: Bool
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
        send(["--warmup-status"])
    }

    private func send(_ args: [String]) {
        generation += 1
        let current = generation
        settings.async { [launch] in
            let parsed = launch(args, Launcher.timeoutSeconds).flatMap(Self.parse)
            Task { @MainActor [weak self] in
                guard let self, current == self.generation, let parsed else { return }
                self.apply(parsed)
            }
        }
    }

    func setPaused(_ next: Bool) {
        paused = next
        summary = next ? "Paused" : "Active"
        send(["--warmup-paused", next ? "on" : "off"])
    }

    func setQuiet(_ spec: String) {
        quiet = spec
        send(["--warmup-quiet", spec.isEmpty ? "off" : spec])
    }

    func setAgyMode(_ mode: String) {
        agyMode = mode
        send(["--warmup-agy", mode])
    }

    func warmNow(onComplete: @escaping () -> Void = {}) {
        guard !isRunningNow else { return }
        isRunningNow = true
        showNowResult(nil)
        generation += 1
        let current = generation
        Task.detached(priority: .userInitiated) { [launch] in
            let raw = launch(["--warmup-now"], Self.warmNowTimeout)
            let parsed = raw.flatMap(Self.parse)
            let result = Self.nowResult(raw)
            await MainActor.run { [weak self] in
                guard let self else { return }
                self.isRunningNow = false
                if current == self.generation, let parsed {
                    self.apply(parsed)
                }
                self.showNowResult(result)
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

    /// The outcome of `--warmup-now` from its JSON, nil when it did not run.
    nonisolated static func nowResult(_ raw: [String: Any]?) -> NowResult {
        guard let raw else {
            return NowResult(text: "Couldn't start warmup", failed: true)
        }
        if raw["busy"] as? Bool == true {
            return NowResult(text: "Warmup already running", failed: false)
        }
        guard raw["ok"] as? Bool == true else {
            return NowResult(text: "Some windows didn't warm up — see warmup.log",
                             failed: true)
        }
        // Why an idle window was left alone, as the runner words it.
        let held = raw["held"] as? String ?? ""
        switch (raw["sent"] as? NSNumber)?.intValue ?? 0 {
        case 0 where !held.isEmpty:
            return NowResult(text: held.prefix(1).uppercased() + held.dropFirst(),
                             failed: true)
        case 0: return NowResult(text: "No idle windows to warm up", failed: false)
        case 1: return NowResult(text: "Warmed up 1 idle window", failed: false)
        case let sent:
            return NowResult(text: "Warmed up \(sent) idle windows", failed: false)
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
        scheduled = data.scheduled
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
            summary: summary,
            scheduled: raw["scheduled"] as? Bool ?? true
        )
    }
}
