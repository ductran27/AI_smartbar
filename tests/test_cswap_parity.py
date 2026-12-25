"""The primer/list snippets exist twice, in two languages. Pin them together.

smartbar/core/cswap.py's PRIMER_CODE and COMBINED_CODE each carry a "Keep in
sync with the copy in macos-swift CswapClient" comment, and nothing enforced
it — `grep CswapClient tests/` came back empty. These are the exact strings
handed to a Python interpreter to drive claude_swap's internals, so a drift
between them means the Mac app and every other front-end freshen the usage
store differently, silently, and only one of them is right.

tests/test_presence.py's TestMacAndLinuxAgree already proves this
source-scraping pattern earns its keep: its own comment records that one of
the four constants it pins HAD drifted. Same approach here, and for the
same reason — it runs in the
ordinary unit suite with no Swift toolchain, so a contributor who never opens
Xcode still cannot break the Mac.

Both sides are read as SOURCE TEXT rather than runtime values. Swift and
Python spell the one escape these snippets contain (\\n) identically in
source, so comparing the files avoids having to reimplement either
language's unescaping rules to make the assertion true.
"""
from __future__ import annotations

import os
import re
import unittest

import smartbar
from smartbar.core import cswap, engine

REPO = os.path.dirname(os.path.dirname(os.path.abspath(smartbar.__file__)))
PY_SOURCE = os.path.join(REPO, "smartbar", "core", "cswap.py")
SWIFT_SOURCE = os.path.join(REPO, "macos-swift", "Sources", "AISmartbar",
                            "CswapClient.swift")


def python_literal(name):
    """The body of `NAME = \"\"\"\\ ... \"\"\"` in cswap.py, as written."""
    with open(PY_SOURCE, encoding="utf-8") as handle:
        text = handle.read()
    match = re.search(r'^%s = """\\\n(.*?)^"""$' % name, text,
                      re.DOTALL | re.MULTILINE)
    assert match, "could not find %s in cswap.py" % name
    return match.group(1)


def swift_literal(name):
    """The body of `static let name = \"\"\" ... \"\"\"` in CswapClient.swift.

    Swift strips from every line the indentation of the CLOSING delimiter, so
    the literal is dedented the same way the compiler would before comparing.
    """
    with open(SWIFT_SOURCE, encoding="utf-8") as handle:
        text = handle.read()
    match = re.search(r'static let %s = """\n(.*?)\n([ \t]*)"""' % name, text,
                      re.DOTALL)
    assert match, "could not find %s in CswapClient.swift" % name
    body, closing_indent = match.group(1), match.group(2)
    lines = []
    for line in body.split("\n"):
        if line.startswith(closing_indent):
            line = line[len(closing_indent):]
        lines.append(line)
    return "\n".join(lines) + "\n"


class TestSnippetsHaveNotDrifted(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.path.exists(SWIFT_SOURCE):
            raise unittest.SkipTest("macos-swift/ is not in this checkout")

    def test_the_primer_snippet_is_identical_in_both_languages(self):
        self.assertEqual(swift_literal("primerCode"), python_literal("PRIMER_CODE"))

    def test_the_combined_snippet_is_identical_in_both_languages(self):
        self.assertEqual(swift_literal("combinedCode"),
                         python_literal("COMBINED_CODE"))

    def test_the_keep_and_add_snippets_are_identical_in_both_languages(self):
        self.assertEqual(swift_literal("keepCode"), python_literal("KEEP_CODE"))
        self.assertEqual(swift_literal("addCode"), python_literal("ADD_CODE"))

    def test_both_apps_leave_the_same_accounts_alone(self):
        self.assertEqual(swift_literal("dueCode"), python_literal("DUE_CODE"))

    def test_both_apps_lock_the_same_file_for_as_long(self):
        with open(SWIFT_SOURCE, encoding="utf-8") as handle:
            swift = handle.read()
        self.assertIn(f'laneFile = "{cswap.LANE_FILE}"', swift)
        self.assertIn(f"timeoutSeconds: Double = {cswap.TIMEOUT}", swift)
        self.assertIn(f"laneWaitSeconds: Double = {cswap.LANE_WAIT}", swift)
        self.assertIn(
            f"combinedRetrySeconds: Double = {cswap.COMBINED_RETRY:.0f}", swift)
        self.assertGreater(cswap.LANE_WAIT, cswap.TIMEOUT)

    def test_both_apps_want_the_same_engine(self):
        path = os.path.join(os.path.dirname(SWIFT_SOURCE), "Engine.swift")
        with open(path, encoding="utf-8") as handle:
            swift = handle.read()
        self.assertIn(f"minVersion = {list(engine.MIN_VERSION)}", swift)
        self.assertIn(f'target = "{engine.TARGET}"', swift)
        self.assertIn('return "Update claude-swap \\(version) to \\(target)"',
                      swift)

    def test_the_scraper_actually_found_something(self):
        """Guard against a regex that silently matches nothing.

        Without this, renaming either constant would turn both tests above
        into a comparison of two empty strings — green, and worthless.
        """
        for body in (python_literal("PRIMER_CODE"), swift_literal("primerCode")):
            self.assertIn("ClaudeAccountSwitcher", body)
            self.assertGreater(len(body.splitlines()), 5)


MODELS_SOURCE = os.path.join(REPO, "macos-swift", "Sources", "AISmartbar",
                             "Models.swift")


def swift_parse_body():
    """The body of Snapshot.parse in Models.swift — the Swift half of the
    same wire format smartbar/core/cswap.py's parse_snapshot decodes."""
    with open(MODELS_SOURCE, encoding="utf-8") as handle:
        text = handle.read()
    match = re.search(r"^    static func parse\(.*?^    \}", text,
                      re.DOTALL | re.MULTILINE)
    assert match, "could not find Snapshot.parse in Models.swift"
    return match.group(0)


class TestEveryWindowKeepsItsResetTime(unittest.TestCase):
    """Both parsers must carry resetsAt/countdown for EVERY window.

    The drift this pins: the Swift spend branch hard-coded `resetsAt: ""`,
    `countdown: ""` while cswap.py's _metric read both from the payload for
    all four window kinds. MetricBarRow renders a countdown for whatever
    metric it is handed, so an enterprise account's Spend row showed a reset
    time on Linux/Windows and a blank on macOS — from one payload.

    Written as "no empty literal survives in the parse body" rather than a
    per-branch match: it needs no update when a fifth window kind is added,
    and a new branch that forgets the two fields fails here on the run it
    lands.
    """

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(MODELS_SOURCE):
            raise unittest.SkipTest("macos-swift/ is not in this checkout")

    def test_the_scraper_actually_found_the_parse_body(self):
        body = swift_parse_body()
        self.assertGreaterEqual(body.count("Metric("), 4,
                                "expected the 5h/7d/spend/scoped branches")

    def test_no_swift_branch_discards_resets_at_or_countdown(self):
        body = swift_parse_body()
        for field in ("resetsAt", "countdown"):
            # assertFalse, not assertNotIn: the latter prints the whole parse
            # body on failure and buries the one line that explains it.
            self.assertFalse('%s: ""' % field in body,
                             '%s is hard-coded empty in Snapshot.parse; read '
                             "it from the payload like cswap.py's _metric "
                             "does, or the macOS row silently loses it" % field)


if __name__ == "__main__":
    unittest.main()
