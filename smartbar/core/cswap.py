"""Thin subprocess wrapper around the claude-swap CLI (the data engine)."""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

from . import paths, portable
from .model import Account, Metric, Snapshot

#: Longest a cswap process may run. It is this high because ending one
#: between a token exchange and its save signs that account out: the limit is
#: only there for a process that hangs.
TIMEOUT = 180

#: Longest to wait for another cswap process of this app. Above TIMEOUT, so
#: a waiter outlives whatever holds the lane.
LANE_WAIT = 200
LANE_FILE = "engine.lock"

#: How long to use the two-process fallback after exit 97.
COMBINED_RETRY = 600.0

# Which slots to read now. An account the server refused within the last hour
# is left to claude-swap's own, slower plan: that plan is how several machines
# with the same account come back under the shared limit.
# Keep in sync with the copy in macos-swift CswapClient.dueCode.
DUE_CODE = """\
import sys
import time


def due(switcher):
    data = switcher._get_sequence_data() or {}
    numbers = {str(n) for n in data.get("sequence", [])}
    try:
        now = time.time()
        for n, row in switcher._usage_store._read_rows().items():
            if (n in numbers and row.get("lastGood")
                    and row.get("email") == data["accounts"][n]["email"]
                    and now - (row.get("last429At") or 0) < 3600
                    and now < (row.get("nextPollAt") or 0) < now + 2000):
                numbers.discard(n)
    except Exception as exc:
        sys.stderr.write("due: %s\\n" % exc)
    return numbers


"""

# Force-freshen claude-swap's usage store, using its own auto-engine
# collector convention: an explicit fetch set makes the store's atomic
# reserve() use stale-OR-plan-due eligibility, which is the sanctioned way
# to beat the 3-min serve TTL (it harvests the 60s "urgent" plans near the
# limit and refreshes alternates parked on long plans). A fresh and
# not-yet-due account is still served from the store, so the sustained
# per-token API rate can never exceed claude-swap's measured budget.
# Account numbers come from the roster file (no keychain reads), not a
# throwaway accounts_snapshot pass.
# Runs under the pipx venv python (see venv_python); any failure is
# non-fatal — the follow-up `cswap list` serves last-good data regardless.
# Keep in sync with the copy in macos-swift CswapClient.primerCode.
PRIMER_CODE = """\
try:
    from claude_swap.switcher import ClaudeAccountSwitcher
    switcher = ClaudeAccountSwitcher()
    numbers = due(switcher)
    if numbers:
        switcher.accounts_snapshot(fetch=numbers)
except Exception as exc:
    sys.stderr.write("primer: %s\\n" % exc)
    sys.exit(1)
"""

# Copy the live login into its slot when Claude Code has rotated the token.
# Claude Code does that about every 8 hours, and the next /login overwrites
# the live copy, so a slot still holding the old token is signed out for
# good. claude-swap 0.26 and later do this themselves, but only after a
# successful usage read; older releases never do.
# `~/.claude.json` says whose login it is and the keychain holds the token,
# and the two can disagree (halfway through a /login, or when an old Claude
# Code session rewrites the file), so the server is asked whose token it is
# and nothing is stored unless the two agree. A stored token that runs out
# later than the live one is the newer of the two and stays.
# Prepended to COMBINED_CODE and ADD_CODE.
# Keep in sync with the copy in macos-swift CswapClient.keepCode.
KEEP_CODE = """\
import contextlib, io, json, sys

def live_login(switcher):
    config = json.loads(switcher._get_claude_config_path().read_text(encoding="utf-8"))
    account = config.get("oauthAccount") or {}
    return (account.get("accountUuid"), account.get("organizationUuid") or "",
            switcher._read_credentials() or "")

def refusal(switcher, login):
    from claude_swap import oauth
    account, org, creds = login
    owner = oauth.fetch_oauth_profile(oauth.extract_access_token(creds) or "")
    if not owner:
        return "could not check it. Sign in again if this stays"
    if owner.get("uuid") != account or (org and (owner.get("organizationUuid") or org) != org):
        return "the login changed, trying again"
    if live_login(switcher) != login:
        return "the login changed, trying again"
    return ""

def keep_login(switcher):
    from claude_swap import oauth
    current = switcher._get_current_account()
    slot = current and switcher._find_account_slot(switcher._get_sequence_data() or {}, *current)
    if not slot:
        return
    login = live_login(switcher)
    live = oauth.extract_oauth_data(login[2]) or {}
    kept = oauth.extract_oauth_data(switcher._read_account_credentials(slot, current[0]) or "") or {}
    if not live.get("refreshToken") or live.get("refreshToken") == kept.get("refreshToken"):
        return
    if (kept.get("expiresAt") or 0) > (live.get("expiresAt") or 0):
        return
    if hasattr(switcher, "_resync_rotated_backup"):
        switcher._resync_rotated_backup(slot, current[0], current[1], login[2])
    elif not refusal(switcher, login):
        with contextlib.redirect_stdout(io.StringIO()):
            switcher.add_account()

"""

# Keep the login, prime AND list in ONE interpreter boot: the primer body
# above, then the real `cswap list --json` in-process (cli.main prints the
# canonical JSON to stdout). Exit 97 marks "claude_swap internals moved", so
# callers fall back for a while.
# Keep in sync with the copy in macos-swift CswapClient.combinedCode.
COMBINED_CODE = """\
try:
    from claude_swap.switcher import ClaudeAccountSwitcher
    switcher = ClaudeAccountSwitcher()
    try:
        keep_login(switcher)
    except Exception as exc:
        sys.stderr.write("keep: %s\\n" % exc)
    numbers = due(switcher)
    if numbers:
        switcher.accounts_snapshot(fetch=numbers)
    from claude_swap import cli
    sys.argv = ["cswap", "list", "--json"]
    cli.main()
except SystemExit:
    raise
except Exception as exc:
    sys.stderr.write("combined: %s\\n" % exc)
    sys.exit(97)
"""

# `cswap add`, but only once the server has said whose token it is: the
# command itself does not check before 0.26, and later ones store the login
# unchecked when they are offline. Exit 3 carries the reason not to store it.
# Keep in sync with the copy in macos-swift CswapClient.addCode.
ADD_CODE = """\
try:
    from claude_swap.switcher import ClaudeAccountSwitcher
    switcher = ClaudeAccountSwitcher()
    login = live_login(switcher)
    reason = refusal(switcher, login) if login[2] else "no Claude login found"
except (ImportError, AttributeError, TypeError) as exc:
    sys.stderr.write("add: %s\\n" % exc)
    sys.exit(97)
except Exception:
    reason = "the login changed, trying again"
if reason:
    sys.stderr.write(reason)
    sys.exit(3)
from claude_swap import cli
sys.argv = ["cswap", "add"]
cli.main()
"""

_combined_off_until = 0.0  # monotonic; set on exit 97

_lane = threading.RLock()
_lane_depth = 0
_lane_handle = None     # the locked file, while the lane is held


class CswapError(Exception):
    """Any failure talking to or parsing output from cswap."""


class CswapTimeout(CswapError):
    """cswap was ended at the limit: what it did before that is unknown."""


@contextlib.contextmanager
def lane():
    """One cswap process at a time, across every process of this app.

    Two at once compete for claude-swap's own lock, can exchange the same
    refresh token twice, and can restore a token the other has just spent;
    each of those signs an account out. The thread lock covers this process
    and the lock file the others (the warm-up agent, the Mac app). Never
    start another program of ours that takes the lane while holding it.
    """
    global _lane_depth
    global _lane_handle
    with _lane:
        if _lane_depth == 0:
            _lane_handle = _lane_file()
        _lane_depth += 1
        try:
            yield
        finally:
            _lane_depth -= 1
            if _lane_depth == 0 and _lane_handle is not None:
                _lane_handle.close()
                _lane_handle = None


def _lane_file():
    path = os.path.join(paths.cache_dir(), LANE_FILE)
    deadline = time.monotonic() + LANE_WAIT
    while True:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            handle = portable.lock(path, strict=True)
        except OSError:
            return None     # nowhere to lock: the thread lock still holds
        if handle is not None:
            return handle
        if time.monotonic() >= deadline:
            raise CswapError("another cswap run has not finished")
        time.sleep(0.1)


#: Windows CreateProcess cannot launch a .bat/.cmd directly (they carry no
#: PE header), so the OS silently reruns it as `cmd.exe /c <full argv>` even
#: for this module's shell=False subprocess.run() calls — cmd.exe then
#: re-parses that whole line, giving &, |, ^, <, >, % and quotes a meaning
#: POSIX never gave them (the "BatBadBut" class of bug, still open as of
#: CPython 3.13: list2cmdline() only implements MSVCRT-style backslash/quote
#: escaping, nothing cmd.exe-aware). Refusing the extension is the whole
#: mitigation — see device_config.py's _BAD_VALUE_WIN comment for why the
#: hazard has to be caught here rather than at config-parsing time.
#:
#: Deliberately NOT applied to SMARTBAR_CLAUDE, the other setting that becomes
#: argv[0]: npm installs Claude Code AS claude.cmd on Windows, so warmup_runner
#: hunts for exactly that extension (see its win32 discovery arm). Refusing it
#: there would reject the normal install rather than a suspicious one. The
#: asymmetry is the point -- for cswap a .bat is unusual (pipx and uv both emit
#: .exe shims), and cswap is the one whose argv carries an account email back
#: out of `list --json`, so it is the one where a re-parse has something to bite.
_SHELL_REPARSED_EXTS = (".bat", ".cmd")


def _reject_shell_reparse(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if sys.platform == "win32" and ext in _SHELL_REPARSED_EXTS:
        raise CswapError(
            f"cswap resolved to a batch file ({path}); refusing to run it "
            "because Windows reruns .bat/.cmd through cmd.exe, which "
            "re-parses the whole argv. Point SMARTBAR_CSWAP at cswap.exe "
            "(or a non-batch launcher) instead."
        )
    return path


def _binary() -> str:
    override = os.environ.get("SMARTBAR_CSWAP")
    if override:
        # ~ is the natural spelling in config.env; unexpanded it produced
        # "No such file or directory: '~/.local/bin/cswap'" on every poll.
        return _reject_shell_reparse(os.path.expanduser(override))
    # shutil.which already honours PATHEXT on Windows, so a bare "cswap" on
    # PATH resolves to cswap.exe (or .bat/.cmd) with no change needed here.
    found = shutil.which("cswap")
    if found:
        return _reject_shell_reparse(found)
    fallback = os.path.expanduser("~/.local/bin/cswap")
    if os.path.exists(fallback):
        return _reject_shell_reparse(fallback)
    fallback_exe = os.path.expanduser("~/.local/bin/cswap.exe")
    if os.path.exists(fallback_exe):
        return fallback_exe
    raise CswapError("cswap binary not found (install claude-swap)")


def venv_python() -> str | None:
    """Interpreter that can import claude_swap, or None.

    On POSIX, pipx installs cswap as a shell launcher whose exec line names
    the venv python (`'exec' '/…/pipx/venvs/claude-swap/bin/python' …`), so
    that path is parsed straight out of the launcher's own source text.

    On Windows there is nothing to parse: pipx (and uv) install `cswap.exe`,
    a compiled PE launcher stub whose first bytes are a binary header rather
    than shell script text, so the exec-line regex can never match it. This
    probes the well-known venv layouts pipx and uv each use for a
    `claude-swap` tool install instead, returning whichever
    `Scripts\\python.exe` exists first.

    SMARTBAR_CSWAP_PYTHON overrides on every platform. None (compiled binary
    with a different layout, mock script, moved venv) simply disables the
    primer — never an error.
    """
    override = os.environ.get("SMARTBAR_CSWAP_PYTHON")
    if override:
        return override
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        local = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            # New pipx (platformdirs): %LOCALAPPDATA%\pipx\pipx\venvs.
            os.path.join(local, "pipx", "pipx", "venvs", "claude-swap",
                         "Scripts", "python.exe") if local else "",
            os.path.expanduser("~/pipx/venvs/claude-swap/Scripts/python.exe"),
            os.path.expanduser(
                "~/.local/pipx/venvs/claude-swap/Scripts/python.exe"),
            # uv on Windows: %APPDATA%\uv\data\tools (and the older layout).
            os.path.join(appdata, "uv", "data", "tools", "claude-swap",
                         "Scripts", "python.exe") if appdata else "",
            os.path.join(appdata, "uv", "tools", "claude-swap",
                         "Scripts", "python.exe") if appdata else "",
            os.path.expanduser(
                "~/.local/share/uv/tools/claude-swap/Scripts/python.exe"),
        ]
        for path in candidates:
            if path and os.path.exists(path):
                return path
        return None
    try:
        with open(_binary(), "rb") as handle:
            head = handle.read(512).decode("utf-8", errors="ignore")
    except (OSError, CswapError):
        return None
    # Two launcher shapes: distlib's quoted sh-exec trick (used when the
    # interpreter path contains a space) and the PLAIN shebang it writes
    # otherwise — which is every standard Linux install. Matching only the
    # quoted form silently disabled the primed near-live path there.
    match = re.search(r"'(/[^']*/bin/python[^']*)'", head)
    if match and os.path.exists(match.group(1)):
        return match.group(1)
    match = re.match(r"#!(/\S*/bin/python\S*)", head)
    if match and os.path.exists(match.group(1)):
        return match.group(1)
    if os.environ.get("SMARTBAR_CSWAP"):
        return None     # never the real engine behind an override
    # Last resort: the standard tool venv locations.
    for candidate in ("~/.local/share/pipx/venvs/claude-swap/bin/python",
                      "~/.local/pipx/venvs/claude-swap/bin/python",
                      "~/.local/share/uv/tools/claude-swap/bin/python"):
        path = os.path.expanduser(candidate)
        if os.path.exists(path):
            return path
    return None


def _exec(argv, feed=None):
    """Run one engine process to its end, inside the lane."""
    # encoding= is not redundant with text=True: text=True alone decodes
    # using the locale codec, which is cp1252 on a stock Windows, and a
    # non-ASCII account email would then raise UnicodeDecodeError.
    kwargs = dict(capture_output=True, text=True, encoding="utf-8",
                  errors="replace", timeout=TIMEOUT, **portable.own_session())
    if feed is not None:
        kwargs["input"] = feed   # answers an interactive [y/N] prompt
    with lane():
        if _lane_handle is not None and sys.platform != "win32":
            # The child outlives us when the app is restarted, and so must
            # the lock.
            kwargs["pass_fds"] = (_lane_handle.fileno(),)
        return subprocess.run(argv, **kwargs)


def _failure(proc) -> str:
    """Why a cswap process failed. With --json the reason is an envelope on
    stdout; otherwise it is text on stderr."""
    try:
        return str(json.loads(proc.stdout)["error"]["message"])[:200]
    except (ValueError, KeyError, TypeError):
        return (proc.stderr or proc.stdout or "").strip()[:200]


def prime_fresh() -> bool:
    """Best-effort store freshen (see PRIMER_CODE); True when it ran clean."""
    python = venv_python()
    if python is None:
        return False
    try:
        return _exec([python, "-c", DUE_CODE + PRIMER_CODE]).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _combined_off() -> bool:
    return time.monotonic() < _combined_off_until


def fetch_combined() -> str | None:
    """Prime + list JSON from one venv-python process; None → fall back.

    A timeout raises instead: whatever held this run up would hold a second
    one up too, and it would ask the server for the same tokens again."""
    global _combined_off_until
    if _combined_off():
        return None
    python = venv_python()
    if python is None:
        return None
    try:
        proc = _exec([python, "-c", KEEP_CODE + DUE_CODE + COMBINED_CODE])
    except subprocess.TimeoutExpired as exc:
        raise CswapTimeout(f"cswap list timed out after {TIMEOUT}s") from exc
    except OSError:
        return None
    if proc.returncode == 97:
        _combined_off_until = time.monotonic() + COMBINED_RETRY
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return proc.stdout


def _run(args, feed=None):
    try:
        proc = _exec([_binary(), *args], feed)
    except subprocess.TimeoutExpired as exc:
        raise CswapTimeout(f"cswap {' '.join(args)} timed out after {TIMEOUT}s") from exc
    except OSError as exc:
        raise CswapError(f"failed to run cswap: {exc}") from exc
    if proc.returncode != 0:
        raise CswapError(f"cswap {' '.join(args)} failed "
                         f"(rc={proc.returncode}): {_failure(proc)}")
    return proc.stdout


def _metric(key, label, short, raw):
    """One window, or None when cswap has no figure for it. An unknown value
    drawn as 0% reads as a free account and becomes the best one to switch
    to."""
    pct = raw.get("pct") if isinstance(raw, dict) else None
    if not isinstance(pct, (int, float)):
        return None
    # `or ""` rather than `.get(key, "")`: cswap emits an explicit null here,
    # and the two-arg .get only substitutes an ABSENT key.
    return Metric(key=key, label=label, short=short, pct=float(pct),
                  resets_at=raw.get("resetsAt") or "",
                  countdown=raw.get("countdown") or "")


def _metrics(usage) -> list:
    """The windows of a `usage` (or `lastGoodUsage`) object, in card order."""
    if not isinstance(usage, dict):
        return []
    rows = [_metric("5h", "5h", "5h", usage.get("fiveHour")),
            _metric("7d", "7d", "7d", usage.get("sevenDay")),
            _metric("spend", "Spend", "$", usage.get("spend"))]
    for scoped in usage.get("scoped") or []:
        if not isinstance(scoped, dict):
            continue
        name = scoped.get("name") or "?"
        rows.append(_metric(f"scoped:{name}", name,
                            name[:1].upper() or "?", scoped))
    return [row for row in rows if row is not None]


# Which slots a warning is about is only in its text: "Account-3 and
# Account-16 hold the same credential (...)". The proven kind comes last, so
# it wins over the one that only compares usage.
_WARNING_SLOT = re.compile(r"Account-(\d+)")
_WARNINGS = (("lockstepUsageWarnings", "Same usage as {}. May be one login"),
             ("duplicateAccountWarnings", "Same login as {}. Sign in again"))


def _mark_warnings(data, accounts) -> None:
    """Put cswap's "two slots hold one login" warnings on the cards."""
    by_number = {a.number: a for a in accounts}
    for name, text in _WARNINGS:
        for message in data.get(name) or []:
            pair = [by_number.get(int(n))
                    for n in _WARNING_SLOT.findall(str(message))[:2]]
            if len(pair) < 2 or None in pair:
                continue
            for account, other in (pair, pair[::-1]):
                account.warning = text.format(
                    other.email if other.email != account.email
                    else f"slot {other.number}")


def snapshot_stamp(accounts) -> str:
    """The one "Updated" time a popover shows, from per-account stamps.

    The ACTIVE account's, because that is the account Claude Code's /usage
    describes too — the same rule the Swift app's Snapshot.dataDate applies,
    which is why the two UIs now stamp a payload identically. "" when that
    account has no reading: another account's time would vouch for figures
    that are not there. With no active slot, the newest reading anything has
    is the closest honest answer.

    Taking whichever account happened to come first is what this replaces:
    cswap refreshes each slot on its own plan, so slot 1 can be three hours
    older than the active one in the same payload, and the popover would
    then claim data was measured long before it actually was.

    max() on the raw strings is deliberate, and safe for a checkable reason
    rather than a hopeful one: claude_swap/json_output.py builds the field as
    `datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")
    .replace("+00:00", "Z")`, so every value is UTC, second-precision and
    fixed-width ("2026-07-20T01:45:03Z"). Lexical order IS chronological
    order there, and no parsing or timezone guessing is needed. A future
    schema that emitted a real offset would break that, which is what
    schema_warning above exists to shout about.

    Only the no-active-slot path uses max() at all; the normal path is the
    exact-match loop, which cares about ordering not one bit.
    """
    for account in accounts:
        if account.active:
            return account.fetched_at
    return max((a.fetched_at for a in accounts if a.fetched_at), default="")


def parse_snapshot(text: str) -> Snapshot:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CswapError(f"cswap returned invalid JSON: {exc}") from exc
    snap = Snapshot()
    version = data.get("schemaVersion")
    if version != 1:
        snap.schema_warning = f"unexpected cswap schemaVersion {version!r}"
    for raw in data.get("accounts", []):
        usage = raw.get("usage")
        status = raw.get("usageStatus") or ""
        acct = Account(number=int(raw.get("number") or 0),
                       email=raw.get("email") or "?",
                       org=raw.get("organizationName") or "",
                       org_uuid=raw.get("organizationUuid") or "",
                       active=bool(raw.get("active", False)),
                       ok=status == "ok" and isinstance(usage, dict),
                       status=status,
                       fetched_at=raw.get("usageFetchedAt") or "",
                       usage_error=raw.get("usageError") or "",
                       retry_at=raw.get("usageRetryAt") or "",
                       disabled=bool(raw.get("disabled")),
                       login_ends=raw.get("loginExpiresAt") or "")
        if acct.ok:
            acct.metrics = _metrics(usage)
        elif raw.get("lastGoodFetchedAt"):
            acct.last_good = _metrics(raw.get("lastGoodUsage"))
            acct.last_good_at = raw["lastGoodFetchedAt"]
        snap.accounts.append(acct)
    _mark_warnings(data, snap.accounts)
    snap.fetched_at = snapshot_stamp(snap.accounts)
    return snap


def fetch(fresh: bool = False) -> Snapshot:
    """Snapshot from cswap; fresh=True force-freshens the store first.

    Fresh path: one combined prime+list process. When that is unavailable
    (no venv python, version drift) fall back to the old two-step behavior —
    best-effort prime, then the plain binary list.
    """
    with lane():
        if fresh:
            combined = fetch_combined()
            if combined is not None:
                try:
                    return parse_snapshot(combined)
                except CswapError:
                    pass  # malformed combined output — the binary list decides
            elif _combined_off():
                prime_fresh()
        return parse_snapshot(_run(["list", "--json"]))


def switch(number: int) -> None:
    # --json, because the human output ends with a usage read of every
    # account, which turns a switch that worked into a slow or failed one.
    _run(["switch", str(number), "--json"])


def remove_account(number: int) -> None:
    """Delete a managed slot — its stored credential backup included.

    The ACTIVE slot is refused: it is the live login, so auto-registration
    would re-add it within a minute and the removal could only ever look
    like a silent failure. cswap's [y/N] prompt (0.22 has no --yes flag) is
    answered on stdin, and the slot NUMBER is sent rather than the email,
    which can hit an interactive ambiguity prompt when one address fills two
    slots. cswap's own refusals — e.g. a live `cswap run` session holding
    the slot — surface as CswapError.
    """
    with lane():
        snap = fetch()
        target = next((a for a in snap.accounts if a.number == number), None)
        if target is None:
            raise CswapError(f"no account #{number} to remove")
        if target.active:
            raise CswapError("the active account cannot be removed — make "
                             "another account active first")
        _run(["remove", str(number)], feed="y\n")


def add() -> None:
    """Register or re-capture the current login as a managed account.

    `cswap add` without a slot never prompts: a new account auto-assigns
    the next slot, and an already-registered one refreshes its stored
    credential in place and clears its dead-token state. It runs through
    ADD_CODE, which first checks whose token it is; without a venv python
    (a mock, a moved venv) the bare command runs.
    """
    python = venv_python()
    if python is not None:
        try:
            proc = _exec([python, "-c", KEEP_CODE + ADD_CODE])
        except subprocess.TimeoutExpired as exc:
            raise CswapTimeout(f"cswap add timed out after {TIMEOUT}s") from exc
        except OSError as exc:
            raise CswapError(f"failed to run cswap: {exc}") from exc
        if proc.returncode == 0:
            return
        if proc.returncode != 97:
            raise CswapError(_failure(proc) or "cswap add failed")
    _run(["add"])


def config_set(key: str, value: str) -> None:
    _run(["config", "set", key, value])


def auto(args: list) -> list:
    """One `cswap auto --once`: look at every account and switch if it is
    time. Returns the events it reported. Its exit code only repeats them, so
    it matters when there are none."""
    argv = ["auto", "--once", "--json", *args]
    try:
        proc = _exec([_binary(), *argv])
    except subprocess.TimeoutExpired as exc:
        raise CswapTimeout(f"cswap auto timed out after {TIMEOUT}s") from exc
    except OSError as exc:
        raise CswapError(f"failed to run cswap: {exc}") from exc
    events = []
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and "event" in event:
            events.append(event)
    if not events:
        raise CswapError(_failure(proc) or "cswap auto gave no answer")
    return events
