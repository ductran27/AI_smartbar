import Foundation

struct GeminiAlert: Equatable {
    let title: String
    let body: String
}

/// Fire-once threshold alerts for the active Gemini (agy) account with
/// re-arm when the usage window resets. Mirror of smartbar/core/alerts.py.
final class GeminiAlertTracker {
    private var fired: [String: String] = [:]

    func check(_ accounts: [Account],
               threshold: Double = Thresholds.red) -> [GeminiAlert] {
        guard let account = accounts.first(where: { $0.active && $0.ok }) else {
            return []
        }
        var alerts: [GeminiAlert] = []
        for metric in account.metrics {
            let key = "\(account.email)-\(metric.key)"
            if metric.pct >= threshold {
                if UsageStore.sameWindow(fired[key], metric.resetsAt) { continue }
                fired[key] = metric.resetsAt
                let title = "Gemini: \(metric.label) — \(metric.usedPct)% used"
                var lines: [String] = []
                let countdown = metric.liveCountdown()
                if !countdown.isEmpty { lines.append("Resets in \(countdown).") }
                if !account.email.isEmpty { lines.append("Account: \(account.email)") }
                if let best = Self.bestSwitch(accounts, threshold: threshold) {
                    if best.metrics.isEmpty {
                        lines.append("Best switch: \(best.email)")
                    } else {
                        lines.append("Best switch: \(best.email) (\(best.worstUsedPct)% used)")
                    }
                }
                alerts.append(GeminiAlert(title: title,
                                          body: lines.joined(separator: "\n")))
            } else if metric.pct < threshold - UsageStore.rearmMargin {
                fired.removeValue(forKey: key)
            }
        }
        return alerts
    }

    private static func bestSwitch(_ accounts: [Account],
                                   threshold: Double) -> Account? {
        accounts
            .filter { !$0.active && $0.ok && $0.switchable
                && ($0.metrics.isEmpty || $0.worstPct < threshold) }
            .min { ($0.metrics.isEmpty ? -1 : $0.worstPct)
                < ($1.metrics.isEmpty ? -1 : $1.worstPct) }
    }
}
