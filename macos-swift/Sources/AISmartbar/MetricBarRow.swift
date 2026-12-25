// One metric row, two stacked lines: the window name, its "resets in …"
// caption and a right-anchored "%" on the first; a full-width 7.5pt filling
// capsule on the second. The bar fills as tokens are spent — same direction
// as /usage.
//
// Only the percentage sits over the bar, because only the percentage is
// about the bar. The countdown used to be anchored over the bar's right end
// too, which is what made people read the whole row as a clock; see
// LABEL_W's comment in popover_theme.py.
//
// A three-line variant (name / bar / "45% used" readout) was tried and
// reverted; see ROW_LABEL_H's comment in popover_theme.py for why density
// won. Geometry is pinned by tests/test_metric_bar_row_parity.py.
import SwiftUI

struct MetricBarRow: View, Equatable {
    let metric: Metric
    /// The last reading of an account that has no current one: dimmed, and
    /// without the caret, which would set a past figure against the time now.
    var old = false
    /// OLD_BAR_ALPHA in popover_layout.py.
    private static let oldBarAlpha = 0.4
    @Environment(\.colorScheme) private var colorScheme

    static func == (lhs: MetricBarRow, rhs: MetricBarRow) -> Bool {
        lhs.metric == rhs.metric && lhs.old == rhs.old
    }

    private var palette: Palette { Palette.of(colorScheme) }

    private var fraction: CGFloat {
        CGFloat(min(max(metric.pct, 0), 100)) / 100
    }

    var body: some View {
        // One per-minute TimelineView drives both the live countdown and the
        // pace caret so a card list creates half as many timer schedules while
        // still updating inside `.equatable()` cards.
        TimelineView(.everyMinute) { context in
            // 15.5pt label line + 3pt gap + 7.5pt bar = ROW_LABEL_H +
            // ROW_LABEL_GAP + BAR_H in the shared theme (26pt total row height).
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 0) {
                    Text(metric.label)
                        .font(.system(size: 13, weight: .bold))
                        .foregroundStyle(palette.text)
                        .lineLimit(1)
                        .frame(width: 73, alignment: .leading)
                        // Per-model names ("GPT-5.3-Codex-Spark") outgrow the
                        // column; the full name (or AGY model group) is one hover away.
                        .help(metric.detail.isEmpty ? metric.label : metric.detail)
                    resetText(now: context.date)
                    // BAR_GAP in the shared theme, twice: a fixed gap after the
                    // label column, then the same number as a FLOOR before the
                    // percentage. The caption truncates into that floor rather
                    // than pushing the percentage off its own column.
                    .padding(.leading, 11.5)
                    Spacer(minLength: 11.5)
                    Text("\(metric.usedPct)%")
                        // Tabular figures via a font FEATURE
                        // (.monospacedDigit()) rather than the monospaced
                        // DESIGN this row used to ask for: cairo has no
                        // OpenType-feature API, so the painted front-ends have
                        // nothing to request and keep stopping digit-jitter the
                        // way they always have — fixed-width right anchoring
                        // alone. SIZE_ROW_VALUE in the shared theme.
                        .font(.system(size: 13, weight: .bold).monospacedDigit())
                        // A spent limit is a deliberate signal (purple bar), not
                        // a disabled row — keep its number readable, just
                        // distinguishable. Both inks come from the palette
                        // rather than the white-with-alpha literal this used to
                        // be, because that literal is invisible on a light card.
                        .foregroundStyle(metric.pct >= 100 ? palette.textSpent
                                                           : palette.text)
                        .lineLimit(1)
                        // VALUE_PCT_W in the shared theme.
                        .frame(width: 35, alignment: .trailing)
                }
                GeometryReader { geo in
                    ZStack(alignment: .leading) {
                        Capsule().fill(palette.barTrack)
                        if fraction > 0 {
                            Capsule()
                                .fill(metric.status.color(in: colorScheme)
                                    .opacity(old ? Self.oldBarAlpha : 1))
                                .frame(width: max(7.5, geo.size.width * fraction))
                        }
                        // The pace caret marks how far through the reset window
                        // "now" sits, independent of how much is spent (the
                        // fill) — see PACE_W's comment in popover_theme.py for
                        // why that has to be a second mark, never a second
                        // colour layered onto the fill, and why it hangs UNDER
                        // the bar instead of cutting a notch through it. nil
                        // (no stated window length, or an unparseable/expired
                        // resetsAt) means no caret at all rather than a guessed
                        // one.
                        if !old, let pace = metric.paceFraction(now: context.date) {
                            let half: CGFloat = 1   // PACE_W / 2
                            let center = min(max(geo.size.width * CGFloat(pace), half),
                                            geo.size.width - half)
                            Rectangle()
                                .fill(palette.pace)
                                // PACE_W x PACE_H in the shared theme.
                                .frame(width: 2, height: 4)
                                // BAR_H / 2 + PACE_H / 2: the ZStack centres
                                // its children on the bar, so this drops the
                                // tick to sit flush under it. It draws into
                                // the 9pt ROW_GAP below (AccountCardView's
                                // VStack spacing), which is why the row still
                                // measures ROW_H exactly.
                                .offset(x: center - half, y: 5.75)
                        }
                    }
                }
                .frame(height: 7.5)
                .animation(.easeOut(duration: 0.6), value: metric.pct)
            }
        }
    }

    /// "resets in 1h 37m", beside the window name it belongs to.
    ///
    /// Worded rather than a bare duration next to a clock mark: "1d 12h"
    /// sitting beside "80%" is read by some people as budget left rather
    /// than time left, which is the most expensive misreading this panel
    /// can produce. Secondary ink and regular weight keep it below the two
    /// facts it sits between — it qualifies the window name, it is not a
    /// third number to compare. SIZE_ROW_VALUE in the shared theme.
    private func resetText(now: Date) -> some View {
        let countdown = metric.liveCountdown(now: now)
        return Text(countdown.isEmpty ? "" : "resets in \(countdown)")
            .font(.system(size: 13))
            .foregroundStyle(palette.textSecondary)
            .lineLimit(1)
    }
}
