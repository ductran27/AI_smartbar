// One card per Claude account: status dot, email, ACTIVE chip or switch
// button, and one metric section (name, bar, readout) per limit (5h / 7d /
// per-model). Every card wears the same quiet hairline; the active one is
// told apart by a leading rail instead of a loud outline. Accounts whose
// stored credential is dead say so and cannot be switched to. Colours come
// from the appearance's Palette — the panel follows the system now. Type
// sizes come from the shared theme rather than SwiftUI's semantic styles;
// see PopoverView.swift's header for why that changed.
import SwiftUI

struct AccountCardView: View, Equatable {
    let account: Account
    // Plain values and actions handed down by PopoverView rather than four
    // observed stores: an @EnvironmentObject re-renders EVERY card on ANY
    // publish of its store (the refresh spinner flipping, an unrelated
    // provider's poll), which is what made a long card list lag. With plain
    // inputs and `.equatable()`, a card whose data did not move is skipped.
    /// PlanStatus's badge and PresenceStatus's device count for this
    /// address — both Claude facts, looked up by email by the parent.
    let claudePlan: String
    let claudeDevices: Int
    /// A switch to this account is running: it shows "Switching…".
    let switching: Bool
    /// A switch or a removal on this card's provider is running: the buttons
    /// that start another one wait for it.
    let busy: Bool
    /// Why the login in use could not be stored, "" when it is.
    var captureError = ""
    /// claude-swap can sign in to one slot by itself.
    var canSignIn = false
    var onSignIn: () -> Void = {}
    let onSwitch: () -> Void
    let onRemove: () -> Void
    @Environment(\.colorScheme) private var colorScheme
    @State private var hovering = false

    private var palette: Palette { Palette.of(colorScheme) }
    // The card whose removal awaits confirmation, named in full — NOT a
    // Bool: card views are recycled by slot number, and OpenAI numbers are
    // re-enumerated positions, so a bare flag could survive a data refresh
    // and point the question at a different address. A token that no
    // longer matches simply dismisses itself (same rule as the shared
    // layout's `confirm` parameter).
    @State private var confirmToken: String?

    private var removalToken: String {
        "\(account.provider):\(account.number):\(account.email)"
    }

    /// Same address, different provider: duc@… can be a Claude, ChatGPT, and
    /// AGY account, so non-Claude cards must not borrow the Claude device
    /// count or plan badge (pinned by TestOpenAIParity / TestAgyParity).
    private var devices: Int {
        account.provider == "claude" ? claudeDevices : 0
    }

    private var accountPlan: String {
        account.provider == "claude" ? claudePlan : account.plan
    }

    /// The actions are closures over long-lived stores, so only the data
    /// decides whether the card must redraw.
    static func == (lhs: AccountCardView, rhs: AccountCardView) -> Bool {
        lhs.account == rhs.account && lhs.claudePlan == rhs.claudePlan
            && lhs.claudeDevices == rhs.claudeDevices
            && lhs.switching == rhs.switching
            && lhs.busy == rhs.busy
            && lhs.captureError == rhs.captureError
            && lhs.canSignIn == rhs.canSignIn
    }

    /// "20x", "Pro", or "" — the plan suffix alone, drawn as its own
    /// micro-chip (planBadge) rather than riding inside the header string.
    /// Composed the same way model.account_badge is, so Swift's chip and
    /// Python's chip can never disagree (pinned by
    /// tests/test_account_card_parity.py).
    private var accountBadge: String { accountPlan }

    /// "a@b.com · 20x" — model.account_label(account) as a plain String,
    /// for the one spot (the remove confirmation) that still wants the
    /// full identity as one un-chipped line. Composed from accountBadge,
    /// the same way model.account_label composes from
    /// account_address/account_badge, so the two can never drift apart.
    private var accountLabel: String {
        let badge = accountBadge
        guard !badge.isEmpty else { return account.email }
        return "\(account.email) \u{00B7} \(badge)"
    }

    /// Consumer freemail domains carry no identity — nearly every personal
    /// inbox lives on one of a handful of them — so the header drops them and
    /// shows the local part alone. Any other domain (a work or school
    /// address) is kept: it is exactly what tells two accounts apart. Mirrors
    /// model.FREEMAIL_DOMAINS — pinned by tests/test_account_card_parity.py.
    private static let freemailDomains: Set<String> = [
        "gmail.com", "googlemail.com",
        "outlook.com", "hotmail.com", "live.com", "msn.com",
        "yahoo.com", "ymail.com",
        "icloud.com", "me.com", "mac.com",
        "proton.me", "protonmail.com",
        "aol.com",
    ]

    /// The address as the header shows it — the bare local part when the
    /// domain is generic freemail, the whole email otherwise. A display
    /// shortening for the one tight line only; the full address stays in the
    /// hover tooltip (hoverHelp) and in the remove confirmation. Mirror of
    /// model.account_display.
    private var displayAddress: String {
        guard let at = account.email.lastIndex(of: "@") else {
            return account.email
        }
        let local = account.email[..<at]
        let domain = account.email[account.email.index(after: at)...]
        if !local.isEmpty
            && Self.freemailDomains.contains(domain.lowercased()) {
            return String(local)
        }
        return account.email
    }

    /// The address line's hover text: the full email (the header may have
    /// dropped its domain or middle-truncated it), then the device or
    /// measurement note when there is one.
    private var hoverHelp: String {
        let extra = headerHelp
        return extra.isEmpty ? account.email : "\(account.email)\n\(extra)"
    }

    /// Non-Claude cards say when their numbers were measured; Claude cards
    /// keep the device story.
    private var headerHelp: String {
        if account.provider == "openai" || account.provider == "agy" {
            guard let measured = account.fetchedAt else { return "" }
            return "Usage measured "
                + measured.formatted(date: .abbreviated, time: .shortened)
        }
        return devicesHelp
    }

    /// Says what the badge counts, and — the part worth being precise about
    /// — that it can only ever see devices running AI smartbar.
    private var devicesHelp: String {
        switch devices {
        case 0: return ""      // nobody on it, or the other devices are unseen
        case 1: return "Only this device has this account active"
        default:
            return "\(devices) devices running AI smartbar have this account "
                 + "active — they share its 5h and weekly limits"
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            if confirmToken == removalToken && account.removable {
                confirmHeader
            } else {
                cardHeader
            }
            if !account.warning.isEmpty {
                warningLine(account.warningText(canSignIn: canSignIn),
                            signIn: offersSignIn && !account.switchBlocked)
            }
            if !account.loginEndsText().isEmpty {
                warningLine(canSignIn ? account.loginEndsText()
                                : "\(account.loginEndsText()). Sign in again",
                            signIn: canSignIn && !account.needsSignIn)
            }
            if account.metrics.isEmpty {
                // By the minute: the age of the last reading moves, and one
                // of its windows can reset, while the card is skipped.
                TimelineView(.everyMinute) { context in
                    VStack(alignment: .leading, spacing: 9) {
                        stateLine(account.cardText(now: context.date,
                                                   captureError: captureError,
                                                   canSignIn: canSignIn))
                        rows(account.oldMetrics(now: context.date), old: true)
                    }
                }
            } else {
                if account.signedOut, let readAt = account.fetchedAt {
                    TimelineView(.everyMinute) { context in
                        Text(Account.readAge(readAt, now: context.date))
                            .font(.system(size: 12.5))
                            .foregroundStyle(palette.textSecondary)
                    }
                }
                rows(account.metrics)
            }
            if !account.savedResetsText.isEmpty {
                // Where the user spends one. The app never does it by itself.
                Text(account.savedResetsText)
                    .font(.system(size: 12.5))
                    .foregroundStyle(palette.text)
                    .lineLimit(1)
                    .help(account.provider == "agy"
                          ? "Use it in agy: /usage" : "Use it in Codex: /usage")
            }
        }
        .padding(.vertical, 11.5)
        .padding(.horizontal, 14)
        .background(
            // A solid ground rather than `.thinMaterial`, whose blur has no
            // portable cairo equivalent: it retires the one deliberate
            // divergence the painted front-ends could never reproduce, so a
            // card is the same object on every platform rather than a blur
            // and two imitations of one. CARD_BG in the shared theme.
            RoundedRectangle(cornerRadius: 15.5, style: .continuous)
                .fill(palette.cardBG)
        )
        .overlay(
            // Every card gets the same quiet hairline now — the active one
            // used to wear a 1.5pt pure-white outline instead, the loudest
            // mark on the panel for information the ACTIVE chip already
            // carries. CARD_BORDER in the shared theme.
            RoundedRectangle(cornerRadius: 15.5, style: .continuous)
                .strokeBorder(palette.cardBorder, lineWidth: 1)
        )
        .overlay(alignment: .leading) {
            if account.active {
                // The rail replaces the outline as the active mark: a
                // quiet ink line rather than a colour, because colour on
                // this panel is reserved for how much budget is left —
                // see Scheme.rail's comment in the shared theme. RAIL_W/
                // RAIL_INSET there.
                RoundedRectangle(cornerRadius: 1.75, style: .continuous)
                    .fill(palette.rail)
                    .frame(width: 3.5)
                    .padding(.vertical, 4)
            }
        }
        .onHover { hovering = $0 }
        // A fresh open never starts mid-question (the painted trays clear
        // their confirm on every open): an armed "Remove x?" otherwise
        // survived closing the popover, and a stray click an hour later
        // deleted the slot.
        .onDisappear { confirmToken = nil }
        // A question that stopped matching (the card became active, or the
        // OpenAI list reordered) is dropped, not parked: parked, it came
        // back armed the moment the same slot/address lined up again.
        .onChange(of: removalToken) { _ in confirmToken = nil }
        .onChange(of: account.removable) { _ in confirmToken = nil }
    }

    // ROW_GAP in the shared theme.
    private func rows(_ metrics: [Metric], old: Bool = false) -> some View {
        VStack(spacing: 9) {
            ForEach(metrics) { metric in
                MetricBarRow(metric: metric, old: old)
                    .equatable()
            }
        }
    }

    private var offersSignIn: Bool { canSignIn && account.needsSignIn }

    @ViewBuilder
    private func stateLine(_ text: String) -> some View {
        if account.switchBlocked || account.needsRestore {
            warningLine(text, signIn: offersSignIn && account.switchBlocked)
        } else {
            Label(text, systemImage: "hourglass")
                .font(.system(size: 12.5))
                .foregroundStyle(palette.textSecondary)
                .lineLimit(2)
        }
    }

    /// A state that needs the user is marked with a drawn mark rather than an
    /// SF Symbol — the whole point of ProviderMark is that Linux's cairo
    /// painter can reproduce the exact same shape (see its file header). Same
    /// icon/gap as the footer's "update held" pause mark (INLINE_ICON/
    /// INLINE_ICON_GAP in the shared theme).
    private func warningLine(_ text: String, signIn: Bool) -> some View {
        HStack(spacing: 10) {
            HStack(alignment: .top, spacing: 4) {
                ProviderMark(kind: "warn")
                    .frame(width: 11.5, height: 11.5)
                Text(text)
                    .lineLimit(2)
            }
            .font(.system(size: 12.5))
            .foregroundStyle(palette.warning)
            if signIn {
                Spacer(minLength: 0)
                Button("Sign in") { onSignIn() }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                    .disabled(busy)
                    .help("Sign in as \(account.email) in Terminal")
                    .accessibilityLabel("Sign in as \(account.email)")
            }
        }
    }

    private var cardHeader: some View {
        HStack(spacing: 9) {
            statusDot
            // Just the address now — the plan/device badge moved into its
            // own micro-chip (planBadge, below) so this line never has to
            // make room for it. A generic freemail domain is dropped
            // (displayAddress) so the name that distinguishes the account
            // reads at a glance; the whole email is in the hover tooltip.
            Text(displayAddress)
                .font(.system(size: 15.5, weight: .semibold))
                .foregroundStyle(palette.text)
                .lineLimit(1)
                .truncationMode(.middle)
                .help(hoverHelp)
            Spacer(minLength: 10)
            // The remove ✕'s HIT TARGET and TAP only exist while the
            // pointer is on a non-active card (mirror of the shared
            // layout's `on_card` guard on its remove hit) — the live
            // login would just be re-registered, so it never offers
            // removal. Its 23pt WIDTH, though, is reserved unconditionally
            // whenever the card is removable, not only while hovering:
            // reserving it only on hover let the header expand into that
            // space when idle, then re-truncate the instant the pointer
            // arrived (the shared layout's FINDING 4, popover_layout._card).
            if account.removable {
                Button { confirmToken = removalToken } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 12.5, weight: .semibold))
                        .foregroundStyle(palette.textTertiary)
                        // REMOVE_HIT in the shared theme
                        .frame(width: 23, height: 23)
                        .opacity(hovering ? 1 : 0)
                }
                .buttonStyle(.plain)
                .disabled(busy)
                // Not disabled off hover (only its OPACITY follows the pointer):
                // .disabled(!hovering) meant a VoiceOver or keyboard user
                // could never remove an account.
                .help("Remove \(account.email) from AI smartbar")
                .accessibilityLabel("Remove \(account.email)")
            }
            if !accountBadge.isEmpty {
                planBadge
            }
            if account.active && switching {
                // The optimistic flip already moved the card here, but the
                // switch is still running: say so instead of claiming ACTIVE.
                switchingChip
            } else if account.needsRestore {
                // The login in use is another account's, so "ACTIVE" would
                // be wrong.
                Button("Restore login") { onSwitch() }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                    .disabled(busy)
                    .help("Claude Code returns to \(account.email)")
            } else if account.active {
                Text("ACTIVE")
                    .font(.system(size: 11.5, weight: .bold))
                    .foregroundStyle(palette.accentText)
                    .padding(.horizontal, 9)
                    .padding(.vertical, 4)
                    .background(Capsule()
                        .fill(Status.green.color(in: colorScheme)))
            } else if account.signedOut {
                chip("Signed out", palette.text)
            } else if account.provider == "openai" || (account.provider == "agy" && !account.switchable) {
                // Read-only card: no switcher configured for this login.
                EmptyView()
            } else {
                Button("Make Active") { onSwitch() }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .disabled((account.provider == "claude" && account.switchBlocked) || busy)
                .help(account.provider == "agy"
                      ? "Switch agy to \(account.email)"
                      : account.switchBlocked
                        ? "Stored credential is dead — switching would log Claude Code out. \(account.stateText)."
                        : "Switch Claude Code to \(account.email)")
                .accessibilityLabel("Make \(account.email) active")
            }
        }
    }

    /// Two rows, not one: the full identity ("a@b.com · 20x (2)") on its
    /// own line, wrapped rather than middle-truncated, above the
    /// Remove/Keep buttons — mirror of the shared layout's confirm state
    /// (popover_layout._card / confirm_header_height). The old one-line
    /// "same height always" design elided an ordinary address at exactly
    /// the moment the user had to be sure what they were deleting; this
    /// trades that for a one-time card-height growth on an explicit user
    /// action, same trade-off the shared layout made.
    private var confirmHeader: some View {
        VStack(alignment: .leading, spacing: 9) {
            Text("Remove \(accountLabel)?")
                .font(.system(size: 15.5, weight: .semibold))
                .foregroundStyle(palette.text)
                .lineLimit(2)
            HStack(spacing: 9) {
                Spacer(minLength: 0)
                Button("Remove") {
                    confirmToken = nil
                    onRemove()
                }
                .buttonStyle(.borderedProminent)
                // DANGER in the shared theme. It used to tint from
                // Status.critical, which the theme's comment claimed was the
                // same red — it never numerically was, so this now takes the
                // palette's own value and the claim is true.
                .tint(palette.danger)
                .controlSize(.small)
                .disabled(busy)
                .help(removeConfirmHelp)
                .accessibilityLabel("Confirm removing \(account.email)")
                Button("Keep") { confirmToken = nil }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
            }
        }
    }

    private var removeConfirmHelp: String {
        switch account.provider {
        case "openai":
            return "Forget this card (labels and last numbers). Signing in with Codex brings it back"
        case "agy":
            return "Forget this card (labels and last numbers). Signing in with agy brings it back"
        default:
            return "Deletes claude-swap's stored credential backup for slot \(account.number). Signing in as this account re-registers it"
        }
    }

    /// Sits immediately left of the ACTIVE chip / Make Active button — a
    /// fact about the account, not something to press, so it gets the same
    /// neutral fill as a disabled control (BUTTON_DISABLED/CHIP_H/
    /// SIZE_CHIP in the shared theme) rather than an accent.
    private var planBadge: some View {
        chip(accountBadge, palette.textSecondary)
    }

    private func chip(_ text: String, _ color: Color) -> some View {
        Text(text)
            .font(.system(size: 11.5))
            .foregroundStyle(color)
            .padding(.horizontal, 9)
            .padding(.vertical, 4)
            .background(Capsule().fill(palette.buttonDisabled))
    }

    /// Stands where the ACTIVE chip will land, in the plan badge's neutral
    /// fill: the account is on its way to active, not there yet.
    private var switchingChip: some View {
        HStack(spacing: 5) {
            ProgressView()
                .controlSize(.mini)
            Text("Switching…")
        }
        .font(.system(size: 11.5, weight: .semibold))
        .foregroundStyle(palette.textSecondary)
        .padding(.horizontal, 9)
        .padding(.vertical, 4)
        .background(Capsule().fill(palette.buttonDisabled))
        .help("Switching to \(account.email)")
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Switching to \(account.email)")
    }

    /// Solid = a real reading (purple when a limit is spent). Hollow gray =
    /// no measurement at all — no data yet, or a dead credential; the label
    /// below spells out which.
    @ViewBuilder
    private var statusDot: some View {
        if account.dotHollow {
            Circle()
                .strokeBorder(account.worstStatus.color(in: colorScheme),
                              lineWidth: 2)
                .frame(width: 9, height: 9)
                .accessibilityLabel("no usage data")
        } else {
            Circle()
                .fill(account.worstStatus.color(in: colorScheme))
                .frame(width: 9, height: 9)
                // The number, not the ramp's internal name ("status low").
                .accessibilityLabel("\(account.worstUsedPct)% used at most")
        }
    }
}
