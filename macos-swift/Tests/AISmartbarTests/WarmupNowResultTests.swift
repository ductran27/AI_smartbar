// Tests for WarmupStatus.nowResult — the line the popover shows after
// "Warm up idle windows now", whose menu closes before the run ends.
import XCTest
@testable import AISmartbar

final class WarmupNowResultTests: XCTestCase {
    func testALauncherThatDidNotRunIsAFailure() {
        let result = WarmupStatus.nowResult(ran: false, ok: false, before: 0, after: nil)
        XCTAssertEqual(result, .init(text: "Couldn't start warmup", failed: true))
    }

    func testAFailedPingIsAFailure() {
        let result = WarmupStatus.nowResult(ran: true, ok: false, before: 1, after: 2)
        XCTAssertTrue(result.failed)
    }

    func testCountsThePingsThisRunSent() {
        XCTAssertEqual(WarmupStatus.nowResult(ran: true, ok: true, before: 1, after: 3).text,
                       "Warmed up 2 idle windows")
        XCTAssertEqual(WarmupStatus.nowResult(ran: true, ok: true, before: 1, after: 2).text,
                       "Warmed up 1 idle window")
    }

    func testNothingToWarmSaysSo() {
        let result = WarmupStatus.nowResult(ran: true, ok: true, before: 2, after: 2)
        XCTAssertEqual(result, .init(text: "No idle windows to warm up", failed: false))
    }

    func testARunAcrossMidnightCountsFromZero() {
        XCTAssertEqual(WarmupStatus.nowResult(ran: true, ok: true, before: 5, after: 1).text,
                       "Warmed up 1 idle window")
    }

    func testAnUnknownStartingCountStaysGeneric() {
        XCTAssertEqual(WarmupStatus.nowResult(ran: true, ok: true, before: nil, after: 3).text,
                       "Warmed up idle windows")
    }
}
