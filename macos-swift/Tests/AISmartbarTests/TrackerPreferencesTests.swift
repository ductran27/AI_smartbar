// Tests for per-provider tracking toggles, status-bar provider resolution,
// grouped Gemini twin-pill / menu-bar readout behavior, and status-bar marks.
import XCTest
@testable import AISmartbar

final class TrackerPreferencesTests: XCTestCase {
    func testCanDisableBlocksLastEnabledTracker() {
        XCTAssertTrue(TrackerPreference.canDisable(
            "system", enabled: ["claude", "system"]))
        XCTAssertFalse(TrackerPreference.canDisable(
            "claude", enabled: ["claude"]))
        // Already disabled tracker can always remain disabled.
        XCTAssertTrue(TrackerPreference.canDisable(
            "agy", enabled: ["claude"]))
    }

    func testResolveMenuBarProviderHonoursExplicitSelection() {
        let enabled: Set<String> = ["claude", "openai", "agy", "system"]
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: "agy", activeTab: "claude",
                lastAITab: "claude", enabled: enabled),
            "agy")
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: "openai", activeTab: "agy",
                lastAITab: "agy", enabled: enabled),
            "openai")
    }

    func testResolveMenuBarProviderFollowsSelectedAndKeepsLastAIOnSystemTab() {
        let enabled: Set<String> = ["claude", "openai", "agy", "system"]
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: TrackerPreference.followTab, activeTab: "agy",
                lastAITab: "claude", enabled: enabled),
            "agy")
        // Viewing System keeps the last AI provider in the menu bar.
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: TrackerPreference.followTab, activeTab: "system",
                lastAITab: "agy", enabled: enabled),
            "agy")
    }

    func testResolveMenuBarProviderFallsBackWhenSelectionDisabled() {
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: "claude", activeTab: "claude",
                lastAITab: "claude", enabled: ["openai", "agy"],
                withData: ["agy"]),
            "agy")
        XCTAssertEqual(
            TrackerPreference.resolveMenuBarProvider(
                selection: "claude", activeTab: "system",
                lastAITab: "claude", enabled: ["system"]),
            "system")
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

    func testProviderMarkImagesAreCachedTemplateImages() {
        for kind in ["claude", "openai", "agy", "system"] {
            let img = MenuBarIcon.providerMarkImage(for: kind)
            XCTAssertTrue(img.isTemplate)
            XCTAssertGreaterThan(img.size.width, 0)
            XCTAssertEqual(img.size.height, MenuBarIcon.pillHeight)
        }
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

        let systemOnly = MenuBarIcon.composed(provider: "system", pills: nil, badged: false)
        XCTAssertTrue(systemOnly.isTemplate)
    }
}
