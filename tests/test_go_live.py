"""
Go-live readiness for every live bank. Separate from the regression suite on
purpose: these describe the state of live configuration, not code, and stay red
until someone fixes the configuration. They run in their own CI job so they are
visible every day without blocking unrelated pull requests.
"""
from __future__ import annotations

import psycopg2

from tests.test_integration import PORTAL_DSN, requires_portal

pytestmark = requires_portal


def test_every_live_bank_can_bid_today() -> None:
    """Go-live check: every active bank passes the no-documents-no-bids gate (db/050).
    No active banks is not a failure: there is nothing to go live yet."""
    conn = psycopg2.connect(PORTAL_DSN or "")
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT i.name, c.missing_docs, c.waived_until
                 FROM institution.institution i
                 JOIN institution.compliance c ON c.institution_id = i.id
                WHERE i.approved AND i.suspended_at IS NULL AND i.offboarded_at IS NULL
                  AND NOT c.can_bid
                ORDER BY i.name"""
        )
        blocked = cur.fetchall()
        assert not blocked, "Banks that cannot bid (upload the documents or grant a "\
            "time-limited waiver): " + "; ".join(
                f"{name}: missing {missing}, waiver {waived}" for name, missing, waived in blocked
            )
    finally:
        conn.close()
