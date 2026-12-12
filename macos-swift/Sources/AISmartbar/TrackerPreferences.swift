// User-level tracker toggles and status-bar provider resolution.
// Foundation-only so every decision is directly unit-testable in XCTest.
import Foundation

enum TrackerPreference {
    static let trackClaudeKey = "trackClaude"
    static let trackOpenAIKey = "trackOpenAI"
    static let trackAgyKey = "trackAgy"
    static let trackSystemKey = "trackSystem"

    static let menuBarProviderKey = "menuBarProvider"
    static let lastAIProviderKey = "lastAIProviderTab"
    static let providerTabKey = "providerTab"
    static let agyMenuBarScopeKey = "agyMenuBarScope"

    static let followTab = "follow"
    static let lowestQuota = "lowest"
    static let agyScopeWorst = "worst"
    static let agyScopeGemini = "gemini"
    static let agyScopeClaude = "3p"
    static let aiProviders = ["claude", "openai", "agy"]
    static let allTrackers = ["claude", "openai", "agy", "system"]

    /// Reads a boolean tracker preference, defaulting to `true` when unset.
    static func isEnabled(_ key: String, defaults: UserDefaults = .standard) -> Bool {
        defaults.object(forKey: key) as? Bool ?? true
    }

    /// Reads which Gemini metric group drives the Gemini menu-bar icon and
    /// readout ("worst" | "gemini" | "3p"), defaulting to "worst".
    static func agyMenuBarScope(defaults: UserDefaults = .standard) -> String {
        let raw = defaults.string(forKey: agyMenuBarScopeKey) ?? agyScopeWorst
        return [agyScopeWorst, agyScopeGemini, agyScopeClaude].contains(raw)
            ? raw : agyScopeWorst
    }

    /// Prevent turning off the very last enabled tracker so the app never
    /// strands the user with an empty panel.
    static func canDisable(_ tracker: String, enabled: Set<String>) -> Bool {
        !enabled.contains(tracker) || enabled.count > 1
    }

    /// Resolves which provider ("claude" | "openai" | "agy" | "system") drives
    /// the menu-bar icon, optional readout text, and hover tooltip.
    ///
    /// - `"follow"` tracks `activeTab` when it is an enabled AI provider, else
    ///   `lastAITab` when enabled (so viewing the System tab keeps the last AI
    ///   quota meter in the menu bar instead of blanking it).
    /// - `"lowest"` picks whichever enabled AI provider currently has the
    ///   highest usage percentage (lowest remaining quota), falling back to
    ///   `activeTab`/`lastAITab` or the first enabled AI provider with data.
    /// - Explicit selection ("claude" / "openai" / "agy") wins when enabled.
    /// - If the chosen provider is disabled, falls back to the first enabled AI
    ///   provider with data, then the first enabled AI provider, then "system".
    static func resolveMenuBarProvider(
        selection: String,
        activeTab: String,
        lastAITab: String,
        enabled: Set<String>,
        withData: Set<String> = [],
        worstPctByProvider: [String: Double] = [:]
    ) -> String {
        let enabledAI = aiProviders.filter { enabled.contains($0) }
        if selection == lowestQuota {
            var bestProvider: String?
            var bestPct: Double = -1
            for provider in enabledAI {
                if let pct = worstPctByProvider[provider], pct > bestPct {
                    bestPct = pct
                    bestProvider = provider
                }
            }
            if let bestProvider { return bestProvider }
            if enabledAI.contains(activeTab), withData.contains(activeTab) {
                return activeTab
            }
            if enabledAI.contains(lastAITab), withData.contains(lastAITab) {
                return lastAITab
            }
        } else if selection == followTab {
            if enabledAI.contains(activeTab) { return activeTab }
            if enabledAI.contains(lastAITab) { return lastAITab }
        } else if enabledAI.contains(selection) {
            return selection
        }
        if let firstWithData = enabledAI.first(where: { withData.contains($0) }) {
            return firstWithData
        }
        if let firstAI = enabledAI.first {
            return firstAI
        }
        return enabled.contains("system") ? "system" : "claude"
    }

    /// Combines hover tooltips across all enabled AI providers when more than
    /// one has data. When only a single provider is present, returns its
    /// tooltip verbatim so single-provider setups stay unchanged.
    static func combinedTooltip(
        primaryProvider: String,
        entries: [(provider: String, title: String, tooltip: String)]
    ) -> String {
        guard !entries.isEmpty else { return "" }
        guard entries.count > 1 else { return entries[0].tooltip }
        let ordered = entries.filter { $0.provider == primaryProvider }
            + entries.filter { $0.provider != primaryProvider }
        return ordered.map { entry -> String in
            let lines = entry.tooltip.split(separator: "\n", omittingEmptySubsequences: false)
            guard let first = lines.first else { return entry.title }
            let rest = lines.dropFirst().map(String.init)
            let header = "\(entry.title) · \(first)"
            return ([header] + rest).joined(separator: "\n")
        }.joined(separator: "\n\n")
    }
}
