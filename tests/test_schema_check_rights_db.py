"""The schema-baseline check logs in as ci_readonly and pg_dump locks every table it dumps.
A table that role may not even lock stops the whole check, so a private table needs
GRANT MAINTAIN (lock, no reading): db/106, db/118."""
from __future__ import annotations

import psycopg2
import pytest

from scripts.schema_baseline import SCHEMAS
from tests.test_bid_rules_db import DSN

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


def test_the_check_can_lock_every_table_it_dumps() -> None:
    conn = psycopg2.connect(DSN)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT c.oid::regclass::text FROM pg_class c
                    WHERE c.relkind IN ('r', 'p') AND c.relnamespace::regnamespace::text = ANY (%s)
                      AND NOT has_table_privilege('ci_readonly', c.oid, 'SELECT, MAINTAIN')
                    ORDER BY 1""",
                (list(SCHEMAS),),
            )
            assert [r[0] for r in cur.fetchall()] == [], "GRANT MAINTAIN on these to ci_readonly"
    finally:
        conn.close()


def test_the_check_cannot_read_what_is_private() -> None:
    conn = psycopg2.connect(DSN)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT has_any_column_privilege(
                              'ci_readonly', 'marketplace.request_client', 'SELECT'),
                          has_column_privilege(
                              'ci_readonly', 'institution.webhook', 'signing_secret', 'SELECT')"""
            )
            assert cur.fetchone() == (False, False)
    finally:
        conn.close()
