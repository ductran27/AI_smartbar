// Tests for WarmupStatus.nowResult — the line the popover shows after
// "Warm up idle windows now", whose menu closes before the run ends.
import XCTest
@testable import AISmartbar

final class WarmupNowResultTests: XCTestCase {
    private func result(ok: Bool = true, busy: Bool = false, sent: Int = 0,
                        held: String = "") -> WarmupStatus.NowResult {
        WarmupStatus.nowResult(["ok": ok, "busy": busy, "sent": sent, "held": held])
    }

    func testALauncherThatDidNotRunIsAFailure() {
        XCTAssertEqual(WarmupStatus.nowResult(nil),
                       .init(text: "Couldn't start warmup", failed: true))
    }

    func testAFailedPingIsAFailure() {
        XCTAssertTrue(result(ok: false, sent: 1).failed)
    }

    func testCountsThePingsThisRunSent() {
        XCTAssertEqual(result(sent: 2).text, "Warmed up 2 idle windows")
        XCTAssertEqual(result(sent: 1).text, "Warmed up 1 idle window")
    }

    func testNothingToWarmSaysSo() {
        XCTAssertEqual(result(), .init(text: "No idle windows to warm up", failed: false))
    }

    func testARunAlreadyGoingIsNotNoIdleWindows() {
        XCTAssertEqual(result(busy: true),
                       .init(text: "Warmup already running", failed: false))
    }

    func testAnIdleWindowLeftAloneSaysWhy() {
        XCTAssertEqual(result(held: "paused until tomorrow after 3 failures"),
                       .init(text: "Paused until tomorrow after 3 failures", failed: true))
        XCTAssertEqual(result(sent: 1, held: "weekly limit reached").text,
                       "Warmed up 1 idle window")
    }
}
