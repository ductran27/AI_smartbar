import XCTest
@testable import AISmartbar

@MainActor
final class AutoSwitchStatusTests: XCTestCase {
    /// Answers by action, and the order they were asked in.
    private final class Helper: @unchecked Sendable {
        private let lock = NSLock()
        private var asked: [String] = []
        var answers: [String: [String: Any]] = [:]
        func answer(_ action: String) -> [String: Any]? {
            lock.lock()
            defer { lock.unlock() }
            asked.append(action)
            return answers[action]
        }
        var actions: [String] {
            lock.lock()
            defer { lock.unlock() }
            return asked
        }
    }

    private let helper = Helper()
    private var told: [String] = []
    private var savedOn = false

    private func make() -> AutoSwitchStatus {
        AutoSwitchStatus(launch: { [helper] in helper.answer($0) },
                         isOnInFile: { self.savedOn },
                         notify: { title, _ in self.told.append(title) })
    }

    private func wait(until done: @escaping () -> Bool) async {
        for _ in 0..<200 where !done() {
            try? await Task.sleep(nanoseconds: 10_000_000)
        }
        XCTAssertTrue(done())
    }

    func testOffAsksOnlyForTheState() async {
        helper.answers = ["status": ["on": false, "available": true, "text": ""]]
        let auto = make()
        auto.setEnabled(true)
        await wait { auto.available }
        XCTAssertFalse(auto.on)
        XCTAssertNil(auto.activity)
        XCTAssertEqual(helper.actions, ["status"])
    }

    func testFoundOnItLooksAtOnceAndTellsOfASwitch() async {
        helper.answers = [
            "status": ["on": true, "available": true, "text": ""],
            "once": ["on": true, "available": true, "switched": true,
                     "title": "Switched to b@x.com", "body": "a@x.com: 5h 86%",
                     "text": "14:05 to b@x.com (5h 86%)"]]
        let auto = make()
        var switched = 0
        auto.onSwitched = { switched += 1 }
        auto.setEnabled(true)
        await wait { switched == 1 }
        XCTAssertEqual(told, ["Switched to b@x.com"])
        XCTAssertEqual(auto.text, "14:05 to b@x.com (5h 86%)")
        XCTAssertEqual(helper.actions, ["status", "once"])
        // Macs slow down hidden apps, unless told otherwise.
        XCTAssertNotNil(auto.activity)
        auto.setEnabled(false)
        XCTAssertNil(auto.activity)
    }

    func testTurnedOnFromATerminalItLooksToo() async {
        helper.answers = [
            "status": ["on": false, "available": true, "text": ""],
            "once": ["on": true, "available": true, "text": ""]]
        let auto = make()
        auto.setEnabled(true)
        await wait { auto.available }
        auto.look()
        XCTAssertEqual(helper.actions, ["status"])
        savedOn = true
        auto.look()
        await wait { auto.on }
        XCTAssertEqual(helper.actions, ["status", "once"])
    }

    func testARefusalToTurnOnIsShown() async {
        helper.answers = ["on": ["on": false, "available": false, "text": "",
                                 "error": "Update claude-swap first"]]
        let auto = make()
        var reason = ""
        auto.onError = { reason = $0 }
        auto.setOn(true)
        await wait { !reason.isEmpty }
        XCTAssertFalse(auto.on)
        XCTAssertEqual(reason, "Update claude-swap first")
    }
}
