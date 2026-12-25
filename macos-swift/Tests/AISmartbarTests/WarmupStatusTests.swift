// Tests for WarmupStatus against a stand-in launcher.
import XCTest
@testable import AISmartbar

@MainActor
final class WarmupStatusTests: XCTestCase {
    private final class Calls: @unchecked Sendable {
        private let lock = NSLock()
        private var log: [String] = []
        func add(_ entry: String) { lock.lock(); log.append(entry); lock.unlock() }
        var all: [String] { lock.lock(); defer { lock.unlock() }; return log }
    }

    private func wait(_ done: @escaping () -> Bool) async throws {
        for _ in 0..<200 where !done() {
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        XCTAssertTrue(done())
    }

    func testSettingChangesRunOneAfterAnother() async throws {
        let calls = Calls()
        let status = WarmupStatus { args, _ in
            calls.add("start " + args[0])
            if args[0] == "--warmup-paused" { Thread.sleep(forTimeInterval: 0.2) }
            calls.add("end " + args[0])
            return nil
        }
        status.setPaused(true)
        status.setQuiet("23-05")
        status.setAgyMode("off")
        try await wait { calls.all.count == 6 }
        XCTAssertEqual(calls.all, [
            "start --warmup-paused", "end --warmup-paused",
            "start --warmup-quiet", "end --warmup-quiet",
            "start --warmup-agy", "end --warmup-agy",
        ])
    }

    func testAMissingAgentIsShown() async throws {
        let status = WarmupStatus { _, _ in
            ["scheduled": false, "summary": "Not installed"]
        }
        XCTAssertTrue(status.scheduled)
        status.refresh()
        try await wait { status.hasLoaded }
        XCTAssertFalse(status.scheduled)
        XCTAssertEqual(status.menuSummary, "Not installed")
    }

    func testAManualRunMayOutlastTheUsualLimit() async throws {
        let calls = Calls()
        let status = WarmupStatus { _, timeout in
            calls.add(timeout > Launcher.timeoutSeconds ? "longer" : "usual")
            return nil
        }
        status.warmNow()
        try await wait { !status.isRunningNow }
        XCTAssertEqual(calls.all, ["longer"])
    }
}
