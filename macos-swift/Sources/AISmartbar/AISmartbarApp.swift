// Menu-bar-only SwiftUI app. The label is the twin-pill "% left" icon
// (same design as the Linux badge); the window-style extra hosts the
// popover UI.
import AppKit
import Carbon.HIToolbox   // controlKey / optionKey for the hotkey
import SwiftUI

@main
struct AISmartbarApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    // Only the stores the menu-bar label can display are observed here: an
    // App-level @StateObject re-runs the scene on publish, so SystemStatus
    // (1 s live stream while open) and PlanStatus stay plain non-observed
    // references — PopoverView observes them itself.
    @StateObject private var store = UsageStore()
    @StateObject private var updates = UpdateStatus()
    @StateObject private var openai = OpenAIStatus()
    @StateObject private var agy = AgyStatus()
    private let plans = PlanStatus()
    private let system = SystemStatus()
    private let warmup = WarmupStatus()

    // Optional menu-bar text label — off by default (see AppOptionsMenu's
    // "Menu bar" section, which writes these same keys). The mode says what
    // to show, the source which window; both are read by model.menu_bar_label.
    @AppStorage("menuBarLabel") private var menuBarLabel = "off"
    @AppStorage("menuBarSource") private var menuBarSource = "5h"
    @AppStorage(TrackerPreference.menuBarProviderKey) private var menuBarProvider = "claude"
    @AppStorage(TrackerPreference.agyMenuBarScopeKey) private var agyMenuBarScope = TrackerPreference.agyScopeWorst
    @AppStorage(TrackerPreference.providerTabKey) private var providerTab = "claude"
    @AppStorage(TrackerPreference.lastAIProviderKey) private var lastAIProviderTab = "claude"
    @AppStorage(TrackerPreference.trackClaudeKey) private var trackClaude = true
    @AppStorage(TrackerPreference.trackOpenAIKey) private var trackOpenAI = true
    @AppStorage(TrackerPreference.trackAgyKey) private var trackAgy = true
    @AppStorage(TrackerPreference.trackSystemKey) private var trackSystem = true

    private var activeMenuBarProvider: String {
        var enabled = Set<String>()
        if trackClaude { enabled.insert("claude") }
        if trackOpenAI && !openai.envDisabled { enabled.insert("openai") }
        if trackAgy && !agy.envDisabled { enabled.insert("agy") }
        if trackSystem && !system.envDisabled { enabled.insert("system") }
        var withData = Set<String>()
        var worstPctByProvider: [String: Double] = [:]
        if let acct = store.snapshot?.activeAccount {
            withData.insert("claude")
            if !acct.metrics.isEmpty { worstPctByProvider["claude"] = acct.worstPct }
        }
        if let acct = openai.activeAccount {
            withData.insert("openai")
            if !acct.metrics.isEmpty { worstPctByProvider["openai"] = acct.worstPct }
        }
        if agy.activeAccount != nil {
            withData.insert("agy")
            if let pct = agy.worstPct(scope: agyMenuBarScope) {
                worstPctByProvider["agy"] = pct
            }
        }
        return TrackerPreference.resolveMenuBarProvider(
            selection: menuBarProvider,
            activeTab: providerTab,
            lastAITab: lastAIProviderTab,
            enabled: enabled,
            withData: withData,
            worstPctByProvider: worstPctByProvider)
    }

    /// Relaxes background polling for enabled AI trackers that are not
    /// currently driving the status bar. Checks each store's flag first so
    /// steady-state renders do zero timer churn and zero dispatches.
    private func syncBackgroundModes(for activeProvider: String) {
        let claudeBG = activeProvider != "claude"
        let openaiBG = activeProvider != "openai"
        let agyBG = activeProvider != "agy"
        let scopeChanged = agy.menuBarScope != agyMenuBarScope
        guard store.isBackgroundMode != claudeBG
            || openai.isBackgroundMode != openaiBG
            || agy.isBackgroundMode != agyBG
            || scopeChanged else { return }
        let targetScope = agyMenuBarScope
        DispatchQueue.main.async {
            store.setBackgroundMode(claudeBG)
            openai.setBackgroundMode(openaiBG)
            agy.setBackgroundMode(agyBG)
            if agy.menuBarScope != targetScope {
                agy.setMenuBarScope(targetScope)
            }
        }
    }

    var body: some Scene {
        MenuBarExtra {
            PopoverView()
                .environmentObject(store)
                .environmentObject(updates)
                .environmentObject(store.presence)
                .environmentObject(plans)
                .environmentObject(openai)
                .environmentObject(agy)
                .environmentObject(system)
                .environmentObject(warmup)
        } label: {
            let provider = activeMenuBarProvider
            let _ = syncBackgroundModes(for: provider)
            let baseSummary: String = {
                switch provider {
                case "openai": return openai.accessibilitySummary
                case "agy": return agy.accessibilitySummary
                case "system": return "AI smartbar: System monitor"
                default: return store.accessibilitySummary
                }
            }()
            let baseTooltip: String = {
                if provider == "system" {
                    return "AI smartbar · System monitor"
                }
                var entries: [(provider: String, title: String, tooltip: String)] = []
                if trackClaude && (provider == "claude" || store.snapshot?.activeAccount != nil) {
                    entries.append(("claude", "Claude", store.tooltipSummary))
                }
                if trackOpenAI && !openai.envDisabled
                    && (provider == "openai" || openai.activeAccount != nil) {
                    entries.append(("openai", "OpenAI", openai.tooltipSummary))
                }
                if trackAgy && !agy.envDisabled
                    && (provider == "agy" || agy.activeAccount != nil) {
                    entries.append(("agy", "Gemini", agy.tooltipSummary))
                }
                return TrackerPreference.combinedTooltip(
                    primaryProvider: provider, entries: entries)
            }()
            // A waiting release badges the icon itself, so a device announces
            // an update without the user opening anything.
            let summary = updates.pendingVersion.isEmpty
                ? baseSummary
                : "\(baseSummary). Update to "
                  + "\(updates.pendingVersion) available"
            // Sighted-user hover tooltip. `.help()` on a MenuBarExtra label is
            // a no-op — macOS only renders the status item button's native
            // toolTip — so push it there directly.
            let _ = StatusItemLocator.shared.updateTooltip(
                updates.pendingVersion.isEmpty
                ? baseTooltip
                : "\(baseTooltip)\n\nUpdate to "
                  + "\(updates.pendingVersion) available")
            // Optional text beside the icon (off by default). The colored
            // pills stay a baked NSImage; the label is live SwiftUI Text so
            // it inherits the menu bar's own light/dark vibrancy.
            let labelText: String = {
                switch provider {
                case "openai":
                    return openai.menuBarText(mode: menuBarLabel, source: menuBarSource)
                case "agy":
                    return agy.menuBarText(mode: menuBarLabel, source: menuBarSource,
                                           scope: agyMenuBarScope)
                case "system":
                    return ""
                default:
                    return store.menuBarText(mode: menuBarLabel, source: menuBarSource)
                }
            }()
            let labelStatus: Status? = {
                switch provider {
                case "openai": return openai.menuBarStatus(source: menuBarSource)
                case "agy": return agy.menuBarStatus(source: menuBarSource,
                                                     scope: agyMenuBarScope)
                case "system": return nil
                default: return store.menuBarStatus(source: menuBarSource)
                }
            }()
            let pillIcon: NSImage = {
                switch provider {
                case "openai": return openai.icon
                case "agy": return agy.icon
                default: return store.icon
                }
            }()
            let statusIcon = MenuBarIcon.composed(
                provider: provider,
                pills: provider == "system" ? nil : pillIcon,
                badged: !updates.pendingVersion.isEmpty)
            HStack(spacing: 3) {
                Image(nsImage: statusIcon)
                if !labelText.isEmpty {
                    MenuBarLabel(text: labelText, status: labelStatus)
                }
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(summary)
        }
        .menuBarExtraStyle(.window)
    }
}

/// The optional text beside the icon, tinted to match the window it reads.
///
/// A small View rather than a colour computed up in the App scene, because
/// the tint is appearance-aware and only a View gets \.colorScheme.
private struct MenuBarLabel: View {
    let text: String
    let status: Status?
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        Text(text)
            // Regular weight and small — a compact, quiet readout beside the
            // bar's other widgets (a temperature, the clock) rather than a
            // bolder number that reads as a badge shouting over them. The
            // status tint, not the size, is what carries the state.
            .font(.system(size: 6, weight: .regular))
            .monospacedDigit()
            .fixedSize()
            .foregroundStyle(color)
    }

    /// The number always wears its window's status colour — the same green→red
    /// the pill shows — so the label restates the state at a glance instead of
    /// a neutral figure. Scheme-aware (unlike the baked pill, StatusPalette's
    /// nsColor) because the label is live Text over the bar's own vibrancy: the
    /// light ramp keeps green and yellow legible on a light menu bar, exactly
    /// the wash-out the dark ramp would cause there. With no window to read,
    /// falls back to primary, which inherits that vibrancy directly.
    private var color: Color {
        guard let status else { return .primary }
        return status.color(in: colorScheme)
    }
}

/// Reaches the menu-bar icon's button, so the hotkey can open the popover
/// the same way a click on the icon does and the tooltip can be set on it.
/// SwiftUI's MenuBarExtra has no public API for either: nothing hands a
/// caller the status item, the window, or any handle that would let code
/// open the popover on demand.
///
/// The route in is the app's own NSStatusBarWindow, which exists the moment
/// the icon is on screen (see `menuBarButton`). If Apple ever renames that
/// window class the search finds nothing and this degrades to "hotkey
/// pressed, nothing opens" (logged, not a crash) — see
/// docs/superpowers/specs/2026-08-16-open-panel-hotkey-design.md.
final class StatusItemLocator {
    static let shared = StatusItemLocator()

    /// The last text actually written to the button, so a re-render that
    /// leaves the tooltip unchanged doesn't re-assign it — see
    /// `shouldApplyTooltip` for why that matters.
    private var appliedTooltip: String?
    /// The found button, held so an unchanged-text render costs nothing
    /// instead of re-walking every window's view tree. Weak: if the status
    /// window is ever torn down and rebuilt, this clears and `menuBarButton`
    /// finds the new one.
    private weak var cachedButton: NSStatusBarButton?

    /// The menu-bar icon's button, found by locating the status bar window
    /// among the app's own windows. (The popover CONTENT window is no route
    /// in: SwiftUI does not create it until the popover is first opened, so a
    /// hotkey pressed before that would find nothing.) Empirically the
    /// NSStatusBarWindow is the sole one among NSApp's windows and its button
    /// is an NSStatusBarButton in the view tree. Nil only in the instant
    /// before the icon is placed; the next state change re-pushes.
    var menuBarButton: NSStatusBarButton? {
        if let cachedButton { return cachedButton }
        for window in NSApp.windows where window.className == "NSStatusBarWindow" {
            if let button = Self.firstStatusBarButton(in: window.contentView) {
                cachedButton = button
                return button
            }
        }
        return nil
    }

    private static func firstStatusBarButton(in view: NSView?) -> NSStatusBarButton? {
        guard let view else { return nil }
        if let button = view as? NSStatusBarButton { return button }
        for subview in view.subviews {
            if let button = firstStatusBarButton(in: subview) { return button }
        }
        return nil
    }

    /// Set the native hover tooltip on the icon's button. This is the one
    /// thing macOS actually renders on hover — the SwiftUI `.help()` modifier
    /// is silently dropped on a MenuBarExtra label.
    ///
    /// The label closure that calls this re-runs on every publish of the two
    /// stores the label reads (usage and updates), but
    /// the tooltip text only moves when the live reset countdown ticks (~once a
    /// minute). Skipping the unchanged writes is not just economy: re-assigning
    /// `toolTip` reinstalls the view's tooltip tracking rectangle, and doing
    /// that while the tooltip is on screen disrupts its mouse-exit dismissal —
    /// the tooltip lingers and fades slowly. Write only when it changed.
    func updateTooltip(_ text: String) {
        guard let button = menuBarButton else { return }  // not placed yet; a later render retries
        guard shouldApplyTooltip(text) else { return }
        button.toolTip = text
    }

    /// The pure "did the tooltip text move?" decision behind `updateTooltip`,
    /// split out so it is unit-testable without a live status-bar button:
    /// true the first time a text is seen and whenever it changes (remembering
    /// it), false for a repeat of the last-applied text.
    func shouldApplyTooltip(_ text: String) -> Bool {
        guard text != appliedTooltip else { return false }
        appliedTooltip = text
        return true
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    // ⌃⌥A (Control+Option+A). Chosen because Control+Option is a modifier
    // pair almost nothing in macOS's own shortcuts or common third-party
    // apps' default bindings claims — unlike bare ⌥ (dozens of system
    // shortcuts), ⌘ (nearly everything), or ⇧⌘ (most "alternate" actions)
    // — and "A" mnemonics "AI smartbar". Matched by physical key position
    // (kVK_ANSI_A = 0x00), not by the character a layout produces, the same
    // way every system-wide-hotkey library keys off a virtual key code: the
    // combo fires from the same physical key regardless of layout, even
    // one where that key does not literally type "a". Windows' equivalent
    // (Ctrl+Alt+A, smartbar/windows/tray.py) mirrors the same physical
    // pair for the same muscle memory across platforms.
    private static let hotkeyKeyCode = 0x00
    private var hotkey: GlobalHotkey?

    func applicationDidFinishLaunching(_ notification: Notification) {
        // Menu-bar only: no Dock icon even when run as a bare binary
        // (the .app bundle also sets LSUIElement as belt-and-braces).
        NSApp.setActivationPolicy(.accessory)
        // Ask for notification authorization and set the presentation delegate.
        // On a Developer-ID-signed build this prompts once, then banners wear
        // the app's own icon; on the ad-hoc build it fails fast and Notifier
        // falls back to osascript. See Notifier.swift.
        Notifier.shared.configure()
        installHotkey()
        // Start Sparkle's background update schedule — a no-op on a checkout
        // install (that copy updates itself with git), live only on a DMG one.
        // Touched here purely to build the shared instance at launch; see
        // SparkleUpdater/Distribution.
        _ = SparkleUpdater.shared
    }

    /// Registers the open-panel hotkey. It works with no permission prompt
    /// (see GlobalHotkey); the one way it can fail is another app already
    /// owning ⌃⌥A, which is logged rather than fatal — the menu-bar icon
    /// still opens the panel.
    private func installHotkey() {
        hotkey = GlobalHotkey(keyCode: Self.hotkeyKeyCode,
                              modifiers: controlKey | optionKey) {
            DispatchQueue.main.async {
                if let button = StatusItemLocator.shared.menuBarButton {
                    // The one call this whole feature exists to make:
                    // simulating the exact click that already opens the
                    // popover, because MenuBarExtra exposes no direct
                    // "open" method of its own — see StatusItemLocator's
                    // own docstring.
                    button.performClick(nil)
                } else {
                    NSLog("ai-smartbar: ⌃⌥A fired but the menu-bar icon "
                          + "is not on screen yet — this should only happen "
                          + "in the instant right after launch")
                }
            }
        }
        if hotkey == nil {
            NSLog("ai-smartbar: could not register ⌃⌥A — another app "
                  + "already uses it")
        }
    }
}
