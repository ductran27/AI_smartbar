// Moves to another Claude account before the one in use reaches a limit,
// through `ai-smartbar --auto-switch` once a minute. core/auto_switch.py
// decides, and words everything shown here. Owned by UsageStore.
import AppKit

@MainActor
final class AutoSwitchStatus: ObservableObject {
    @Published private(set) var on = false { didSet { holdOffAppNap() } }
    /// False while claude-swap is too old to switch safely by itself.
    @Published private(set) var available = false
    /// The last switch, or what is wrong; "" when there is nothing to say.
    @Published private(set) var text = ""

    /// Mirror of auto_switch.EVERY_SECONDS.
    static let everySeconds: TimeInterval = 60

    /// Runs the launcher with one action; its JSON or nil.
    typealias Launch = @Sendable (String) -> [String: Any]?
    private let launch: Launch
    private let isOnInFile: () -> Bool
    private let notify: (String, String) -> Void
    private var timer: Timer?
    private var wakeObserver: NSObjectProtocol?
    private var isLooking = false
    private var generation = 0
    private var trackingEnabled = false { didSet { holdOffAppNap() } }
    private(set) var activity: NSObjectProtocol?

    /// Called after a switch, to show the account now in use.
    var onSwitched: () -> Void = {}
    /// Called with why it could not be turned on.
    var onError: (String) -> Void = { _ in }

    init(launch: @escaping Launch = { Launcher.json(["--auto-switch", $0]) },
         isOnInFile: @escaping () -> Bool = { AutoSwitchStatus.readFile() },
         notify: @escaping (String, String) -> Void = {
             UsageStore.notify(title: $0, body: $1)
         }) {
        self.launch = launch
        self.isOnInFile = isOnInFile
        self.notify = notify
        // The timer stands still while the Mac sleeps.
        wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification, object: nil, queue: .main
        ) { [weak self] _ in
            Task { @MainActor in self?.look() }
        }
    }

    deinit {
        timer?.invalidate()
        if let activity { ProcessInfo.processInfo.endActivity(activity) }
        if let wakeObserver {
            NSWorkspace.shared.notificationCenter.removeObserver(wakeObserver)
        }
    }

    /// Follows the Claude tracker: switched off, nothing of Claude runs.
    func setEnabled(_ enabled: Bool) {
        trackingEnabled = enabled
        timer?.invalidate()
        timer = nil
        guard enabled else { return }
        let timer = Timer.scheduledTimer(
            withTimeInterval: Self.everySeconds, repeats: true
        ) { [weak self] _ in
            Task { @MainActor in self?.look() }
        }
        timer.tolerance = 5
        self.timer = timer
        run("status")
    }

    /// macOS slows the timers of an app nobody looks at, and that is when
    /// this has to work. The Mac may still go to sleep.
    private func holdOffAppNap() {
        if on && trackingEnabled {
            guard activity == nil else { return }
            activity = ProcessInfo.processInfo.beginActivity(
                options: .userInitiatedAllowingIdleSystemSleep,
                reason: "Watching the limits of the Claude account in use")
        } else if let activity {
            ProcessInfo.processInfo.endActivity(activity)
            self.activity = nil
        }
    }

    func refresh() { run("status") }

    func setOn(_ next: Bool) {
        on = next
        text = ""
        run(next ? "on" : "off")
    }

    /// The choice as auto_switch.py saved it.
    nonisolated private static func readFile() -> Bool {
        guard let data = try? Data(contentsOf: Launcher.cacheFile("auto-switch.json")),
              let state = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else { return false }
        return state["on"] as? Bool ?? false
    }

    /// One look, when it is on and none is running.
    func look() {
        // It can also be turned on from a terminal.
        guard trackingEnabled, !isLooking, on || isOnInFile() else { return }
        isLooking = true
        run("once")
    }

    private func run(_ action: String) {
        // The answer of an older question must not undo a click.
        if action != "once" { generation += 1 }
        let current = generation
        Task.detached(priority: .utility) { [launch] in
            let answer = launch(action)
            await MainActor.run { [weak self] in
                guard let self else { return }
                if action == "once" { self.isLooking = false }
                self.take(answer, action: action, isLatest: current == self.generation)
            }
        }
    }

    private func take(_ answer: [String: Any]?, action: String, isLatest: Bool) {
        if let title = answer?["title"] as? String, !title.isEmpty {
            notify(title, answer?["body"] as? String ?? "")
        }
        if answer?["switched"] as? Bool == true { onSwitched() }
        guard isLatest else { return }
        guard let answer else {
            if action == "on" { on = false }
            if action == "on" || action == "off" { onError("the helper did not answer") }
            return
        }
        let wasOn = on && action != "on"
        on = answer["on"] as? Bool ?? false
        available = answer["available"] as? Bool ?? false
        text = answer["text"] as? String ?? ""
        if let error = answer["error"] as? String, !error.isEmpty { onError(error) }
        // Just turned on, or found on at launch: do not wait a minute.
        if on, !wasOn, action != "once" { look() }
    }
}
