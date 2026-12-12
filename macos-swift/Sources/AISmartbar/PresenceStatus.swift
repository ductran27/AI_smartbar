// How many devices are on each account right now. Reads the JSON file that
// smartbar/presence_runner.py leaves behind, and spawns that runner on a
// timer — deliberately NOT a Swift port of it: presence is git plumbing
// (ls-remote, an atomic ref replace, clock-skew rules), and a second
// implementation of that in another language is a second thing to get
// wrong. Same arrangement as UpdateStatus + update_runner.py.
//
// The state file is keyed by Account.identity rather than the hash that
// goes on the wire, which is what keeps this side to a dictionary lookup.
import AppKit
import Foundation

@MainActor
final class PresenceStatus: ObservableObject {
    /// Account.identity -> devices currently on that account. Empty when the remote
    /// has never been read: an absent badge is honest, "(1)" would not be.
    @Published private(set) var counts: [String: Int] = [:]

    private var beatTimer: Timer?
    private var activationObserver: NSObjectProtocol?
    private var terminateObserver: NSObjectProtocol?
    private var lastSnapshot: Snapshot?
    private var hasAnnounced = false
    private var trackingEnabled: Bool =
        TrackerPreference.isEnabled(TrackerPreference.trackClaudeKey)

    // nonisolated: leave() runs off the main actor (it is called from the
    // terminate notification and must not hop actors on the way out), and
    // these only read the process environment.
    nonisolated private static let defaultInterval: TimeInterval = 300

    nonisolated private static var interval: TimeInterval {
        let raw = ProcessInfo.processInfo.environment["SMARTBAR_PRESENCE_INTERVAL"] ?? ""
        guard let value = Double(raw), value.isFinite else { return defaultInterval }
        return max(60, value)
    }

    /// Mirror of core/presence.ttl(): three missed beats by default, an
    /// explicit SMARTBAR_PRESENCE_TTL floored at two LOCAL intervals, and
    /// everything floored at three DEFAULT intervals — the window judges
    /// OTHER devices' cadence, which this device's config says nothing
    /// about (a 60s local interval must not declare every 300s device
    /// dead). tests/test_presence.py pins the two languages together.
    nonisolated private static var ttl: TimeInterval {
        let beat = interval
        let floorWindow = 3 * defaultInterval
        let raw = ProcessInfo.processInfo.environment["SMARTBAR_PRESENCE_TTL"] ?? ""
        guard let explicit = Double(raw), explicit.isFinite else {
            return max(3 * beat, floorWindow)
        }
        return max(2 * beat, max(floorWindow, explicit))
    }

    /// Mirror of core/presence.enabled() — SMARTBAR_PRESENCE=off is the
    /// kill switch for every remote write this app can make.
    nonisolated private static var isEnabled: Bool {
        let raw = ProcessInfo.processInfo.environment["SMARTBAR_PRESENCE"] ?? ""
        let value = raw.trimmingCharacters(in: .whitespaces).lowercased()
        // Same falsy spellings as core/presence.enabled().
        return !["off", "0", "false", "no"].contains(value)
    }

    init() {
        reload()
        guard Self.isEnabled else { return }
        if trackingEnabled {
            startTimer()
        }
        activationObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didBecomeActiveNotification,
            object: nil, queue: .main
        ) { [weak self] _ in
            Task { @MainActor in self?.reload() }
        }
        // Quitting withdraws this device, so the others stop counting it
        // straight away instead of waiting out the whole TTL.
        terminateObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.willTerminateNotification,
            object: nil, queue: .main
        ) { [weak self] _ in
            self?.leave()
        }
    }

    private func startTimer() {
        beatTimer?.invalidate()
        // Only a beat rewrites the state file, and each beat re-reads it as
        // its runner exits — so the beat timer alone keeps the counts
        // current (and ages them out). Opening the popover re-reads too.
        let timer = Timer.scheduledTimer(withTimeInterval: Self.interval,
                                         repeats: true) { [weak self] _ in
            Task { @MainActor in self?.beat() }
        }
        timer.tolerance = 30
        self.beatTimer = timer
    }

    func setEnabled(_ enabled: Bool) {
        guard enabled != trackingEnabled else { return }
        trackingEnabled = enabled
        if enabled {
            guard Self.isEnabled else { return }
            startTimer()
            reload()
            if lastSnapshot != nil { beat() }
        } else {
            beatTimer?.invalidate()
            beatTimer = nil
            hasAnnounced = false
            lastSnapshot = nil
            if !counts.isEmpty { counts = [:] }
        }
    }

    deinit {
        beatTimer?.invalidate()
        for observer in [activationObserver, terminateObserver] {
            if let observer { NotificationCenter.default.removeObserver(observer) }
        }
    }

    private static var stateURL: URL { Launcher.cacheFile("presence-state.json") }

    func reload() {
        // Opting out hides the badges at once rather than leaving whatever
        // the last beat wrote on screen for ever.
        guard Self.isEnabled, trackingEnabled else {
            if !counts.isEmpty { counts = [:] }
            return
        }
        guard let data = try? Data(contentsOf: Self.stateURL),
              let raw = (try? JSONSerialization.jsonObject(with: data))
                  as? [String: Any]
        else { return }
        // Mirror of presence_client.counts(): the file may be left over
        // from a session that ended yesterday, and it keeps sitting there
        // if beats stop happening at all. Counts older than the window are
        // not an answer.
        let checked = raw["checkedAt"] as? Double ?? 0
        let window = Self.ttl
        guard checked > 0, Date().timeIntervalSince1970 - checked <= window else {
            if !counts.isEmpty { counts = [:] }
            return
        }
        var fresh: [String: Int] = [:]
        for (identity, value) in raw["counts"] as? [String: Any] ?? [:] {
            if let number = value as? Int, number > 0 { fresh[identity] = number }
        }
        // @Published fires on every assignment: only write when it moved,
        // or every card would re-render on a minute timer for nothing.
        if fresh != counts { counts = fresh }
    }

    /// Remember what the store last saw, so a beat can hand the runner the
    /// account list instead of making it run cswap again. The first real
    /// snapshot also triggers the first beat: a device that just started
    /// should appear to the others now, not in five minutes.
    func update(from snapshot: Snapshot?) {
        lastSnapshot = snapshot
        guard !hasAnnounced, snapshot != nil, Self.isEnabled, trackingEnabled else { return }
        hasAnnounced = true
        beat()
    }

    func beat() {
        guard Self.isEnabled, trackingEnabled else { return }
        let active = lastSnapshot?.activeAccount?.identity ?? ""
        let identities = lastSnapshot?.accounts.map { $0.identity } ?? []
        let payload: [String: Any] = ["active": active, "accounts": identities]
        guard let body = try? JSONSerialization.data(withJSONObject: payload)
        else { return }
        Task.detached(priority: .utility) {
            // The runner writes its state file as it finishes: show what it
            // found the moment it exits, however long the round trip took.
            Self.spawn(["--presence-beat"], stdin: body) {
                Task { @MainActor in self.reload() }
            }
        }
    }

    /// Withdraw on quit so the other devices stop counting this one at once.
    nonisolated func leave() {
        guard Self.isEnabled,
              TrackerPreference.isEnabled(TrackerPreference.trackClaudeKey) else { return }
        Self.spawn(["--presence-leave"], stdin: Data())
    }

    /// Fire and forget. Presence must never be able to stall the UI, so
    /// nothing here is waited on and every failure is silent. `onExit` runs
    /// (off the main thread) when the runner ends.
    nonisolated private static func spawn(_ arguments: [String], stdin: Data,
                                          onExit: (@Sendable () -> Void)? = nil) {
        guard let process = Launcher.process(arguments) else { return }
        if let onExit { process.terminationHandler = { _ in onExit() } }
        let input = Pipe()
        process.standardInput = input
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        guard (try? process.run()) != nil else { return }
        try? input.fileHandleForWriting.write(contentsOf: stdin)
        try? input.fileHandleForWriting.close()
    }
}
