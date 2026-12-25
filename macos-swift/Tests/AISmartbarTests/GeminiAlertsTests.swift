// Tests for GeminiAlertTracker — fire-once / re-arm threshold alerts for the
// active Gemini (agy) account. Mirror of tests/test_alerts.py::TestGeminiAlerts.
import XCTest
@testable import AISmartbar

final class GeminiAlertsTests: XCTestCase {
    private func agyAccount(
        pct: Double,
        resetsAt: String = "r1",
        countdown: String = "1h 12m",
        active: Bool = true,
        ok: Bool = true,
        email: String = "dev@example.com",
        key: String = "gemini:5h",
        label: String = "Gemini 5h"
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
        account.provider = "agy"
        return [account]
    }

    func testFiresOnceAtThreshold() {
        let tracker = GeminiAlertTracker()
        let first = tracker.check(agyAccount(pct: 92), threshold: 90)
        XCTAssertEqual(first.count, 1)
        XCTAssertEqual(first[0].title, "Gemini: Gemini 5h — 92% used")
        XCTAssertEqual(first[0].body, "Resets in 1h 12m.\nAccount: dev@example.com")
        // Held on subsequent checks within the same window.
        XCTAssertEqual(tracker.check(agyAccount(pct: 95), threshold: 90), [])
    }

    func testRearmsOnDropBelowThreshold() {
        let tracker = GeminiAlertTracker()
        XCTAssertEqual(tracker.check(agyAccount(pct: 92), threshold: 90).count, 1)
        XCTAssertEqual(tracker.check(agyAccount(pct: 10), threshold: 90), [])
        XCTAssertEqual(tracker.check(agyAccount(pct: 91), threshold: 90).count, 1)
    }

    func testRearmsOnNewResetWindow() {
        let tracker = GeminiAlertTracker()
        XCTAssertEqual(
            tracker.check(agyAccount(pct: 92, resetsAt: "r1"), threshold: 90).count,
            1
        )
        XCTAssertEqual(
            tracker.check(agyAccount(pct: 95, resetsAt: "r2"), threshold: 90).count,
            1
        )
    }

    func testReadingsAroundTheLineAreOneAlert() {
        let tracker = GeminiAlertTracker()
        XCTAssertEqual([89, 90, 89, 90, 88, 91].map {
            tracker.check(agyAccount(pct: $0), threshold: 90).count
        }, [0, 1, 0, 0, 0, 0])
        XCTAssertEqual([87.9, 90].map {
            tracker.check(agyAccount(pct: $0), threshold: 90).count
        }, [0, 1], "two points below re-arms")
        XCTAssertEqual([89, 90].map {
            tracker.check(agyAccount(pct: $0, resetsAt: "r2"), threshold: 90).count
        }, [0, 1], "and so does a new window")
    }

    func testSubsecondDriftDoesNotRefire() {
        let tracker = GeminiAlertTracker()
        XCTAssertEqual(
            tracker.check(
                agyAccount(pct: 92, resetsAt: "2026-08-24T17:00:00.617540+00:00"),
                threshold: 90
            ).count,
            1
        )
        XCTAssertEqual(
            tracker.check(
                agyAccount(pct: 93, resetsAt: "2026-08-24T17:00:00.275084+00:00"),
                threshold: 90
            ),
            []
        )
        // Across a minute boundary inside the same 5-minute bucket.
        XCTAssertEqual(
            tracker.check(
                agyAccount(pct: 94, resetsAt: "2026-08-24T16:59:59.912345+00:00"),
                threshold: 90
            ),
            []
        )
        // A genuinely new window hours later still refires.
        XCTAssertEqual(
            tracker.check(
                agyAccount(pct: 91, resetsAt: "2026-08-24T22:00:00+00:00"),
                threshold: 90
            ).count,
            1
        )
    }

    func testIgnoresSignedOutOrNotOkAccounts() {
        let tracker = GeminiAlertTracker()
        XCTAssertEqual(
            tracker.check(agyAccount(pct: 95, active: false, ok: true), threshold: 90),
            []
        )
        XCTAssertEqual(
            tracker.check(agyAccount(pct: 95, active: true, ok: false), threshold: 90),
            []
        )
        XCTAssertEqual(
            tracker.check(agyAccount(pct: 95, active: false, ok: false), threshold: 90),
            []
        )
    }

    func testExactTitleAndBodyFormatting() {
        let tracker = GeminiAlertTracker()
        let alerts = tracker.check(
            agyAccount(
                pct: 96.4,
                resetsAt: "unparseable",
                countdown: "2h 30m",
                email: "user@acme.com",
                key: "3p:7d",
                label: "Claude 7d"
            ),
            threshold: 90
        )
        XCTAssertEqual(alerts, [
            GeminiAlert(
                title: "Gemini: Claude 7d — 96% used",
                body: "Resets in 2h 30m.\nAccount: user@acme.com"
            ),
        ])

        // Empty countdown and email omit those lines cleanly.
        let bareTracker = GeminiAlertTracker()
        let bare = bareTracker.check(
            agyAccount(pct: 90, resetsAt: "", countdown: "", email: ""),
            threshold: 90
        )
        XCTAssertEqual(bare, [
            GeminiAlert(title: "Gemini: Gemini 5h — 90% used", body: ""),
        ])
    }

    func testSuggestsBestSwitchableGeminiAccount() {
        let tracker = GeminiAlertTracker()
        let active = agyAccount(pct: 92, email: "a@x.com")[0]
        var alt = agyAccount(pct: 20, active: false, email: "free@x.com")[0]
        alt.number = 2
        alt.switchable = true
        let alerts = tracker.check([active, alt], threshold: 90)
        XCTAssertEqual(alerts.count, 1)
        XCTAssertTrue(alerts[0].body.contains("Best switch: free@x.com (20% used)"),
                      alerts[0].body)
    }
}
