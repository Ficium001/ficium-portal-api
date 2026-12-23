"""Run pytest and fail when a test did not actually run: a skipped test looks green.

Until 23 Dec 2026 one skip was accepted ("no configured bank yet"). It hid that neither golden
path had run for weeks. The journeys now bring their own bank, so no skip is acceptable.
Outcomes are collected from pytest's own reports, so nothing is parsed from files.

Usage: python scripts/require_ran.py tests/test_golden_path.py [pytest args...]
"""

from __future__ import annotations

import sys
from typing import Any

import pytest


class Outcomes:
    def __init__(self) -> None:
        self.ran = 0
        self.skipped: list[str] = []

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.skipped and report.when in ("setup", "call"):
            reason = str(report.longrepr[-1]) if isinstance(report.longrepr, tuple) else ""
            self.skipped.append(f"{report.nodeid}: {reason or 'skipped'}")
        elif report.when == "call" and not report.skipped:
            self.ran += 1


def main(args: list[str]) -> int:
    seen = Outcomes()
    code = pytest.main(args, plugins=[seen])
    print(f"ran {seen.ran}, skipped {len(seen.skipped)}")
    if code not in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED):
        return int(code)
    if seen.skipped or not seen.ran:
        print("::error::" + ("; ".join(seen.skipped) or "no tests ran"))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
