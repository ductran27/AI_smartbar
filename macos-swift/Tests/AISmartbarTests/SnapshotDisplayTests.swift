// What a card, the menu bar and the best-switch choice make of a cswap
// payload. Mirrors tests/test_cswap.py and tests/test_model.py.
import XCTest
@testable import AISmartbar

final class SnapshotDisplayTests: XCTestCase {
    private let now = TimeRemaining.parseISO("2026-07-24T18:00:00Z")!
    private let later = "2026-07-24T20:00:00Z"

    private func metric(_ key: String, _ pct: Double, resetsAt: String = "") -> Metric {
        Metric(key: key, label: key, pct: pct, resetsAt: resetsAt, countdown: "")
    }

    private func account(_ number: Int = 1, active: Bool = true, status: String = "ok",
                         _ metrics: [Metric] = []) -> Account {
        Account(number: number, email: "\(number)@x.com", active: active,
                ok: status == "ok", status: status, metrics: metrics, fetchedAt: nil)
    }

    private func parse(_ json: String) throws -> Snapshot {
        try Snapshot.parse(Data(json.utf8))
    }

    func testAFailedReadKeepsTheLastReadingApart() throws {
        let snapshot = try parse("""
        {"accounts": [{"number": 1, "email": "a@x.com", "active": true,
          "usageStatus": "unavailable", "usage": null, "usageError": "http-429",
          "usageRetryAt": "2026-07-24T18:30:00Z", "disabled": true,
          "lastGoodFetchedAt": "2026-07-24T17:48:00Z",
          "lastGoodUsage": {"fiveHour": {"pct": 62, "resetsAt": "\(later)"},
                            "sevenDay": {"pct": 35, "resetsAt": "2026-07-24T17:59:00Z"}}}]}
        """)
        let card = snapshot.accounts[0]
        XCTAssertFalse(card.ok)
        XCTAssertTrue(card.metrics.isEmpty)
        XCTAssertTrue(card.pillStates.isEmpty)
        XCTAssertTrue(card.disabled)
        XCTAssertEqual(card.oldMetrics(now: now).map(\.pct), [62],
                       "a window that has reset since is left out")
        let retry = TimeRemaining.parseISO("2026-07-24T18:30:00Z")!
            .formatted(date: .omitted, time: .shortened)
        XCTAssertEqual(card.cardText(now: now),
                       "Rate limited. Retry at \(retry). Read 12m ago")
    }

    func testAWindowWithoutAFigureIsNotZero() throws {
        let snapshot = try parse("""
        {"accounts": [{"number": 1, "usageStatus": "ok",
          "usage": {"fiveHour": {"pct": null}, "sevenDay": {"pct": 4},
                    "spend": null, "scoped": [{"name": "Fable", "pct": null}]}}]}
        """)
        XCTAssertEqual(snapshot.accounts[0].metrics.map(\.key), ["7d"])
    }

    func testASharedLoginWarnsOnBothCards() throws {
        let snapshot = try parse("""
        {"accounts": [{"number": 1, "email": "a@x.com"}, {"number": 2, "email": "b@x.com"},
                      {"number": 3, "email": "a@x.com"}],
         "lockstepUsageWarnings": ["Account-1 and Account-3 report the same usage"],
         "duplicateAccountWarnings": [
           "Account-1 and Account-2 hold the same credential (Account-2 is the active one)",
           "Account-1 and Account-9 hold the same one"]}
        """)
        XCTAssertEqual(snapshot.accounts.map { $0.warningText() },
                       ["Same login as b@x.com. Sign in again",
                        "Same login as a@x.com. Sign in again",
                        "Same usage as slot 1. May be one login"])
        XCTAssertEqual(snapshot.accounts[0].warningText(canSignIn: true),
                       "Same login as b@x.com", "its button says the rest")
        XCTAssertEqual(snapshot.accounts.map(\.needsSignIn), [true, true, false])
    }

    func testALoginAboutToEndIsShownAndToldOnce() throws {
        let snapshot = try parse("""
        {"accounts": [
          {"number": 1, "email": "a@x.com", "active": true, "usageStatus": "ok",
           "usage": {}, "loginExpiresAt": "2026-08-20T00:00:00Z"},
          {"number": 2, "email": "b@x.com", "usageStatus": "ok",
           "usage": {}, "loginExpiresAt": "2026-07-26T00:00:00Z"},
          {"number": 3, "email": "c@x.com", "usageStatus": "relogin_required",
           "loginExpiresAt": "2026-07-26T00:00:00Z"}]}
        """)
        let texts = snapshot.accounts.map { $0.loginEndsText(now: now) }
        XCTAssertEqual(texts[0], "")
        XCTAssertTrue(texts[1].hasPrefix("Login ends "), texts[1])
        XCTAssertEqual(texts[2], "", "a dead login says so by itself")
        XCTAssertEqual(snapshot.accounts[1].loginEndsText(
            now: now.addingTimeInterval(864_000)), "Login has ended")
        var fired: [String: String] = [:]
        let told = UsageStore.loginAlerts(snapshot.accounts, fired: &fired, now: now)
        XCTAssertEqual(told.map(\.body), ["Sign in again: b@x.com"])
        XCTAssertTrue(UsageStore.loginAlerts(snapshot.accounts, fired: &fired,
                                             now: now).isEmpty)
    }

    func testTheLastReadingIsCarriedToTheNextSnapshot() {
        var good = account(1, [metric("5h", 62, resetsAt: later)])
        good.fetchedAt = now.addingTimeInterval(-720)
        var before = Snapshot(accounts: [good])
        for _ in 0..<2 {      // also from a snapshot that had none itself
            var after = Snapshot(accounts: [account(1, status: "unavailable"),
                                            account(2, status: "unavailable")])
            after.keepLastGood(from: before)
            XCTAssertEqual(after.accounts[0].lastGood, good.metrics)
            XCTAssertEqual(after.accounts[0].lastGoodAt, good.fetchedAt)
            XCTAssertTrue(after.accounts[1].lastGood.isEmpty)
            XCTAssertEqual(after.accounts[0].cardText(now: now),
                           "Usage not available. Read 12m ago")
            before = after
        }
    }

    func testUpdatedDoesNotBorrowAnotherAccountsTime() {
        var other = account(2, active: false)
        other.fetchedAt = now
        XCTAssertNil(Snapshot(accounts: [account(1), other]).dataDate)
        XCTAssertEqual(Snapshot(accounts: [other]).dataDate, now)
    }

    func testBestSwitchSkipsSpentAndDisabledAccounts() {
        var held = account(3, active: false, [metric("5h", 5)])
        held.disabled = true
        var snapshot = Snapshot(accounts: [account(1, [metric("5h", 95)]),
                                           account(2, active: false, [metric("5h", 90)]),
                                           held])
        XCTAssertNil(snapshot.bestSwitch)
        snapshot.accounts[2].disabled = false
        XCTAssertEqual(snapshot.bestSwitch?.number, 3)
    }

    func testAnothersLoginOffersToRestoreItsOwn() {
        XCTAssertTrue(account(1, status: "foreign_credential").needsRestore)
        XCTAssertFalse(account(1, active: false, status: "foreign_credential").needsRestore)
    }

    func testALoginThatWasNotStoredSaysWhy() {
        XCTAssertEqual(account(1, status: "relogin_required")
                        .cardText(now: now, captureError: "no answer"),
                       "Login not saved: no answer")
    }

    func testADeadLoginOffersToSignIn() {
        var dead = account(1, active: false, status: "relogin_required")
        XCTAssertTrue(dead.needsSignIn)
        XCTAssertEqual(dead.cardText(now: now, canSignIn: true), "Re-login required")
        XCTAssertEqual(dead.cardText(now: now),
                       AccountState.text(forStatus: "relogin_required"))
        dead.provider = "openai"
        XCTAssertFalse(dead.needsSignIn)
        XCTAssertFalse(account(1, status: "unavailable").needsSignIn)
    }

    func testAnOldReadingNamesItsDay() {
        let noon = Calendar.current.startOfDay(for: now).addingTimeInterval(43_200)
        XCTAssertTrue(TimeRemaining.clockOrDay(noon.addingTimeInterval(-60), now: noon).contains(":"))
        let day = TimeRemaining.clockOrDay(noon.addingTimeInterval(-3 * 86_400), now: noon)
        XCTAssertNotNil(day.range(of: #"^\d{1,2} [A-Z][a-z]{2}$"#, options: .regularExpression), day)
    }

    func testOnlyASignedOutChatGPTCardCanBeRemoved() {
        var card = account(2, active: false)
        XCTAssertTrue(card.removable, "a Claude slot")
        card.provider = "openai"
        XCTAssertFalse(card.removable, "signed in through another Codex home")
        card.status = "signed_out"
        XCTAssertTrue(card.removable)
        card.active = true
        XCTAssertFalse(card.removable)
    }

    func testASignedOutCardSaysSoInItsChipOnly() {
        var old = account(2, active: false, status: "signed_out")
        old.provider = "openai"
        old.stateTextOverride = "Signed out — no usage left to show"
        XCTAssertTrue(old.signedOut)
        XCTAssertEqual(old.cardText(now: now), "No usage left to show")
        XCTAssertEqual(Account.readAge(now.addingTimeInterval(-11_100), now: now),
                       "Read 3h 5m ago")
        old.switchable = true
        XCTAssertFalse(old.signedOut, "its login is stored: it has a button")
        XCTAssertFalse(account(3, active: false).signedOut, "signed in elsewhere")
    }

    func testSignedOutIsNotAFailedSave() {
        let none = Snapshot(accounts: [])
        let idle = Snapshot(accounts: [account(1, active: false)])
        let out = "No Claude login is active"
        XCTAssertTrue(none.noActiveText(captureError: out).text.hasPrefix("No accounts yet"))
        XCTAssertEqual(idle.noActiveText(captureError: out).text, out)
        XCTAssertFalse(idle.noActiveText(captureError: out).warns)
        let off = "This login is not added. Run: cswap add"
        XCTAssertEqual(idle.noActiveText(captureError: off,
                                         environment: ["SMARTBAR_AUTO_ADD": "off"]).text, off)
        XCTAssertEqual(idle.noActiveText(captureError: "no answer").text,
                       "Login not saved: no answer")
        XCTAssertTrue(idle.noActiveText(captureError: "no answer").warns)
        XCTAssertEqual(idle.noActiveText(captureError: "").text, "Current login isn't registered")
    }

    func testTheMenuBarReadsTheWeeklyWindowWithoutA5hOne() {
        XCTAssertEqual(account(1, [metric("7d", 30)])
                        .menuBarLabel(mode: "percentLeft", source: "5h"), "70%")
        XCTAssertEqual(account(1, [metric("5h", 30)])
                        .menuBarLabel(mode: "percentLeft", source: "7d"), "")
        XCTAssertEqual(account(1, [metric("gemini:7d", 30), metric("3p:7d", 40)])
                        .menuBarLabel(mode: "percentLeft", source: "5h",
                                      scope: TrackerPreference.agyScopeWorst), "60%")
    }

    func testDriftOfAResetTimeIsNotANewWindow() {
        XCTAssertFalse(UsageStore.sameWindow(nil, later))
        XCTAssertTrue(UsageStore.sameWindow("2026-08-24T01:22:29+00:00",
                                            "2026-08-24T01:22:31+00:00"))
        XCTAssertFalse(UsageStore.sameWindow("2026-08-24T17:00:00Z",
                                             "2026-08-24T22:00:00Z"))
        XCTAssertFalse(UsageStore.sameWindow("r1", "r2"))
    }
}
