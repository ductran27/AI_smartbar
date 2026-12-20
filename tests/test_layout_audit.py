"""Audit-driven layout/paint pins (2026-08-24, batch B9)."""
from __future__ import annotations

import unittest

from smartbar.core import popover_layout

try:
    import cairo
except ImportError:      # pragma: no cover - the README promises skips
    cairo = None


class TestPinOriginOnStackedMonitors(unittest.TestCase):
    def test_lower_monitor_does_not_push_the_panel_down(self):
        areas = [(0, 0, 2560, 1440), (2560, 600, 1920, 1080)]
        x, y = popover_layout.pin_origin(areas, (340, 600), 12)
        self.assertEqual(y, 12)                       # margin only
        self.assertEqual(x, 2560 - 340 - 12)

    def test_vertical_stack_uses_the_chosen_monitor_top(self):
        areas = [(0, 0, 2560, 1440), (0, 1440, 1920, 1080)]
        _x, y = popover_layout.pin_origin(areas, (340, 600), 12)
        self.assertEqual(y, 12)

    def test_a_real_menu_bar_strut_still_clears(self):
        # Single monitor whose work area starts under the menu bar.
        areas = [(0, 25, 1920, 1055)]
        _x, y = popover_layout.pin_origin(areas, (340, 600), 12)
        self.assertEqual(y, 25 + 12)


@unittest.skipIf(cairo is None, "pycairo not installed")
class TestWrapSplitsOverlongTokens(unittest.TestCase):
    def test_a_single_token_wider_than_the_slot_is_split(self):
        from smartbar.paint import popover_draw
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 10, 10)
        ctx = cairo.Context(surface)
        ctx.set_font_size(12)
        token = "/Users/me/.local/share/claude-swap/backups/slot-3.json:"
        lines = popover_draw._wrap(ctx, token + " permission denied",
                                   120.0, 3)
        for line in lines:
            self.assertLessEqual(ctx.text_extents(line).x_advance, 120.0 + 1)


if __name__ == "__main__":
    unittest.main()
