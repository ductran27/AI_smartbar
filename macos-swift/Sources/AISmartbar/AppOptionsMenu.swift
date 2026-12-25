// Native More menu for secondary app commands. The frequently used refresh
// action stays visible in the popover header; infrequent and app-level actions
// live here so the header remains compact as the app grows.
import AppKit
import SwiftUI

struct AppOptionsMenu: View {
    @EnvironmentObject private var store: UsageStore
    @EnvironmentObject private var plans: PlanStatus
    @EnvironmentObject private var openai: OpenAIStatus
    @EnvironmentObject private var agy: AgyStatus
    @EnvironmentObject private var warmup: WarmupStatus
    @EnvironmentObject private var autoSwitch: AutoSwitchStatus
    @EnvironmentObject private var updates: UpdateStatus
    @Environment(\.colorScheme) private var colorScheme

    // The optional menu-bar text label — off by default. Same @AppStorage
    // keys the MenuBarExtra label reads in AISmartbarApp, so a change here
    // updates the icon immediately. The "Read from" window only matters once a
    // text mode is on, so it is disabled while the label is off. The label
    // always wears its window's status colour — there is no tint toggle.
    @AppStorage("menuBarLabel") private var menuBarLabel = "off"
    @AppStorage("menuBarSource") private var menuBarSource = "5h"
    @AppStorage(TrackerPreference.menuBarProviderKey) private var menuBarProvider = "claude"
    @AppStorage(TrackerPreference.agyMenuBarScopeKey) private var agyMenuBarScope = TrackerPreference.agyScopeWorst
    @AppStorage(TrackerPreference.trackClaudeKey) private var trackClaude = true
    @AppStorage(TrackerPreference.trackOpenAIKey) private var trackOpenAI = true
    @AppStorage(TrackerPreference.trackAgyKey) private var trackAgy = true

    private var enabledTrackerSet: Set<String> {
        var set = Set<String>()
        if trackClaude { set.insert("claude") }
        if trackOpenAI && !openai.envDisabled { set.insert("openai") }
        if trackAgy && !agy.envDisabled { set.insert("agy") }
        return set
    }

    var body: some View {
        Menu {
            Button {
                // A DMG copy has no checkout to pull, so its updates run
                // through Sparkle; a checkout copy keeps the git updater.
                // Distribution decides — see SparkleUpdater/Distribution.
                if SparkleUpdater.shared.isActive {
                    SparkleUpdater.shared.checkForUpdates()
                } else {
                    updates.checkNow()
                }
            } label: {
                Label(updateCheckTitle, systemImage: "arrow.down.circle")
            }
            .disabled(updates.isChecking || updates.isUpdating)

            if trackClaude && store.canSignIn {
                Button {
                    store.signIn()
                } label: {
                    Label("Add account", systemImage: "person.badge.plus")
                }
                .disabled(store.switchInFlight)
            }

            if trackClaude && autoSwitch.available {
                Toggle("Auto switch", isOn: Binding(
                    get: { autoSwitch.on },
                    set: { autoSwitch.setOn($0) }
                ))
                if !autoSwitch.text.isEmpty { Text(autoSwitch.text) }
            }

            Divider()

            Menu {
                Picker("Status bar provider", selection: $menuBarProvider) {
                    Text("Follow selected tab").tag(TrackerPreference.followTab)
                    Text("Auto (most constrained)").tag(TrackerPreference.lowestQuota)
                    Text("Claude").tag("claude")
                        .disabled(!trackClaude)
                    Text("OpenAI").tag("openai")
                        .disabled(!trackOpenAI || openai.envDisabled)
                    Text("Gemini").tag("agy")
                        .disabled(!trackAgy || agy.envDisabled)
                }
                .pickerStyle(.inline)

                if trackAgy && !agy.envDisabled {
                    Divider()
                    Picker("Gemini quota source", selection: $agyMenuBarScope) {
                        Text("Worst of Gemini & Claude").tag(TrackerPreference.agyScopeWorst)
                        Text("Gemini models").tag(TrackerPreference.agyScopeGemini)
                        Text("Claude models (3P)").tag(TrackerPreference.agyScopeClaude)
                    }
                    .pickerStyle(.inline)
                }
            } label: {
                Label("Status bar icon", systemImage: "menubar.rectangle")
            }

            if trackAgy && !agy.envDisabled {
                Menu {
                    Text(geminiSwitcherLabel)
                    Divider()
                    Button {
                        chooseGeminiSwitcher()
                    } label: {
                        Label("Choose Switcher Script…", systemImage: "folder")
                    }
                    if agy.switcherSource == "config" {
                        Button(role: .destructive) {
                            agy.saveSwitcherPath(nil)
                        } label: {
                            Label("Clear Switcher", systemImage: "xmark.circle")
                        }
                    }
                } label: {
                    Label("Gemini switcher", systemImage: "arrow.triangle.2.circlepath")
                }
            }

            Menu {
                trackerToggle("Claude", id: "claude", isOn: Binding(
                    get: { trackClaude },
                    set: { next in
                        guard next || TrackerPreference.canDisable(
                            "claude", enabled: enabledTrackerSet) else { return }
                        trackClaude = next
                        store.setEnabled(next)
                        plans.setEnabled(next)
                    }
                ), envDisabled: false)
                trackerToggle("OpenAI", id: "openai", isOn: Binding(
                    get: { trackOpenAI && !openai.envDisabled },
                    set: { next in
                        guard next || TrackerPreference.canDisable(
                            "openai", enabled: enabledTrackerSet) else { return }
                        trackOpenAI = next
                        openai.setEnabled(next)
                    }
                ), envDisabled: openai.envDisabled)
                trackerToggle("Gemini", id: "agy", isOn: Binding(
                    get: { trackAgy && !agy.envDisabled },
                    set: { next in
                        guard next || TrackerPreference.canDisable(
                            "agy", enabled: enabledTrackerSet) else { return }
                        trackAgy = next
                        agy.setEnabled(next)
                    }
                ), envDisabled: agy.envDisabled)
            } label: {
                Label("Trackers", systemImage: "switch.2")
            }

            Menu {
                Text(warmup.menuSummary)
                Divider()
                Toggle("Auto-warmup", isOn: Binding(
                    get: { warmup.scheduled && !warmup.paused },
                    set: { warmup.setPaused(!$0) }
                ))
                .disabled(!warmup.scheduled)
                Picker("Quiet hours", selection: Binding(
                    get: { warmup.quiet },
                    set: { warmup.setQuiet($0) }
                )) {
                    Text("Off").tag("")
                    Text("23:00–05:00").tag("23-05")
                    Text("22:00–06:00").tag("22-06")
                    Text("00:00–07:00").tag("00-07")
                    if !["", "23-05", "22-06", "00-07"].contains(warmup.quiet) {
                        Text(warmup.quiet).tag(warmup.quiet)
                    }
                }
                .pickerStyle(.inline)
                .disabled(!warmup.scheduled)
                // Also without the tracker: the pings do not depend on it.
                if !agy.envDisabled {
                    Divider()
                    Picker("Gemini warmup", selection: Binding(
                        get: { warmup.agyMode },
                        set: { warmup.setAgyMode($0) }
                    )) {
                        Text("Gemini & Claude (3P)").tag("on")
                        Text("Gemini only").tag("gemini")
                        Text("Claude (3P) only").tag("3p")
                        Text("Off").tag("off")
                    }
                    .pickerStyle(.inline)
                }
                Divider()
                Button {
                    warmup.warmNow {
                        if trackClaude { store.refresh() }
                        if trackAgy && !agy.envDisabled { agy.refresh() }
                    }
                } label: {
                    Label(warmup.isRunningNow
                          ? "Warming idle windows…"
                          : "Warm up idle windows now",
                          systemImage: "flame")
                }
                .disabled(warmup.isRunningNow)
            } label: {
                Label("Warmup", systemImage: "flame")
            }

            Divider()

            Picker("Menu-bar text", selection: $menuBarLabel) {
                Text("Icon only").tag("off")
                Text("Percent left").tag("percentLeft")
                Text("Time to reset").tag("reset")
            }
            .pickerStyle(.inline)

            Picker("Read from", selection: $menuBarSource) {
                Text("5-hour limit").tag("5h")
                Text("Weekly limit").tag("7d")
            }
            .pickerStyle(.inline)
            .disabled(menuBarLabel == "off")

            Divider()

            Button {
                showAboutPanel()
            } label: {
                // Version AND build: on channel=main the version names the
                // last release, which can be many commits behind the code
                // actually running. See BuildInfo.swift.
                Label("About AI smartbar · v\(updates.currentVersion)"
                      + AppBuild.suffix,
                      systemImage: "info.circle")
            }

            Button {
                NSApplication.shared.terminate(nil)
            } label: {
                Label("Quit AI smartbar", systemImage: "power")
            }
            .keyboardShortcut("q", modifiers: .command)
        } label: {
            // The same face as PopoverView.headerIcon, so More matches the
            // refresh and scroll buttons beside it.
            Label("More options", systemImage: "ellipsis.circle")
                .labelStyle(.iconOnly)
                .font(.system(size: 17.5, weight: .semibold))
                .foregroundStyle(Palette.of(colorScheme).textSecondary)
                .frame(width: 35, height: 35)
                .contentShape(Rectangle())
        }
        .menuIndicator(.hidden)
        .menuStyle(.button)
        // .plain, not .borderless: a borderless menu button is drawn by
        // AppKit, which ignores the label's font and frame — the glyph came
        // out ~13pt in a ~21pt box, smaller than refresh and off its grid.
        .buttonStyle(.plain)
        .help("More options")
        .accessibilityLabel("More options")
    }

    @ViewBuilder
    private func trackerToggle(_ title: String, id: String,
                               isOn: Binding<Bool>,
                               envDisabled: Bool) -> some View {
        if envDisabled {
            Toggle("\(title) (disabled in config)", isOn: .constant(false))
                .disabled(true)
        } else {
            Toggle(title, isOn: isOn)
                .disabled(isOn.wrappedValue
                          && !TrackerPreference.canDisable(id, enabled: enabledTrackerSet))
        }
    }

    private var updateCheckTitle: String {
        updates.isChecking ? "Checking for Updates…" : "Check for Updates"
    }

    private var geminiSwitcherLabel: String {
        if !agy.switcherPath.isEmpty {
            let name = URL(fileURLWithPath: agy.switcherPath).lastPathComponent
            switch agy.switcherSource {
            case "env": return "Env: \(name)"
            case "auto": return "Auto: \(name)"
            default: return "Script: \(name)"
            }
        }
        return "Auto-discover (agy-swap / agy-switch)"
    }

    private func chooseGeminiSwitcher() {
        let panel = NSOpenPanel()
        panel.title = "Select Gemini / agy Switcher Executable"
        panel.message = "Choose an executable implementing `list --json`, `switch <email>`, and `remove <email>`."
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        let localBin = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".local/bin")
        if FileManager.default.fileExists(atPath: localBin.path) {
            panel.directoryURL = localBin
        }
        NSApplication.shared.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK, let url = panel.url else { return }
        guard FileManager.default.isExecutableFile(atPath: url.path) else {
            agy.switchError = "Selected switcher is not executable: \(url.lastPathComponent)"
            return
        }
        agy.saveSwitcherPath(url.path)
    }

    private func showAboutPanel() {
        let credits = NSMutableAttributedString(string: "Created by Duc Tran\n")
        if let profile = URL(string: "https://github.com/ductran27/") {
            credits.append(NSAttributedString(
                string: "github.com/ductran27",
                attributes: [
                    .foregroundColor: NSColor.linkColor,
                    .underlineStyle: NSUnderlineStyle.single.rawValue,
                    .link: profile,
                ]
            ))
        } else {
            credits.append(NSAttributedString(string: "github.com/ductran27"))
        }

        NSApplication.shared.activate(ignoringOtherApps: true)
        NSApplication.shared.orderFrontStandardAboutPanel(options: [
            .credits: credits,
        ])
    }
}
