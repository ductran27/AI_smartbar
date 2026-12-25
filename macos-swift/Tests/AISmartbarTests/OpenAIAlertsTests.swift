// Tests for OpenAIAlertTracker — fire-once / re-arm threshold alerts for the
// active OpenAI / Codex account. Mirror of tests/test_alerts.py::TestOpenAIAlerts.
import XCTest
@testable import AISmartbar

final class OpenAIAlertsTests: XCTestCase {
    private func openaiAccount(
        pct: Double,
        resetsAt: String = "r1",
        countdown: String = "1h 12m",
        active: Bool = true,
        ok: Bool = true,
        email: String = "codex@example.com",
        key: String = "5h",
        label: String = "5h"
    ) -> [Account] {
        var account = Account(
            number: 1,
            email: email,
            active: active,
            ok: ok,
            status: ok ? "ok" : "signed_out",
            metrics: [
                Metric(key: key, label: label, pct: pct,
                       resetsAt: resetsAt, countdown: countdown),
            ],
            fetchedAt: nil
        )
        account.provider = "openai"
        return [account]
    }

    func testFiresOnceAtThreshold() {
        let tracker = OpenAIAlertTracker()
        let first = tracker.check(openaiAccount(pct: 92), threshold: 90)
        XCTAssertEqual(first.count, 1)
        XCTAssertEqual(first[0].title, "OpenAI: 5h — 92% used")
        XCTAssertEqual(first[0].body, "Resets in 1h 12m.\nAccount: codex@example.com")
        XCTAssertEqual(tracker.check(openaiAccount(pct: 95), threshold: 90), [])
    }

    func testRearmsOnDropAndNewWindow() {
        let tracker = OpenAIAlertTracker()
        XCTAssertEqual(tracker.check(openaiAccount(pct: 92, resetsAt: "r1"), threshold: 90).count, 1)
        XCTAssertEqual(tracker.check(openaiAccount(pct: 10, resetsAt: "r1"), threshold: 90), [])
        XCTAssertEqual(tracker.check(openaiAccount(pct: 91, resetsAt: "r1"), threshold: 90).count, 1)
        XCTAssertEqual(tracker.check(openaiAccount(pct: 94, resetsAt: "r2"), threshold: 90).count, 1)
    }

    func testReadingsAroundTheLineAreOneAlert() {
        let tracker = OpenAIAlertTracker()
        XCTAssertEqual([89, 90, 89, 90, 88, 91].map {
            tracker.check(openaiAccount(pct: $0), threshold: 90).count
        }, [0, 1, 0, 0, 0, 0])
        XCTAssertEqual([87.9, 90].map {
            tracker.check(openaiAccount(pct: $0), threshold: 90).count
        }, [0, 1], "two points below re-arms")
        XCTAssertEqual([89, 90].map {
            tracker.check(openaiAccount(pct: $0, resetsAt: "r2"), threshold: 90).count
        }, [0, 1], "and so does a new window")
    }

    func testSubsecondDriftDoesNotRefire() {
        let tracker = OpenAIAlertTracker()
        XCTAssertEqual(
            tracker.check(
                openaiAccount(pct: 92, resetsAt: "2026-08-24T17:00:00.617540+00:00"),
                threshold: 90
            ).count,
            1
        )
        XCTAssertEqual(
            tracker.check(
                openaiAccount(pct: 94, resetsAt: "2026-08-24T16:59:59.912345+00:00"),
                threshold: 90
            ),
            []
        )
    }

    func testIgnoresInactiveOrNotOk() {
        let tracker = OpenAIAlertTracker()
        XCTAssertEqual(tracker.check(openaiAccount(pct: 95, active: false, ok: true), threshold: 90), [])
        XCTAssertEqual(tracker.check(openaiAccount(pct: 95, active: true, ok: false), threshold: 90), [])
    }
}
