// Reads the updater's state file so the popover can name this device's
// version and offer a one-click upgrade. All the real work lives in
// smartbar/update_runner.py — this is a reader plus a trigger, and it is a
// trigger *outside* this process on purpose: applying an update restarts
// this very app, so it has to run as the launchd update job, not as a child
// of the window that started it.
import AppKit
import Foundation

@MainActor
final class UpdateStatus: ObservableObject {
    @Published private(set) var pendingVersion = ""   // "" when up to date
    @Published private(set) var blockedReason = ""    // policy hold, e.g. dirty tree
    @Published private(set) var isUpdating = false
    @Published private(set) var isChecking = false
    /// Set when the button could not even launch the updater. Shown NEXT to
    /// the button rather than instead of it: the offer is still valid and
    /// still worth retrying, so replacing it would take away the only
    /// control that could recover.
    @Published private(set) var launchError = ""
    /// What the last manual check found, shown for a moment then cleared. The
    /// TEXT comes from Python — see checkNow().
    @Published private(set) var checkResult = ""

    // nonisolated: the detached trigger below reads it off the main actor.
    nonisolated static let label = "com.ductran.ai-smartbar.update"
    /// The updater can take a while (a cold release build); give up waiting
    /// only after this, so a blocked run can't pin the button forever.
    private static let updateGrace: TimeInterval = 600

    private var repoRoot = ""      // learned from the state file
    private var checkToken = 0     // generation of the result-clear timer
    private var triggeredAt: Date?
    private var lastReloadAt: Date?
    private var reloadGeneration = 0
    private var timer: Timer?
    private var activationObserver: NSObjectProtocol?

    var currentVersion: String { AppVersion.current }

    init() {
        reload()
        // The badge has to appear without the user opening anything, so poll
        // the state file — slowly, since the updater itself only looks for a
        // new release every 6 h. This is a small local file read.
        let timer = Timer.scheduledTimer(withTimeInterval: 300, repeats: true) {
            [weak self] _ in
            Task { @MainActor in self?.reload() }
        }
        timer.tolerance = 30
        self.timer = timer
        activationObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didBecomeActiveNotification,
            object: nil, queue: .main
        ) { [weak self] _ in
            Task { @MainActor in self?.reload() }
        }
    }

    deinit {
        timer?.invalidate()
        if let activationObserver {
            NotificationCenter.default.removeObserver(activationObserver)
        }
    }

    private static var stateURL: URL { Launcher.cacheFile("update-state.json") }

    /// Reads the updater's small local JSON file off the main thread so
    /// opening the popover never stalls on synchronous disk I/O. Throttled
    /// to 2 s unless `force` is set so `didBecomeActive` and `onAppear` don't
    /// read it twice back-to-back on the same click.
    func reload(force: Bool = false) {
        if let started = triggeredAt,
           Date().timeIntervalSince(started) > Self.updateGrace {
            isUpdating = false
            triggeredAt = nil
        }
        let now = Date()
        if !force, let last = lastReloadAt, now.timeIntervalSince(last) < 2 {
            return
        }
        lastReloadAt = now
        reloadGeneration += 1
        let generation = reloadGeneration
        let url = Self.stateURL
        Task.detached(priority: .utility) {
            guard let data = try? Data(contentsOf: url),
                  let raw = (try? JSONSerialization.jsonObject(with: data))
                      as? [String: Any]
            else { return }
            let root = raw["repoRoot"] as? String ?? ""
            let pending = raw["pendingVersion"] as? String ?? ""
            let ref = raw["pendingRef"] as? String ?? ""
            let action = raw["action"] as? String ?? ""
            let reason = raw["reason"] as? String ?? ""
            await MainActor.run { [weak self] in
                guard let self, generation == self.reloadGeneration else { return }
                if !root.isEmpty {
                    self.repoRoot = root
                }
                // What to offer, and the same no-op guard on both halves: a target
                // equal to what we already run means the updater hasn't re-checked
                // since the restart, and re-offering it would be an upgrade to here.
                //
                // Two halves because the channels target different things. On
                // release the target is a tag and `pendingVersion` carries it. On
                // main the target is a COMMIT: ui_state leaves pendingVersion empty
                // and puts the sha in `pendingRef`, so reading only the version field
                // showed "up to date" to a device whose own updater had already
                // decided to rebuild it — the button and the icon badge could never
                // appear on a main-channel device at all.
                //
                // The fallback is reached only when pendingVersion is ABSENT, never
                // when the guard above emptied it: on release, pendingRef holds the
                // tag, and falling through to it would re-offer the very no-op the
                // version guard just suppressed.
                let next: String
                if !pending.isEmpty {
                    next = (pending == AppVersion.current) ? "" : pending
                } else {
                    // Compared against the sha this bundle was BUILT from, not the
                    // checkout's HEAD: the checkout moves on a fetch, the bundle only
                    // on a rebuild, and it is the rebuild being offered.
                    next = (ref.isEmpty || ref == AppBuild.sha)
                        ? "" : String(ref.prefix(AppBuild.abbrev))
                }
                if next != self.pendingVersion { self.pendingVersion = next }
                let blocked = action == "blocked" ? reason : ""
                if blocked != self.blockedReason { self.blockedReason = blocked }
            }
        }
    }

    /// Ask the remote NOW, instead of waiting out the agent's 6-hourly timer.
    ///
    /// The button below only ever appears once a check has already FOUND
    /// something, so without this a device could sit hours behind a release
    /// with no way to ask.
    ///
    /// Deliberately not decided here: `--check-update --json` returns the
    /// wording AND the rules behind it (chiefly that run_once exits 0 both when
    /// a device is current and when another run holds the lock, so "up to date"
    /// may not be inferred from an exit code). Re-implementing that in Swift is
    /// how this app already came to disagree with itself about the presence
    /// staleness window — so this side only displays what Python decided.
    func checkNow() {
        guard !isChecking, !isUpdating else { return }
        isChecking = true
        checkResult = ""
        launchError = ""      // a fresh interaction supersedes the last one
        Task.detached(priority: .userInitiated) {
            // Launcher resolves the checkout (baked root, the updater's
            // state file, ~/AI_smartbar, a DMG's bundled backend) — a device
            // installed with --no-auto-update never writes repoRoot into the
            // state file, so the state-file-only lookup answered "✕ Could
            // not check" forever there.
            let answer = Launcher.json(["--check-update", "--json"]) ?? [:]
            await MainActor.run { [weak self] in
                guard let self else { return }
                self.isChecking = false
                // Every real outcome's wording comes from Python. This string
                // is the one case Python cannot describe: the helper did not
                // answer at all (missing checkout, unreadable JSON), so it is
                // deliberately different from any label check_outcome emits.
                self.checkResult = answer["label"] as? String ?? "✕ Could not check"
                self.reload(force: true)          // the run rewrote the state file
                if let title = answer["title"] as? String,
                   let body = answer["body"] as? String {
                    UsageStore.notify(title: title, body: body)
                }
                // Clear after a moment so the footer goes back to the
                // version — but only THIS check's result: two checks inside
                // 20 s let the first timer wipe the second's answer early.
                self.checkToken += 1
                let token = self.checkToken
                Task { @MainActor [weak self] in
                    try? await Task.sleep(nanoseconds: 20_000_000_000)
                    guard let self, self.checkToken == token,
                          !self.isChecking else { return }
                    self.checkResult = ""
                }
            }
        }
    }

    func installUpdate() {
        guard !isUpdating else { return }
        isUpdating = true
        triggeredAt = Date()
        launchError = ""
        checkResult = ""
        let uid = getuid()
        let root = repoRoot
        Task.detached(priority: .userInitiated) {
            if Self.startUpdater(uid: uid, root: root) { return }
            await MainActor.run { [weak self] in
                guard let self else { return }
                // Nothing is running, so the spinner must come down NOW
                // rather than at the 10-minute grace: a click that silently
                // starts nothing and then shows "Updating…" for ten minutes
                // is worse than one that plainly failed.
                self.isUpdating = false
                self.triggeredAt = nil
                // Same class as "✕ Could not check" below — the updater was
                // never reached, so Python has no wording for this either.
                self.launchError = "Could not start the updater"
            }
        }
    }

    /// Launches the updater out-of-process; true when something really started.
    ///
    /// Both arms are unwaitable by design (the callee restarts this app), so
    /// "did it work" can only mean "did the process spawn" — but that much
    /// has to be reported, because the no-agent-and-no-repoRoot case used to
    /// fall through both branches and launch nothing at all.
    nonisolated private static func startUpdater(uid: uid_t,
                                                 root: String) -> Bool {
        if agentInstalled() {
            // launchd owns the job, so it survives this app being restarted
            // by the update it is performing. Plain kickstart, NOT -k: -k
            // kills a running instance, and the agent writes pendingVersion
            // (which draws this very button) BEFORE its 1-3 minute build —
            // clicking "hurry up" killed the apply mid-install, with no
            // signal handler and no rollback. A job already running is the
            // update; kickstart of a running job is a harmless no-op.
            return spawnAndWait("/bin/launchctl",
                                ["kickstart", "gui/\(uid)/\(label)"])
        }
        // Device opted out of the agent: run the updater detached. The
        // checkout comes from the same resolution the other helpers use.
        let checkout = Launcher.path().map {
            String($0.dropLast("/bin/ai-smartbar".count))
        } ?? root
        guard !checkout.isEmpty else { return false }
        return spawn("/bin/sh",
                     ["-c", "nohup \"\(checkout)/bin/ai-smartbar\" --update "
                          + ">/dev/null 2>&1 &"])
    }

    /// launchctl returns immediately (only the JOB restarts this app), so it
    /// can be waited on — a plist that exists but is not bootstrapped fails
    /// instantly, and "Updating…" used to show for ten minutes anyway.
    nonisolated private static func spawnAndWait(_ executable: String,
                                                 _ arguments: [String]) -> Bool {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        do { try process.run() } catch { return false }
        process.waitUntilExit()
        return process.terminationStatus == 0
    }

    nonisolated private static func agentInstalled() -> Bool {
        let path = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(label).plist").path
        return FileManager.default.fileExists(atPath: path)
    }

    /// Fire and forget — never waited on: the callee restarts this process.
    /// Returns whether it was launched, which is all we can honestly observe.
    nonisolated private static func spawn(_ executable: String,
                                          _ arguments: [String]) -> Bool {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        do { try process.run() } catch { return false }
        return true
    }
}
