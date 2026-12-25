import Foundation

struct OpenAIAlert: Equatable {
    let title: String
    let body: String
}

/// Fire-once threshold alerts for the active OpenAI / Codex account with
/// re-arm when the usage window resets. Mirror of smartbar/core/alerts.py.
final class OpenAIAlertTracker {
    private var fired: [String: String] = [:]

    func check(_ accounts: [Account],
               threshold: Double = Thresholds.red) -> [OpenAIAlert] {
        guard let account = accounts.first(where: { $0.active && $0.ok }) else {
            return []
        }
        var alerts: [OpenAIAlert] = []
        for metric in account.metrics {
            let key = "\(account.email)-\(metric.key)"
            if metric.pct >= threshold {
                if UsageStore.sameWindow(fired[key], metric.resetsAt) { continue }
                fired[key] = metric.resetsAt
                let title = "OpenAI: \(metric.label) — \(metric.usedPct)% used"
                var lines: [String] = []
                let countdown = metric.liveCountdown()
                if !countdown.isEmpty { lines.append("Resets in \(countdown).") }
                if !account.email.isEmpty { lines.append("Account: \(account.email)") }
                alerts.append(OpenAIAlert(title: title,
                                          body: lines.joined(separator: "\n")))
            } else if metric.pct < threshold - UsageStore.rearmMargin {
                fired.removeValue(forKey: key)
            }
        }
        return alerts
    }
}
