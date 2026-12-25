// Which claude-swap is installed and whether it is new enough.
// Mirror of smartbar/core/engine.py, which says why and does the update.
import Foundation

enum Engine {
    static let minVersion = [1, 7, 0]
    static let target = "1.8.0"

    /// The installed version, or nil when it cannot be told. Read from the
    /// package's folder name, so it starts no process.
    static func version(python: String? = CswapClient.venvPython()) -> String? {
        guard let python else { return nil }
        let lib = URL(fileURLWithPath: python).deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("lib")
        let files = FileManager.default
        let prefix = "claude_swap-", suffix = ".dist-info"
        let found = ((try? files.contentsOfDirectory(atPath: lib.path)) ?? [])
            .filter { $0.hasPrefix("python") }
            .flatMap { name -> [String] in
                let site = lib.appendingPathComponent(name + "/site-packages")
                return (try? files.contentsOfDirectory(atPath: site.path)) ?? []
            }
            .filter { $0.hasPrefix(prefix) && $0.hasSuffix(suffix) }
            .map { String($0.dropFirst(prefix.count).dropLast(suffix.count)) }
        return found.max { parts($0).lexicographicallyPrecedes(parts($1)) }
    }

    /// One line for the popover while the engine is too old.
    static func notice(python: String? = CswapClient.venvPython()) -> String? {
        guard let version = version(python: python),
              !isCurrent(python: python) else { return nil }
        return "Update claude-swap \(version) to \(target)"
    }

    static func isCurrent(python: String? = CswapClient.venvPython()) -> Bool {
        guard let version = version(python: python) else { return false }
        return !parts(version).lexicographicallyPrecedes(minVersion)
    }

    static func parts(_ version: String) -> [Int] {
        Array(version.split { !$0.isNumber }.compactMap { Int($0) }.prefix(3))
    }
}
