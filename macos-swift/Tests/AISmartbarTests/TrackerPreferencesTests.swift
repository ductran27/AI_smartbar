// Tests for per-provider tracking toggles, status-bar provider resolution,
// grouped Gemini twin-pill / menu-bar readout behavior, and status-bar marks.
import XCTest
@testable import AISmartbar

final class TrackerPreferencesTests: XCTestCase {
    func testCanDisableBlocksLastEnabledTracker() {
        XCTAssertTrue(TrackerPreference.canDisable(
            "agy", enabled: ["claude", "agy"]))
        XCTAssertFalse(TrackerPreference.canDisable(
            "claude", enabled: ["claude"]))
        // Already disabled tracker can always remain disabled.
        XCTAssertTrue(TrackerPreference.canDisable(
            "agy", enabled: ["claude"]))
    }

    func testResolveMenuBarProviderHonoursExplicitSelection() {
        let enabled: Set<String> = ["claude", "openai", "agy"]
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: "agy", activeTab: "claude", enabled: enabled),
            "agy")
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: "openai", activeTab: "agy", enabled: enabled),
            "openai")
    }

    func testResolveMenuBarProviderFollowsSelectedTab() {
        let enabled: Set<String> = ["claude", "openai", "agy"]
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: TrackerPreference.followTab, activeTab: "agy",
                enabled: enabled),
            "agy")
        // A tab whose tracker is off falls back to the first enabled provider.
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: TrackerPreference.followTab, activeTab: "agy",
                enabled: ["openai"]),
            "openai")
    }

    func testResolveMenuBarProviderFallsBackWhenSelectionDisabled() {
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: "claude", activeTab: "claude",
                enabled: ["openai", "agy"], withData: ["agy"]),
            "agy")
    }

    func testGeminiTwinPillStatesAndMenuBarReadout() {
        let now = TimeRemaining.parseISO("2026-12-12T10:00:00Z")!
        var acct = Account(
            number: 1,
            email: "g@example.com",
            active: true,
            ok: true,
            status: "ok",
            metrics: [
                Metric(key: "gemini:5h", label: "Gemini 5h", pct: 12,
                       resetsAt: "2026-12-12T14:20:00Z", countdown: ""),
                Metric(key: "gemini:7d", label: "Gemini 7d", pct: 65,
                       resetsAt: "2026-12-13T01:30:00Z", countdown: ""),
                Metric(key: "3p:5h", label: "Claude 5h", pct: 0,
                       resetsAt: "2026-12-12T15:00:00Z", countdown: ""),
                Metric(key: "3p:7d", label: "Claude 7d", pct: 30,
                       resetsAt: "2026-12-19T10:00:00Z", countdown: ""),
            ],
            fetchedAt: now)
        acct.provider = "agy"

        let pills = acct.pillStates
        XCTAssertEqual(pills.count, 2)
        XCTAssertEqual(pills[0].fraction, 0.65, accuracy: 0.001)
        XCTAssertEqual(pills[0].status, .yellow)
        XCTAssertEqual(pills[1].fraction, 0.30, accuracy: 0.001)
        XCTAssertEqual(pills[1].status, .green)

        XCTAssertEqual(acct.menuBarLabel(mode: "percentLeft", source: "5h", now: now), "88%")
        XCTAssertEqual(acct.menuBarLabel(mode: "percentLeft", source: "7d", now: now), "35%")
        XCTAssertEqual(acct.menuBarLabel(mode: "reset", source: "5h", now: now), "4h 20m")
        XCTAssertEqual(acct.menuBarLabelStatus(source: "7d"), .yellow)
    }

    func testComposedStatusIconCombinesMarkAndTwinPillsInSingleImage() {
        let pills = MenuBarIcon.image(for: [(0.40, .green), (0.75, .low)])
        let combined = MenuBarIcon.composed(provider: "agy", pills: pills, badged: false)
        XCTAssertFalse(combined.isTemplate)
        XCTAssertEqual(combined.size.height, MenuBarIcon.pillHeight)
        XCTAssertGreaterThan(combined.size.width, pills.size.width)

        // Identical inputs return the cached NSImage reference so SwiftUI
        // skips redundant NSStatusBarButton redraws on unrelated publishes.
        let again = MenuBarIcon.composed(provider: "agy", pills: pills, badged: false)
        XCTAssertTrue(combined === again)

        let badged = MenuBarIcon.composed(provider: "agy", pills: pills, badged: true)
        XCTAssertFalse(badged.isTemplate)
        XCTAssertEqual(badged.size.width, combined.size.width + MenuBarIcon.badgeDiameter)
        XCTAssertFalse(combined === badged)
    }

    func testResolveMenuBarProviderLowestQuotaPicksMostConstrainedEnabledAI() {
        let enabled: Set<String> = ["claude", "openai", "agy"]
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: TrackerPreference.lowestQuota,
                activeTab: "claude",
                enabled: enabled,
                withData: ["claude", "agy"],
                worstPctByProvider: ["claude": 42, "agy": 81]),
            "agy")

        // Disabled provider's score must be ignored even if higher.
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: TrackerPreference.lowestQuota,
                activeTab: "claude",
                enabled: ["claude"],
                withData: ["claude", "agy"],
                worstPctByProvider: ["claude": 42, "agy": 95]),
            "claude")
    }

    func testCombinedTooltipSingleVsMultipleProviders() {
        let single = TrackerPreference.combinedTooltip(
            primaryProvider: "agy",
            entries: [("agy", "Gemini", "g@x.com\nGemini 5h 10% used")])
        XCTAssertEqual(single, "g@x.com\nGemini 5h 10% used")

        let multi = TrackerPreference.combinedTooltip(
            primaryProvider: "agy",
            entries: [
                ("claude", "Claude", "c@x.com\n5h 20% used"),
                ("agy", "Gemini", "g@x.com\nGemini 5h 10% used"),
            ])
        XCTAssertEqual(
            multi,
            "Gemini · g@x.com\nGemini 5h 10% used\n\nClaude · c@x.com\n5h 20% used")
    }

    func testGeminiMenuBarScopesGeminiClaudeAndWorst() {
        let now = TimeRemaining.parseISO("2026-12-12T10:00:00Z")!
        var acct = Account(
            number: 1,
            email: "g@example.com",
            active: true,
            ok: true,
            status: "ok",
            metrics: [
                Metric(key: "gemini:5h", label: "Gemini 5h", pct: 12,
                       resetsAt: "2026-12-12T14:20:00Z", countdown: ""),
                Metric(key: "gemini:7d", label: "Gemini 7d", pct: 65,
                       resetsAt: "2026-12-13T01:30:00Z", countdown: ""),
                Metric(key: "3p:5h", label: "Claude 5h", pct: 80,
                       resetsAt: "2026-12-12T15:00:00Z", countdown: ""),
                Metric(key: "3p:7d", label: "Claude 7d", pct: 30,
                       resetsAt: "2026-12-19T10:00:00Z", countdown: ""),
            ],
            fetchedAt: now)
        acct.provider = "agy"

        // "worst": 5h picks 3p:5h (80% -> 20% left), 7d picks gemini:7d (65% -> 35% left).
        XCTAssertEqual(
            acct.menuBarLabel(mode: "percentLeft", source: "5h",
                              scope: TrackerPreference.agyScopeWorst, now: now), "20%")
        XCTAssertEqual(
            acct.menuBarLabelStatus(source: "5h", scope: TrackerPreference.agyScopeWorst), .low)
        XCTAssertEqual(
            acct.menuBarLabel(mode: "percentLeft", source: "7d",
                              scope: TrackerPreference.agyScopeWorst, now: now), "35%")
        XCTAssertEqual(acct.worstPct(scope: TrackerPreference.agyScopeWorst), 80, accuracy: 0.001)

        // "gemini": pills are [Gemini 5h, Gemini 7d], 5h readout ignores higher 3p:5h.
        let geminiPills = acct.pillStates(scope: TrackerPreference.agyScopeGemini)
        XCTAssertEqual(geminiPills.count, 2)
        XCTAssertEqual(geminiPills[0].fraction, 0.12, accuracy: 0.001)
        XCTAssertEqual(geminiPills[1].fraction, 0.65, accuracy: 0.001)
        XCTAssertEqual(
            acct.menuBarLabel(mode: "percentLeft", source: "5h",
                              scope: TrackerPreference.agyScopeGemini, now: now), "88%")
        XCTAssertEqual(acct.worstPct(scope: TrackerPreference.agyScopeGemini), 65, accuracy: 0.001)

        // "3p": pills are [Claude 5h, Claude 7d], 7d readout reads 3p:7d (30% -> 70% left).
        let claudePills = acct.pillStates(scope: TrackerPreference.agyScopeClaude)
        XCTAssertEqual(claudePills.count, 2)
        XCTAssertEqual(claudePills[0].fraction, 0.80, accuracy: 0.001)
        XCTAssertEqual(claudePills[1].fraction, 0.30, accuracy: 0.001)
        XCTAssertEqual(
            acct.menuBarLabel(mode: "percentLeft", source: "7d",
                              scope: TrackerPreference.agyScopeClaude, now: now), "70%")
        XCTAssertEqual(acct.worstPct(scope: TrackerPreference.agyScopeClaude), 80, accuracy: 0.001)
    }
}
