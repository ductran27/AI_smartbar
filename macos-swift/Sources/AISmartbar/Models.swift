// Data model + presentation logic, ported 1:1 from the unit-tested Python
// core (smartbar/core/model.py + cswap.py parser). Foundation-only: no UI
// imports, so this file is independent of SwiftUI availability.
import Foundation

// MARK: - Wire format (cswap list --json, schemaVersion 1; see
// tests/fixtures/cswap_list.json for a captured real payload)

struct CswapList: Decodable {
    var accounts: [CswapAccountRaw]?
}

struct CswapAccountRaw: Decodable {
    var number: Int?
    var email: String?
    var organizationUuid: String?
    var active: Bool?
    var usageStatus: String?
    var usage: CswapUsageRaw?
    var usageFetchedAt: String?    // when cswap actually read the usage API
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
    var switchable: Bool = false       // true when a switcher can activate this card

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
        return AccountState.text(forStatus: status)
    }

    /// Activating this slot would restore a dead stored credential.
    var switchBlocked: Bool { AccountState.switchBlocked(status: status) }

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
    private func menuBarMetric(for source: String) -> Metric? {
        if let exact = metrics.first(where: { $0.key == source }) {
            return exact
        }
        let suffix = ":\(source)"
        return metrics.first(where: { !$0.isScoped && $0.key.hasSuffix(suffix) })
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
        return menuBarMetric(for: source)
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
    /// time (the active account's, since that's what /usage shows too).
    var dataDate: Date? {
        activeAccount?.fetchedAt ?? accounts.compactMap { $0.fetchedAt }.max()
    }

    /// Best non-active account to switch to (most headroom), or nil.
    var bestSwitch: Account? {
        accounts.filter { !$0.active && $0.ok && !$0.metrics.isEmpty && !$0.switchBlocked }
            .min(by: { $0.worstPct < $1.worstPct })
    }

    /// The live login's own slot reports a dead stored credential — the
    /// state `cswap add` heals by re-capturing the live credential.
    var needsRecapture: Bool { activeAccount?.switchBlocked == true }

    static func parse(_ data: Data) throws -> Snapshot {
        let decoded: CswapList
        do {
            decoded = try JSONDecoder().decode(CswapList.self, from: data)
        } catch {
            throw CswapError.badJSON(String(describing: error))
        }
        let accounts: [Account] = (decoded.accounts ?? []).map { raw in
            let status = raw.usageStatus ?? ""
            let ok = status == "ok" && raw.usage != nil
            var metrics: [Metric] = []
            if ok, let usage = raw.usage {
                if let window = usage.fiveHour {
                    metrics.append(Metric(key: "5h", label: "5h",
                                          pct: window.pct ?? 0,
                                          resetsAt: window.resetsAt ?? "",
                                          countdown: window.countdown ?? ""))
                }
                if let window = usage.sevenDay {
                    metrics.append(Metric(key: "7d", label: "7d",
                                          pct: window.pct ?? 0,
                                          resetsAt: window.resetsAt ?? "",
                                          countdown: window.countdown ?? ""))
                }
                if let window = usage.spend {
                    // resetsAt/countdown carried through like every other
                    // window: MetricBarRow renders a countdown for whatever
                    // it is given, so dropping them here was the Spend row
                    // showing a reset time on Linux/Windows and nothing on
                    // macOS. Pinned by test_cswap_parity.py's
                    // TestEveryWindowKeepsItsResetTime.
                    metrics.append(Metric(key: "spend", label: "Spend",
                                          pct: window.pct ?? 0,
                                          resetsAt: window.resetsAt ?? "",
                                          countdown: window.countdown ?? ""))
                }
                for scoped in usage.scoped ?? [] {
                    let name = (scoped.name?.isEmpty == false) ? scoped.name! : "?"
                    metrics.append(Metric(key: "scoped:\(name)", label: name,
                                          pct: scoped.pct ?? 0,
                                          resetsAt: scoped.resetsAt ?? "",
                                          countdown: scoped.countdown ?? ""))
                }
            }
            return Account(number: raw.number ?? 0,
                           email: raw.email ?? "?",
                           orgUuid: raw.organizationUuid ?? "",
                           active: raw.active ?? false,
                           ok: ok,
                           status: status,
                           metrics: metrics,
                           fetchedAt: TimeRemaining.parseISO(raw.usageFetchedAt ?? ""))
        }
        return Snapshot(accounts: accounts)
    }
}


// MARK: - System tab payload (ai-smartbar --sysmon --json / --stream)
// ONE SHARED ANSWER, NOT A SWIFT PORT: every string here — captions, meta,
// the leftovers chip and foot, the kill token — is formed by
// smartbar/core/sysmon.py. Swift decodes and lays out; it maps nothing, has
// no rule, no threshold and no wording of its own (pinned by
// tests/test_sysmon_parity.py).

struct SystemPayload: Decodable, Equatable {
    var live: Bool
    var pollInterval: Int?   // the device's configured poll period (seconds)
    var machine: SysMachine
    var cpu: SysCPU
    var history: SysHistory
    var mem: SysMem
    var leftovers: SysGroup
    var busy: SysGroup
}

struct SysMachine: Decodable, Equatable {
    var caption: String
}

struct SysCPU: Decodable, Equatable {
    var pct: Int
    var cores: [Int]
    var caption: String
}

struct SysHistory: Decodable, Equatable {
    // A missing minute (sleep, app not running) decodes as nil — an honest
    // gap the strip draws as track-only, never smeared over.
    var pct: [Int?]
    var peakText: String
    var lastPct: Int
}

struct SysMem: Decodable, Equatable {
    var pct: Double
    var caption: String
    // Memory now carries its own 60-minute trend, the same SysHistory shape as
    // CPU (core/sysmon.build_view), so both draw as one chart.
    var history: SysHistory
}

struct SysGroup: Decodable, Equatable {
    var chip: String?
    var caption: String?
    var foot: String?
    var rows: [ProcRow]
    var burning: Int?      // leftovers: burning count over the FULL set
    var more: Int?         // leftovers: rows beyond the displayed cap
    var autoKill: Bool?    // leftovers: effective auto-kill state
    var junkTokens: [String]? // leftovers: safe orphaned junk kill tokens
}

struct ProcRow: Decodable, Equatable, Identifiable {
    var token: String
    var kind: String       // junk / idle / hot / session / system
    var name: String
    var sub: String
    var meta: String
    var burning: Bool?     // leftovers only
    var killable: Bool?    // busy only; absent (nil) on leftovers = killable

    var id: String { token }
    var isKillable: Bool { killable ?? true }
}
