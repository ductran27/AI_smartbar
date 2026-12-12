"""Render the popover to a PNG without a desktop session.

`ai-smartbar --preview-popover` exists because this panel is hand-painted
for a platform that is easy to develop for and hard to look at: it renders
the exact same layout and painter the tray uses, so the result can be
reviewed (and diffed after a change) from any machine with pycairo. `--demo`
covers every card state at once and needs no claude-swap install.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from smartbar import __version__
from smartbar.core import model, paths, popover_layout

CACHE_DIR = paths.cache_dir()
DEFAULT_PATH = os.path.join(CACHE_DIR, "popover-preview.png")


def demo_snapshot():
    """One of every card state: spent, active, near-limit, dead credential.

    The active card also carries a device count, since "(2)" next to an
    address is only reviewable if the preview actually draws one.
    """
    # Same reason the device count is here: the pace caret is only
    # reviewable if the preview draws one, and it refuses to guess without
    # a resets_at (model.pace_fraction). These are stamped RELATIVE to now
    # so the caret lands in the same place whenever the preview is run,
    # rather than drifting to an edge as a hardcoded date goes stale.
    now = datetime.now(timezone.utc)

    def resets_in(**delta) -> str:
        return (now + timedelta(**delta)).isoformat()

    def rows(five, seven, fable):
        # Fable keeps its countdown but gets NO resets_at-backed caret: a
        # scoped bucket states no window length, so there is nothing to
        # measure "how far through" against — the deliberate gap
        # model.window_seconds documents.
        return [model.Metric(key="5h", label="5h", short="5h", pct=five,
                             countdown="1h 38m",
                             resets_at=resets_in(hours=1, minutes=38)),
                model.Metric(key="7d", label="7d", short="7d", pct=seven,
                             countdown="1d 23h",
                             resets_at=resets_in(days=1, hours=23)),
                model.Metric(key="scoped:Fable", label="Fable", short="F",
                             pct=fable, countdown="1d 23h")]
    snapshot = model.Snapshot(accounts=[
        model.Account(number=1, email="abuilder@mail.example",
                      metrics=rows(0.0, 79.0, 100.0)),
        model.Account(number=2, email="jsmith@campus.example", active=True,
                      metrics=rows(49.0, 10.0, 0.0), devices=2),
        model.Account(number=3, email="dev@mail.example",
                      metrics=rows(3.0, 93.0, 89.0)),
        model.Account(number=4, email="an.old.account@gmail.com", ok=False,
                      status="relogin_required", metrics=[]),
    ], fetched_at="")
    # A ChatGPT login + a remembered one, so the provider tab row and the
    # read-only OpenAI card states are reviewable without a Codex install.
    snapshot.openai = [
        model.Account(number=1, email="you@openai.example", active=True,
                      provider="openai", plan="Pro", metrics=[
                          model.Metric(key="5h", label="5h", short="5h",
                                       pct=12.0, countdown="2h 4m"),
                          model.Metric(key="7d", label="7d", short="7d",
                                       pct=25.0, countdown="3d 2h")]),
        model.Account(number=2, email="former@openai.example", ok=False,
                      provider="openai", status="signed_out", metrics=[]),
    ]
    snapshot.agy = [
        model.Account(number=1, email="you@agy.example", active=True,
                      provider="agy", metrics=[
                          model.Metric(key="gemini:5h", label="Gemini 5h",
                                       short="Gemini 5h", pct=10.4,
                                       resets_at=resets_in(minutes=29),
                                       detail="Gemini Models (5h)"),
                          model.Metric(key="gemini:7d", label="Gemini 7d",
                                       short="Gemini 7d", pct=60.6,
                                       resets_at=resets_in(hours=16, minutes=45),
                                       detail="Gemini Models (7d)"),
                          model.Metric(key="3p:5h", label="Claude 5h",
                                       short="Claude 5h", pct=0.0,
                                       resets_at=resets_in(hours=5),
                                       detail="Claude and GPT models (5h)"),
                          model.Metric(key="3p:7d", label="Claude 7d",
                                       short="Claude 7d", pct=0.0,
                                       resets_at=resets_in(days=7),
                                       detail="Claude and GPT models (7d)")]),
    ]
    return snapshot


def demo_system() -> dict:
    """A System-tab payload covering every row state — two burning junk
    orphans, an idle dev server, a folded Busy list with a live session and a
    system process, 16 cores and a 60-minute history with a gap — so the tab
    is reviewable via --preview-popover without sampling the real machine."""
    from smartbar.core import sysmon
    procs = [
        sysmon.Proc(22493, 1, 501, 50_000, 21600, 5.0,
                    "/Applications/Google Chrome.app/Contents/MacOS/Google "
                    "Chrome --headless --user-data-dir=/tmp/cdp-prof-9603",
                    start=1000),
        sysmon.Proc(22499, 22493, 501, 400_000, 21600, 575.0,
                    "Google Chrome Helper (GPU) --type=gpu-process",
                    start=1000),
        sysmon.Proc(50914, 1, 501, 60_000, 39600, 4.0,
                    "/Applications/Google Chrome.app/Contents/MacOS/Google "
                    "Chrome --headless --user-data-dir=/tmp/cdp-prof-9683",
                    start=900),
        sysmon.Proc(50937, 50914, 501, 300_000, 39600, 437.0,
                    "Google Chrome Helper (GPU) --type=gpu-process",
                    start=900),
        sysmon.Proc(41210, 1, 501, 30_000, 3 * 86400, 0.0,
                    "/usr/local/bin/node /Volumes/x/serve-dist.mjs",
                    start=500),
        sysmon.Proc(300, 1, 501, 500_000, 4000, 24.0,
                    "/Applications/Firefox.app/Contents/MacOS/firefox",
                    start=100),
        sysmon.Proc(301, 1, 501, 300_000, 4000, 22.0,
                    "/Applications/Firefox.app/Contents/MacOS/firefox "
                    "-contentproc", start=100),
        sysmon.Proc(400, 1, 501, 900_000, 3600, 32.0,
                    "/Users/x/.local/bin/claude", start=3000),
        sysmon.Proc(2, 1, 0, 260_000, 999999, 20.0,
                    "/System/Library/CoreServices/WindowServer", start=1),
    ]
    cores = [43, 38, 33, 29, 15, 5, 5, 2, 8, 2, 0, 0, 1, 0, 0, 0]
    mem = {"totalBytes": 64 * 2**30, "usedBytes": 35 * 2**30,
           "pct": 54.4, "compressedBytes": 2 * 2**30 + 2**29}
    history = [70, 82, 88, 91, 84, 79, 85, None, None, 12, 10, 11, 9, 8, 10,
               12, 40, 55, 60, 45, 30, 20, 15, 13]
    # Memory drifts, where CPU spikes: a gentler line that shares CPU's sleep
    # gap (the machine was asleep those minutes for both), so the pair reads as
    # one timeline and the trend chart is reviewable with real-looking data.
    mem_history = [48, 50, 52, 55, 58, 60, 57, None, None, 44, 45, 46, 44, 43,
                   45, 47, 50, 54, 56, 53, 50, 49, 52, 55]
    return sysmon.build_view(procs=procs, cores=cores, mem=mem,
                             load=(4.0, 5.7, 6.1), prev_cpu={},
                             now=datetime.now(timezone.utc), my_uid=501,
                             own_pids=set(), history=history,
                             mem_history=mem_history)


def _pending() -> tuple:
    """(pending_version, blocked_reason) from the updater — best effort."""
    try:
        from smartbar import update_runner
        from smartbar.core import update
        state = update_runner.load_state()
        return (update.pending_version(state),
                state.get("reason", "") if state.get("action") == "blocked"
                else "")
    except Exception:
        return "", ""


def render(path: str = "", *, scale: float = 2.0, demo: bool = False,
           scheme: str = "dark", provider: str = "") -> str:
    from smartbar.core import popover_theme
    from smartbar.paint import popover_draw

    appearance = popover_theme.scheme_for(scheme)

    error = ""
    system = None
    if demo:
        snapshot = demo_snapshot()
        system = demo_system()
    else:
        from smartbar.core import cswap
        try:
            snapshot = cswap.fetch()
        except Exception as exc:          # no cswap here? still show the UI
            snapshot, error = demo_snapshot(), f"demo data ({exc})"
        else:
            try:
                from smartbar.core import codex
                snapshot.openai = codex.accounts()
            except Exception:             # the preview must never crash
                pass
            try:
                from smartbar.core import agy
                snapshot.agy = agy.accounts()
            except Exception:             # the preview must never crash
                pass
    pending, blocked = _pending()
    layout = popover_layout.build(snapshot, version=__version__,
                                  pending_version=pending,
                                  blocked_reason=blocked,
                                  fetched_at=snapshot.fetched_at,
                                  scheme=appearance, provider=provider,
                                  system=system)
    path = path or DEFAULT_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    # No background argument: the layout carries the scheme's own window
    # colour, so the painter cannot be handed a ground the cards were not
    # drawn against.
    popover_draw.render_png(layout, path, scale=scale)
    if error:
        print(error)
    return path
