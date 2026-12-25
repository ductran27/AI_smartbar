// Runs `cswap login` in Terminal, because it asks for a code. The script
// leaves a marker behind, so the store knows when to look again.
import AppKit
import Foundation

enum SignIn {
    private static var marker: URL { Launcher.cacheFile("sign-in-done") }

    /// `slot` nil signs in to an account that has no slot yet.
    static func open(slot: Int?) throws {
        guard let cswap = CswapClient.binaryPath() else { throw CswapError.notFound }
        let file = Launcher.cacheFile("sign-in.command")
        try script(cswap: cswap, slot: slot, marker: marker.path)
            .write(to: file, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700],
                                              ofItemAtPath: file.path)
        guard NSWorkspace.shared.open(file) else {
            throw CocoaError(.fileReadUnknown)
        }
    }

    static func script(cswap: String, slot: Int?, marker: String) -> String {
        func quoted(_ text: String) -> String {
            "'" + text.replacingOccurrences(of: "'", with: "'\\''") + "'"
        }
        let target = slot.map { " \($0)" } ?? ""
        return """
        #!/bin/sh
        \(quoted(cswap)) login\(target)
        : > \(quoted(marker))

        """
    }

    /// True once after a sign-in has ended.
    static func finished() -> Bool {
        (try? FileManager.default.removeItem(at: marker)) != nil
    }
}
