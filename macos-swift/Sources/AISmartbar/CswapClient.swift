// Thin Process wrapper around the claude-swap CLI — the data engine.
// Foundation-only; mirrors smartbar/core/cswap.py.
import Foundation

enum CswapError: Error, CustomStringConvertible {
    case notFound
    case failed(Int32, String)
    case refused(String)
    case timedOut
    case busy
    case badJSON(String)

    /// cswap was ended at the limit: what it did before that is unknown.
    var isTimeout: Bool {
        if case .timedOut = self { return true }
        return false
    }

    var description: String {
        switch self {
        case .notFound:
            return "cswap not found — install claude-swap (pipx install claude-swap)"
        case .failed(let code, let detail):
            return "cswap failed (rc=\(code)): \(detail)"
        case .refused(let reason):
            return reason
        case .timedOut:
            return "cswap did not finish in time"
        case .busy:
            return "another cswap run has not finished"
        case .badJSON(let detail):
            return "cswap returned invalid JSON: \(detail)"
        }
    }
}

enum CswapClient {
    /// Longest a cswap process may run. It is this high because ending one
    /// between a token exchange and its save signs that account out: the
    /// limit is only there for a process that hangs.
    static let timeoutSeconds: Double = 180

    /// Longest to wait for another cswap process of this app. Above
    /// timeoutSeconds, so a waiter outlives whatever holds the lane.
    static let laneWaitSeconds: Double = 200
    static let laneFile = "engine.lock"

    /// How long to use the two-process fallback after exit 97.
    static let combinedRetrySeconds: Double = 600

    /// Which slots to read now: an account the server refused within the last
    /// hour is left to claude-swap's own, slower plan.
    /// Keep in sync with smartbar/core/cswap.py DUE_CODE.
    static let dueCode = """
    import sys
    import time


    def due(switcher):
        data = switcher._get_sequence_data() or {}
        numbers = {str(n) for n in data.get("sequence", [])}
        try:
            now = time.time()
            for n, row in switcher._usage_store._read_rows().items():
                if (n in numbers and row.get("lastGood")
                        and row.get("email") == data["accounts"][n]["email"]
                        and now - (row.get("last429At") or 0) < 3600
                        and now < (row.get("nextPollAt") or 0) < now + 2000):
                    numbers.discard(n)
        except Exception as exc:
            sys.stderr.write("due: %s\\n" % exc)
        return numbers


    """

    /// Force-freshens claude-swap's usage store, via its own auto-engine
    /// collector convention (explicit fetch set → the store's atomic
    /// reserve() uses stale-OR-plan-due eligibility — the sanctioned way
    /// to beat the 3-min serve TTL and harvest urgent 60s plans). A
    /// fresh-and-not-yet-due account is still served from the store, so the
    /// per-token API budget is preserved by construction.
    /// Keep in sync with smartbar/core/cswap.py PRIMER_CODE.
    static let primerCode = """
    try:
        from claude_swap.switcher import ClaudeAccountSwitcher
        switcher = ClaudeAccountSwitcher()
        numbers = due(switcher)
        if numbers:
            switcher.accounts_snapshot(fetch=numbers)
    except Exception as exc:
        sys.stderr.write("primer: %s\\n" % exc)
        sys.exit(1)
    """

    /// Copies the live login into its slot when Claude Code has rotated the
    /// token, once the server has said whose token it is; the reasons are in
    /// smartbar/core/cswap.py. Prepended to combinedCode and addCode.
    /// Keep in sync with smartbar/core/cswap.py KEEP_CODE.
    static let keepCode = """
    import contextlib, io, json, sys

    def live_login(switcher):
        config = json.loads(switcher._get_claude_config_path().read_text(encoding="utf-8"))
        account = config.get("oauthAccount") or {}
        return (account.get("accountUuid"), account.get("organizationUuid") or "",
                switcher._read_credentials() or "")

    def refusal(switcher, login):
        from claude_swap import oauth
        account, org, creds = login
        owner = oauth.fetch_oauth_profile(oauth.extract_access_token(creds) or "")
        if not owner:
            return "could not check it. Sign in again if this stays"
        if owner.get("uuid") != account or (org and (owner.get("organizationUuid") or org) != org):
            return "the login changed, trying again"
        if live_login(switcher) != login:
            return "the login changed, trying again"
        return ""

    def keep_login(switcher):
        from claude_swap import oauth
        current = switcher._get_current_account()
        slot = current and switcher._find_account_slot(switcher._get_sequence_data() or {}, *current)
        if not slot:
            return
        login = live_login(switcher)
        live = oauth.extract_oauth_data(login[2]) or {}
        kept = oauth.extract_oauth_data(switcher._read_account_credentials(slot, current[0]) or "") or {}
        if not live.get("refreshToken") or live.get("refreshToken") == kept.get("refreshToken"):
            return
        if (kept.get("expiresAt") or 0) > (live.get("expiresAt") or 0):
            return
        if hasattr(switcher, "_resync_rotated_backup"):
            switcher._resync_rotated_backup(slot, current[0], current[1], login[2])
        elif not refusal(switcher, login):
            with contextlib.redirect_stdout(io.StringIO()):
                switcher.add_account()

    """

    /// Keep the login, prime AND list in ONE interpreter boot: the primer
    /// body above, then the real `cswap list --json` in-process (cli.main
    /// prints the canonical JSON to stdout). Exit 97 marks "claude_swap
    /// internals moved", so we fall back for a while.
    /// Keep in sync with smartbar/core/cswap.py COMBINED_CODE.
    static let combinedCode = """
    try:
        from claude_swap.switcher import ClaudeAccountSwitcher
        switcher = ClaudeAccountSwitcher()
        try:
            keep_login(switcher)
        except Exception as exc:
            sys.stderr.write("keep: %s\\n" % exc)
        numbers = due(switcher)
        if numbers:
            switcher.accounts_snapshot(fetch=numbers)
        from claude_swap import cli
        sys.argv = ["cswap", "list", "--json"]
        cli.main()
    except SystemExit:
        raise
    except Exception as exc:
        sys.stderr.write("combined: %s\\n" % exc)
        sys.exit(97)
    """

    /// `cswap add`, but only once the server has said whose token it is.
    /// Exit 3 carries the reason not to store it.
    /// Keep in sync with smartbar/core/cswap.py ADD_CODE.
    static let addCode = """
    try:
        from claude_swap.switcher import ClaudeAccountSwitcher
        switcher = ClaudeAccountSwitcher()
        login = live_login(switcher)
        reason = refusal(switcher, login) if login[2] else "no Claude login found"
    except (ImportError, AttributeError, TypeError) as exc:
        sys.stderr.write("add: %s\\n" % exc)
        sys.exit(97)
    except Exception:
        reason = "the login changed, trying again"
    if reason:
        sys.stderr.write(reason)
        sys.exit(3)
    from claude_swap import cli
    sys.argv = ["cswap", "add"]
    cli.main()
    """

    // Set on exit 97; touched from concurrent fetch tasks.
    private static let latchLock = NSLock()
    private static var combinedOffUntilStorage = Date.distantPast
    private static var combinedOff: Bool {
        latchLock.lock()
        defer { latchLock.unlock() }
        return Date() < combinedOffUntilStorage
    }
    private static func turnCombinedOff() {
        latchLock.lock()
        defer { latchLock.unlock() }
        combinedOffUntilStorage = Date().addingTimeInterval(combinedRetrySeconds)
    }

    private static let laneLock = NSRecursiveLock()
    private static var laneDepth = 0   // guarded by laneLock
    private static var laneFileHeld: Int32 = -1   // ditto

    /// One cswap process at a time, across every process of this app; mirror
    /// of cswap.lane. Two at once compete for claude-swap's own lock, can
    /// exchange the same refresh token twice, and can restore a token the
    /// other has just spent; each of those signs an account out. The lock
    /// covers this process and the lock file the others (the warm-up agent,
    /// `--remove-account`). Never start another program of ours that takes
    /// the lane while holding it.
    static func exclusively<T>(_ body: () throws -> T) throws -> T {
        laneLock.lock()
        defer { laneLock.unlock() }
        if laneDepth == 0 { laneFileHeld = try lockLaneFile() }
        laneDepth += 1
        defer {
            laneDepth -= 1
            if laneDepth == 0, laneFileHeld >= 0 {
                close(laneFileHeld)
                laneFileHeld = -1
            }
        }
        return try body()
    }

    /// The locked descriptor, or -1 when there is nowhere to lock.
    private static func lockLaneFile() throws -> Int32 {
        let url = Launcher.cacheFile(laneFile)
        try? FileManager.default.createDirectory(
            at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let file = open(url.path, O_RDWR | O_CREAT | O_CLOEXEC, 0o644)
        guard file >= 0 else { return -1 }
        let deadline = Date().addingTimeInterval(laneWaitSeconds)
        while flock(file, LOCK_EX | LOCK_NB) != 0 {
            guard errno == EWOULDBLOCK || errno == EINTR else {
                close(file)
                return -1
            }
            guard Date() < deadline else {
                close(file)
                throw CswapError.busy
            }
            usleep(100_000)
        }
        return file
    }

    /// launchd-launched GUI apps get a bare PATH, so resolve explicitly.
    static func binaryPath() -> String? {
        let env = ProcessInfo.processInfo.environment
        if let override = env["SMARTBAR_CSWAP"], !override.isEmpty {
            return (override as NSString).expandingTildeInPath
        }
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let candidates = [
            home + "/.local/bin/cswap",
            "/opt/homebrew/bin/cswap",
            "/usr/local/bin/cswap",
        ]
        return candidates.first { FileManager.default.isExecutableFile(atPath: $0) }
    }

    /// Run one engine process to its end, inside the lane.
    private static func runProcess(
        _ executable: String, arguments: [String]
    ) throws -> ProcessRunner.Result {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        let result = try exclusively {
            if laneFileHeld >= 0 {
                // The child outlives us when the app is restarted, and so
                // must the lock. Nothing else but the standard streams
                // reaches a child; the lock file is empty.
                process.standardInput = FileHandle(
                    fileDescriptor: laneFileHeld, closeOnDealloc: false)
            }
            return try ProcessRunner.run(process, timeout: timeoutSeconds)
        }
        if result.timedOut { throw CswapError.timedOut }
        return result
    }

    /// Why a cswap process failed. With --json the reason is an envelope on
    /// stdout; otherwise it is text on stderr.
    static func failure(stdout: Data, stderr: Data) -> String {
        if let raw = (try? JSONSerialization.jsonObject(with: stdout)) as? [String: Any],
           let error = raw["error"] as? [String: Any],
           let message = error["message"] as? String {
            return String(message.prefix(200))
        }
        let text = String(data: stderr.isEmpty ? stdout : stderr, encoding: .utf8) ?? ""
        return String(text.trimmingCharacters(in: .whitespacesAndNewlines).prefix(200))
    }

    @discardableResult
    static func run(_ arguments: [String]) throws -> Data {
        guard let binary = binaryPath() else { throw CswapError.notFound }
        let result = try runProcess(binary, arguments: arguments)
        guard result.status == 0 else {
            throw CswapError.failed(
                result.status, failure(stdout: result.stdout, stderr: result.stderr))
        }
        return result.stdout
    }

    /// The pipx venv interpreter that can import claude_swap, parsed from
    /// the cswap launcher's exec line; nil (compiled binary, mock, moved
    /// venv) just disables the primer/combined paths.
    static func venvPython() -> String? {
        let env = ProcessInfo.processInfo.environment
        if let override = env["SMARTBAR_CSWAP_PYTHON"], !override.isEmpty {
            return override
        }
        guard let binary = binaryPath(),
              let handle = FileHandle(forReadingAtPath: binary),
              let head = String(data: handle.readData(ofLength: 512),
                                encoding: .utf8)
        else { return nil }
        defer { try? handle.close() }
        // Two launcher shapes (mirror of cswap.venv_python): distlib's
        // quoted sh-exec trick, used only when the interpreter path has a
        // space, and the PLAIN shebang it writes otherwise.
        if let match = head.range(of: #"'(/[^']*/bin/python[^']*)'"#,
                                  options: .regularExpression) {
            let path = String(head[match].dropFirst().dropLast())
            if FileManager.default.isExecutableFile(atPath: path) { return path }
        }
        if let match = head.range(of: #"^#!(/\S*/bin/python\S*)"#,
                                  options: .regularExpression) {
            let path = String(head[match].dropFirst(2))
            if FileManager.default.isExecutableFile(atPath: path) { return path }
        }
        if let override = env["SMARTBAR_CSWAP"], !override.isEmpty {
            return nil  // never the real engine behind an override
        }
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        for candidate in [home + "/.local/share/pipx/venvs/claude-swap/bin/python",
                          home + "/.local/pipx/venvs/claude-swap/bin/python",
                          home + "/.local/share/uv/tools/claude-swap/bin/python"]
        where FileManager.default.isExecutableFile(atPath: candidate) {
            return candidate
        }
        return nil
    }

    /// Best-effort store freshen; failures are silent (the follow-up list
    /// serves last-good data regardless). Fallback for when the combined
    /// path is unavailable.
    @discardableResult
    static func primeFresh() -> Bool {
        guard let python = venvPython(),
              let result = try? runProcess(python, arguments: ["-c", dueCode + primerCode])
        else { return false }
        return result.status == 0
    }

    /// Prime + list JSON from one venv-python process; nil → fall back. A
    /// timeout throws instead: whatever held this run up would hold a second
    /// one up too, and it would ask the server for the same tokens again.
    static func fetchCombined() throws -> Data? {
        guard !combinedOff, let python = venvPython() else { return nil }
        let result: ProcessRunner.Result
        do {
            result = try runProcess(python, arguments: ["-c", keepCode + dueCode + combinedCode])
        } catch let error as CswapError {
            throw error
        } catch {
            return nil
        }
        if result.status == 97 {
            turnCombinedOff()
            return nil
        }
        guard result.status == 0, !result.stdout.isEmpty else { return nil }
        return result.stdout
    }

    static func fetch(fresh: Bool = false) throws -> Snapshot {
        try exclusively {
            if fresh {
                if let combined = try fetchCombined(),
                   let snapshot = try? Snapshot.parse(combined) {
                    return snapshot
                }
                if combinedOff { primeFresh() }
            }
            return try Snapshot.parse(run(["list", "--json"]))
        }
    }

    /// --json, because the human output ends with a usage read of every
    /// account, which turns a switch that worked into a slow or failed one.
    static func switchTo(_ number: Int) throws {
        try run(["switch", String(number), "--json"])
    }

    /// Register or re-capture the current login. `cswap add` without a
    /// slot never prompts: a new account auto-assigns the next slot, and an
    /// already-registered one refreshes its stored credential in place and
    /// clears its dead-token state. It runs through addCode, which first
    /// checks whose token it is; without a venv python the bare command runs.
    static func add() throws {
        if let python = venvPython() {
            let result = try runProcess(python, arguments: ["-c", keepCode + addCode])
            if result.status == 0 { return }
            if result.status != 97 {
                throw CswapError.refused(
                    failure(stdout: result.stdout, stderr: result.stderr))
            }
        }
        try run(["add"])
    }
}
