"""ci_readonly, the login behind the GitHub checks, on a real database (db/119): it can lock
every table for the schema dump, and it sees no client, bank or message."""
from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import psycopg2
import pytest

from scripts.schema_baseline import SCHEMAS
from tests.test_bid_rules_db import DSN, World
from tests.test_reconcile import reconcile

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")

# Everything the login may see rows in. Adding to this list is a decision: no personal detail.
OPEN_TABLES = {
    "ops.schema_migration", "integration.api_traffic_hour",                  # the checks
    "catalog.market_rule", "catalog.workflow_preset", "entitlements.module",  # reference data
    "institution.benefit_cat", "institution.doc_type",
}
OPEN_VIEWS = {
    "ops.check_request", "ops.check_bid", "ops.check_deal", "ops.check_outbox",
    "ops.check_live_bank", "institution.compliance",
}


@pytest.fixture
def w() -> Iterator[World]:
    conn = psycopg2.connect(DSN)
    try:
        yield World(conn.cursor())
    finally:
        conn.rollback()
        conn.close()


def _all(w: World, sql: str, *args: Any) -> list[Any]:
    w.cur.execute(sql, args)
    return [r[0] if len(r) == 1 else r for r in w.cur.fetchall()]


def _tables(w: World) -> list[str]:
    return _all(w, """SELECT format('%%I.%%I', n.nspname, c.relname) FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                       WHERE c.relkind IN ('r', 'p') AND n.nspname = ANY (%s)""", list(SCHEMAS))


def test_it_is_an_ordinary_role(w: World) -> None:
    past_rules = "SELECT rolbypassrls OR rolsuper FROM pg_roles WHERE rolname = 'ci_readonly'"
    assert w.q(past_rules) is False
    assert _all(w, "SELECT roleid::regrole::text FROM pg_auth_members "
                   "WHERE member = 'ci_readonly'::regrole") == []


def test_it_can_lock_every_table_the_schema_dump_reads(w: World) -> None:
    tables = _tables(w)
    w.cur.execute("SET LOCAL ROLE ci_readonly")
    w.cur.execute(f"LOCK TABLE {', '.join(tables)} IN ACCESS SHARE MODE")


def test_it_sees_rows_only_where_a_policy_lets_it(w: World) -> None:
    policies = _all(w, """SELECT DISTINCT format('%%I.%%I', n.nspname, c.relname) FROM pg_policy p
                            JOIN pg_class c ON c.oid = p.polrelid
                            JOIN pg_namespace n ON n.oid = c.relnamespace
                           WHERE n.nspname = ANY (%s) AND (0 = ANY (p.polroles)
                                 OR 'ci_readonly'::regrole = ANY (p.polroles))""", list(SCHEMAS))
    assert set(policies) == OPEN_TABLES
    assert _all(w, """SELECT c.oid::regclass::text FROM pg_class c
                       WHERE c.relkind IN ('r', 'p') AND NOT c.relrowsecurity
                         AND c.relnamespace::regnamespace::text = ANY (%s)""", list(SCHEMAS)) == []


def test_views_that_skip_the_rules_are_the_ones_listed(w: World) -> None:
    views = _all(w, """SELECT format('%%I.%%I', n.nspname, c.relname) FROM pg_class c
                         JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE c.relkind IN ('v', 'm') AND n.nspname = ANY (%s)
                          AND has_table_privilege('ci_readonly', c.oid, 'SELECT')
                          AND NOT coalesce('security_invoker=on' = ANY (c.reloptions), false)""",
                 list(SCHEMAS))
    assert set(views) == OPEN_VIEWS
    assert _all(w, """SELECT c.relname FROM pg_class c, unnest(ARRAY['anon', 'authenticated']) r
                       WHERE c.relnamespace = 'ops'::regnamespace AND c.relname LIKE 'check%%'
                         AND has_table_privilege(r, c.oid, 'SELECT')""") == []


def test_with_real_rows_it_reads_statuses_and_nothing_else(w: World) -> None:
    bid = w.place()
    w.accept(bid)
    w.q("RESET ROLE")
    w.q("SET LOCAL session_replication_role = replica")
    w.q("""INSERT INTO marketplace.bid_acceptance
             (request_id, bid_id, institution_id, full_name, email)
           VALUES (%s, %s, %s, 'Sam Sample', 'sam@client.test') ON CONFLICT DO NOTHING""",
        w.request, bid, w.bank)
    assert w.q("SELECT count(*) FROM marketplace.bid_acceptance") >= 1
    tables = _tables(w)
    w.q("SET LOCAL ROLE ci_readonly")
    for t in tables:
        if t in OPEN_TABLES or not w.q("SELECT has_table_privilege(%s, 'SELECT')", t):
            continue
        assert w.q(f"SELECT count(*) FROM {t}") == 0, t
    assert w.q("SELECT status FROM ops.check_request WHERE id = %s", w.request) == "accepted"
    assert w.q("SELECT status FROM ops.check_bid WHERE id = %s", bid) == "accepted"
    assert w.q("SELECT can_bid FROM ops.check_live_bank WHERE name = 'Test Bank'") is not None


@pytest.mark.parametrize(("status", "ends", "reported"), [
    (None, None, False),               # no Deals: no deal, by design (db/056)
    ("active", None, True),            # switched on in the admin site
    ("active", "yesterday", False),    # ran out
    ("suspended", None, False),
])
def test_an_accepted_offer_without_a_deal_is_reported_if_the_bank_has_deals(
    w: World, status: str | None, ends: str | None, reported: bool
) -> None:
    """Since db/115 a bank gets Deals through entitlements. The check looked at the older
    institution.modules only, so it skipped every bank licensed that way (db/125)."""
    bid = w.place()
    w.accept(bid)
    if status:
        w.q("""INSERT INTO entitlements.institution_entitlement
                 (institution_id, module_code, status, valid_from, valid_to)
               VALUES (%s, 'DEALS', %s, now() - interval '9 days', %s::timestamptz)""",
            w.bank, status, ends)
    w.q("SET LOCAL ROLE ci_readonly")
    bids = _all(w, "SELECT to_jsonb(b) FROM ops.check_bid b WHERE id = %s", bid)
    found = reconcile.find(
        {"requests": [], "deal_progress": []}, {"requests": [], "bids": bids, "pipelines": []}
    )
    assert [(rule, i) for rule, i, _ in found] == ([("R8", bid)] if reported else [])


def test_the_checks_run_as_this_login(monkeypatch: pytest.MonkeyPatch) -> None:
    dsn = DSN + ("&" if "?" in DSN else "?") + "options=" + quote("-c role=ci_readonly")
    monkeypatch.setenv("PORTAL_DB_DSN", dsn)

    def load(name: str) -> Any:
        path = Path(__file__).parents[1] / "scripts" / f"{name}.py"
        spec = importlib.util.spec_from_file_location(f"{name}_as_ci", path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(__import__("sys").modules, spec.name, mod)
        spec.loader.exec_module(mod)
        return mod

    canary, reconcile = load("canary"), load("reconcile")
    assert canary.portal_outbox_backlog()[0] == "PASS"
    assert canary.stale_windows()[0] in ("PASS", "WARN")
    assert canary.traffic("PORTAL_DB_DSN", "integration.api_traffic_hour")()[0] == "PASS"
    seen: list[str] = []
    real = reconcile._rows

    def rows(d: str, sql: str) -> Any:
        if d == "app":
            return []
        seen.append(sql)
        return real(d, sql)

    monkeypatch.setattr(reconcile, "_rows", rows)
    monkeypatch.setenv("APP_DB_DSN", "app")
    reconcile.main()
    assert len(seen) == 3 and all("ops.check_" in s for s in seen)
