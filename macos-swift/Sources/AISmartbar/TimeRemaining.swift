// Live countdown from an absolute ISO-8601 reset time — mirror of
// smartbar/core/reset_countdown_format.py; format matches cswap's
// oauth.format_reset ("44m", "1h 44m", "6d 13h", clamped at "0m").
import Foundation

enum TimeRemaining {
    /// "3:10 PM", or "22 Dec" on another day: a bare time would read as
    /// today's. Mirror of popover_layout.updated_label.
    static func clockOrDay(_ date: Date, now: Date = Date()) -> String {
        if Calendar.current.isDate(date, inSameDayAs: now) {
            return date.formatted(date: .omitted, time: .shortened)
        }
        let day = DateFormatter()
        day.locale = Locale(identifier: "en_US_POSIX")
        day.dateFormat = "d MMM"
        return day.string(from: date)
    }

    /// Built once: every metric row parses its reset time on each render,
    /// and constructing a formatter per call was a measurable share of a
    /// redraw with many accounts. ISO8601DateFormatter is thread-safe.
    private static let formatter: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter
    }()

    /// Tolerant ISO-8601 parse: cswap emits fractional seconds
    /// ("…T05:40:00.162682+00:00") and a "Z" suffix, both of which trip
    /// ISO8601DateFormatter's fixed format — strip the fraction first.
    static func parseISO(_ text: String) -> Date? {
        guard !text.isEmpty else { return nil }
        var cleaned = text
        if let dot = cleaned.firstIndex(of: ".") {
            let digits = cleaned[cleaned.index(after: dot)...]
                .prefix { $0.isASCII && $0.isNumber }
            if !digits.isEmpty {
                cleaned.removeSubrange(dot..<digits.endIndex)
            }
        }
        return formatter.date(from: cleaned)
    }

    /// Countdown text to `resetsAt` at `now`, or nil when unparseable
    /// (callers fall back to cswap's fetch-time string — stale beats blank).
    static func countdown(to resetsAt: String, now: Date = Date()) -> String? {
        guard let resets = parseISO(resetsAt) else { return nil }
        return span(from: now, to: resets)
    }

    /// The same wording for any stretch of time.
    static func span(from start: Date, to end: Date) -> String {
        let total = max(0, Int(end.timeIntervalSince(start)))
        let days = total / 86400
        let hours = (total % 86400) / 3600
        let minutes = (total % 3600) / 60
        if days > 0 { return "\(days)d \(hours)h" }
        if hours > 0 { return "\(hours)h \(minutes)m" }
        return "\(minutes)m"
    }
}
