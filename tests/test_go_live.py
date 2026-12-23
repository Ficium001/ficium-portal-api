"""
Go-live readiness for every live bank. Separate from the regression suite on
purpose: these describe the state of live configuration, not code, and stay red
until someone fixes the configuration. They run in their own CI job so they are
visible every day without blocking unrelated pull requests.
"""
from __future__ import annotations

import os

import psycopg2
import pytest

# The live database, on purpose, with the read-only login (db/119): this file only looks.
PORTAL_DSN = os.environ.get("PORTAL_DB_DSN")
pytestmark = pytest.mark.skipif(not PORTAL_DSN, reason="PORTAL_DB_DSN not set")


def test_every_live_bank_can_bid_today() -> None:
    """Go-live check: every active bank passes the no-documents-no-bids gate (db/050).
    No active banks is not a failure: there is nothing to go live yet."""
    conn = psycopg2.connect(PORTAL_DSN or "")
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT name, missing_docs, waived_until FROM ops.check_live_bank
                WHERE NOT can_bid ORDER BY name"""
        )
        blocked = cur.fetchall()
        assert not blocked, "Banks that cannot bid (upload the documents or grant a "\
            "time-limited waiver): " + "; ".join(
                f"{name}: missing {missing}, waiver {waived}" for name, missing, waived in blocked
            )
    finally:
        conn.close()
