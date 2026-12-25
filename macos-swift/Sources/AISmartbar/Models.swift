// Data model + presentation logic, ported 1:1 from the unit-tested Python
// core (smartbar/core/model.py + cswap.py parser). Foundation-only: no UI
// imports, so this file is independent of SwiftUI availability.
import Foundation

// MARK: - Wire format (cswap list --json, schemaVersion 1; see
// tests/fixtures/cswap_list.json for a captured real payload)

struct CswapList: Decodable {
    var accounts: [CswapAccountRaw]?
    // Each message names the two slots it is about in its text only.
    var duplicateAccountWarnings: [String]?
    var lockstepUsageWarnings: [String]?
}

struct CswapAccountRaw: Decodable {
    var number: Int?
    var email: String?
    var organizationUuid: String?
    var active: Bool?
    var usageStatus: String?
    var usage: CswapUsageRaw?
    var usageFetchedAt: String?    // when cswap actually read the usage API
    // Sent by newer engines for an account whose usage read failed.
    var lastGoodUsage: CswapUsageRaw?
    var lastGoodFetchedAt: String?
    var usageError: String?
    var usageRetryAt: String?
    var loginExpiresAt: String?
    var disabled: Bool?
}

struct CswapUsageRaw: Decodable {
    var fiveHour: CswapWindowRaw?
    var sevenDay: CswapWindowRaw?
    var spend: CswapWindowRaw?
    var scoped: [CswapScopedRaw]?
}

struct CswapWindowRaw: Decodable {
    var pct: Double?
    var resetsAt: String?
    var countdown: String?
}

struct CswapScopedRaw: Decodable {
    var name: String?
    var pct: Double?
    var resetsAt: String?
    var countdown: String?
}

// MARK: - Domain
// v3 semantics: every user-visible number is "% used" (the /usage scale);
// the 5-step status ramp is judged on usage and bars/pills FILL as tokens
// are spent (mirror of smartbar/core/model.py).

/// The used ramp — green → yellow → low → critical → full (purple, spent) —
/// plus `gray`, which is OFF that ramp: it means "no measurement at all".
enum Status: String {
    case green, yellow, low, critical, full, gray
}

enum Thresholds {
    /// Read once: `ProcessInfo.environment` rebuilds a dictionary on every
    /// access, and status(forUsedPct:) runs for every row on every render.
    private static let environment = ProcessInfo.processInfo.environment

    static func envDouble(_ name: String, _ fallback: Double) -> Double {
        guard let raw = environment[name],
              let value = Double(raw) else { return fallback }
        return value
    }

    private static func value(_ name: String, _ fallback: Double) -> Double {
        if environment["SMARTBAR_TEST_THRESHOLD"] != nil {
            return envDouble("SMARTBAR_TEST_THRESHOLD", fallback)
        }
        return envDouble(name, fallback)
    }

    static var yellow: Double { value("SMARTBAR_YELLOW", 50) }
    static var low: Double { value("SMARTBAR_LOW", 75) }
    static var red: Double { value("SMARTBAR_RED", 90) }

    static func status(forUsedPct pct: Double) -> Status {
        let used = max(0, pct)
        if used >= 100 { return .full }   // spent, not merely critical
        if used >= red { return .critical }
        if used >= low { return .low }
        if used >= yellow { return .yellow }
        return .green
    }
}

/// Card/row explanation for a cswap usageStatus without usable usage data
/// (mirror of model.STATE_TEXT).
enum AccountState {
    static func text(forStatus status: String) -> String {
        switch status {
        case "capturing":
            return "Signed in. Loading usage…"
        case "relogin_required":
            return "Re-login required — sign in as this account in Claude Code once"
        case "token_expired":
            return "Token expired — Claude Code refreshes it on next use"
        case "keychain_unavailable":
            return "Keychain locked — credentials unreadable"
        case "no_credentials":
            return "No stored credentials"
        case "api_key":
            return "API-key account — no subscription usage"
        case "unavailable":
            return "Usage not available"
        case "foreign_credential":
            return "Claude Code is using another account's login"
        default:
            return "No usage data"
        }
    }

    /// Slots whose STORED credential is dead: switching to one would
    /// restore a credential Anthropic already rejected.
    static func switchBlocked(status: String) -> Bool {
        status == "relogin_required" || status == "no_credentials"
    }
}

struct Metric: Identifiable, Equatable {
    var key: String        // "5h", "7d", "spend", or "scoped:<Name>"
    var label: String      // "5h", "7d", "Spend", "Fable"
    var pct: Double        // % used, as reported by cswap (the /usage scale)
    var resetsAt: String
    var countdown: String  // preformatted by cswap, e.g. "4h 3m"
    var detail: String = "" // optional hover tooltip (e.g. AGY model group)

    var id: String { key }
    var status: Status { Thresholds.status(forUsedPct: pct) }

    /// `countdown` only counts when there is no resetsAt to count from:
    /// cswap re-formats it on every list call, so comparing it made every
    /// poll look like a change and re-rendered every card for nothing.
    static func == (lhs: Metric, rhs: Metric) -> Bool {
        lhs.key == rhs.key && lhs.label == rhs.label && lhs.pct == rhs.pct
            && lhs.resetsAt == rhs.resetsAt && lhs.detail == rhs.detail
            && (!lhs.resetsAt.isEmpty || lhs.countdown == rhs.countdown)
    }
    var isScoped: Bool { key.hasPrefix("scoped:") }

    var usedPct: Int { Int(max(0, pct).rounded()) }

    /// Countdown recomputed from the absolute reset time so the wait shown
    /// stays live however old the snapshot is; cswap's fetch-time string is
    /// the fallback when resetsAt is unparseable.
    func liveCountdown(now: Date = Date()) -> String {
        TimeRemaining.countdown(to: resetsAt, now: now) ?? countdown
    }

    /// How far through its reset window this metric is, 0...1, or nil —
    /// mirror of model.pace_fraction. nil when metricWindowSeconds(key)
    /// says the window has no stated length, when resetsAt is empty or
    /// unparseable, or when the reset has already passed (nothing left to
    /// pace against). Otherwise `1 - (time left) / (window length)`,
    /// clamped to 0...1: 0 right after a reset, 1 right before the next
    /// one — "how far through this window are we", independent of how
    /// much of the budget is actually spent (that's `fraction`).
    func paceFraction(now: Date = Date()) -> Double? {
        guard let window = metricWindowSeconds(forKey: key) else { return nil }
        guard let resets = TimeRemaining.parseISO(resetsAt) else { return nil }
        let remaining = resets.timeIntervalSince(now)
        guard remaining > 0 else { return nil }
        return min(max(1 - remaining / window, 0), 1)
    }
}

/// Mirror of model.window_seconds: the length of the reset window a metric
/// KEY names, in seconds, or nil when the window has no stated length.
/// Only "<n>h"/"<n>d" keys (Claude Code's "5h"/"7d", and whatever shape
/// core/codex.py._window_key emits for a Codex rate-limit window — it
/// follows this exact pattern) have one. "spend" and every "scoped:<Name>"
/// per-model bucket carry a reset TIME (resetsAt) but no window LENGTH
/// cswap tells us, so they get nil here rather than a guessed length
/// paceFraction() could silently be wrong about.
private func metricWindowSeconds(forKey key: String) -> Double? {
    guard key.range(of: #"^(?:[a-z0-9_-]+:)?(\d+)[hd]$"#, options: .regularExpression) != nil
    else { return nil }
    let span = key.split(separator: ":").last ?? Substring(key)
    let digits = span.dropLast()
    guard let amount = Double(digits) else { return nil }
    return amount * (key.hasSuffix("d") ? 86400 : 3600)
}

struct Account: Identifiable, Equatable {
    var number: Int
    var email: String
    var orgUuid: String = ""      // cswap organizationUuid; see identity
    var active: Bool
    var ok: Bool           // usageStatus == "ok" and usage present
    var status: String     // raw cswap usageStatus ("" when absent)
    var metrics: [Metric]
    var fetchedAt: Date?   // usageFetchedAt: when the measurement was taken
    // "claude" (cswap slots) or "openai" (OpenAIStatus). OpenAI cards have
    // no switch button and must not borrow the Claude plan badge or device
    // count for the same address (pinned by TestOpenAIParity).
    var provider: String = "claude"
    var plan: String = ""              // OpenAI/AGY cards carry their badge inline
    var stateTextOverride: String = "" // display text computed by Python
    var savedResetsText: String = ""   // ditto: "1 saved reset, use by 3 Jan"
    var switchable: Bool = false       // true when a switcher can activate this card
    /// The last reading of an account whose newest usage read failed, and
    /// when it was taken. Kept apart from `metrics` so that only the card
    /// shows it: alerts, best switch, the icon and warm-up must not act on
    /// old figures.
    var lastGood: [Metric] = []
    var lastGoodAt: Date?
    var usageError: String = ""        // why the read failed ("http-429", "timeout")
    var retryAt: Date?                 // when cswap reads the usage again
    var disabled: Bool = false         // held out of rotation in cswap
    var warning: String = ""           // cswap thinks two slots hold one login
    var sharesLogin: Bool = false      // ... and has proof of it
    var loginEnds: Date?               // when this login has to be renewed

    var id: Int { number }

    /// Key for per-account Python answers (plan badge, device count) —
    /// mirror of core/model.account_identity. The address alone is not an
    /// account: one email can hold an Enterprise seat and a personal Max
    /// org (pinned by tests/test_model_parity.py).
    var identity: String { orgUuid.isEmpty ? email : "\(email)|\(orgUuid)" }

    /// Explanation shown when there is no usable usage data ("" otherwise).
    var stateText: String {
        if !stateTextOverride.isEmpty && metrics.isEmpty {
            return stateTextOverride
        }
        if ok { return metrics.isEmpty ? "No usage data" : "" }
        var text = AccountState.text(forStatus: status)
        if status == "unavailable" {
            if usageError == "http-429" { text = "Rate limited" }
            if let retryAt {
                text += ". Retry at \(retryAt.formatted(date: .omitted, time: .shortened))"
            }
        }
        return text
    }

    /// The last reading to draw on a card that has no current one, without
    /// the windows that have reset since: their figure is wrong now, not
    /// only old. Mirror of model.old_metrics.
    func oldMetrics(now: Date = Date()) -> [Metric] {
        guard metrics.isEmpty else { return [] }
        return lastGood.filter { metric in
            guard let resets = TimeRemaining.parseISO(metric.resetsAt) else { return true }
            return resets > now
        }
    }

    /// The line on a card without a current reading: its state, and the age
    /// of the old bars under it. `captureError` is why the login in use could
    /// not be stored; it replaces "sign in again" on the card of that login,
    /// where the user has just signed in. With `canSignIn` the card has a
    /// button that says how. Mirror of model.card_text.
    func cardText(now: Date = Date(), captureError: String = "",
                  canSignIn: Bool = false) -> String {
        var text = stateText.isEmpty ? "No usage data" : stateText
        if signedOut { text = "No usage left to show" }
        if canSignIn && status == "relogin_required" { text = "Re-login required" }
        if !captureError.isEmpty && active && switchBlocked {
            text = "Login not saved: \(captureError)"
        }
        if let lastGoodAt, !oldMetrics(now: now).isEmpty {
            let end = text.hasSuffix("…") || text.hasSuffix(".") ? "" : "."
            text += "\(end) \(Self.readAge(lastGoodAt, now: now))"
        }
        return text
    }

    /// "Read 3h 5m ago".
    static func readAge(_ date: Date, now: Date = Date()) -> String {
        "Read \(TimeRemaining.span(from: date, to: now)) ago"
    }

    /// A remembered login that can only be looked at. Its card says so in a
    /// chip, where the active card says ACTIVE. Mirror of model.signed_out.
    var signedOut: Bool { status == "signed_out" && !active && !switchable }

    /// The line above the bars about a login two slots share.
    func warningText(canSignIn: Bool = false) -> String {
        sharesLogin && !canSignIn ? "\(warning). Sign in again" : warning
    }

    /// Mirror of model.LOGIN_WARN_DAYS.
    static let loginWarnDays: Double = 3

    /// "Login ends 26 Dec at 16:26" during its last days, else "". Mirror of
    /// model.login_ends_text.
    func loginEndsText(now: Date = Date()) -> String {
        guard let loginEnds, !switchBlocked,
              loginEnds.timeIntervalSince(now) <= Self.loginWarnDays * 86400
        else { return "" }
        if loginEnds <= now { return "Login has ended" }
        return "Login ends " + loginEnds.formatted(
            .dateTime.day().month(.abbreviated).hour().minute())
    }

    /// Whether this slot is the one of `login`.
    func holds(_ login: ClaudeLogin) -> Bool {
        number > 0 && email == login.email
            && (orgUuid == login.orgUuid || orgUuid.isEmpty || login.orgUuid.isEmpty)
    }

    /// Only a new sign-in to this slot helps.
    var needsSignIn: Bool { provider == "claude" && (switchBlocked || sharesLogin) }

    /// Activating this slot would restore a dead stored credential.
    var switchBlocked: Bool { AccountState.switchBlocked(status: status) }

    /// Not a login that is in place: the next read would bring it back. A
    /// ChatGPT login of another Codex home is in place without being active.
    /// Mirror of popover_layout._removable.
    var removable: Bool {
        !active && !(provider == "openai" && status != "signed_out")
    }

    /// Claude Code holds another account's login under this one's name.
    /// Switching to this same slot puts its own login back.
    var needsRestore: Bool { active && status == "foreign_credential" }

    var generalWorst: Metric? {
        metrics.filter { !$0.isScoped }.max(by: { $0.pct < $1.pct })
    }

    var worstPct: Double { metrics.map { $0.pct }.max() ?? 0 }
    var worstUsedPct: Int { Int(max(0, worstPct).rounded()) }
    var worstStatus: Status {
        metrics.max(by: { $0.pct < $1.pct })?.status ?? .gray
    }

    /// Mirror of model.dot_style. v3 paints a dot gray at 100% used, which is
    /// the very same gray a dataless account gets — so "the Fable bucket is
    /// spent" and "this slot's credential is dead" rendered identically.
    /// Hollow means there is NO measurement behind the dot.
    var dotHollow: Bool { metrics.isEmpty }

    /// States for the twin-pill icon: general all-models pill first (or one
    /// pill per non-scoped prefix group for providers like Gemini/AGY that
    /// report `gemini:*` and `3p:*` buckets), then one pill per scoped
    /// (per-model) metric. Pills FILL as tokens are spent. Empty when there is
    /// no data (the renderer draws the hollow "?" state).
    var pillStates: [(fraction: Double, status: Status)] {
        var states: [(fraction: Double, status: Status)] = []
        var unprefixed: [Metric] = []
        var groupOrder: [String] = []
        var grouped: [String: [Metric]] = [:]
        var scoped: [Metric] = []
        for metric in metrics {
            if metric.isScoped {
                scoped.append(metric)
            } else if let colon = metric.key.firstIndex(of: ":") {
                let prefix = String(metric.key[..<colon])
                if grouped[prefix] == nil {
                    groupOrder.append(prefix)
                    grouped[prefix] = []
                }
                grouped[prefix]?.append(metric)
            } else {
                unprefixed.append(metric)
            }
        }
        if let general = unprefixed.max(by: { $0.pct < $1.pct }) {
            states.append((min(general.pct, 100) / 100, general.status))
        }
        for prefix in groupOrder {
            if let worst = grouped[prefix]?.max(by: { $0.pct < $1.pct }) {
                states.append((min(worst.pct, 100) / 100, worst.status))
            }
        }
        for metric in scoped {
            states.append((min(metric.pct, 100) / 100, metric.status))
        }
        return states
    }

    /// One-line "% used" summary (accessibility label for the icon).
    var summary: String {
        if metrics.isEmpty { return stateText.isEmpty ? "no usage data" : stateText }
        return metrics.map { "\($0.label) \($0.usedPct)% used" }
            .joined(separator: " · ")
    }

    /// Multi-line hover tooltip body for the menu-bar icon: the account
    /// address, then one line per metric with its "% used" and live reset
    /// countdown ("5h 47% used · resets in 2h 13m"). `now` is injected so the
    /// countdown is testable against a fixed clock. When a metric has no
    /// usable countdown at all (unparseable resetsAt and no fetch-time
    /// fallback), its "· resets in …" clause is dropped rather than shown
    /// blank. The one-line `summary` stays the concise VoiceOver label; this
    /// is the sighted-hover counterpart, richer because a tooltip has room.
    func tooltip(now: Date = Date()) -> String {
        guard !metrics.isEmpty else { return "\(email)\n\(summary)" }
        let lines = metrics.map { metric -> String in
            let left = metric.liveCountdown(now: now)
            let resets = left.isEmpty ? "" : " · resets in \(left)"
            return "\(metric.label) \(metric.usedPct)% used\(resets)"
        }
        return ([email] + lines).joined(separator: "\n")
    }

    /// Resolves the metric a menu-bar readout (`5h` / `7d`) reads: exact key
    /// match first (Claude, OpenAI), else the first non-scoped grouped key
    /// ending in `:<source>` (e.g. `gemini:5h`, `gemini:7d`).
    private func windowMetric(for source: String) -> Metric? {
        if let exact = metrics.first(where: { $0.key == source }) {
            return exact
        }
        let suffix = ":\(source)"
        return metrics.first(where: { !$0.isScoped && $0.key.hasSuffix(suffix) })
    }

    /// The same, for the readout: an account without a 5 hour window reads
    /// its weekly one instead.
    private func menuBarMetric(for source: String) -> Metric? {
        windowMetric(for: source) ?? (source == "5h" ? windowMetric(for: "7d") : nil)
    }

    /// The optional text beside the menu-bar icon — mirror of
    /// model.menu_bar_label (pinned by tests/test_menubar_label_parity.py).
    /// `mode` is what to show ("percentLeft" / "reset"; "off" or an absent
    /// window yields ""), `source` which window to read ("5h" or the "7d"
    /// weekly limit) — both are the literal @AppStorage values. Returns ""
    /// whenever there is nothing honest to show, and the caller draws the
    /// icon alone.
    func menuBarLabel(mode: String, source: String, now: Date = Date()) -> String {
        if mode == "off" { return "" }
        guard let metric = menuBarMetric(for: source) else { return "" }
        switch mode {
        case "percentLeft": return "\(max(0, 100 - metric.usedPct))%"
        case "reset": return metric.liveCountdown(now: now)
        default: return ""
        }
    }

    /// The status of the window a menu-bar label reads, so the text can be
    /// tinted the same green→red the pill is — nil when that window is absent.
    func menuBarLabelStatus(source: String) -> Status? {
        menuBarMetric(for: source)?.status
    }

    /// Scoped pill states for grouped providers (Gemini/AGY):
    /// - `"gemini"`: the `gemini:*` windows (e.g. Gemini 5h, Gemini 7d)
    /// - `"3p"`: the `3p:*` windows (e.g. Claude 5h, Claude 7d)
    /// - `"worst"` (default): one pill per group (`[Gemini worst, Claude worst]`)
    func pillStates(scope: String) -> [(fraction: Double, status: Status)] {
        guard scope == TrackerPreference.agyScopeGemini
           || scope == TrackerPreference.agyScopeClaude else {
            return pillStates
        }
        let prefix = "\(scope):"
        let scopedMetrics = metrics.filter { $0.key.hasPrefix(prefix) }
        guard !scopedMetrics.isEmpty else { return pillStates }
        return scopedMetrics.map { (min($0.pct, 100) / 100, $0.status) }
    }

    /// Resolves a menu-bar metric for grouped providers honouring `scope`:
    /// `"gemini"` → `gemini:<source>`, `"3p"` → `3p:<source>`, `"worst"` →
    /// highest-usage bucket ending in `:<source>` across all non-scoped groups.
    private func menuBarMetric(for source: String, scope: String) -> Metric? {
        if scope == TrackerPreference.agyScopeGemini
           || scope == TrackerPreference.agyScopeClaude {
            let keyed = "\(scope):\(source)"
            if let match = metrics.first(where: { $0.key == keyed }) {
                return match
            }
        } else if scope == TrackerPreference.agyScopeWorst {
            let suffix = ":\(source)"
            let matches = metrics.filter { !$0.isScoped && $0.key.hasSuffix(suffix) }
            if let worst = matches.max(by: { $0.pct < $1.pct }) {
                return worst
            }
        }
        if let metric = windowMetric(for: source) { return metric }
        return source == "5h" ? menuBarMetric(for: "7d", scope: scope) : nil
    }

    func menuBarLabel(mode: String, source: String, scope: String,
                      now: Date = Date()) -> String {
        if mode == "off" { return "" }
        guard let metric = menuBarMetric(for: source, scope: scope) else { return "" }
        switch mode {
        case "percentLeft": return "\(max(0, 100 - metric.usedPct))%"
        case "reset": return metric.liveCountdown(now: now)
        default: return ""
        }
    }

    func menuBarLabelStatus(source: String, scope: String) -> Status? {
        menuBarMetric(for: source, scope: scope)?.status
    }

    func worstPct(scope: String) -> Double {
        if scope == TrackerPreference.agyScopeGemini
           || scope == TrackerPreference.agyScopeClaude {
            let prefix = "\(scope):"
            let matching = metrics.filter { $0.key.hasPrefix(prefix) }
            if let maxPct = matching.map(\.pct).max() {
                return maxPct
            }
        }
        return worstPct
    }
}

struct Snapshot: Equatable {
    var accounts: [Account]

    var activeAccount: Account? { accounts.first(where: { $0.active }) }

    /// When cswap last measured usage at the API — the honest "Updated"
    /// time (the active account's, since that's what /usage shows too). nil
    /// when that account has no reading: another account's time would vouch
    /// for figures that are not there.
    var dataDate: Date? {
        guard let active = activeAccount else {
            return accounts.compactMap { $0.fetchedAt }.max()
        }
        return active.fetchedAt
    }

    /// Best non-active account to switch to (most headroom), or nil when each
    /// of them is used up or held out of rotation.
    var bestSwitch: Account? {
        accounts.filter { !$0.active && $0.ok && !$0.metrics.isEmpty && !$0.disabled
                && !$0.switchBlocked && $0.worstPct < Thresholds.red }
            .min(by: { $0.worstPct < $1.worstPct })
    }

    /// The line shown while no account is active, and whether it is a warning.
    /// Only a save that was tried can have failed: signed out, there is
    /// nothing to save. Mirror of popover_layout._no_active_text.
    func noActiveText(
        captureError: String,
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> (text: String, warns: Bool) {
        let noAccounts = "No accounts yet — sign in to Claude Code and it will be registered automatically"
        func idle(_ login: ClaudeLogin?) -> String? {
            RecapturePolicy.idleReason(for: self, login: login, environment: environment)
        }
        if captureError.isEmpty {
            return (accounts.isEmpty ? noAccounts : "Current login isn't registered", false)
        }
        if captureError == idle(ClaudeLogin()) {
            return (accounts.isEmpty ? noAccounts : captureError, false)
        }
        if captureError == idle(nil) { return (captureError, false) }
        return ("Login not saved: \(captureError)", true)
    }

    /// Give each account without a reading the last one it had. Newer engines
    /// send it themselves; this covers the older ones, for as long as the app
    /// runs. Mirror of model.keep_last_good.
    mutating func keepLastGood(from previous: Snapshot?) {
        guard let previous else { return }
        for index in accounts.indices {
            let account = accounts[index]
            guard account.metrics.isEmpty, account.lastGood.isEmpty,
                  let old = previous.accounts.last(where: {
                      $0.identity == account.identity
                  }) else { continue }
            if !old.metrics.isEmpty, let readAt = old.fetchedAt {
                accounts[index].lastGood = old.metrics
                accounts[index].lastGoodAt = readAt
            } else {
                accounts[index].lastGood = old.lastGood
                accounts[index].lastGoodAt = old.lastGoodAt
            }
        }
    }

    /// Put cswap's "two slots hold one login" warnings on the cards. Mirror
    /// of cswap._mark_warnings.
    private mutating func markWarnings(_ messages: [String]?, proven: Bool,
                                       _ text: (String) -> String) {
        for message in messages ?? [] {
            let slots = message.matches(of: #/Account-(\d+)/#).prefix(2)
                .compactMap { Int($0.1) }
                .compactMap { slot in accounts.firstIndex { $0.number == slot } }
            guard slots.count == 2 else { continue }
            for (index, other) in [(slots[0], slots[1]), (slots[1], slots[0])] {
                accounts[index].warning = text(
                    accounts[other].email != accounts[index].email
                        ? accounts[other].email : "slot \(accounts[other].number)")
                accounts[index].sharesLogin = proven
            }
        }
    }

    /// The live login's own slot reports a dead stored credential — the
    /// state `cswap add` heals by re-capturing the live credential.
    var needsRecapture: Bool { activeAccount?.switchBlocked == true }

    /// Show the login that `cswap add` is about to store as loading, with a
    /// card of its own when it has no slot yet. Mirror of
    /// model.mark_capturing.
    mutating func markCapturing(_ login: ClaudeLogin?) {
        if let index = accounts.firstIndex(where: { $0.active }) {
            accounts[index].status = "capturing"
        } else if let login, !login.email.isEmpty {
            accounts.append(Account(number: 0, email: login.email,
                                    orgUuid: login.orgUuid, active: true,
                                    ok: false, status: "capturing",
                                    metrics: [], fetchedAt: nil))
        }
    }

    static func parse(_ data: Data) throws -> Snapshot {
        let decoded: CswapList
        do {
            decoded = try JSONDecoder().decode(CswapList.self, from: data)
        } catch {
            throw CswapError.badJSON(String(describing: error))
        }
        // A window without a figure is left out: drawn as 0% it reads as a
        // free account and becomes the best one to switch to.
        func rows(_ usage: CswapUsageRaw?) -> [Metric] {
            var rows: [Metric] = []
            if let window = usage?.fiveHour, let pct = window.pct {
                rows.append(Metric(key: "5h", label: "5h", pct: pct,
                                   resetsAt: window.resetsAt ?? "",
                                   countdown: window.countdown ?? ""))
            }
            if let window = usage?.sevenDay, let pct = window.pct {
                rows.append(Metric(key: "7d", label: "7d", pct: pct,
                                   resetsAt: window.resetsAt ?? "",
                                   countdown: window.countdown ?? ""))
            }
            if let window = usage?.spend, let pct = window.pct {
                // resetsAt/countdown carried through like every other
                // window: MetricBarRow renders a countdown for whatever
                // it is given, so dropping them here was the Spend row
                // showing a reset time on Linux/Windows and nothing on
                // macOS. Pinned by test_cswap_parity.py's
                // TestEveryWindowKeepsItsResetTime.
                rows.append(Metric(key: "spend", label: "Spend", pct: pct,
                                   resetsAt: window.resetsAt ?? "",
                                   countdown: window.countdown ?? ""))
            }
            for scoped in usage?.scoped ?? [] {
                guard let pct = scoped.pct else { continue }
                let name = (scoped.name?.isEmpty == false) ? scoped.name! : "?"
                rows.append(Metric(key: "scoped:\(name)", label: name, pct: pct,
                                   resetsAt: scoped.resetsAt ?? "",
                                   countdown: scoped.countdown ?? ""))
            }
            return rows
        }
        let accounts: [Account] = (decoded.accounts ?? []).map { raw in
            let status = raw.usageStatus ?? ""
            let ok = status == "ok" && raw.usage != nil
            var account = Account(number: raw.number ?? 0,
                                  email: raw.email ?? "?",
                                  orgUuid: raw.organizationUuid ?? "",
                                  active: raw.active ?? false,
                                  ok: ok,
                                  status: status,
                                  metrics: ok ? rows(raw.usage) : [],
                                  fetchedAt: TimeRemaining.parseISO(raw.usageFetchedAt ?? ""))
            account.usageError = raw.usageError ?? ""
            account.retryAt = TimeRemaining.parseISO(raw.usageRetryAt ?? "")
            account.disabled = raw.disabled ?? false
            account.loginEnds = TimeRemaining.parseISO(raw.loginExpiresAt ?? "")
            if !ok, let readAt = TimeRemaining.parseISO(raw.lastGoodFetchedAt ?? "") {
                account.lastGood = rows(raw.lastGoodUsage)
                account.lastGoodAt = readAt
            }
            return account
        }
        var snapshot = Snapshot(accounts: accounts)
        // The proven kind last, so it wins over the one that only compares
        // usage.
        snapshot.markWarnings(decoded.lockstepUsageWarnings, proven: false) {
            "Same usage as \($0). May be one login"
        }
        snapshot.markWarnings(decoded.duplicateAccountWarnings, proven: true) {
            "Same login as \($0)"
        }
        return snapshot
    }
}
