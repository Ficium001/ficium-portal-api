"""Run pytest and fail when the tests did not actually run.

A skipped test looks green. The golden-path journeys must run, with one accepted
exception: there is no configured bank yet (fresh database, before the first bank
is onboarded). That skip passes with a GitHub warning; every other skip fails.
Outcomes are collected from pytest's own reports, so nothing is parsed from files.

Usage: python scripts/require_ran.py tests/test_golden_path.py [pytest args...]
"""

from __future__ import annotations

import sys
from typing import Any

import pytest

ACCEPTED_SKIP = "no active bank with a deal template"


class Outcomes:
    def __init__(self) -> None:
        self.ran = 0
        self.accepted = 0
        self.bad: list[str] = []

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.skipped and report.when in ("setup", "call"):
            reason = str(report.longrepr[-1]) if isinstance(report.longrepr, tuple) else ""
            if ACCEPTED_SKIP in reason:
                self.accepted += 1
            else:
                self.bad.append(f"{report.nodeid}: {reason or 'skipped'}")
        elif report.when == "call" and not report.skipped:
            self.ran += 1


def main(args: list[str]) -> int:
    seen = Outcomes()
    code = pytest.main(args, plugins=[seen])
    print(f"ran {seen.ran}, accepted skips {seen.accepted}, other skips {len(seen.bad)}")
    if code not in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED):
        return int(code)
    if seen.accepted:
        print(f"::warning::golden path not run: {ACCEPTED_SKIP} yet")
    if seen.bad or (seen.ran == 0 and seen.accepted == 0):
        print("\n".join(seen.bad) or "no tests ran")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
