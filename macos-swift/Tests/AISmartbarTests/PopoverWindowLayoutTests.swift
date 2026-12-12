// Tests for PopoverWindowLayout — keeping MenuBarExtra's panel tightly sized
// to the active tab and pinned beneath the menu bar when switching between
// tall (Claude) and short (AGY/OpenAI) tabs.
import XCTest
@testable import AISmartbar

final class PopoverWindowLayoutTests: XCTestCase {
    func testShrinksFromBottomUpKeepingTopPinned() {
        // Tall Claude panel (650pt) anchored at y=1080 under menu bar.
        let current = CGRect(x: 500, y: 430, width: 418, height: 650)
        let target = PopoverWindowLayout.frame(current: current,
                                               contentHeight: 290,
                                               maxTopY: 1080)
        XCTAssertEqual(target, CGRect(x: 500, y: 790, width: 418, height: 290))
        XCTAssertEqual(target?.maxY, current.maxY)
    }

    func testGrowsDownwardKeepingTopPinned() {
        let current = CGRect(x: 500, y: 790, width: 418, height: 290)
        let target = PopoverWindowLayout.frame(current: current,
                                               contentHeight: 650,
                                               maxTopY: 1080)
        XCTAssertEqual(target, CGRect(x: 500, y: 430, width: 418, height: 650))
        XCTAssertEqual(target?.maxY, current.maxY)
    }

    func testPullsBackUpWhenAppKitDroppedWindowBelowMenuBar() {
        // Panel drifted ~200pt below the menu bar (maxY=880 vs maxTopY=1080).
        let drifted = CGRect(x: 500, y: 590, width: 418, height: 290)
        let target = PopoverWindowLayout.frame(current: drifted,
                                               contentHeight: 290,
                                               maxTopY: 1080)
        XCTAssertEqual(target, CGRect(x: 500, y: 790, width: 418, height: 290))
        XCTAssertEqual(target?.maxY, 1080)
    }

    func testReturnsNilWhenAlreadyMatchingWithinTolerance() {
        let current = CGRect(x: 500, y: 790, width: 418, height: 290)
        XCTAssertNil(PopoverWindowLayout.frame(current: current,
                                               contentHeight: 289.8,
                                               maxTopY: 1080))
    }

    func testIgnoresNonPositiveHeight() {
        let current = CGRect(x: 500, y: 790, width: 418, height: 290)
        XCTAssertNil(PopoverWindowLayout.frame(current: current,
                                               contentHeight: 0,
                                               maxTopY: 1080))
    }
}
