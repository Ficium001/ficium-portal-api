"""Fail a CI step when a JUnit report shows the tests did not actually run.

A skipped test looks green. The golden-path journeys must run, with one accepted
exception: there is no configured bank yet (fresh database, before the first bank
is onboarded). That skip passes with a GitHub warning; every other skip fails.

Usage: python scripts/require_ran.py report.xml
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET

ACCEPTED_SKIP = "no active bank with a deal template"


def main(path: str) -> int:
    root = ET.parse(path).getroot()
    cases = root.iter("testcase")
    ran, accepted, bad = 0, 0, []
    for case in cases:
        skip = case.find("skipped")
        if skip is None:
            ran += 1
        elif ACCEPTED_SKIP in (skip.get("message") or ""):
            accepted += 1
        else:
            bad.append(f"{case.get('name')}: {skip.get('message')}")
    print(f"ran {ran}, accepted skips {accepted}, other skips {len(bad)}")
    if accepted:
        print(f"::warning::{path}: golden path not run - {ACCEPTED_SKIP} yet")
    if bad or (ran == 0 and accepted == 0):
        print("\n".join(bad) or "no tests ran")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
