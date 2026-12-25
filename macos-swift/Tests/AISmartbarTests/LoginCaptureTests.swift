import XCTest
@testable import AISmartbar

final class LoginCaptureTests: XCTestCase {
    private var folder: URL!
    private var file: String { folder.appendingPathComponent(".claude.json").path }

    override func setUpWithError() throws {
        folder = FileManager.default.temporaryDirectory
            .appendingPathComponent("login-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: folder,
                                                withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try FileManager.default.removeItem(at: folder)
    }

    private func write(_ email: String?, at signedIn: Int = 1,
                       padding: String = "") throws {
        var root: [String: Any] = ["padding": padding]
        if let email {
            root["oauthAccount"] = ["accountUuid": "id-\(email)",
                                    "emailAddress": email,
                                    "organizationUuid": "org",
                                    "profileFetchedAt": signedIn]
        }
        try JSONSerialization.data(withJSONObject: root)
            .write(to: URL(fileURLWithPath: file))
    }

    private func account(_ number: Int, active: Bool, status: String = "ok") -> Account {
        Account(number: number, email: "\(number)@x.com", active: active,
                ok: status == "ok", status: status, metrics: [], fetchedAt: nil)
    }

    func testOnlyADifferentLoginCounts() async throws {
        let watch = LoginWatch(path: file)
        var seen = await watch.poll()
        XCTAssertNil(seen.login, "a missing file is unknown, not signed out")
        try write("a@x.com")
        seen = await watch.poll()
        XCTAssertFalse(seen.changed, "the first read is the baseline")
        try write("a@x.com", padding: "an ordinary config write")
        seen = await watch.poll()
        XCTAssertFalse(seen.changed)
        try write("bb@x.com")
        seen = await watch.poll()
        XCTAssertTrue(seen.changed)
        XCTAssertEqual(seen.login?.email, "bb@x.com")
        try write("bb@x.com", at: 22)
        seen = await watch.poll()
        XCTAssertTrue(seen.changed, "the same account signed in again")
        try write(nil)
        seen = await watch.poll()
        XCTAssertFalse(seen.changed)
        XCTAssertEqual(seen.login, ClaudeLogin(), "signed out")
    }

    func testALoginBehindASymlinkIsSeen() async throws {
        try write("a@x.com")
        let link = folder.appendingPathComponent("link.json").path
        try FileManager.default.createSymbolicLink(
            atPath: link, withDestinationPath: file)
        let watch = LoginWatch(path: link)
        _ = await watch.poll()
        try write("bb@x.com")
        let seen = await watch.poll()
        XCTAssertTrue(seen.changed)
    }

    func testWhichSlotHoldsALogin() {
        let slot = account(1, active: true)
        XCTAssertTrue(slot.holds(ClaudeLogin(key: "k", email: "1@x.com", orgUuid: "org")))
        XCTAssertFalse(slot.holds(ClaudeLogin(key: "k", email: "2@x.com", orgUuid: "org")))
        XCTAssertFalse(account(0, active: true)
            .holds(ClaudeLogin(key: "k", email: "0@x.com", orgUuid: "org")))
    }

    func testHealingOneAccountDoesNotDelayTheNext() {
        var policy = RecapturePolicy()
        let start = Date()
        func act(_ number: Int, _ key: String, _ after: TimeInterval) -> RecapturePolicy.Action? {
            policy.action(
                for: Snapshot(accounts: [account(number, active: true,
                                                 status: "relogin_required")]),
                login: ClaudeLogin(key: key, email: "\(number)@x.com"),
                now: start.addingTimeInterval(after), environment: [:])
        }
        XCTAssertEqual(act(3, "c", 0), .heal)
        XCTAssertEqual(act(16, "d", 60), .heal)
        XCTAssertNil(act(16, "d", 70), "the same login waits its turn")
        XCTAssertEqual(act(16, "d", 81), .heal)
        XCTAssertEqual(policy.attempt, 2)
    }

    func testRegisteringNeedsALogin() {
        var policy = RecapturePolicy()
        let nobody = Snapshot(accounts: [account(1, active: false)])
        XCTAssertNil(policy.action(for: nobody, login: ClaudeLogin(),
                                   now: Date(), environment: [:]))
        XCTAssertEqual(policy.action(for: nobody, login: nil, now: Date(),
                                     environment: [:]), .register)
        XCTAssertNil(policy.action(for: nobody, login: nil, now: Date(),
                                   environment: ["SMARTBAR_AUTO_ADD": "off"]))
    }

    func testTheAccountBeingStoredIsShownAsLoading() {
        var known = Snapshot(accounts: [account(16, active: true,
                                                status: "relogin_required")])
        known.markCapturing(nil)
        XCTAssertEqual(known.activeAccount?.stateText, "Signed in. Loading usage…")
        XCTAssertEqual(known.activeAccount?.switchBlocked, false)

        var new = Snapshot(accounts: [account(1, active: false)])
        new.markCapturing(ClaudeLogin(key: "k", email: "new@x.com", orgUuid: "org"))
        XCTAssertEqual(new.activeAccount?.email, "new@x.com")
        XCTAssertEqual(new.accounts.count, 2)
    }

    func testWhyALoginIsNotAdded() {
        let nobody = Snapshot(accounts: [account(1, active: false)])
        let someone = Snapshot(accounts: [account(1, active: true)])
        let login = ClaudeLogin(key: "k", email: "a@x.com")
        XCTAssertNotNil(RecapturePolicy.idleReason(
            for: nobody, login: ClaudeLogin(), environment: [:]))
        XCTAssertNotNil(RecapturePolicy.idleReason(
            for: nobody, login: login, environment: ["SMARTBAR_AUTO_ADD": "off"]))
        XCTAssertNil(RecapturePolicy.idleReason(
            for: nobody, login: login, environment: [:]))
        XCTAssertNil(RecapturePolicy.idleReason(
            for: someone, login: login, environment: ["SMARTBAR_AUTO_ADD": "off"]))
    }

    func testTheEngineVersionComesFromTheFolderName() throws {
        let venv = folder.appendingPathComponent("venv")
        let python = venv.appendingPathComponent("bin/python").path
        XCTAssertNil(Engine.version(python: python))
        XCTAssertNil(Engine.notice(python: python), "unknown is not old")
        let site = venv.appendingPathComponent("lib/python3.14/site-packages")
        func install(_ version: String) throws {
            try FileManager.default.createDirectory(
                at: site.appendingPathComponent("claude_swap-\(version).dist-info"),
                withIntermediateDirectories: true)
        }
        try install("0.22.0")
        XCTAssertEqual(Engine.notice(python: python),
                       "Update claude-swap 0.22.0 to \(Engine.target)")
        try install("1.10.0")
        try install("1.9.0")
        XCTAssertEqual(Engine.version(python: python), "1.10.0")
        XCTAssertNil(Engine.notice(python: python))
    }

    func testTheReasonACswapRunFailed() {
        let envelope = Data(#"{"schemaVersion":1,"error":{"message":"slot is busy"}}"#.utf8)
        XCTAssertEqual(CswapClient.failure(stdout: envelope, stderr: Data("noise".utf8)),
                       "slot is busy")
        XCTAssertEqual(CswapClient.failure(stdout: Data(), stderr: Data("no login\n".utf8)),
                       "no login")
    }

    func testAChildPastItsLimitIsReported() throws {
        let slow = Process()
        slow.executableURL = URL(fileURLWithPath: "/bin/sleep")
        slow.arguments = ["5"]
        XCTAssertTrue(try ProcessRunner.run(slow, timeout: 0.2).timedOut)
        let quick = Process()
        quick.executableURL = URL(fileURLWithPath: "/usr/bin/true")
        XCTAssertFalse(try ProcessRunner.run(quick, timeout: 5).timedOut)
    }

    func testTheSignInScript() {
        XCTAssertEqual(
            SignIn.script(cswap: "/a b/it's/cswap", slot: 3, marker: "/tmp/done"),
            "#!/bin/sh\n'/a b/it'\\''s/cswap' login 3\n: > '/tmp/done'\n")
        XCTAssertTrue(SignIn.script(cswap: "/c", slot: nil, marker: "/m")
            .contains("'/c' login\n"))
    }
}
