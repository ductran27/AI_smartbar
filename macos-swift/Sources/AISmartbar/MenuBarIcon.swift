// Draws the twin-pill menu-bar icon: one vertical pill per metric group
// (general limit first, then per-model buckets), fill anchored to the
// bottom = % tokens USED, rising as the budget is spent (a nearly full
// pill means nearly at the limit). Colored image, not a template — the
// fixed track shade reads on any menu-bar tint.
import AppKit

enum MenuBarIcon {
    static let pillWidth: CGFloat = 5
    static let pillHeight: CGFloat = 16
    static let gap: CGFloat = 2
    static let margin: CGFloat = 2

    static func image(for states: [(fraction: Double, status: Status)]) -> NSImage {
        let count = states.isEmpty ? 2 : states.count
        let width = margin * 2 + pillWidth * CGFloat(count) + gap * CGFloat(count - 1)
        let size = NSSize(width: width, height: pillHeight)
        let image = NSImage(size: size, flipped: false) { _ in
            for index in 0..<count {
                let x = margin + CGFloat(index) * (pillWidth + gap)
                let frame = NSRect(x: x, y: 0, width: pillWidth, height: pillHeight)
                if states.isEmpty {
                    // Hollow pill: no data (loading or >=3 failed refreshes).
                    let outline = NSBezierPath(
                        roundedRect: frame.insetBy(dx: 0.5, dy: 0.5),
                        xRadius: 2, yRadius: 2)
                    outline.lineWidth = 1
                    NSColor(white: 0.55, alpha: 0.8).setStroke()
                    outline.stroke()
                    continue
                }
                NSColor(white: 0.5, alpha: 0.45).setFill()
                NSBezierPath(roundedRect: frame, xRadius: 2.5, yRadius: 2.5).fill()
                let state = states[index]
                guard state.fraction > 0 else { continue }
                let fillHeight = max(2, pillHeight * CGFloat(min(state.fraction, 1)))
                let radius = min(2.5, fillHeight / 2)
                let fillRect = NSRect(x: x, y: 0, width: pillWidth, height: fillHeight)
                state.status.nsColor.setFill()
                NSBezierPath(roundedRect: fillRect, xRadius: radius, yRadius: radius).fill()
            }
            if states.isEmpty {
                let question = NSAttributedString(
                    string: "?",
                    attributes: [
                        .font: NSFont.systemFont(ofSize: 9, weight: .bold),
                        // Mid-gray, not white: on the light menu bar the
                        // no-data "?" was invisible (only hollow pills).
                        .foregroundColor: NSColor(white: 0.55, alpha: 0.95),
                    ])
                let bounds = question.size()
                question.draw(at: NSPoint(x: (width - bounds.width) / 2,
                                          y: (pillHeight - bounds.height) / 2))
            }
            return true
        }
        image.isTemplate = false
        return image
    }

    /// The same icon plus an "update waiting" dot, drawn in a widened frame.
    ///
    /// The dot deliberately does NOT overlay a pill: a pill's top is its
    /// most meaningful region (nearly full = nearly at the limit), so
    /// covering it would trade usage information for a notification. Making
    /// the icon a little wider IS the notification.
    static func badged(_ base: NSImage) -> NSImage {
        let size = NSSize(width: base.size.width + badgeDiameter,
                          height: base.size.height)
        let image = NSImage(size: size, flipped: false) { _ in
            base.draw(at: .zero, from: .zero, operation: .sourceOver, fraction: 1)
            let dot = NSRect(x: size.width - badgeDiameter,
                             y: pillHeight - badgeDiameter,
                             width: badgeDiameter, height: badgeDiameter)
            badgeColor.setFill()
            NSBezierPath(ovalIn: dot).fill()
            return true
        }
        image.isTemplate = false
        return image
    }

    static let badgeDiameter: CGFloat = 5
    /// System red — brighter than either usage red (#E4604B / #CC2F2F) so an
    /// update never reads as a usage alarm.
    static let badgeColor = NSColor(red: 1.0, green: 0.23, blue: 0.19, alpha: 1)

    // MARK: - Provider mark for the macOS status bar

    /// Cached template NSImages (one per provider kind) so the menu-bar label
    /// never redraws vector paths on minute ticks. `isTemplate = true` lets
    /// macOS tint the mark automatically for light/dark menu bar vibrancy.
    private static var markCache: [String: NSImage] = [:]
    private static let markLock = NSLock()

    static func providerMarkImage(for kind: String,
                                  glyphSize: CGFloat = 13) -> NSImage {
        let key = "\(kind)-\(Int(glyphSize))"
        markLock.lock()
        if let cached = markCache[key] {
            markLock.unlock()
            return cached
        }
        markLock.unlock()

        let canvas = NSSize(width: glyphSize + 1, height: pillHeight)
        let ox = (canvas.width - glyphSize) / 2
        let oy = (canvas.height - glyphSize) / 2
        let image = NSImage(size: canvas, flipped: true) { _ in
            NSColor.black.setStroke()
            NSColor.black.setFill()
            drawMark(for: kind, origin: NSPoint(x: ox, y: oy), size: glyphSize)
            return true
        }
        image.isTemplate = true
        markLock.lock()
        markCache[key] = image
        markLock.unlock()
        return image
    }

    private struct ComposedSlot: Hashable {
        let provider: String
        let badged: Bool
    }

    private struct ComposedEntry {
        let pillsID: ObjectIdentifier?
        let image: NSImage
    }

    private static var composedCache: [ComposedSlot: ComposedEntry] = [:]

    static let markGlyphSize: CGFloat = 12
    static let markToPillsGap: CGFloat = 1

    /// Combines the provider mark and the colored twin-pill quota bars into a
    /// single `NSImage`. SwiftUI's `MenuBarExtra` label maps to a single
    /// `NSStatusBarButton` (at most one `Image` + one `Text`), so placing two
    /// `Image` views in an `HStack` silently drops the second one. Drawing
    /// into one `NSImage(size:flipped:drawingHandler:)` keeps both visible
    /// while letting `NSColor.labelColor` adapt the mark to the menu bar's
    /// live light/dark appearance and keeping the quota pills colored.
    ///
    /// Cached per `(provider, badged)` slot against the `pills` reference so
    /// unrelated store publishes (`isRefreshing`, minute clock ticks) return
    /// the exact same `NSImage` instance without reallocating or leaking old
    /// pill images.
    static func composed(provider: String,
                         pills: NSImage?,
                         badged: Bool = false) -> NSImage {
        let slot = ComposedSlot(provider: provider, badged: badged)
        let pillsID = pills.map(ObjectIdentifier.init)
        markLock.lock()
        if let entry = composedCache[slot], entry.pillsID == pillsID {
            markLock.unlock()
            return entry.image
        }
        markLock.unlock()

        let result: NSImage
        if let pills {
            let markWidth = markGlyphSize + 1
            let pillsX = markWidth + markToPillsGap
            let baseWidth = pillsX + pills.size.width
            let totalWidth = badged ? baseWidth + badgeDiameter : baseWidth
            let size = NSSize(width: totalWidth, height: pillHeight)
            let image = NSImage(size: size, flipped: false) { _ in
                drawFlippedMark(for: provider, width: markWidth, glyphSize: markGlyphSize)
                pills.draw(at: NSPoint(x: pillsX, y: 0),
                           from: .zero,
                           operation: .sourceOver,
                           fraction: 1)
                if badged {
                    let dot = NSRect(x: size.width - badgeDiameter,
                                     y: pillHeight - badgeDiameter,
                                     width: badgeDiameter, height: badgeDiameter)
                    badgeColor.setFill()
                    NSBezierPath(ovalIn: dot).fill()
                }
                return true
            }
            image.isTemplate = false
            result = image
        } else if !badged {
            result = providerMarkImage(for: provider, glyphSize: markGlyphSize)
        } else {
            let markWidth = markGlyphSize + 1
            let size = NSSize(width: markWidth + badgeDiameter, height: pillHeight)
            let image = NSImage(size: size, flipped: false) { _ in
                drawFlippedMark(for: provider, width: markWidth, glyphSize: markGlyphSize)
                let dot = NSRect(x: size.width - badgeDiameter,
                                 y: pillHeight - badgeDiameter,
                                 width: badgeDiameter, height: badgeDiameter)
                badgeColor.setFill()
                NSBezierPath(ovalIn: dot).fill()
                return true
            }
            image.isTemplate = false
            result = image
        }

        markLock.lock()
        composedCache[slot] = ComposedEntry(pillsID: pillsID, image: result)
        markLock.unlock()
        return result
    }

    /// Draws the provider mark in top-down coordinates inside a bottom-up
    /// (`flipped: false`) drawing handler, tinted with `NSColor.labelColor`
    /// so it tracks the menu bar's live light/dark vibrancy.
    private static func drawFlippedMark(for kind: String,
                                        width: CGFloat,
                                        glyphSize: CGFloat) {
        let ox = (width - glyphSize) / 2
        let oy = (pillHeight - glyphSize) / 2
        NSGraphicsContext.saveGraphicsState()
        let flip = NSAffineTransform()
        flip.translateX(by: 0, yBy: pillHeight)
        flip.scaleX(by: 1, yBy: -1)
        flip.concat()
        NSColor.labelColor.setStroke()
        NSColor.labelColor.setFill()
        drawMark(for: kind, origin: NSPoint(x: ox, y: oy), size: glyphSize)
        NSGraphicsContext.restoreGraphicsState()
    }

    private static func drawMark(for kind: String, origin: NSPoint, size: CGFloat) {
        switch kind {
        case "claude":
            drawClaudeMark(origin: origin, size: size)
        case "openai":
            drawOpenAIMark(origin: origin, size: size)
        case "agy":
            drawAgyMark(origin: origin, size: size)
        case "system":
            drawSystemMark(origin: origin, size: size)
        default:
            drawClaudeMark(origin: origin, size: size)
        }
    }

    private static let claudeReach: [CGFloat] =
        [1.00, 0.86, 0.94, 0.82, 0.90, 1.00, 0.84, 0.92, 0.88, 0.97, 0.83]
    private static let claudeSkew: [CGFloat] =
        [0.00, 0.04, -0.03, 0.02, -0.05, 0.01, 0.03, -0.02, 0.05, -0.01, 0.02]

    private static func drawClaudeMark(origin: NSPoint, size: CGFloat) {
        let cx = origin.x + size / 2
        let cy = origin.y + size / 2
        let tau = CGFloat.pi * 2
        let base = size * 0.075
        let path = NSBezierPath()
        for (i, reach) in claudeReach.enumerated() {
            let angle = tau * CGFloat(i) / CGFloat(claudeReach.count)
                + tau * claudeSkew[i] - tau / 4
            let nx = cos(angle + tau / 4), ny = sin(angle + tau / 4)
            let tip = size * 0.5 * reach
            path.move(to: NSPoint(x: cx + base * nx, y: cy + base * ny))
            path.line(to: NSPoint(x: cx + tip * cos(angle),
                                  y: cy + tip * sin(angle)))
            path.line(to: NSPoint(x: cx - base * nx, y: cy - base * ny))
            path.close()
        }
        let hub = size * 0.14
        path.appendOval(in: NSRect(x: cx - hub, y: cy - hub,
                                   width: hub * 2, height: hub * 2))
        path.fill()
    }

    private static func drawOpenAIMark(origin: NSPoint, size: CGFloat) {
        let cx = origin.x + size / 2
        let cy = origin.y + size / 2
        let tau = CGFloat.pi * 2
        let peak = size * 0.46
        let valley = peak * 0.78
        let core = size * 0.23
        func polar(_ r: CGFloat, _ angle: CGFloat) -> NSPoint {
            NSPoint(x: cx + r * cos(angle), y: cy + r * sin(angle))
        }
        let path = NSBezierPath()
        path.move(to: polar(valley, 0))
        for k in 0..<6 {
            let here = tau * CGFloat(k) / 6
            let next = tau * CGFloat(k + 1) / 6
            path.curve(to: polar(valley, next),
                       controlPoint1: polar(peak, here + tau / 24),
                       controlPoint2: polar(peak, next - tau / 24))
        }
        path.close()
        for k in 0..<6 {
            let pt = polar(core, tau * CGFloat(k) / 6 + tau / 12)
            if k == 0 { path.move(to: pt) } else { path.line(to: pt) }
        }
        path.close()
        path.lineWidth = max(1, size * 0.13)
        path.lineCapStyle = .round
        path.lineJoinStyle = .round
        path.stroke()
    }

    private static func drawAgyMark(origin: NSPoint, size: CGFloat) {
        let cx = origin.x + size / 2
        let cy = origin.y + size / 2
        let arch = NSBezierPath()
        arch.move(to: NSPoint(x: cx - size * 0.36, y: cy + size * 0.38))
        arch.curve(to: NSPoint(x: cx, y: cy - size * 0.40),
                   controlPoint1: NSPoint(x: cx - size * 0.18, y: cy - size * 0.02),
                   controlPoint2: NSPoint(x: cx - size * 0.07, y: cy - size * 0.40))
        arch.curve(to: NSPoint(x: cx + size * 0.36, y: cy + size * 0.38),
                   controlPoint1: NSPoint(x: cx + size * 0.07, y: cy - size * 0.40),
                   controlPoint2: NSPoint(x: cx + size * 0.18, y: cy - size * 0.02))
        arch.lineWidth = max(1.1, size * 0.14)
        arch.lineCapStyle = .round
        arch.lineJoinStyle = .round
        arch.stroke()

        let r = size * 0.12
        NSBezierPath(ovalIn: NSRect(x: cx - r, y: cy + size * 0.18 - r,
                                    width: r * 2, height: r * 2)).fill()
    }

    private static func drawSystemMark(origin: NSPoint, size: CGFloat) {
        let cx = origin.x + size / 2
        let cy = origin.y + size / 2
        let path = NSBezierPath()
        path.move(to: NSPoint(x: cx - size * 0.46, y: cy))
        path.line(to: NSPoint(x: cx - size * 0.20, y: cy))
        path.line(to: NSPoint(x: cx - size * 0.06, y: cy - size * 0.34))
        path.line(to: NSPoint(x: cx + size * 0.10, y: cy + size * 0.30))
        path.line(to: NSPoint(x: cx + size * 0.22, y: cy))
        path.line(to: NSPoint(x: cx + size * 0.46, y: cy))
        path.lineWidth = max(1.1, size * 0.14)
        path.lineCapStyle = .round
        path.lineJoinStyle = .round
        path.stroke()
    }
}
