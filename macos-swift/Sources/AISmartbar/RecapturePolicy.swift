// Decides when to run `cswap add`: register a login that has no slot, or
// store the live login again when the active slot's copy died.
// Mirror of smartbar/core/recapture.py, which says why nothing else does.
import Foundation

struct RecapturePolicy {
    enum Action: Equatable { case register, heal }

    /// Seconds to wait after the 1st, 2nd, 3rd... attempt for one login.
    static let retryAfter: [TimeInterval] = [20, 60, 300, 600]

    /// Which try the last returned action is, from 1.
    private(set) var attempt = 0
    private var tries: [String: (attempts: Int, last: Date)] = [:]

    /// `login` is nil when the config could not be read.
    mutating func action(for snapshot: Snapshot, login: ClaudeLogin?, now: Date,
                         environment env: [String: String]) -> Action? {
        guard env["SMARTBAR_AUTO_ADD"] != "off" else { return nil }
        guard let active = snapshot.activeAccount else {
            // Signed out: there is nothing to register.
            if let login, login.key.isEmpty { return nil }
            return claim(.register, key: "register|\(login?.key ?? "")", now: now)
        }
        guard env["SMARTBAR_RECAPTURE"] != "off", snapshot.needsRecapture
        else { return nil }
        return claim(.heal, key: "heal|\(active.identity)|\(login?.key ?? "")",
                     now: now)
    }

    /// Why the login in place is not being added, or nil when it is.
    static func idleReason(for snapshot: Snapshot, login: ClaudeLogin?,
                           environment env: [String: String]) -> String? {
        guard snapshot.activeAccount == nil else { return nil }
        if let login, login.key.isEmpty { return "No Claude login is active" }
        if env["SMARTBAR_AUTO_ADD"] == "off" {
            return "This login is not added. Run: cswap add"
        }
        return nil
    }

    private mutating func claim(_ action: Action, key: String, now: Date) -> Action? {
        let done = tries[key]?.attempts ?? 0
        if let last = tries[key]?.last {
            let wait = Self.retryAfter[min(done, Self.retryAfter.count) - 1]
            guard now.timeIntervalSince(last) >= wait else { return nil }
        }
        tries[key] = (done + 1, now)
        attempt = done + 1
        return action
    }
}
