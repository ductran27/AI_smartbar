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

    private var lastStarted: Date?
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
        generation += 1
        let current = generation
        Task.detached(priority: .userInitiated) {
            let parsed = Self.run(["--warmup-now"])
            await MainActor.run { [weak self] in
                guard let self else { return }
                self.isRunningNow = false
                if current == self.generation, let parsed {
                    self.apply(parsed)
                }
                onComplete()
            }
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
        guard let raw = Launcher.json(args) else { return nil }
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
