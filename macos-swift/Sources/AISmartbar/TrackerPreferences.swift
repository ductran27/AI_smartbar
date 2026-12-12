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

    static let followTab = "follow"
    static let aiProviders = ["claude", "openai", "agy"]
    static let allTrackers = ["claude", "openai", "agy", "system"]

    /// Reads a boolean tracker preference, defaulting to `true` when unset.
    static func isEnabled(_ key: String, defaults: UserDefaults = .standard) -> Bool {
        defaults.object(forKey: key) as? Bool ?? true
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
    /// - Explicit selection ("claude" / "openai" / "agy") wins when enabled.
    /// - If the chosen provider is disabled, falls back to the first enabled AI
    ///   provider with data, then the first enabled AI provider, then "system".
    static func resolveMenuBarProvider(
        selection: String,
        activeTab: String,
        lastAITab: String,
        enabled: Set<String>,
        withData: Set<String> = []
    ) -> String {
        let enabledAI = aiProviders.filter { enabled.contains($0) }
        if selection == followTab {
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
}
