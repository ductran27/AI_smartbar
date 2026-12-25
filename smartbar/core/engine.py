"""Which claude-swap is installed, whether it is safe to rely on, and how to
update it.

Older releases lose logins in ways the app cannot fully prevent: 0.22 never
copies a token Claude Code has rotated into the account's slot, and nothing
before 1.7 takes back a token that a `cswap run` session rotated.

The version is read from the package's folder name, so asking for it starts
no process and touches no credential.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import sys

from . import cswap, portable

#: Oldest release checked to keep every rotated token, sessions included.
MIN_VERSION = (1, 7, 0)
#: The release the update installs.
TARGET = "1.8.0"

UPGRADE_TIMEOUT = 600


def _parts(text: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", text)[:3])


def version() -> str:
    """The installed version ("0.22.0"), or "" when it cannot be told."""
    python = cswap.venv_python()
    if not python:
        return ""
    venv = os.path.dirname(os.path.dirname(python))
    found = []
    for site in (("lib", "python*", "site-packages"), ("Lib", "site-packages")):
        found += glob.glob(os.path.join(glob.escape(venv), *site,
                                        "claude_swap-*.dist-info"))
    versions = [os.path.basename(path)[len("claude_swap-"):-len(".dist-info")]
                for path in found]
    return max(versions, key=_parts, default="")


def outdated() -> bool:
    """True when the installed version is known to be too old."""
    found = version()
    return bool(found) and _parts(found) < MIN_VERSION


def keeps_session_tokens() -> bool:
    """Whether a `cswap run` session may refresh a slot's token safely.
    False when the version is unknown."""
    found = version()
    return bool(found) and _parts(found) >= MIN_VERSION


def notice() -> str:
    """One line for the UIs while the engine is too old, or ""."""
    return f"Update claude-swap {version()} to {TARGET}" if outdated() else ""


def upgrade_argv() -> list:
    """The command that installs TARGET the way claude-swap was installed,
    or [] when that is unknown."""
    python = (cswap.venv_python() or "").replace(os.sep, "/")
    search = os.pathsep.join([os.path.expanduser("~/.local/bin"),
                              "/opt/homebrew/bin", "/usr/local/bin",
                              os.environ.get("PATH", "")])
    package = f"claude-swap=={TARGET}"
    if "/pipx/" in python:
        tool, args = "pipx", ["install", "--force", package]
    elif "/uv/" in python:
        tool, args = "uv", ["tool", "install", "--force", package]
    else:
        return []
    found = shutil.which(tool, path=search)
    return [found, *args] if found else []


def upgrade() -> tuple:
    """Install TARGET. Returns (ok, message for the user)."""
    argv = upgrade_argv()
    if not argv:
        return False, f"Install claude-swap {TARGET} with pipx or uv"
    if sys.platform == "win32":     # the running cswap.exe is locked
        tool = os.path.splitext(os.path.basename(argv[0]))[0]
        return False, "Run in a terminal: " + " ".join([tool, *argv[1:]])
    try:
        with cswap.lane():      # no cswap process may be running meanwhile
            done = subprocess.run(argv, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=UPGRADE_TIMEOUT,
                                  **portable.own_session())
    except (cswap.CswapError, OSError, subprocess.TimeoutExpired) as exc:
        return False, f"claude-swap update failed: {exc}"
    if done.returncode != 0 or outdated():
        lines = (done.stderr or done.stdout or "").strip().splitlines()
        reason = lines[-1][:200] if lines else "no output"
        return False, f"claude-swap update failed: {reason}"
    return True, f"claude-swap {version()} installed"
