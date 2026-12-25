// Notices a Claude Code /login within seconds instead of at the next poll.
// Mirror of smartbar/core/login_watch.py, which says what the config can
// and cannot tell.
import Foundation

/// The signed-in Claude account. An empty `key` means signed out.
struct ClaudeLogin: Equatable {
    var key = ""
    var email = ""
    var orgUuid = ""
}

/// Remembers the last login seen and says when it changed. An actor, so the
/// config (hundreds of KB on a busy Mac) is never read on the main thread.
actor LoginWatch {
    static let watchSeconds: TimeInterval = 5
    static let settleSeconds: TimeInterval = 2

    private let path: String?
    private var stamp = ""
    private var login: ClaudeLogin?

    init(path: String? = nil) {
        self.path = path
    }

    /// `changed` is true when a different login is in place since the last
    /// call; `login` is nil until a config has been read. The first read
    /// only sets the baseline, and a missing or half-written file keeps the
    /// previous answer.
    func poll() -> (changed: Bool, login: ClaudeLogin?) {
        let file = path ?? Self.configPath()
        // The file behind a symlink: the link itself never changes.
        let real = URL(fileURLWithPath: file).resolvingSymlinksInPath().path
        guard let info = try? FileManager.default.attributesOfItem(atPath: real)
        else { return (false, login) }
        let modified = (info[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
        let current = "\(file)|\(modified)|\(info[.size] ?? 0)|\(info[.systemFileNumber] ?? 0)"
        guard current != stamp,
              let data = FileManager.default.contents(atPath: file),
              let found = Self.parse(data) else { return (false, login) }
        stamp = current
        let previous = login
        login = found
        guard let previous else { return (false, found) }
        return (!found.key.isEmpty && found.key != previous.key, found)
    }

    /// The login in place now; nil when the config cannot be read.
    static func current() -> ClaudeLogin? {
        FileManager.default.contents(atPath: configPath()).flatMap(parse)
    }

    /// Claude Code's global config, resolved the way claude-swap does it.
    static func configPath(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> String {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let base = environment["CLAUDE_CONFIG_DIR"] ?? ""
        let legacy = (base.isEmpty ? home + "/.claude" : base) + "/.config.json"
        if FileManager.default.fileExists(atPath: legacy) { return legacy }
        return (base.isEmpty ? home : base) + "/.claude.json"
    }

    /// The login in a config; nil when the data is not a config.
    static func parse(_ data: Data) -> ClaudeLogin? {
        guard let root = (try? JSONSerialization.jsonObject(with: data))
                as? [String: Any] else { return nil }
        guard let block = root["oauthAccount"] as? [String: Any],
              let email = block["emailAddress"] as? String, !email.isEmpty
        else { return ClaudeLogin() }
        let org = block["organizationUuid"] as? String ?? ""
        let account = block["accountUuid"] as? String ?? email
        // Moves when the same account signs in again, which is exactly when
        // a dead slot deserves another attempt.
        let signedIn = (block["profileFetchedAt"] as? NSNumber)?.stringValue ?? ""
        return ClaudeLogin(key: [account, org, signedIn].joined(separator: "|"),
                           email: email, orgUuid: org)
    }
}
