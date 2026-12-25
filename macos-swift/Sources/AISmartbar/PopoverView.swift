// Content of the MenuBarExtra window: compact header (title, Updated
// stamp, stale marker, refresh and More menu), one card per account, and a
// transient updater footer that appears only while there is status to show.
// Follows the system appearance; every colour comes from Palette.
//
// Type is set with explicit `.system(size:)` values from the shared theme
// (SIZE_TITLE / SIZE_CAPTION / SIZE_EMAIL in popover_theme.py), NOT with
// the semantic styles (.headline / .callout / .caption / .caption2) this
// view used to ask for. Those styles resolve to macOS's own sizes, which
// meant the one platform whose frames the shared theme claims to mirror
// was the one platform ignoring its type scale: the theme's title size and
// the one macOS actually drew were points apart, and the gap widened every
// time the table was scaled while the semantic sizes stood still. Cards
// grew, the addresses inside them did not. Sizes come from the table now, so
// the panel is the same instrument on every platform in type as well as in
// geometry.
import AppKit
import SwiftUI

struct PopoverView: View {
    @EnvironmentObject private var store: UsageStore
    @EnvironmentObject private var updates: UpdateStatus
    @EnvironmentObject private var openai: OpenAIStatus
    @EnvironmentObject private var agy: AgyStatus
    @EnvironmentObject private var warmup: WarmupStatus
    @EnvironmentObject private var presence: PresenceStatus
    @EnvironmentObject private var plans: PlanStatus
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @AppStorage("providerTab") private var providerTab = "claude"
    @AppStorage(TrackerPreference.trackClaudeKey) private var trackClaude = true
    @AppStorage(TrackerPreference.trackOpenAIKey) private var trackOpenAI = true
    @AppStorage(TrackerPreference.trackAgyKey) private var trackAgy = true
    /// Where the header's scroll buttons go next, reported by the card list
    /// on screen. Empty when that list does not scroll.
    @State private var listStep = CardListStep()
    /// The slot a switch was asked for. UsageStore.switchInFlight is also true
    /// while an account is being removed.
    @State private var switchingTo: Int?

    private var palette: Palette { Palette.of(colorScheme) }

    var body: some View {
        // Wraps the whole panel so the scroll buttons in the header can reach
        // the card list's ScrollView further down.
        ScrollViewReader { proxy in
            VStack(alignment: .leading, spacing: 10) {
                // The tab row is part of the header block, not a section of its
                // own: TAB_TOP_GAP (4pt) under the title, as popover_layout
                // draws it — the plain section gap had crept back in here.
                VStack(alignment: .leading, spacing: 4) {
                    header(proxy)
                    if showsTabs {
                        providerTabs
                    }
                }
                // One error line for the card actions of the tab on screen —
                // switching or removing. Scoped per tab: one shared line let
                // an old Claude switch error mask a newer OpenAI failure and
                // follow the user onto every tab.
                if let actionError {
                    Label(actionError, systemImage: "exclamationmark.triangle")
                        .font(.system(size: 12.5))
                        .foregroundStyle(palette.warning)
                        .lineLimit(2)
                        .help(actionError)
                }
                if selectedProvider == "openai" {
                    if openai.accounts.isEmpty {
                        providerEmptyState(
                            loading: !openai.hasFetched || openai.isRefreshing,
                            error: openai.lastError,
                            message: "No OpenAI accounts found — sign in to Codex CLI")
                    } else {
                        if let forecast = openai.forecast {
                            resetForecastRow(forecast)
                        }
                        openAIList
                    }
                } else if selectedProvider == "agy" {
                    if agy.accounts.isEmpty {
                        providerEmptyState(
                            loading: !agy.hasFetched || agy.isRefreshing,
                            error: agy.lastError,
                            message: "No Gemini accounts found — sign in with agy login")
                    } else {
                        agyList
                    }
                } else {
                    if let notice = store.engineNotice, !notice.isEmpty {
                        engineRow(notice)
                    }
                    if let snapshot = store.snapshot,
                       !snapshot.accounts.isEmpty || store.lastError == nil {
                        if snapshot.activeAccount == nil {
                            noActiveAccount(snapshot)
                        }
                        accountList(snapshot)
                    } else {
                        loadingOrError
                    }
                }
                warmupActivity
                footer
            }
            .onPreferenceChange(CardListStepKey.self) { listStep = $0 }
        }
        .padding(.horizontal, 14)
        .padding(.bottom, 14)
        .padding(.top, 6)
        .frame(width: 418)
        // WINDOW_BG in the shared theme. Painted explicitly rather than left
        // to the MenuBarExtra's own chrome so the Mac and the cairo painters
        // agree on the ground every other colour was tuned against — the
        // panel is meant to read as one instrument on every platform, not as
        // whatever each host's popover material happens to be.
        .background(palette.windowBG)
        // Keep the MenuBarExtra panel tightly sized to the active tab and
        // anchored flush beneath the menu bar. Without this, switching from
        // a tall tab (Claude) to a short one (AGY/OpenAI) leaves the panel
        // oversized with PopoverView floating vertically centered — creating
        // a visible gap below the menu bar and sharp unclipped corners.
        .fixedSize(horizontal: false, vertical: true)
        .background(
            GeometryReader { geo in
                PopoverWindowSizer(contentHeight: geo.size.height,
                                   tab: selectedProvider)
            }
        )
        // Opening the popover is the user looking: refresh ONLY the visible
        // tab (instead of bursting all 4 subprocesses at once) and re-read
        // the updater's cheap local state file. Other tabs refresh lazily on
        // selection.
        .onAppear {
            updates.reload()
            warmup.refresh(ifOlderThan: 120)
            if trackClaude { store.autoSwitch.refresh() }
            refreshTab(selectedProvider)
        }
        .onChange(of: selectedProvider) { next in
            refreshTab(next)
        }
        // Errors are about the last thing the user did; a fresh open
        // starts clean rather than replaying a failure from an hour ago.
        .onDisappear {
            store.clearActionErrors()
            if openai.removeError != nil { openai.removeError = nil }
            if agy.switchError != nil { agy.switchError = nil }
            if agy.removeError != nil { agy.removeError = nil }
            warmup.dismissFailedNowResult()
        }
    }

    private var actionError: String? {
        switch selectedProvider {
        case "openai": return openai.removeError
        case "agy": return agy.switchError ?? agy.removeError
        default: return store.switchError ?? store.removeError
        }
    }

    /// One card, fed plain values so `.equatable()` can skip it whenever
    /// its data did not move — see AccountCardView's inputs for why.
    private func card(_ account: Account) -> some View {
        AccountCardView(
            account: account,
            claudePlan: plans.plans[account.identity] ?? "",
            claudeDevices: presence.counts[account.identity] ?? 0,
            // Per provider: OpenAI cards have no switcher, so a Claude switch
            // must not mark their active card "Switching…".
            switching: account.provider == "agy" ? agy.switchInFlight
                : account.provider == "claude" && store.switchInFlight
                    && switchingTo == account.number,
            busy: account.provider == "agy" ? agy.switchInFlight
                : account.provider == "claude" && store.switchInFlight,
            captureError: account.provider == "claude" ? captureError : "",
            canSignIn: account.provider == "claude" && store.canSignIn,
            onSignIn: { [store] in store.signIn(account.number) },
            onSwitch: { [store, agy] in
                if account.provider == "agy" {
                    agy.switchTo(account.email)
                } else {
                    switchingTo = account.number
                    store.switchTo(account.number)
                }
            },
            onRemove: { [store, openai, agy] in
                if account.provider == "openai" {
                    openai.remove(account.email)
                } else if account.provider == "agy" {
                    agy.remove(account.email)
                } else {
                    switchingTo = nil
                    store.removeAccount(account.number)
                }
            })
            .equatable()
    }

    /// Why the login in use could not be stored, "" when it is.
    private var captureError: String { store.captureError ?? "" }

    /// Without any account, Claude still has something to show: that its first
    /// read is running, why it failed, or that a login could not be stored.
    /// Not on a machine without claude-swap (mirror of popover_layout.build's
    /// claude_waits and claude_warns).
    private var showsClaudeTab: Bool {
        guard trackClaude else { return false }
        if let snapshot = store.snapshot,
           !snapshot.accounts.isEmpty
            || snapshot.noActiveText(captureError: captureError).warns { return true }
        return (store.snapshot == nil || store.lastError != nil)
            && store.lastError != String(describing: CswapError.notFound)
    }

    private var enabledTrackers: [String] {
        var list: [String] = []
        if trackClaude { list.append("claude") }
        if trackOpenAI && !openai.envDisabled { list.append("openai") }
        if trackAgy && !agy.envDisabled { list.append("agy") }
        return list
    }

    /// The tabs that actually have something to show; the row itself shows
    /// only with two or more (mirror of popover_layout.build).
    private var availableTabs: [String] {
        var tabs: [String] = []
        if showsClaudeTab { tabs.append("claude") }
        if trackOpenAI && !openai.envDisabled && !openai.accounts.isEmpty {
            tabs.append("openai")
        }
        if trackAgy && !agy.envDisabled && !agy.accounts.isEmpty {
            tabs.append("agy")
        }
        return tabs
    }

    private var showsTabs: Bool { availableTabs.count >= 2 }

    /// The provider a returning user last picked, but only honoured while
    /// the tab row is on screen and the tab still exists — stale AppStorage
    /// otherwise falls back to the plain auto-resolve.
    private var selectedProvider: String {
        guard showsTabs, availableTabs.contains(providerTab) else {
            return autoSelectedProvider
        }
        return providerTab
    }

    private var autoSelectedProvider: String {
        availableTabs.first ?? enabledTrackers.first ?? "claude"
    }

    private func refreshTab(_ id: String) {
        switch id {
        case "claude":
            if trackClaude { store.refresh(ifOlderThan: 30) }
        case "openai":
            if trackOpenAI { openai.refresh(ifOlderThan: 30) }
        case "agy":
            if trackAgy { agy.refresh(ifOlderThan: 30) }
        default:
            break
        }
    }

    @ViewBuilder
    private func providerEmptyState(loading: Bool, error: String?,
                                    message: String) -> some View {
        if loading {
            HStack(spacing: 9) {
                ProgressView()
                    .controlSize(.small)
                Text("Loading usage…")
                    .font(.system(size: 12.5))
                    .foregroundStyle(palette.textSecondary)
            }
        } else if let error {
            errorLine(error)
        } else {
            Label(message, systemImage: "person.crop.circle")
                .font(.system(size: 12.5))
                .foregroundStyle(palette.textSecondary)
                .lineLimit(2)
        }
    }

    private func errorLine(_ text: String) -> some View {
        Label(text, systemImage: "exclamationmark.triangle")
            .font(.system(size: 12.5))
            .foregroundStyle(palette.warning)
            .lineLimit(2)      // popover_layout caps the error at 2 lines
            .help(text)
    }

    @ViewBuilder
    private func noActiveAccount(_ snapshot: Snapshot) -> some View {
        let line = snapshot.noActiveText(captureError: captureError)
        if line.warns {
            errorLine(line.text)
        } else {
            Label(line.text,
                  systemImage: "person.crop.circle.badge.plus")
                .font(.system(size: 12.5))
                .foregroundStyle(palette.textSecondary)
                .lineLimit(2)
        }
    }

    /// claude-swap is too old for this app: one line and its button.
    private func engineRow(_ notice: String) -> some View {
        HStack(spacing: 10) {
            Text(notice)
                .font(.system(size: 12.5))
                .foregroundStyle(palette.text)
                .lineLimit(1)
                .help(notice)
            Spacer(minLength: 6.5)
            Button(store.engineUpdating ? "Updating…" : "Update") {
                store.updateEngine()
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
            .disabled(store.engineUpdating)
            .help("Install the newer claude-swap")
            .accessibilityLabel(store.engineUpdating
                                ? "Updating claude-swap" : "Update claude-swap")
        }
    }

    /// Equal-width tabs across the full row, so the row's edges line up with
    /// the cards below and no tab looks bigger than another (mirror of
    /// popover_layout.build).
    private var providerTabs: some View {
        HStack(spacing: 7.5) {
            ForEach(availableTabs, id: \.self) { id in
                tabButton(tabTitle(for: id), id: id)
            }
        }
    }

    private func tabTitle(for id: String) -> String {
        switch id {
        case "openai": return "OpenAI"
        case "agy": return "Gemini"
        default: return "Claude"
        }
    }

    /// The mark sits BESIDE its label and the tabs read as faded /
    /// not-faded rather than coloured (mirror of popover_layout.build's tab
    /// row — TAB_H, TAB_MARK, TAB_MARK_GAP).
    ///
    /// A stacked mark over a filled accent pill was tried and reverted: it
    /// was the loudest thing on a panel whose only job is to colour-code how
    /// much budget is left, and it won that contest. The mark never REPLACES
    /// the label, so a tab stays readable to anyone who doesn't recognise the
    /// provider's mark on sight, and it takes the label's own colour so an
    /// unselected tab recedes mark-and-all rather than the mark competing
    /// with the fade as a second signal.
    private func tabButton(_ title: String, id: String) -> some View {
        let selected = selectedProvider == id
        let color = selected ? palette.text : palette.textTertiary
        return Button { providerTab = id } label: {
            HStack(spacing: 6.5) {
                ProviderMark(kind: id)
                    .frame(width: 14, height: 14)
                Text(title)
                    .font(.system(size: 12.5, weight: selected ? .semibold : .regular))
                    .lineLimit(1)
                    .minimumScaleFactor(0.85)
            }
            .foregroundStyle(color)
            .padding(.horizontal, 6)
            .padding(.vertical, 5)
            .frame(maxWidth: .infinity)
            .background(Capsule()
                .fill(selected ? palette.tabBGSelected : palette.tabBG))
            .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .help("Show \(title) accounts")
        // Selection is drawn only as ink weight; say it to VoiceOver too.
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    /// How tall the card list may grow before it starts scrolling, and how
    /// many cards are worth wrapping in a ScrollView at all.
    ///
    /// A three-metric card is ~153.5pt (23 padding + 25.5 header + 9 gap +
    /// 3x26 rows + 2x9 row gaps), so 555 clears three of them and stops short of
    /// a fourth — the point past which the panel would be taller than it is
    /// useful. These are named rather
    /// than repeated at both call sites below, which is the one thing the
    /// three-line-row experiment left behind: the pair has to move together,
    /// and it did not when the cards got taller.
    private static let listMaxHeight: CGFloat = 555
    private static let listScrollsPast = 4

    private var openAIList: some View {
        let cards = VStack(spacing: 9) {
            // Keyed by address: OpenAI `number`s are list positions, so a
            // reorder or removal re-bound card state to other accounts.
            ForEach(openai.accounts, id: \.email) { account in
                card(account)
                    .cardListAnchor(account.email)
            }
        }
        return ScrollingCardList(count: openai.accounts.count,
                                 scrollsPast: Self.listScrollsPast,
                                 maxHeight: Self.listMaxHeight) { cards }
    }

    /// The "Tibo reset" odds: one quiet line above the OpenAI cards, kept
    /// below the bars in ink so it never competes with the usage itself.
    /// Mirrors popover_layout's "forecast" row; a click opens the source.
    @ViewBuilder
    private func resetForecastRow(_ forecast: ResetForecast) -> some View {
        let row = HStack(spacing: 8) {
            Text(forecast.text)
                .foregroundStyle(palette.textSecondary)
            Spacer(minLength: 8)
            if !forecast.confidence.isEmpty {
                Text(forecast.confidence)
                    .foregroundStyle(palette.textTertiary)
            }
        }
        .font(.system(size: 12.5))
        .lineLimit(1)
        .contentShape(Rectangle())
        .help(forecast.detail)
        .accessibilityElement(children: .combine)
        if let url = forecast.url {
            Link(destination: url) { row }
                .buttonStyle(.plain)
        } else {
            row
        }
    }

    private var agyList: some View {
        let cards = VStack(spacing: 9) {
            ForEach(agy.accounts, id: \.email) { account in
                card(account)
                    .cardListAnchor(account.email)
            }
        }
        return ScrollingCardList(count: agy.accounts.count,
                                 scrollsPast: Self.listScrollsPast,
                                 maxHeight: Self.listMaxHeight) { cards }
    }

    /// "Warm up idle windows now" lives in the More menu, which closes on
    /// click — so its progress and outcome show here, then clear themselves.
    @ViewBuilder
    private var warmupActivity: some View {
        if warmup.isRunningNow {
            HStack(spacing: 9) {
                ProgressView()
                    .controlSize(.small)
                Text("Warming idle windows…")
                    .font(.system(size: 12.5))
                    .foregroundStyle(palette.textSecondary)
            }
            .accessibilityElement(children: .combine)
        } else if let result = warmup.nowResult {
            Label(result.text,
                  systemImage: result.failed ? "exclamationmark.triangle" : "checkmark.circle")
                .font(.system(size: 12.5))
                .foregroundStyle(result.failed ? palette.warning : palette.textSecondary)
                .lineLimit(2)
        }
    }

    /// Transient updater status, plus the one-click upgrade when a release is
    /// waiting. With no update activity this section disappears completely;
    /// the running version lives in the About menu row.
    @ViewBuilder
    private var footer: some View {
        if showsFooter {
            HStack(spacing: 10) {
                // A failed launch outranks a policy hold: it is the one the
                // user just caused, and the only one they can retry from here.
                if !updates.launchError.isEmpty {
                    Label(updates.launchError,
                          systemImage: "exclamationmark.triangle")
                        .font(.system(size: 12.5))
                        .foregroundStyle(palette.warning)
                        .lineLimit(1)
                } else if !updates.blockedReason.isEmpty {
                    Label("update held", systemImage: "pause.circle")
                        .font(.system(size: 12.5))
                        .foregroundStyle(palette.textTertiary)
                        .help("Update held back: \(updates.blockedReason)")
                }
                Spacer(minLength: 6.5)
                if updates.isUpdating {
                    ProgressView()
                        .controlSize(.small)
                    Text("Updating…")
                        .font(.system(size: 12.5))
                        .foregroundStyle(palette.textSecondary)
                } else if !updates.pendingVersion.isEmpty {
                    // A manual check still reports while an update waits;
                    // it used to run with no visible result at all.
                    checkStatus
                    Button("Update to \(updates.pendingVersion)") {
                        updates.installUpdate()
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .help("Fetch, rebuild and restart AI smartbar")
                    .accessibilityLabel("Update to version \(updates.pendingVersion)")
                } else {
                    checkStatus
                }
            }
            .padding(.top, 1)
        }
    }

    @ViewBuilder
    private var checkStatus: some View {
        if updates.isChecking {
            ProgressView()
                .controlSize(.small)
            Text("Checking…")
                .font(.system(size: 12.5))
                .foregroundStyle(palette.textSecondary)
        } else if !updates.checkResult.isEmpty {
            Text(updates.checkResult)
                .font(.system(size: 12.5))
                .foregroundStyle(palette.textSecondary)
        }
    }

    private var showsFooter: Bool {
        !updates.blockedReason.isEmpty
            || updates.isUpdating
            || !updates.pendingVersion.isEmpty
            || updates.isChecking
            || !updates.checkResult.isEmpty
            || !updates.launchError.isEmpty
    }

    private func accountList(_ snapshot: Snapshot) -> some View {
        let cards = VStack(spacing: 9) {
            ForEach(snapshot.accounts) { account in
                card(account)
                    .cardListAnchor(String(account.number))
            }
        }
        return ScrollingCardList(count: snapshot.accounts.count,
                                 scrollsPast: Self.listScrollsPast,
                                 maxHeight: Self.listMaxHeight) { cards }
    }

    private func header(_ proxy: ScrollViewProxy) -> some View {
        let refreshBusy = (selectedProvider == "claude" && store.isRefreshing)
            || (selectedProvider == "openai" && openai.isRefreshing)
            || (selectedProvider == "agy" && agy.isRefreshing)
        return HStack(spacing: 10) {
            Text("AI smartbar")
                .font(.system(size: 16.5, weight: .semibold))
                .foregroundStyle(palette.text)
            // Measurement time for the active provider tab: when usage was
            // actually read, not when we last polled.
            if let updated = headerUpdatedDate {
                Text("Updated \(TimeRemaining.clockOrDay(updated))")
                    .font(.system(size: 12.5))
                    .foregroundStyle(palette.textTertiary)
                    .lineLimit(1)
                    .help(headerFreshnessHelp)
            }
            if headerIsStale {
                Image(systemName: "wifi.slash")
                    .font(.system(size: 12.5, weight: .semibold))
                    .foregroundStyle(palette.warning)
                    .help(headerStaleError ?? "last refresh failed; showing old data")
            }
            Spacer()
            // One card per press, for a pointer that cannot scroll
            // comfortably — a phone driving this Mac over remote desktop.
            if listStep.scrolls {
                HStack(spacing: 0) {
                    scrollButton(up: true, proxy)
                    scrollButton(up: false, proxy)
                }
            }
            HStack(spacing: 0) {
                Button {
                    if trackClaude {
                        store.refresh(force: true)
                        plans.refresh()
                    }
                    if trackOpenAI { openai.refresh(fresh: true) }
                    if trackAgy { agy.refresh() }
                } label: {
                    // A fetch is a Python run of a few seconds: spin in the
                    // button's own box so the header does not shift.
                    if refreshBusy {
                        ProgressView()
                            .controlSize(.small)
                            .frame(width: 35, height: 35)
                    } else {
                        headerIcon("arrow.clockwise.circle")
                    }
                }
                .buttonStyle(.borderless)
                .disabled(refreshBusy)
                .help(refreshBusy ? "Refreshing…" : "Refresh now")
                .accessibilityLabel(refreshBusy ? "Refreshing" : "Refresh now")
                AppOptionsMenu()
            }
            // Each circle sits centred in its 35pt box; pull the row out by
            // the box's empty half so the last circle's edge lands on the
            // cards' edge below it. Only the target overhangs the margin.
            .padding(.trailing, -(35 - 17.5) / 2)
        }
    }

    private var headerUpdatedDate: Date? {
        switch selectedProvider {
        case "claude": return store.snapshot?.dataDate
        case "openai": return openai.activeAccount?.fetchedAt
        case "agy": return agy.dataDate
        default: return nil
        }
    }

    private var headerIsStale: Bool {
        (selectedProvider == "claude" && store.isStale)
            || (selectedProvider == "openai" && openai.isStale)
            || (selectedProvider == "agy" && agy.isStale)
    }

    private var headerStaleError: String? {
        switch selectedProvider {
        case "claude": return store.lastError
        case "openai": return openai.lastError
        case "agy": return agy.lastError
        default: return nil
        }
    }

    /// The one face every header button wears — refresh, the scroll pair and
    /// AppOptionsMenu's More (which spells the same values out) — so they
    /// read as one set: the same circled glyph, the same size, the same box.
    private func headerIcon(_ symbol: String, enabled: Bool = true) -> some View {
        // Header chrome sits a step back from the cards it frames — they are
        // what you opened the panel to read.
        Image(systemName: symbol)
            .font(.system(size: 17.5, weight: .semibold))
            .foregroundStyle(enabled ? palette.textSecondary : palette.textTertiary)
            // 35pt keeps a comfortable pointer target without the 44pt frame
            // padding the whole header row out — the gap between the title
            // and the cards/tabs was mostly this.
            .frame(width: 35, height: 35)
            .contentShape(Rectangle())
    }

    /// Scrolls the card list by one card, landing it flush with the top edge
    /// rather than leaving one half-cut under the tabs.
    private func scrollButton(up: Bool, _ proxy: ScrollViewProxy) -> some View {
        let target = up ? listStep.up : listStep.down
        let title = up ? "Scroll up" : "Scroll down"
        return Button {
            guard let target else { return }
            withAnimation(reduceMotion ? nil : .easeOut(duration: 0.2)) {
                proxy.scrollTo(target, anchor: .top)
            }
        } label: {
            headerIcon(up ? "chevron.up.circle" : "chevron.down.circle",
                       enabled: target != nil)
        }
        .buttonStyle(.borderless)
        .disabled(target == nil)
        .help(title)
        .accessibilityLabel(title)
    }

    private var headerFreshnessHelp: String {
        var parts: [String] = []
        if selectedProvider == "agy" {
            if let measured = agy.dataDate {
                parts.append("Usage measured \(measured.formatted(date: .omitted, time: .standard))")
            }
            if let polled = agy.lastRefresh {
                parts.append("agy polled \(polled.formatted(date: .omitted, time: .standard))")
            }
        } else if selectedProvider == "openai" {
            if let measured = openai.activeAccount?.fetchedAt {
                parts.append("Usage measured \(measured.formatted(date: .abbreviated, time: .shortened))")
            }
            if let polled = openai.lastRefresh {
                parts.append("Codex files read \(polled.formatted(date: .omitted, time: .standard))")
            }
        } else {
            if let measured = store.snapshot?.dataDate {
                parts.append("Usage measured \(measured.formatted(date: .omitted, time: .standard))")
            }
            if let polled = store.lastRefresh {
                parts.append("cswap polled \(polled.formatted(date: .omitted, time: .standard))")
            }
        }
        return parts.isEmpty ? "No data yet" : parts.joined(separator: " · ")
    }

    @ViewBuilder
    private var loadingOrError: some View {
        if let error = store.lastError {
            errorLine(error)
        } else {
            HStack(spacing: 9) {
                ProgressView()
                    .controlSize(.small)
                Text("Loading usage…")
                    .font(.system(size: 12.5))
                    .foregroundStyle(palette.textSecondary)
            }
        }
    }
}

/// Pure layout decisions for a scrolling card list, split out from the view
/// so the two behaviours the panel got wrong can be pinned by a test without
/// a live layout pass: the list collapsing to a fixed sliver, and the list
/// growing taller than its cap. The view wiring in `ScrollingCardList` is
/// otherwise only verifiable by opening the panel with enough accounts.
enum CardListLayout {
    /// Whether `count` cards should scroll rather than lay out in full.
    static func scrolls(count: Int, scrollsPast: Int) -> Bool {
        count > scrollsPast
    }

    /// The height a scrolling list occupies: its measured content height,
    /// capped at `maxHeight`. Always tied to the content (never a fixed
    /// height independent of it — that was the sliver) and never past the cap.
    static func height(contentHeight: CGFloat, maxHeight: CGFloat) -> CGFloat {
        min(contentHeight, maxHeight)
    }

    /// The named space card frames are measured in: the scrolling list's
    /// viewport, so y = 0 is its top edge.
    static let space = "cardList"

    /// Where the scroll buttons go from here, one card per press: down brings
    /// the card after the top one to the TOP edge, while any card is still
    /// cut off below; up brings the card cut off above to the TOP edge. A
    /// page per press moved three cards at once and read as sliding too far.
    static func step(frames: [CardFrame], viewport: CGFloat) -> CardListStep {
        let cards = frames.sorted { $0.minY < $1.minY }
        // Layout rounding leaves a landed card a fraction of a point off its
        // edge; that card is in view, not a step away.
        let slack: CGFloat = 1
        let moreBelow = cards.contains { $0.maxY > viewport + slack }
        return CardListStep(
            up: cards.last { $0.minY < -slack }?.id,
            down: moreBelow ? cards.first { $0.minY > slack }?.id : nil)
    }
}

/// One card's vertical extent in the list viewport (see CardListLayout.space).
struct CardFrame: Equatable {
    let id: String
    let minY: CGFloat
    let maxY: CGFloat
}

/// The card each scroll button scrolls to; nil when that way is already
/// fully in view. Both nil means the list on screen does not scroll.
struct CardListStep: Equatable {
    var up: String?
    var down: String?

    var scrolls: Bool { up != nil || down != nil }
}

private struct CardFramesKey: PreferenceKey {
    static let defaultValue: [CardFrame] = []
    static func reduce(value: inout [CardFrame], nextValue: () -> [CardFrame]) {
        value.append(contentsOf: nextValue())
    }
}

/// Carries a scrolling list's CardListStep up to the header's buttons.
private struct CardListStepKey: PreferenceKey {
    static let defaultValue = CardListStep()
    static func reduce(value: inout CardListStep, nextValue: () -> CardListStep) {
        let next = nextValue()
        if next.scrolls { value = next }
    }
}

private extension View {
    /// Makes a card a target for the scroll buttons: an id to scroll to, and
    /// its frame reported to the list around it.
    func cardListAnchor(_ id: String) -> some View {
        self.id(id).background(
            GeometryReader { proxy in
                let frame = proxy.frame(in: .named(CardListLayout.space))
                Color.clear.preference(
                    key: CardFramesKey.self,
                    value: [CardFrame(id: id, minY: frame.minY, maxY: frame.maxY)])
            })
    }
}

/// Reports the natural (unscrolled) height of a card stack up to its
/// enclosing ScrollView. See `ScrollingCardList` for why the ScrollView
/// needs that height handed to it explicitly.
private struct CardStackHeightKey: PreferenceKey {
    static let defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        value = max(value, nextValue())
    }
}

/// A vertical stack of account cards that lays out at its natural height
/// until it would grow past `maxHeight`, then caps there and scrolls.
///
/// The height is MEASURED and applied explicitly rather than left to a bare
/// `ScrollView { … }.frame(maxHeight:)`. Inside the auto-sizing
/// MenuBarExtra(.window) panel, a ScrollView asked to size itself returns
/// SwiftUI's ~10pt "unspecified" height along its scroll axis, and
/// `.frame(maxHeight:)` only caps a height — it never grows one — so the
/// list rendered as a ~10pt sliver on first open: every card was there but
/// all past the first were scrolled out of a viewport too short to show
/// them. Switching to another provider tab and back forced a fresh layout
/// with the window already sized, which is exactly the "click OpenAI, click
/// back to Claude" workaround this fixes. Measuring the stack's real height
/// and pinning the ScrollView to `min(that, maxHeight)` hands the window a
/// concrete height on the FIRST pass: no collapse, and no dead space when a
/// few short cards don't reach the cap. Below `scrollsPast` cards it is a
/// plain VStack, exactly as before.
private struct ScrollingCardList<Content: View>: View {
    let count: Int
    let scrollsPast: Int
    let maxHeight: CGFloat
    let content: Content

    // Seeded at the cap, not 0, so a list long enough to scroll paints at
    // full height on the first pass — the common case settles with no
    // visible resize, and a shorter list only ever shrinks to fit once,
    // never grows in from a sliver.
    @State private var contentHeight: CGFloat
    @State private var step = CardListStep()

    init(count: Int, scrollsPast: Int, maxHeight: CGFloat,
         @ViewBuilder content: () -> Content) {
        self.count = count
        self.scrollsPast = scrollsPast
        self.maxHeight = maxHeight
        self.content = content()
        _contentHeight = State(initialValue: maxHeight)
    }

    var body: some View {
        if CardListLayout.scrolls(count: count, scrollsPast: scrollsPast) {
            let viewport = CardListLayout.height(contentHeight: contentHeight,
                                                 maxHeight: maxHeight)
            ScrollView(showsIndicators: false) {
                content.background(
                    GeometryReader { proxy in
                        Color.clear.preference(key: CardStackHeightKey.self,
                                               value: proxy.size.height)
                    })
            }
            .frame(height: viewport)
            .coordinateSpace(name: CardListLayout.space)
            .onPreferenceChange(CardStackHeightKey.self) { contentHeight = $0 }
            // Fires on every scrolled frame; the step only changes when a
            // card crosses an edge, so only that reaches the header.
            .onPreferenceChange(CardFramesKey.self) { frames in
                let next = CardListLayout.step(frames: frames, viewport: viewport)
                if next != step { step = next }
            }
            .preference(key: CardListStepKey.self, value: step)
        } else {
            content
        }
    }
}

/// Pure frame computation for pinning the MenuBarExtra panel to its content
/// height directly beneath the menu bar whenever a tab switch shrinks or
/// grows the popover.
enum PopoverWindowLayout {
    /// Returns the resized window frame keeping the top edge pinned under
    /// the menu bar, or nil when the window already matches within 0.5pt.
    static func frame(current: CGRect,
                      contentHeight: CGFloat,
                      maxTopY: CGFloat? = nil) -> CGRect? {
        guard contentHeight > 0 else { return nil }
        let height = ceil(contentHeight)
        let topY: CGFloat
        if let maxTopY, current.maxY < maxTopY - 24 {
            // AppKit already dropped the window away from the menu bar while
            // resizing: pull its top edge back up under the bar.
            topY = maxTopY
        } else {
            topY = current.maxY
        }
        let target = CGRect(x: current.origin.x,
                            y: topY - height,
                            width: current.width,
                            height: height)
        if abs(target.origin.y - current.origin.y) < 0.5
            && abs(target.size.height - current.size.height) < 0.5 {
            return nil
        }
        return target
    }
}

/// Resizes the hosting MenuBarExtra NSPanel to match `contentHeight` while
/// preserving its top edge under the menu bar (on attach, reopen, and every
/// tab/content height change).
private struct PopoverWindowSizer: NSViewRepresentable {
    let contentHeight: CGFloat
    let tab: String

    func makeNSView(context: Context) -> SizerView {
        SizerView()
    }

    func updateNSView(_ view: SizerView, context: Context) {
        view.update(height: contentHeight, tab: tab)
    }

    final class SizerView: NSView {
        var desiredHeight: CGFloat = 0
        private var lastHeight: CGFloat = 0
        private var lastTab: String = ""
        private var delayedResize: DispatchWorkItem?
        private var observer: NSObjectProtocol?

        func update(height: CGFloat, tab: String) {
            let rounded = ceil(height)
            desiredHeight = height
            guard rounded != lastHeight || tab != lastTab else { return }
            lastHeight = rounded
            lastTab = tab
            scheduleResize()
        }

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            delayedResize?.cancel()
            delayedResize = nil
            if let observer {
                NotificationCenter.default.removeObserver(observer)
                self.observer = nil
            }
            if let window {
                observer = NotificationCenter.default.addObserver(
                    forName: NSWindow.didBecomeKeyNotification,
                    object: window,
                    queue: .main
                ) { [weak self] _ in
                    self?.scheduleResize()
                }
                scheduleResize()
            }
        }

        deinit {
            delayedResize?.cancel()
            if let observer {
                NotificationCenter.default.removeObserver(observer)
            }
        }

        func scheduleResize() {
            delayedResize?.cancel()
            DispatchQueue.main.async { [weak self] in
                self?.applyResize()
            }
            // Catch a delayed resize SwiftUI's MenuBarExtra posts on the
            // next runloop turn after a tab switch; no-op if already right.
            let work = DispatchWorkItem { [weak self] in
                self?.applyResize()
            }
            delayedResize = work
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.05, execute: work)
        }

        private func applyResize() {
            guard let window, desiredHeight > 0 else { return }
            let frameHeight = window.frameRect(
                forContentRect: NSRect(x: 0, y: 0,
                                       width: window.frame.width,
                                       height: desiredHeight)).height
            let maxTopY = window.screen.map { $0.visibleFrame.maxY - 6 }
            guard let target = PopoverWindowLayout.frame(
                current: window.frame,
                contentHeight: frameHeight,
                maxTopY: maxTopY) else { return }
            window.setFrame(target, display: true)
        }
    }
}
