"""Pure layout for the popover — no cairo, no GTK, no clock of its own.

Turns a snapshot into positioned primitives plus named hit rectangles, so
the Linux panel is the same UI as the macOS one rather than a lookalike:
identical card structure, identical bar geometry, identical wording. Being
a pure function also makes the part most likely to rot — where a click
lands — unit-testable (tests/test_popover_layout.py).

Mirrors PopoverView.swift + AccountCardView.swift + MetricBarRow.swift.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone

from smartbar.core import model
from smartbar.core import popover_theme as t
from smartbar.core.reset_countdown_format import parse_iso, remaining_text
from smartbar.core.reset_countdown_format import prefers_24_hour_clock

NO_ACCOUNTS = ("No accounts yet — sign in to Claude Code and it will be "
               "registered automatically")
UNREGISTERED = "Current login isn't registered — adding it automatically"
# The System tab's vitals card names the machine it measures.
MACHINE_TITLE = "This Mac" if sys.platform == "darwin" else "This computer"


def pin_origin(workareas, size, margin):
    """Top-right corner for a pinned panel, given every monitor's work area.

    `workareas` is a list of (x, y, width, height); `size` is (width, height).

    Deliberately NOT the "primary" monitor. A headless dummy plug — routine on
    desktops that must keep a GPU output alive — often claims primary while
    being smaller than, and stacked on top of, the display the user actually
    looks at; anchoring to it parks a permanent readout in the middle of the
    visible screen. The roomiest work area is the real one. `y` then clears
    the tallest top panel across all monitors, because a monitor that hosts no
    panel reports no strut for one that overlaps it.

    Returns (x, y), or None when there are no work areas to place against.
    """
    areas = [a for a in workareas if a and a[2] > 0 and a[3] > 0]
    if not areas:
        return None
    x0, y0, width, _height = max(areas, key=lambda a: a[2] * a[3])
    # Clear the menu bar/panel strut of the CHOSEN monitor only: taking the
    # max top across ALL monitors parked the panel hundreds of pixels down
    # (or fully off-screen) on vertically stacked arrangements, because a
    # lower monitor's y-origin is not a strut at all.
    overlapping = [a for a in areas
                   if a[0] < x0 + width and a[0] + a[2] > x0]
    top = max([a[1] for a in overlapping
               if a[1] >= y0 and a[1] - y0 < _height / 2] or [y0])
    panel_w, _panel_h = size
    return (x0 + width - panel_w - margin, top + margin)


def restore_origin(saved, workareas, size):
    """A user-dragged origin, if it would still leave the panel grabbable.

    `saved` is the (x, y) a drag ended on — this run or a previous one —
    and `workareas`/`size` are as in pin_origin. Monitors come and go
    between sessions, so a remembered spot is honoured only while a decent
    slice of the panel's top edge — the part you grab to drag it — still
    lands inside some current work area (at least 60px of width and the
    top 24px of height). Anything else returns None and the panel re-parks
    in its default corner rather than stranding itself off-screen.
    """
    if not saved:
        return None
    try:
        x, y = int(saved[0]), int(saved[1])
    except (TypeError, ValueError, IndexError):
        return None
    panel_w, _panel_h = size
    for ax, ay, aw, ah in (a for a in workareas if a and a[2] > 0 and a[3] > 0):
        grab_w = min(x + panel_w, ax + aw) - max(x, ax)
        grab_h = min(y + 24, ay + ah) - max(y, ay)
        if grab_w >= 60 and grab_h >= 24:
            return (x, y)
    return None


def updated_label(fetched_at: str, now=None, hour24=None) -> str:
    """"Updated 2:02 PM" (or "Updated 14:02") from an ISO stamp, or "".

    Mirrors the Swift header, which asks SwiftUI's own `.formatted(time:
    .shortened)` and so already follows the Mac's Region setting; this
    side has no such API, so `hour24=None` (the default) asks
    prefers_24_hour_clock() to guess instead. Pass True/False to force one
    convention regardless of the guess (mainly for tests, where the
    machine running them must not change the expected output).
    """
    stamp = parse_iso(fetched_at)
    if stamp is None:
        return ""
    local = stamp.astimezone()
    if hour24 is None:
        hour24 = prefers_24_hour_clock()
    if hour24:
        return "Updated " + local.strftime("%H:%M")
    return "Updated " + local.strftime("%I:%M %p").lstrip("0")


def _lines_for_width(text, width, *, size=t.SIZE_CAPTION, bold=False,
                     cap=t.STATE_MAX_LINES) -> int:
    """How many lines `text` needs at `width`, capped at `cap`.

    Estimated from text_width() rather than measured, so card/row height
    stays a pure function of numbers already in the layout; the renderer
    wraps to the same limit (popover_draw._wrap). Every caller passes its
    OWN available width — a full-width top-level slot and a card's inner
    width are not the same number, and hardcoding one for both is exactly
    how FINDING 1 happened.
    """
    if width <= 0 or t.text_width(text, size, bold=bold) <= width:
        return 1
    return cap


def state_lines(account) -> int:
    """How many lines an account's explanatory caption needs inside a card
    (SwiftUI wraps at 2 via .lineLimit(2)).

    A blocked account's line makes room for a warn glyph in front of it
    (see _card_body), narrower by the same INLINE_ICON/
    INLINE_ICON_GAP the glyph and its gap reserve there — otherwise this
    could estimate one line for text that, indented past the glyph, wraps
    to two, silently overflowing the card height reserved for it.
    """
    text = model.state_text(account) or "No usage data"
    room = t.WIDTH - 2 * t.PAD - 2 * t.CARD_PAD_H
    if model.switch_blocked(account):
        room -= t.INLINE_ICON + t.INLINE_ICON_GAP
    return _lines_for_width(text, room)


def _confirm_question(account):
    """(question text, wrapped line count) for the remove-confirm header.

    Shared by confirm_header_height() and _card() so the height RESERVED
    for the question and the height it is actually drawn with cannot drift
    apart — the exact trap FINDING 1 hit with the top-level state labels.
    """
    room = t.WIDTH - 2 * t.PAD - 2 * t.CARD_PAD_H
    text = f"Remove {model.account_label(account)}?"
    lines = _lines_for_width(text, room, size=t.SIZE_EMAIL, bold=True,
                             cap=t.CONFIRM_MAX_LINES)
    return text, lines


def confirm_header_height(account) -> float:
    """Height of the remove-confirm header: the full, never-middle-
    truncated question (wrapped if a long address needs it) stacked above
    its own Remove/Keep button row — see _card()'s confirm branch."""
    _, lines = _confirm_question(account)
    question_h = t.CARD_HEADER_H + (lines - 1) * t.CONFIRM_LINE_H
    return question_h + t.CARD_INNER_GAP + t.BUTTON_H


def card_height(account, confirm=False) -> float:
    """Height of one account card: metrics, explanatory line, or (with
    `confirm=True`) the remove-confirm header in place of the normal one.

    The confirm header is allowed to be taller than the normal one — a
    deliberate one-time growth on an explicit user action, so the full
    account identity can be shown un-truncated (see FINDING 2). The rest
    of the card (its body) never reflows because of it.
    """
    if account.metrics:
        body = (len(account.metrics) * t.ROW_H
                + (len(account.metrics) - 1) * t.ROW_GAP)
    else:
        body = t.STATE_ROW_H + (state_lines(account) - 1) * t.STATE_LINE_H
    header = confirm_header_height(account) if confirm else t.CARD_HEADER_H
    return t.CARD_PAD_V * 2 + header + t.CARD_INNER_GAP + body


def _button(shapes, hits, s, name, right, cy, text, *, enabled=True,
            accent=False, danger=False, hover="", tooltip=""):
    """Right-aligned pill button; returns its left edge."""
    bold = accent or danger
    width = t.text_width(text, t.SIZE_CAPTION, bold=bold) + t.BUTTON_PAD_H * 2
    x = right - width
    top = cy - t.BUTTON_H / 2
    # A filled button takes the scheme's accent_text, NOT its ink: `text` is
    # near-black on light, which on a saturated blue or red fill is the one
    # combination that reads as a rendering bug rather than a style.
    label_color = s.text if enabled else s.text_tertiary
    if accent:
        fill = s.accent_hover if hover == name else s.accent
        border = None
        label_color = s.accent_text
    elif danger:
        fill = s.danger_hover if hover == name else s.danger
        border = None
        label_color = s.accent_text
    elif not enabled:
        fill, border = s.button_disabled, None
    else:
        fill = s.button_bg_hover if hover == name else s.button_bg
        border = s.button_border
    shapes.append(t.Box(x, top, width, t.BUTTON_H, radius=t.BUTTON_H / 2,
                        fill=fill, stroke=border))
    shapes.append(t.Label(x + width / 2, cy, text, size=t.SIZE_CAPTION,
                          bold=bold, anchor="center", color=label_color))
    hits.append(t.Hit(name, x, top, width, t.BUTTON_H, enabled=enabled,
                      tooltip=tooltip))
    return x


def _bar(shapes, s, x, y, w, metric, now):
    """Track + proportional fill + pace caret for one metric, at a given
    x/y/width. Factored out of _card_body and kept that way: the caret
    maths is worth having in exactly one place."""
    shapes.append(t.Box(x, y, w, t.BAR_H, radius=t.BAR_H / 2,
                        fill=s.bar_track))
    fraction = min(max(metric.pct, 0.0), 100.0) / 100.0
    if fraction > 0:
        # The floor is the bar's own height, so the smallest possible fill is
        # a dot the track's width rather than a sliver clipped by its own
        # corner radius. Derived from BAR_H rather than hardcoded, so it
        # cannot fall out of step with the track if the bar is resized.
        shapes.append(t.Box(x, y, max(t.BAR_H, w * fraction), t.BAR_H,
                            radius=t.BAR_H / 2,
                            fill=s.status_rgba(model.color(metric.pct))))
    # See PACE_W's own comment (popover_theme.py) for why "how far through
    # the window" has to be a second MARK rather than a second colour on
    # the fill, and why that mark hangs UNDER the bar instead of cutting
    # it. The x maths is unchanged from the notch it replaces: still
    # centred on the pace position, still clamped so a window that has only
    # just opened (or is about to close) keeps its tick under the bar
    # rather than half a hairline outside it.
    pace = model.pace_fraction(metric, now)
    if pace is not None:
        half = t.PACE_W / 2
        center = min(max(x + w * pace, x + half), x + w - half)
        shapes.append(t.Box(center - half, y + t.BAR_H, t.PACE_W, t.PACE_H,
                            radius=0.0, fill=s.pace))


def _card(shapes, hits, s, account, top, now, hover, confirm=""):
    """One account card: dot, email, ACTIVE chip or Make Active, metric rows.

    Hovering a non-active card reveals a small ✕ (hit "remove:<p>:<id>");
    `confirm` naming this card swaps the header for a two-row "Remove
    <full label>?" question over its own [Remove][Keep] button row
    (mirror of AccountCardView's hover/confirm states). That block is
    allowed to be TALLER than the normal one-line header — see
    confirm_header_height(): the full identity, un-truncated, is worth a
    one-time height change on an explicit user action; the card's body
    never reflows because of it.
    """
    provider = getattr(account, "provider", "claude") or "claude"
    ident = account.number if provider == "claude" else account.email
    pid = f"{provider}:{ident}"
    # A stale confirm token can name a card that turned active under it
    # (data refresh) — the active guard here keeps that card unremovable.
    is_confirm = confirm == pid and not account.active
    height = card_height(account, confirm=is_confirm)
    left, right = t.PAD, t.WIDTH - t.PAD
    # The whole card is a non-action hover region (see t.Hit) — appended
    # FIRST so every real button inside it wins hit-testing.
    hits.append(t.Hit(f"card:{pid}", left, top, right - left, height))
    shapes.append(t.Box(
        left, top, right - left, height, radius=t.CARD_RADIUS, fill=s.card_bg,
        stroke=s.card_border, line_width=1.0))
    if account.active:
        # Drawn AFTER the card so it sits on top, and deliberately inset
        # into the card's own horizontal padding rather than shifting
        # inner_l — becoming active must never reflow a row.
        shapes.append(t.Box(left, top + t.RAIL_INSET, t.RAIL_W,
                            height - t.RAIL_INSET * 2, radius=t.RAIL_W / 2,
                            fill=s.rail))

    inner_l, inner_r = left + t.CARD_PAD_H, right - t.CARD_PAD_H

    if is_confirm:
        question, lines = _confirm_question(account)
        question_h = t.CARD_HEADER_H + (lines - 1) * t.CONFIRM_LINE_H
        shapes.append(t.Label(inner_l, top + t.CARD_PAD_V + question_h / 2,
                              question, size=t.SIZE_EMAIL, bold=True,
                              color=s.text, max_width=inner_r - inner_l,
                              max_lines=lines))
        button_cy = (top + t.CARD_PAD_V + question_h + t.CARD_INNER_GAP
                     + t.BUTTON_H / 2)
        keep_l = _button(shapes, hits, s, "cancel-remove", inner_r, button_cy,
                         "Keep", hover=hover, tooltip="Keep this account")
        # Wording from AccountCardView.confirmHeader's Remove button's
        # .help(), which differs by provider: non-Claude cards have no
        # cswap re-registration story.
        if provider == "openai":
            confirm_tip = (
                "Forget this card (labels and last numbers). Signing in with "
                "Codex brings it back")
        elif provider == "agy":
            confirm_tip = (
                "Forget this card (labels and last numbers). Signing in with "
                "agy brings it back")
        else:
            confirm_tip = (
                f"Deletes claude-swap's stored credential backup for slot "
                f"{account.number}. Signing in as this account re-registers it")
        _button(shapes, hits, s, f"confirm-remove:{pid}", keep_l - 8,
                button_cy, "Remove", hover=hover, danger=True,
                tooltip=confirm_tip)
        header_h = question_h + t.CARD_INNER_GAP + t.BUTTON_H
        _card_body(shapes, hits, s, account, top, now, inner_l, inner_r,
                   pid=pid, header_h=header_h)
        return height

    head_cy = top + t.CARD_PAD_V + t.CARD_HEADER_H / 2
    dot_color = s.status_rgba(model.dot_color(account))
    shapes.append(t.Dot(inner_l + t.DOT_R, head_cy, t.DOT_R, dot_color,
                        hollow=model.dot_style(account) == "hollow"))

    if account.active:
        chip_w = t.text_width("ACTIVE", t.SIZE_CHIP, bold=True) + 18
        chip_x = inner_r - chip_w
        shapes.append(t.Box(chip_x, head_cy - t.CHIP_H / 2, chip_w, t.CHIP_H,
                            radius=t.CHIP_H / 2,
                            fill=s.status_rgba("green")))
        shapes.append(t.Label(chip_x + chip_w / 2, head_cy, "ACTIVE",
                              size=t.SIZE_CHIP, bold=True, anchor="center",
                              color=s.accent_text))
        control_l = chip_x
    elif provider == "agy" and getattr(account, "switchable", False):
        switch_tip = f"Switch agy to {account.email}"
        control_l = _button(shapes, hits, s, f"switch:agy:{account.email}",
                            inner_r, head_cy, "Make Active", hover=hover,
                            enabled=True, tooltip=switch_tip)
    elif provider != "claude":
        # No switcher exists for a ChatGPT login (or agy without a switcher):
        # a remembered account is a read-only card, so the header keeps the
        # full width instead.
        control_l = inner_r
    else:
        # A dead stored credential must not be switchable: activating it
        # would restore a login Anthropic already rejected.
        blocked = model.switch_blocked(account)
        # Wording from AccountCardView.cardHeader's "Make Active" button's
        # .help().
        switch_tip = (
            f"Stored credential is dead — switching would log Claude Code "
            f"out. {model.state_text(account)}." if blocked else
            f"Switch Claude Code to {account.email}")
        control_l = _button(shapes, hits, s, f"switch:{account.number}",
                            inner_r, head_cy, "Make Active", hover=hover,
                            enabled=not blocked, tooltip=switch_tip)

    # The plan/device badge used to ride inside account_label as plain text;
    # now it gets its own quiet micro-chip so the address line stays just
    # the address. Sitting right of the address and left of the ACTIVE
    # chip / Make Active button, same neutral fill as a disabled control —
    # it is a fact about the account, not something to press.
    badge = model.account_badge(account)
    if badge:
        badge_w = t.text_width(badge, t.SIZE_CHIP) + 18
        badge_x = control_l - 8 - badge_w
        shapes.append(t.Box(badge_x, head_cy - t.CHIP_H / 2, badge_w,
                            t.CHIP_H, radius=t.CHIP_H / 2,
                            fill=s.button_disabled))
        shapes.append(t.Label(badge_x + badge_w / 2, head_cy, badge,
                              size=t.SIZE_CHIP, anchor="center",
                              color=s.text_secondary))
        control_l = badge_x

    # The ✕ exists only while the pointer is on this card (any of its hover
    # names) and never on the active card — the live login would just be
    # re-registered, so offering to remove it would be a lie. Its gutter is
    # reserved UNCONDITIONALLY on a removable card, though: reserving it
    # only while hovering (the old behaviour) let a long address wrap to
    # the full width, then re-truncate the instant the pointer arrived
    # (FINDING 4).
    removable = not account.active
    label_r = control_l - 10 - (t.REMOVE_HIT + 8 if removable else 0)
    on_card = hover in (f"card:{pid}", f"remove:{pid}",
                        f"switch:{account.number}",
                        f"switch:agy:{account.email}")
    if removable and on_card:
        cx = control_l - 10 - t.REMOVE_HIT / 2
        shapes.append(t.Glyph("close", cx, head_cy, t.REMOVE_ICON,
                              s.text if hover == f"remove:{pid}"
                              else s.text_tertiary))
        # Wording from AccountCardView.cardHeader's remove (✕) button's
        # .help().
        hits.append(t.Hit(f"remove:{pid}", cx - t.REMOVE_HIT / 2,
                          head_cy - t.REMOVE_HIT / 2,
                          t.REMOVE_HIT, t.REMOVE_HIT,
                          tooltip=f"Remove {account.email} from AI smartbar"))

    # One local, used twice: where the address starts and what it may
    # occupy have to agree. Written out twice they did not survive the last
    # scale-up — the start moved and the width it was measured against did
    # not, quietly granting the label 1pt more room than the row had.
    label_l = inner_l + t.DOT_R * 2 + 9
    shapes.append(t.Label(label_l, head_cy,
                          model.account_display(account),
                          size=t.SIZE_EMAIL, bold=True, color=s.text,
                          max_width=label_r - label_l,
                          mode="middle"))
    # The header may drop a freemail domain (account_display) or middle-
    # truncate a long address to fit, so the WHOLE email rides in a hover
    # tooltip. A tooltip-only tracker over just the address text — not the
    # badge/✕/switch to its right, whose own tooltips must stay reachable
    # (TestDisabledSwitchTooltip) — reusing the card's own name so hovering
    # the address still counts as "on this card" for the ✕. Mirrors
    # AccountCardView.cardHeader's .help(hoverHelp) on the address Text.
    hits.append(t.Hit(f"card:{pid}", label_l, head_cy - t.CARD_HEADER_H / 2,
                      label_r - label_l, t.CARD_HEADER_H,
                      tooltip=account.email))

    _card_body(shapes, hits, s, account, top, now, inner_l, inner_r, pid=pid)
    return height


def _card_body(shapes, hits, s, account, top, now, inner_l, inner_r,
               pid="", header_h=t.CARD_HEADER_H):
    """Metric rows, or the explanatory line on a data-less card — shared by
    the normal header and the (possibly taller) remove-confirm header.

    A metric row is two stacked lines: window name, "resets in …", and the
    percentage on the first; the bar on the second. See ROW_LABEL_H's
    comment in popover_theme for why the readout stayed on the label's line
    rather than moving under the bar, and LABEL_W's for why the countdown
    sits beside the name rather than over the bar's end.
    """
    body_top = top + t.CARD_PAD_V + header_h + t.CARD_INNER_GAP
    if not account.metrics:
        blocked = model.switch_blocked(account)
        lines = state_lines(account)
        block_h = t.STATE_ROW_H + (lines - 1) * t.STATE_LINE_H
        color = s.warning if blocked else s.text_secondary
        text_l = inner_l
        if blocked:
            # A dead credential is the one data-less state that needs a
            # glyph as well as a color — warning alone reads as just this
            # account's usual shade, not "you need to act". Same
            # icon/gap the countdown's clock uses, reused rather than
            # giving this its own pair of constants for the same job.
            shapes.append(t.Glyph("warn", inner_l + t.INLINE_ICON / 2,
                                  body_top + block_h / 2, t.INLINE_ICON,
                                  color))
            text_l = inner_l + t.INLINE_ICON + t.INLINE_ICON_GAP
        shapes.append(t.Label(text_l, body_top + block_h / 2,
                              model.state_text(account) or "No usage data",
                              size=t.SIZE_CAPTION, color=color,
                              max_width=inner_r - text_l, max_lines=lines))
        return

    bar_l, bar_w = inner_l, inner_r - inner_l
    # The reset caption starts one gap past the label column and truncates
    # one gap before the percentage's, so a long countdown can never reach
    # the number over the bar.
    reset_l = inner_l + t.LABEL_W + t.BAR_GAP
    reset_w = (inner_r - t.VALUE_PCT_W - t.BAR_GAP) - reset_l
    for index, metric in enumerate(account.metrics):
        row_top = body_top + index * (t.ROW_H + t.ROW_GAP)
        label_cy = row_top + t.ROW_LABEL_H / 2
        shapes.append(t.Label(inner_l, label_cy, metric.label,
                              size=t.SIZE_ROW_LABEL, bold=True, color=s.text,
                              max_width=t.LABEL_W))
        detail = getattr(metric, "detail", "") or ""
        if detail:
            hits.append(t.Hit(f"card:{pid}", inner_l, row_top, t.LABEL_W,
                              t.ROW_LABEL_H, tooltip=detail))
        # Countdown recomputed from the absolute reset time so an old
        # snapshot still shows a live wait (mirror of Metric.liveCountdown).
        countdown = remaining_text(metric.resets_at, now) or metric.countdown
        if countdown:
            # Worded, not a bare duration beside a clock glyph. "1d 12h"
            # sitting next to "80%" is read by some people as budget left
            # rather than time left — the most expensive misreading this
            # panel can produce, and the reason the caption says what it
            # measures out loud. Secondary ink and regular weight put it
            # below the two facts it sits between; it qualifies the window
            # name, it is not a third number to compare.
            shapes.append(t.Label(reset_l, label_cy, f"resets in {countdown}",
                                  size=t.SIZE_ROW_VALUE,
                                  color=s.text_secondary,
                                  max_width=reset_w))
        # The bar's own readout, and the only value over the bar. Bold and
        # right-anchored flush with the track's end, so "how full is this"
        # and "what number is that" line up instead of being separated by a
        # countdown. The spent ink comes from the scheme rather than the
        # ink-with-alpha literal it used to be, because that literal was
        # white and a white readout is invisible on a light card.
        color = s.text_spent if metric.pct >= 100 else s.text
        shapes.append(t.Label(inner_r, label_cy, f"{round(metric.pct)}%",
                              size=t.SIZE_ROW_VALUE, bold=True, mono=True,
                              anchor="right", color=color))

        bar_top = row_top + t.ROW_LABEL_H + t.ROW_LABEL_GAP
        _bar(shapes, s, bar_l, bar_top, bar_w, metric, now)


# --- System tab (machine vitals + process rows) ----------------------------

_KIND_COLORS = {
    "junk": "critical", "hot": "yellow", "session": "green",
    "idle": "gray", "system": "gray",
}


def _kind_ink(s, kind):
    """The chip label ink for a process kind — reusing the status ramp so the
    System tab introduces no new colour vocabulary (junk reads critical, a
    session reads green, everything neutral is tertiary)."""
    name = _KIND_COLORS.get(kind, "gray")
    return s.status_rgba(name) if name != "gray" else s.text_tertiary


def _metric_line(shapes, s, inner_l, inner_r, y, label, caption, value):
    """The label/caption/value line a vitals row shares with a metric row:
    bold label left, secondary caption in the middle, mono value right."""
    label_cy = y + t.ROW_LABEL_H / 2
    shapes.append(t.Label(inner_l, label_cy, label, size=t.SIZE_ROW_LABEL,
                          bold=True, color=s.text, max_width=t.LABEL_W))
    shapes.append(t.Label(inner_r, label_cy, value, size=t.SIZE_ROW_VALUE,
                          bold=True, mono=True, anchor="right", color=s.text))
    if caption:
        cap_l = inner_l + t.LABEL_W + t.BAR_GAP
        cap_w = (inner_r - t.VALUE_PCT_W - t.BAR_GAP) - cap_l
        shapes.append(t.Label(cap_l, label_cy, caption, size=t.SIZE_ROW_VALUE,
                              color=s.text_secondary, max_width=cap_w))


def _column_strip(shapes, s, x, y, w, values, height, gap):
    """A row of value columns (per-core CPU, or the minute history): a track
    box per column, and a fill box rising from the bottom in the used-ramp
    colour of that column's own value. A None value (a missing history
    minute) draws the track only — an honest gap, not a smear."""
    count = len(values)
    if count == 0:
        return
    col_w = max(1.0, (w - (count - 1) * gap) / count)
    for index, value in enumerate(values):
        cx = x + index * (col_w + gap)
        shapes.append(t.Box(cx, y, col_w, height, radius=2.0,
                            fill=s.bar_track))
        if value is None:
            continue
        fill_h = max(0.0, min(100.0, value)) / 100.0 * height
        if fill_h > 0:
            shapes.append(t.Box(cx, y + height - fill_h, col_w, fill_h,
                                radius=2.0,
                                fill=s.status_rgba(model.color(value))))


def _ramp_stops(s):
    """The vertical used-ramp as gradient stops, offset 0 at the bottom (value
    0) to 1 at the top (value 100). Built from the SAME thresholds and colours
    the bars use (model.color), so a trend's height reads in exactly the ink a
    bar of that value would — green climbing to amber to red. The ramp is
    capped at critical: "full" purple is a discrete "limit spent" state for an
    account pill, not a band a CPU/memory line passes through on its way up."""
    yellow = model.yellow_threshold() / 100.0
    low = model.low_threshold() / 100.0
    red = model.red_threshold() / 100.0
    return [(0.0, s.status_rgba("green")), (yellow, s.status_rgba("yellow")),
            (low, s.status_rgba("low")), (red, s.status_rgba("critical")),
            (1.0, s.status_rgba("critical"))]


def _history_area(shapes, s, x, y, w, values, height):
    """A 60-minute trend as an Area chart (see t.Area / popover_theme's System
    note): the used-ramp gradient under a stroked top edge, on a track panel.
    Shared by the CPU and memory histories so they are the one chart twice."""
    shapes.append(t.Area(x, y, w, height, list(values), _ramp_stops(s),
                         s.bar_track))


def _vitals_card(shapes, s, system, top):
    """The "This Mac" card: CPU total over a per-core strip, then two 60-minute
    trend charts — CPU history and memory — the machine's context for reading
    the process lists below."""
    left, right = t.PAD, t.WIDTH - t.PAD
    inner_l, inner_r = left + t.CARD_PAD_H, right - t.CARD_PAD_H
    inner_w = inner_r - inner_l
    cpu, mem = system["cpu"], system["mem"]
    cpu_block = t.ROW_LABEL_H + t.ROW_LABEL_GAP + t.SYS_CORES_H
    hist_block = t.ROW_LABEL_H + t.ROW_LABEL_GAP + t.SYS_HIST_H
    # Memory is now its own trend chart, the same height as the CPU history —
    # the two read as a matched pair rather than a chart over a lone bar.
    mem_block = t.ROW_LABEL_H + t.ROW_LABEL_GAP + t.SYS_HIST_H
    height = (t.CARD_PAD_V * 2 + t.CARD_HEADER_H + t.CARD_INNER_GAP
              + cpu_block + t.ROW_GAP + hist_block + t.ROW_GAP + mem_block)
    shapes.append(t.Box(left, top, right - left, height, radius=t.CARD_RADIUS,
                        fill=s.card_bg, stroke=s.card_border, line_width=1.0))

    head_cy = top + t.CARD_PAD_V + t.CARD_HEADER_H / 2
    shapes.append(t.Dot(inner_l + t.DOT_R, head_cy, t.DOT_R,
                        s.status_rgba(model.color(cpu["pct"]))))
    title_l = inner_l + t.DOT_R * 2 + 8
    shapes.append(t.Label(title_l, head_cy, MACHINE_TITLE, size=t.SIZE_EMAIL,
                          bold=True, color=s.text))
    cap_l = title_l + t.text_width(MACHINE_TITLE, t.SIZE_EMAIL, bold=True) + 8
    shapes.append(t.Label(cap_l, head_cy, system["machine"]["caption"],
                          size=t.SIZE_CAPTION, color=s.text_tertiary,
                          max_width=inner_r - cap_l))

    y = top + t.CARD_PAD_V + t.CARD_HEADER_H + t.CARD_INNER_GAP
    _metric_line(shapes, s, inner_l, inner_r, y, "CPU", cpu["caption"],
                 f"{cpu['pct']}%")
    _column_strip(shapes, s, inner_l, y + t.ROW_LABEL_H + t.ROW_LABEL_GAP,
                  inner_w, cpu["cores"], t.SYS_CORES_H, t.SYS_CORE_GAP)

    y += cpu_block + t.ROW_GAP
    hist = system["history"]
    _metric_line(shapes, s, inner_l, inner_r, y, "60 min", hist["peakText"],
                 f"{hist['lastPct']}%")
    _history_area(shapes, s, inner_l, y + t.ROW_LABEL_H + t.ROW_LABEL_GAP,
                  inner_w, hist["pct"], t.SYS_HIST_H)

    y += hist_block + t.ROW_GAP
    # Memory shows its GB caption and current %, with the 60-minute trend
    # under it — the same chart as CPU history, so the two sit as a pair. The
    # current reading is the row's own %, not the last minute's sample.
    mem_hist = mem.get("history", {}).get("pct", [])
    _metric_line(shapes, s, inner_l, inner_r, y, "MEM", mem["caption"],
                 f"{round(mem['pct'])}%")
    _history_area(shapes, s, inner_l, y + t.ROW_LABEL_H + t.ROW_LABEL_GAP,
                  inner_w, mem_hist, t.SYS_HIST_H)
    return height


def _proc_row(shapes, hits, s, row, top, inner_l, inner_r, hover, confirm,
              tall=False):
    """One process row. A one-line row (Busy) is: kind chip · name · meta,
    with a ✕ on hover. A `tall` row (Leftovers) gives the name+meta their own
    line and puts the sub (pid · profile) on a second line below, so a long
    name and a long identifier both fit without fighting over one line. A
    killable row under the pointer reveals a ✕ that arms an in-row "Kill …?
    [Kill] [Keep]" confirm (the account-removal affordance, reused)."""
    token = row["token"]
    killable = row.get("killable", True)
    row_h = t.SYS_ROW_TALL if tall else t.SYS_ROW_H
    row_cy = top + row_h / 2
    line1 = (top + 13) if tall else row_cy
    # Whole-row hover region, appended first so the ✕/buttons win hit-testing.
    hits.append(t.Hit(f"row:{token}", inner_l, top, inner_r - inner_l, row_h))

    if confirm == token and killable:
        question = f"Kill {row['name']}?"
        keep_l = _button(shapes, hits, s, "cancel-kill", inner_r, row_cy,
                         "Keep", hover=hover, tooltip="Leave it running")
        kill_l = _button(shapes, hits, s, f"confirm-kill:{token}", keep_l - 7,
                         row_cy, "Kill", hover=hover, danger=True,
                         tooltip="Send SIGTERM, then SIGKILL if it ignores it")
        shapes.append(t.Label(inner_l, row_cy, question, size=t.SIZE_ROW_LABEL,
                              bold=True, color=s.text,
                              max_width=kill_l - 10 - inner_l, mode="middle"))
        return

    chip_w = t.PROC_KIND_W
    shapes.append(t.Box(inner_l, line1 - t.CHIP_H / 2, chip_w, t.CHIP_H,
                        radius=t.CHIP_H / 2, fill=s.button_disabled))
    shapes.append(t.Label(inner_l + chip_w / 2, line1, row["kind"],
                          size=t.SIZE_CHIP, anchor="center",
                          color=_kind_ink(s, row["kind"])))
    name_l = inner_l + chip_w + 8
    on_row = hover in (f"row:{token}", f"kill:{token}")
    # mono=True — the label below is DRAWN mono; the regular-face estimate
    # ran ~8% short and the name's truncation edge overlapped the meta.
    meta_w = t.text_width(row["meta"], t.SIZE_CAPTION, mono=True)
    shapes.append(t.Label(inner_r, line1, row["meta"], size=t.SIZE_CAPTION,
                          mono=True, anchor="right", color=s.text_secondary))
    avail_r = inner_r - meta_w - 10
    # Reserve the ✕ gutter for EVERY killable row, hovered or not, so the
    # name's truncation width never changes the instant the pointer arrives
    # (the account-card fix at label_r above; FINDING 4). Only the glyph and
    # its hit are gated on hover.
    if killable:
        cx = avail_r - t.REMOVE_HIT / 2
        avail_r -= t.REMOVE_HIT + 7
        if on_row:
            shapes.append(t.Glyph("close", cx, line1, t.REMOVE_ICON,
                                  s.text if hover == f"kill:{token}"
                                  else s.text_tertiary))
            hits.append(t.Hit(f"kill:{token}", cx - t.REMOVE_HIT / 2,
                              line1 - t.REMOVE_HIT / 2, t.REMOVE_HIT,
                              t.REMOVE_HIT, tooltip=f"Kill {row['name']}"))
    sub = row.get("sub") or ""
    if tall:
        # Name+meta on line 1 (the name gets the whole width up to the ✕/
        # meta), the sub on its own line below in tertiary ink.
        shapes.append(t.Label(name_l, line1, row["name"],
                              size=t.SIZE_ROW_LABEL, color=s.text,
                              max_width=avail_r - name_l, mode="middle"))
        if sub:
            shapes.append(t.Label(name_l, top + 28, sub, size=t.SIZE_CAPTION,
                                  color=s.text_tertiary,
                                  max_width=inner_r - name_l))
        return
    # One-line row: a short sub (e.g. "×4") folds into the name as one label
    # so the fold count can never be truncated to "…" on its own by a
    # width estimate that disagrees with the renderer's measurement.
    name_text = f"{row['name']}   {sub}" if sub else row["name"]
    shapes.append(t.Label(name_l, line1, name_text, size=t.SIZE_ROW_LABEL,
                          color=s.text, max_width=avail_r - name_l,
                          mode="middle"))


def _proc_card(shapes, hits, s, title, caption, block, top, hover, confirm,
               foot="", tall=False,
               empty="Nothing left behind — every orphan is gone."):
    """A card of process rows (Leftovers or Busy), with a header chip and an
    optional foot line. Leftover rows are `tall` (two lines: name+meta, then
    the pid/profile sub); Busy rows are single-line. `empty` is the card's
    own no-rows line — the Busy card used to borrow the Leftovers wording
    ("every orphan is gone") on an idle machine."""
    left, right = t.PAD, t.WIDTH - t.PAD
    inner_l, inner_r = left + t.CARD_PAD_H, right - t.CARD_PAD_H
    rows = block.get("rows", [])
    row_h = t.SYS_ROW_TALL if tall else t.SYS_ROW_H
    body = len(rows) * row_h if rows else t.STATE_ROW_H
    foot_h = (t.CARD_INNER_GAP + t.STATE_LINE_H) if foot else 0
    height = (t.CARD_PAD_V * 2 + t.CARD_HEADER_H + t.CARD_INNER_GAP
              + body + foot_h)
    shapes.append(t.Box(left, top, right - left, height, radius=t.CARD_RADIUS,
                        fill=s.card_bg, stroke=s.card_border, line_width=1.0))

    head_cy = top + t.CARD_PAD_V + t.CARD_HEADER_H / 2
    shapes.append(t.Label(inner_l, head_cy, title, size=t.SIZE_EMAIL,
                          bold=True, color=s.text))
    cap_l = inner_l + t.text_width(title, t.SIZE_EMAIL, bold=True) + 8
    # The chip is drawn first (from the right) so the caption's truncation
    # width is the REAL gap to it, not a guessed reserve that let a wide
    # "N burning · X cores" chip overrun the caption (found in preview).
    chip = block.get("chip", "")
    caption_r = inner_r
    if chip:
        chip_w = t.text_width(chip, t.SIZE_CHIP) + 16
        chip_x = inner_r - chip_w
        caption_r = chip_x - 8
        burning = "burning" in chip
        shapes.append(t.Box(chip_x, head_cy - t.CHIP_H / 2, chip_w, t.CHIP_H,
                            radius=t.CHIP_H / 2, fill=s.button_disabled))
        shapes.append(t.Label(chip_x + chip_w / 2, head_cy, chip,
                              size=t.SIZE_CHIP, anchor="center",
                              color=s.danger if burning else s.text_secondary))
    if caption:
        shapes.append(t.Label(cap_l, head_cy, caption, size=t.SIZE_CAPTION,
                              color=s.text_tertiary,
                              max_width=caption_r - cap_l))

    y = top + t.CARD_PAD_V + t.CARD_HEADER_H + t.CARD_INNER_GAP
    if rows:
        for row in rows:
            _proc_row(shapes, hits, s, row, y, inner_l, inner_r, hover,
                      confirm, tall=tall)
            y += row_h
    else:
        shapes.append(t.Label(inner_l, y + t.STATE_ROW_H / 2, empty,
                              size=t.SIZE_CAPTION, color=s.text_secondary))
        y += t.STATE_ROW_H
    if foot:
        y += t.CARD_INNER_GAP
        shapes.append(t.Label(inner_l, y + t.STATE_LINE_H / 2, foot,
                              size=t.SIZE_CAPTION, color=s.text_tertiary,
                              max_width=inner_r - inner_l))
    return height


def _system_view(shapes, hits, s, system, top, hover, confirm):
    """The three System-tab cards, returning the cursor at the bottom of the
    last one (the shared footer picks up from there)."""
    left = system["leftovers"]
    foot = left.get("foot", "")
    if left.get("more"):
        foot += f" · +{left['more']} more"
    cursor = top + _vitals_card(shapes, s, system, top) + t.CARD_GAP
    cursor += _proc_card(shapes, hits, s, "Leftovers",
                         "orphans of dead sessions", left, cursor, hover,
                         confirm, foot=foot, tall=True) + t.CARD_GAP
    cursor += _proc_card(shapes, hits, s, "Busy",
                         system["busy"].get("caption", ""), system["busy"],
                         cursor, hover, confirm,
                         empty="Nothing busy right now.")
    return cursor


def build(snapshot, *, version="", pending_version="", blocked_reason="",
          fetched_at="", stale=False, error="", now=None, hover="",
          provider="", confirm="", action_error="", refreshing=False,
          stale_reason="", scheme=t.DARK, system=None,
          agy_stale=False, agy_stale_reason="") -> t.Layout:
    """Positioned primitives + hit rects for the whole popover.

    `scheme` is the appearance to paint — a t.Scheme, or the name of one
    ("dark"/"light") for front-ends that just pass through whatever the host
    reports. Only colour depends on it: the geometry below is identical in
    both, so nothing about WHERE anything lands can differ between
    appearances, and a hit rect measured in one is valid in the other.

    `provider` selects the visible tab ("claude"/"openai"/"agy"/"system"); ""
    auto-resolves to Claude when it has accounts, else OpenAI, else AGY.

    The tab row exists to choose BETWEEN providers, so it appears only when
    both of them actually have accounts — one provider means one pill, which
    is a button that changes nothing.

    `confirm` names the card whose removal awaits confirmation
    ("<provider>:<id>", the suffix of its "remove:" hit); that card's
    header becomes the Remove/Keep question. A token naming a card that
    is not rendered — or that turned active — is simply ignored.

    `action_error` renders a dismissible one-line banner (hit
    "dismiss-error") under the header/tabs for the most recent switch or
    remove failure — mirrors PopoverView.body's `switchError ??
    removeError`. `refreshing` dims the ⟳ glyph and disables its hit so a
    second click cannot queue a second fetch while one is in flight
    (mirrors `.disabled(store.isRefreshing)`).

    `stale_reason` is why the last refresh failed, surfaced on hover of
    the "stale" marker (mirrors `store.lastError`); `blocked_reason` is
    likewise surfaced on hover of the footer's "update held" label
    (mirrors `.help("Update held back: …")`). Both were previously
    computed and then thrown away (FINDING 7).
    """
    now = now or datetime.now(timezone.utc)
    s = scheme if isinstance(scheme, t.Scheme) else t.scheme_for(scheme)
    shapes, hits = [], []
    right = t.WIDTH - t.PAD

    accounts = list(snapshot.accounts) if snapshot is not None else []
    openai = list(getattr(snapshot, "openai", []) or []) if snapshot else []
    agy_accounts = list(getattr(snapshot, "agy", []) or []) if snapshot else []
    # Which tabs exist: a provider gets a pill only when it has something to
    # show. System rides the same row (its payload is passed in when the
    # feature is on), so the row rule generalises from "both providers" to
    # "two or more tabs" — a Claude-only machine with System off looks
    # exactly as it did before this feature.
    tabs = []
    if accounts:
        tabs.append(("claude", "Claude"))
    if openai:
        tabs.append(("openai", "OpenAI"))
    if agy_accounts:
        tabs.append(("agy", "Gemini"))
    if system is not None:
        # The payload's own count (from the FULL junk set), not a count of
        # the 8 rows the panel displays — 9 burning orphans read "System · 8"
        # before this. Older payloads without the field fall back.
        left_block = system["leftovers"]
        burning = left_block.get("burning",
                                 sum(1 for row in left_block["rows"]
                                     if row.get("burning")))
        tabs.append(("system", f"System · {burning}" if burning else "System"))
    tab_names = [name for name, _ in tabs]
    if provider in tab_names:
        selected = provider
    elif accounts:
        selected = "claude"
    elif openai:
        selected = "openai"
    elif agy_accounts:
        selected = "agy"
    elif system is not None:
        selected = "system"
    else:
        selected = "claude"

    if selected == "agy":
        active_agy = next(
            (a for a in agy_accounts
             if a.active and getattr(a, "fetched_at", "")),
            None)
        first_agy = next(
            (a for a in agy_accounts if getattr(a, "fetched_at", "")),
            None)
        header_fetched_at = (active_agy.fetched_at if active_agy
                             else first_agy.fetched_at if first_agy else "")
        header_stale = bool(agy_stale)
        header_stale_reason = agy_stale_reason
    else:
        header_fetched_at = fetched_at
        header_stale = stale
        header_stale_reason = stale_reason

    head_cy = t.PAD + t.HEADER_H / 2
    title = "AI smartbar"
    shapes.append(t.Label(t.PAD, head_cy, title, size=t.SIZE_TITLE,
                          bold=True, color=s.text))
    updated = updated_label(header_fetched_at, now)
    # Both offsets below are DERIVED from the module's own text_width()
    # estimate, never hardcoded — popover_layout has no font engine, so an
    # estimate is the only width it can know, and deriving the "stale"
    # marker's position from that SAME estimate (rather than the
    # renderer's real, narrower measurement) keeps the two offsets
    # consistent with EACH OTHER even though neither matches cairo exactly.
    updated_x = (t.PAD + t.text_width(title, t.SIZE_TITLE, bold=True)
                 + t.HEADER_LABEL_GAP)
    if updated:
        shapes.append(t.Label(updated_x, head_cy, updated,
                              size=t.SIZE_CAPTION, color=s.text_tertiary))
    if header_stale:
        stale_x = (updated_x + t.text_width(updated, t.SIZE_CAPTION)
                   + t.HEADER_LABEL_GAP)
        shapes.append(t.Label(stale_x, head_cy, "stale", size=t.SIZE_CAPTION,
                              color=s.warning))
        # Non-action hit (see t.Hit) purely so a front-end can show WHY on
        # hover — mirrors store.lastError / agy.lastError on PopoverView.header's
        # stale-icon .help().
        stale_w = t.text_width("stale", t.SIZE_CAPTION)
        hits.append(t.Hit("stale", stale_x, head_cy - t.ICON_BUTTON_W / 2,
                          stale_w, t.ICON_BUTTON_W,
                          tooltip=(header_stale_reason
                                   or "last refresh failed; showing old data")))
    for name, offset in (("quit", 0.0), ("refresh", t.ICON_BUTTON_W)):
        cx = right - offset - t.ICON_BUTTON_W / 2
        # Refreshing dims the glyph AND disables its hit (mirrors
        # .disabled(store.isRefreshing) on PopoverView.header's refresh
        # button) so a second click while a fetch is in flight cannot
        # queue another.
        busy = refreshing and name == "refresh"
        # Header chrome sits a step back from the content it frames — the
        # cards are what you came to read — and brightens to full ink only
        # under the pointer. The old "pure white on hover" was a dark-only
        # literal: on a light scheme it would have hovered to invisible.
        color = (s.text_tertiary if busy
                 else s.text if hover == name else s.text_secondary)
        shapes.append(t.Glyph(name, cx, head_cy, t.SIZE_ICON, color))
        tip = "Refresh now" if name == "refresh" else "Quit AI smartbar"
        hits.append(t.Hit(name, cx - t.ICON_BUTTON_W / 2,
                          head_cy - t.ICON_BUTTON_W / 2,
                          t.ICON_BUTTON_W, t.ICON_BUTTON_W,
                          enabled=not busy, tooltip=tip))

    cursor = t.PAD + t.HEADER_H + t.SECTION_GAP
    if len(tabs) >= 2:
        # The tab row is part of the header block, not a section of its
        # own, so it sits TAB_TOP_GAP under the title instead of a full
        # SECTION_GAP (mirrored by PopoverView's nested header VStack).
        cursor = t.PAD + t.HEADER_H + t.TAB_TOP_GAP
        x = t.PAD
        cy = cursor + t.TAB_H / 2
        # Equal-width tabs across the full row, so the row's edges line up
        # with the cards below and no tab looks bigger than another; each
        # tab centres its mark and label (mirrored by PopoverView's
        # providerTabs).
        width = (right - t.PAD - t.TAB_GAP * (len(tabs) - 1)) / len(tabs)
        for name, text in tabs:
            current = name == selected
            label_w = t.text_width(text, t.SIZE_CAPTION, bold=current)
            content_w = t.TAB_MARK + t.TAB_MARK_GAP + label_w
            inset = max(4.0, (width - content_w) / 2)
            hit_name = f"tab:{name}"
            # Faded / not-faded, not colored: the selected provider is full
            # strength and the other recedes (mirrored by tabButton in
            # PopoverView.swift). A filled accent pill was tried and reverted
            # — it was the loudest thing on a panel whose only job is to
            # colour-code how much budget is left, and it won that contest.
            if current:
                fill, color = s.tab_bg_selected, s.text
            elif hover == hit_name:
                fill, color = s.tab_bg_hover, s.text
            else:
                fill, color = s.tab_bg, s.text_tertiary
            shapes.append(t.Box(x, cy - t.BUTTON_H / 2, width, t.BUTTON_H,
                                radius=t.BUTTON_H / 2, fill=fill))
            # The mark sits BESIDE the label, never instead of it — a tab
            # has to stay readable to anyone who doesn't recognise the
            # provider's mark on sight, so it never becomes an icon-only
            # button. It takes the label's own color, so a faded tab reads
            # as faded mark-and-all rather than the mark competing with the
            # fade as a second signal.
            mark_cx = x + inset + t.TAB_MARK / 2
            shapes.append(t.Glyph(name, mark_cx, cy, t.TAB_MARK, color))
            label_x = x + inset + t.TAB_MARK + t.TAB_MARK_GAP
            max_label_w = max(0.0, width - inset - 4.0
                              - t.TAB_MARK - t.TAB_MARK_GAP)
            shapes.append(t.Label(label_x, cy, text, size=t.SIZE_CAPTION,
                                  bold=current, color=color,
                                  max_width=max_label_w))
            tip = ("Show machine vitals and leftover processes"
                   if name == "system" else f"Show {text} accounts")
            hits.append(t.Hit(hit_name, x, cy - t.BUTTON_H / 2, width,
                              t.BUTTON_H, tooltip=tip))
            x += width + t.TAB_GAP
        cursor += t.TAB_H + t.SECTION_GAP
    if action_error:
        # One error line for whichever card action failed most recently —
        # mirrors PopoverView.body's `switchError ?? removeError`, in
        # the same spot: under the header/tabs, above the account list.
        gutter = t.REMOVE_HIT + 8   # dismiss "x", same math as a card's ✕
        text_w = right - t.PAD - gutter
        lines = _lines_for_width(action_error, text_w)
        block_h = t.STATE_ROW_H + (lines - 1) * t.STATE_LINE_H
        err_cy = cursor + block_h / 2
        shapes.append(t.Label(t.PAD, err_cy, action_error,
                              size=t.SIZE_CAPTION, color=s.warning,
                              max_width=text_w, max_lines=lines))
        dx = right - t.REMOVE_HIT / 2
        shapes.append(t.Glyph("close", dx, err_cy, t.REMOVE_ICON,
                              s.text if hover == "dismiss-error"
                              else s.text_tertiary))
        hits.append(t.Hit("dismiss-error", dx - t.REMOVE_HIT / 2,
                          err_cy - t.REMOVE_HIT / 2, t.REMOVE_HIT,
                          t.REMOVE_HIT, tooltip="Dismiss"))
        cursor += block_h + t.CARD_GAP
    if selected == "system":
        # The System tab must not hide what a first run or a broken cswap
        # needs the user to SEE: with no accounts the tab list collapsed to
        # [system], auto-selected it, and the loading/error/onboarding
        # lines lived only in the account branch — the user was never told
        # to sign in, and a cswap failure was invisible (audit E-1). The
        # same state lines render above the vitals here.
        state_text = ""
        if snapshot is None:
            state_text = error or "Loading usage…"
        elif not accounts and not openai and not agy_accounts:
            state_text = NO_ACCOUNTS
        if state_text:
            lines = _lines_for_width(state_text, right - t.PAD)
            block_h = t.STATE_ROW_H + (lines - 1) * t.STATE_LINE_H
            shapes.append(t.Label(t.PAD, cursor + block_h / 2, state_text,
                                  size=t.SIZE_CAPTION,
                                  color=s.warning if (snapshot is None
                                                      and error)
                                  else s.text_secondary,
                                  max_width=right - t.PAD, max_lines=lines))
            cursor += block_h + t.CARD_GAP
        # The System tab renders machine vitals + process rows instead of
        # account cards; the footer below is shared with the account path.
        cursor = _system_view(shapes, hits, s, system, cursor, hover, confirm)
    else:
        if selected == "claude":
            cards = accounts
        elif selected == "openai":
            cards = openai
        else:
            cards = agy_accounts
        if snapshot is None:
            text_ = error or "Loading usage…"
            lines = _lines_for_width(text_, right - t.PAD)
            block_h = t.STATE_ROW_H + (lines - 1) * t.STATE_LINE_H
            shapes.append(t.Label(t.PAD, cursor + block_h / 2, text_,
                                  size=t.SIZE_CAPTION,
                                  color=s.warning if error
                                  else s.text_secondary,
                                  max_width=right - t.PAD, max_lines=lines))
            cursor += block_h + t.CARD_GAP
        elif selected == "claude" and snapshot.active_account is None:
            # cswap registration is a Claude story; the OpenAI tab never begs
            # the user to sign in to Claude Code. max_lines=2 (SwiftUI wraps
            # at 2 here too) plus the matching height growth is FINDING 1:
            # NO_ACCOUNTS needs ~355pt in a 308pt slot, and without both it
            # used to middle-truncate into nonsense.
            text_ = NO_ACCOUNTS if not accounts else UNREGISTERED
            lines = _lines_for_width(text_, right - t.PAD)
            block_h = t.STATE_ROW_H + (lines - 1) * t.STATE_LINE_H
            shapes.append(t.Label(t.PAD, cursor + block_h / 2, text_,
                                  size=t.SIZE_CAPTION, color=s.text_secondary,
                                  max_width=right - t.PAD, max_lines=lines))
            cursor += block_h + t.CARD_GAP
        for account in cards:
            cursor += _card(shapes, hits, s, account, cursor, now, hover,
                            confirm) + t.CARD_GAP
        if cards:
            cursor -= t.CARD_GAP

    cursor += t.SECTION_GAP
    foot_cy = cursor + t.FOOTER_H / 2
    label = f"v{version}" if version else ""
    if blocked_reason:
        label = (label + " · update held").strip(" ·")
    if label:
        label_x = t.PAD
        if blocked_reason:
            # Mirrors PopoverView.footer's "pause.circle" SF Symbol in
            # front of "Update held" — same icon/gap the countdown's clock
            # and a blocked card's warn triangle use, reused rather than
            # a fourth pair of constants for the same "glyph beside a line
            # of text" job.
            shapes.append(t.Glyph("pause", t.PAD + t.INLINE_ICON / 2,
                                  foot_cy, t.INLINE_ICON, s.text_tertiary))
            label_x = t.PAD + t.INLINE_ICON + t.INLINE_ICON_GAP
        shapes.append(t.Label(label_x, foot_cy, label, size=t.SIZE_CAPTION,
                              color=s.text_tertiary))
        if blocked_reason:
            # Non-action hit: PopoverView.footer's "Update held" label's
            # .help() shows the actual reason on hover rather than a bare
            # "update held" label. Starts at t.PAD, not label_x, so the
            # glyph is inside the hoverable area too.
            label_w = t.text_width(label, t.SIZE_CAPTION)
            hits.append(t.Hit("update-held", t.PAD, foot_cy - t.FOOTER_H / 2,
                              label_x - t.PAD + label_w, t.FOOTER_H,
                              tooltip=f"Update held back: {blocked_reason}"))
    if pending_version:
        _button(shapes, hits, s, "update", right, foot_cy,
                f"Update to {pending_version}", accent=True, hover=hover,
                tooltip="Fetch, rebuild and restart AI smartbar")
    return t.Layout(t.WIDTH, cursor + t.FOOTER_H + t.PAD, shapes, hits,
                    background=s.window_bg)
