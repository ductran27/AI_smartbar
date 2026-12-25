"""Notices a Claude Code /login within seconds instead of at the next poll.

Usage polls are 1 to 3 minutes apart, so a new login used to sit unnoticed
for that long. Claude Code writes who is signed in to the `oauthAccount`
block of ~/.claude.json, which costs one stat() to watch.

The block says WHO is signed in, never whether the token is good, and a
stale Claude Code session can write an old identity back. It is therefore
only a hint to ask cswap again, and a key that paces `cswap add` per login.

Mirrored by macos-swift LoginWatch.swift.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass

WATCH_SECONDS = 5     # between two looks at the file
SETTLE_SECONDS = 2    # /login writes the config and the token separately


@dataclass(frozen=True)
class Login:
    """The signed-in account. An empty `key` means signed out."""
    key: str = ""
    email: str = ""
    org_uuid: str = ""


def config_path() -> str:
    """Claude Code's global config, resolved the way claude-swap does it."""
    base = os.environ.get("CLAUDE_CONFIG_DIR", "")
    home = os.path.expanduser("~")
    legacy = os.path.join(base or os.path.join(home, ".claude"), ".config.json")
    if os.path.exists(legacy):
        return legacy
    return os.path.join(base or home, ".claude.json")


def parse(text: str) -> Login | None:
    """The login in a config's text; None when the text is not a config."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    block = data.get("oauthAccount")
    if not isinstance(block, dict) or not block.get("emailAddress"):
        return Login()
    email = str(block["emailAddress"])
    org = str(block.get("organizationUuid") or "")
    # profileFetchedAt moves when the same account signs in again, which is
    # exactly when a dead slot deserves another attempt.
    key = "|".join((str(block.get("accountUuid") or email), org,
                    str(block.get("profileFetchedAt") or "")))
    return Login(key=key, email=email, org_uuid=org)


def current() -> Login | None:
    """The login in place now; None when the config cannot be read."""
    try:
        with open(config_path(), encoding="utf-8", errors="replace") as handle:
            return parse(handle.read())
    except OSError:
        return None


class LoginWatch:
    """Remembers the last login seen and says when it changed."""

    def __init__(self, path: str | None = None):
        self._path = path
        self._stamp = None
        self.login = None       # None until a config has been read

    def poll(self) -> bool:
        """True when a different login is in place since the last call.

        The first successful read only sets the baseline: the app's own
        first fetch already covers it. A missing or half-written file keeps
        the previous answer and is read again next time.
        """
        path = self._path or config_path()
        try:
            info = os.stat(path)
            stamp = (path, info.st_mtime_ns, info.st_size, info.st_ino)
            if stamp == self._stamp:
                return False
            with open(path, encoding="utf-8", errors="replace") as handle:
                login = parse(handle.read())
        except OSError:
            return False
        if login is None:
            return False
        self._stamp = stamp
        previous, self.login = self.login, login
        return previous is not None and bool(login.key) \
            and login.key != previous.key
