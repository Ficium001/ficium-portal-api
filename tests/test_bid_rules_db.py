"""The bid rules on a real Postgres (db/111).

Everything here is decided in the database, so it is tested in the database: CI builds an
empty cell from db/ (job bid-rules in ci.yml) and runs this against it. Skipped without
BID_RULES_DSN. Each test runs in a transaction that is rolled back.
"""

# ruff: noqa: E501, E731  (SQL reads better on one line)
from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg2
import psycopg2.extras
import pytest

DSN = os.environ.get("BID_RULES_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


class World:
    """One bank (Mauritius, licensed for home loans), three people, one open request."""

    def __init__(self, cur: Any) -> None:
        self.cur = cur
        self.bank, self.maker, self.checker, self.outsider = (str(uuid.uuid4()) for _ in range(4))
        self.uid = {m: str(uuid.uuid4()) for m in (self.maker, self.checker, self.outsider)}
        self.request, self.consumer = str(uuid.uuid4()), str(uuid.uuid4())
        self.key: dict[str, str] = {}   # the department each person has to themselves
        self._seed()

    def q(self, sql: str, *args: Any) -> Any:
        self.cur.execute(sql, args)
        if self.cur.description is None:
            return None
        row = self.cur.fetchone()
        return row[0] if row and len(row) == 1 else row

    def _seed(self) -> None:
        q = self.q
        # Reference data a new cell gets from its own seed; an empty cell has none.
        q("SET LOCAL session_replication_role = replica")
        q(
            "INSERT INTO catalog.currency (code, name, symbol) VALUES ('MUR','Rupee','Rs'),('INR','Rupee','Rs') ON CONFLICT DO NOTHING"
        )
        q("""INSERT INTO catalog.country (code, name, currency, iso3)
             VALUES ('MU','Mauritius','MUR','MUS'),('IN','India','INR','IND') ON CONFLICT DO NOTHING""")
        q("""INSERT INTO catalog.market_rule (country, status, disclosure, late_charges_required)
             VALUES ('MU','live','bank_choice',false),('IN','live','named_only',true)
             ON CONFLICT (country) DO UPDATE SET status = 'live'""")
        self.product = q("SELECT id FROM catalog.product WHERE code = 'home_loan'")
        if self.product is None:
            fam = str(uuid.uuid4())
            self.product = str(uuid.uuid4())
            q("INSERT INTO catalog.product_family (id, code, label) VALUES (%s,'fam_t','Home Loan')", fam)
            q("""INSERT INTO catalog.product (id, family_id, code, label, pricing)
                 VALUES (%s,%s,'home_loan','Home Loan','instalment_loan')""", self.product, fam)
        for c, m in (("bid.submit", "inst:marketplace"), ("bid.withdraw", "inst:bids")):
            q(
                """INSERT INTO governance.four_eyes_catalog (category, label, screen, maker_module)
                 VALUES (%s,%s,'Bids',%s) ON CONFLICT DO NOTHING""",
                c,
                c,
                m,
            )
        q("""INSERT INTO institution.system_group (id, slug, label, module_permissions, created_by)
             VALUES (gen_random_uuid(),'institution_admin','Administrator','{*,inst:esign}',gen_random_uuid()) ON CONFLICT (slug) DO NOTHING""")
        q(
            """INSERT INTO institution.institution (id, name, legal_name, institution_type, country, approved, timezone)
             VALUES (%s,'Test Bank','Test Bank Ltd','commercial_bank','MUS',true,'Indian/Mauritius')""",
            self.bank,
        )
        for m, email in ((self.maker, "maker"), (self.checker, "checker"), (self.outsider, "outsider")):
            q("INSERT INTO institution.member (id, institution_id, auth_user_id, email) VALUES (%s,%s,%s,%s)",
              m, self.bank, self.uid[m], f"{m[:6]}@bank.test")
            self.key[m] = email
        q(
            "INSERT INTO institution.product_config (institution_id, product_id, enabled) VALUES (%s,%s,true)",
            self.bank,
            self.product,
        )
        q("""INSERT INTO institution.doc (institution_id, doc_type_id, storage_path, file_name, mime_type, status, uploaded_at)
             SELECT %s, dt.id, 'zz/x.pdf', 'x.pdf', 'application/pdf', 'approved', now() FROM institution.doc_type dt""", self.bank)
        self.new_request(self.request)
        q("SET LOCAL session_replication_role = origin")
        # With triggers off the product came on without its workflow (db/115). No bank is like that.
        q("SELECT institution.ensure_workflow(%s,%s)", self.bank, self.product)
        self.department(self.key[self.maker], ["inst:marketplace", "inst:bids"], {self.maker: "works"})
        self.department(self.key[self.checker], ["inst:bids"], {self.checker: "checks"})
        self.department(self.key[self.outsider], [], {self.outsider: "works"})

    def department(self, key: str, opens: list[str], people: dict[str, str], name: str | None = None, **more: Any) -> None:
        """A department as it should be: what its people open, and who is in it as what (db/150)."""
        self.q(
            """INSERT INTO institution.department (institution_id, key, name, opens) VALUES (%s,%s,%s,%s)
                 ON CONFLICT (institution_id, key) DO UPDATE SET opens = excluded.opens, name = excluded.name""",
            self.bank, key, name or key.capitalize(), opens)
        for column, value in more.items():
            self.q(f"UPDATE institution.department SET {column} = %s WHERE institution_id = %s AND key = %s",
                   json.dumps(value) if isinstance(value, dict) else value, self.bank, key)
        self.q("DELETE FROM institution.department_member WHERE department_id = (SELECT id FROM institution.department WHERE institution_id = %s AND key = %s)", self.bank, key)
        for member, role in people.items():
            self.q("""INSERT INTO institution.department_member (department_id, institution_id, member_id, role)
                      SELECT id, institution_id, %s, %s FROM institution.department WHERE institution_id = %s AND key = %s""", member, role, self.bank, key)

    def opens(self, member: str, *modules: str, products: list[str] | None = None) -> None:
        """What one person opens, through the department they have to themselves."""
        self.q("UPDATE institution.department SET opens = %s, products = %s::uuid[] WHERE key = %s AND id IN (SELECT department_id FROM institution.department_member WHERE member_id = %s)",
               list(modules), products, self.key[member], member)

    def admin(self, *members: str) -> None:
        self.q("UPDATE institution.member SET is_primary_admin = true WHERE id = ANY (%s::uuid[])", list(members))

    def role(self, member: str, role: str) -> None:
        self.q("UPDATE institution.department_member SET role = %s WHERE member_id = %s", role, member)

    def new_request(self, rid: str, country: str = "MU", currency: str = "MUR") -> None:
        self.q(
            """INSERT INTO marketplace.request (id, consumer_id, consumer_ref, product_id, country, currency, amount,
                    term_months, params, status, bid_window_opens_at, bid_window_closes_at, idempotency_key, source)
                  VALUES (%s,%s,'C-1',%s,%s,%s,1000000,240,'{}','bidding', now() - interval '60 days',
                          now() + interval '5 days',%s,'app')""",
            rid,
            self.consumer,
            self.product,
            country,
            currency,
            rid,
        )

    def as_member(self, member: str) -> None:
        self.q(
            "SELECT set_config('request.jwt.claims', %s, true)",
            json.dumps(
                {"sub": self.uid[member], "institution_id": self.bank, "role": "authenticated"}
            ),
        )

    def payload(self, **over: Any) -> dict[str, Any]:
        return {
            "request_id": self.request,
            "rate": 0.0875,
            "rate_type": "fixed",
            "amount_offered": 1000000,
            "term_months": 240,
            "rate_valid_days": 30,
            **over,
        }

    def submit(
        self, p: dict[str, Any], category: str = "bid.submit", member: str | None = None
    ) -> str:
        self.as_member(member or self.maker)
        return self.q(
            "SELECT governance.submit(%s,'request',NULL,%s::jsonb)", category, json.dumps(p)
        )

    def four_eyes(self, category: str, on: bool) -> None:
        self.q(
            """INSERT INTO governance.four_eyes_policy (institution_id, category, enabled, changed_by) VALUES (%s,%s,%s,%s)
                  ON CONFLICT (institution_id, category) DO UPDATE SET enabled = excluded.enabled""",
            self.bank,
            category,
            on,
            self.maker,
        )

    def place(self, **over: Any) -> str:
        self.four_eyes("bid.submit", False)
        a = self.submit(self.payload(**over))
        return self.q("SELECT id FROM marketplace.bid WHERE via_action_id = %s", a)

    def refused(self, fn: Any, needle: str) -> None:
        self.cur.execute("SAVEPOINT s")
        with pytest.raises(psycopg2.Error) as e:
            fn()
        self.cur.execute("ROLLBACK TO SAVEPOINT s")
        assert needle in str(e.value), str(e.value)

    def raw(self, sql: str, *args: Any) -> None:
        """A change no channel can make (time passing), with triggers off."""
        self.q("SET LOCAL session_replication_role = replica")
        self.q(sql, *args)
        self.q("SET LOCAL session_replication_role = origin")

    def accept(self, bid: str) -> Any:
        return self.q(
            "SELECT marketplace.accept_bid(%s,%s,%s,%s::jsonb)",
            self.request,
            bid,
            self.consumer,
            json.dumps({"full_name": "A B", "email": "a@b.test"}),
        )


@pytest.fixture
def w() -> Iterator[World]:
    conn = psycopg2.connect(DSN)
    try:
        with conn.cursor() as cur:
            yield World(cur)
    finally:
        conn.rollback()
        conn.close()


def test_offer_is_stored_whole(w: World) -> None:
    bid = w.place(
        fee_structure={
            "fees": [{"label": "Processing", "type": "percent", "value": 1, "when": "upfront"}],
            "late_charges": "2 % a year on what is late",
        }
    )
    row = w.q(
        """SELECT rate_valid_days, submitted_by::text, fee_structure, expires_at > now() + interval '29 days'
                   FROM marketplace.bid WHERE id = %s""",
        bid,
    )
    assert row[0] == 30 and row[1] == w.maker and row[3]
    q = row[2]["quote"]
    assert q["upfront_fees"] == 10000 and 0.0875 < q["apr"] < 0.0905
    assert q["monthly_repayment"] == 8837.11
    assert w.q("SELECT count(*) FROM marketplace.bid_version WHERE bid_id = %s", bid) == 1


def test_eighths_of_a_percent_survive(w: World) -> None:
    bid = w.place(rate=0.08125)
    assert float(w.q("SELECT rate FROM marketplace.bid WHERE id = %s", bid)) == 0.08125


def test_accept_after_window_closes_until_the_market_deadline(w: World) -> None:
    bid = w.place()
    w.raw(
        "UPDATE marketplace.request SET bid_window_closes_at = now() - interval '1 hour' WHERE id = %s",
        w.request,
    )
    w.q("SELECT marketplace.close_expired_windows()")
    assert w.q("SELECT status FROM marketplace.request WHERE id = %s", w.request) == "closed"
    assert w.accept(bid)["repeat"] is False


def test_accept_refused_after_the_acceptance_period(w: World) -> None:
    bid = w.place()
    w.raw(
        "UPDATE marketplace.request SET status='closed', bid_window_closes_at = now() - interval '8 days' WHERE id = %s",
        w.request,
    )
    w.refused(lambda: w.accept(bid), "OFFER_LAPSED")
    assert w.q("SELECT marketplace.expire_lapsed_offers()") == 1
    assert w.q("SELECT closed_reason FROM marketplace.bid WHERE id = %s", bid) == "no_decision"
    assert w.q("SELECT status FROM marketplace.request WHERE id = %s", w.request) == "expired"


def test_lapsed_offer_cannot_be_accepted_even_while_bidding_is_open(w: World) -> None:
    bid = w.place(rate_valid_days=1)
    w.raw("UPDATE marketplace.bid SET expires_at = now() - interval '1 minute' WHERE id = %s", bid)
    w.refused(lambda: w.accept(bid), "OFFER_LAPSED")
    w.q("SELECT marketplace.expire_lapsed_offers()")
    assert (
        w.q("SELECT status || ' ' || closed_reason FROM marketplace.bid WHERE id = %s", bid)
        == "expired lapsed"
    )


def test_needs_marketplace_access_even_when_a_second_person_approves(w: World) -> None:
    w.four_eyes("bid.submit", True)
    w.refused(lambda: w.submit(w.payload(), member=w.outsider), "You do not have access")


def test_unlicensed_product_refused_at_submission(w: World) -> None:
    w.q("UPDATE institution.product_config SET enabled = false")
    w.refused(lambda: w.submit(w.payload()), "not licensed for Home Loan")


def test_products_of_the_department_apply(w: World) -> None:
    w.opens(w.maker, "inst:marketplace", "inst:bids", products=[str(uuid.uuid4())])
    w.refused(lambda: w.submit(w.payload()), "None of your departments prices this product")


def test_one_offer_waiting_per_request(w: World) -> None:
    w.four_eyes("bid.submit", True)
    w.submit(w.payload())
    w.refused(lambda: w.submit(w.payload(rate=0.08)), "already waiting for approval")


def test_other_country_and_draft_market(w: World) -> None:
    other = str(uuid.uuid4())
    w.new_request(other, "IN", "INR")
    w.refused(lambda: w.submit(w.payload(request_id=other)), "country your bank does not serve")
    w.q("UPDATE institution.institution SET country = 'IN' WHERE id = %s", w.bank)
    w.refused(lambda: w.submit(w.payload(request_id=other)), "what late payment costs")
    w.q("UPDATE catalog.market_rule SET status = 'draft' WHERE country = 'IN'")
    w.refused(lambda: w.submit(w.payload(request_id=other)), "Bidding is not open in India")


def test_request_list_is_the_banks_country_only(w: World) -> None:
    w.new_request(str(uuid.uuid4()), "IN", "INR")
    w.as_member(w.maker)
    w.q("SET LOCAL ROLE authenticated")
    assert w.q("SELECT count(*) FROM marketplace.request") == 1
    w.q("RESET ROLE")


def test_named_only_market_overrides_an_anonymous_bank(w: World) -> None:
    w.q("UPDATE catalog.market_rule SET disclosure = 'named_only' WHERE country = 'MU'")
    w.q("UPDATE institution.institution SET bid_disclosure = 'anonymous' WHERE id = %s", w.bank)
    assert w.q("SELECT disclosure FROM marketplace.bid WHERE id = %s", w.place()) == "named"


def test_unknown_fee_field_and_silly_values_refused(w: World) -> None:
    w.refused(
        lambda: w.submit(w.payload(fee_structure={"processing": 500})), 'unknown field "processing"'
    )
    w.refused(lambda: w.submit(w.payload(rate=8.75)), "as a fraction")
    w.refused(
        lambda: w.submit(
            w.payload(fee_structure={"fees": [{"label": "X", "type": "percent", "value": 100}]})
        ),
        "as large as",
    )


def test_reference_rate_must_add_up(w: World) -> None:
    w.q(
        "INSERT INTO institution.reference_rate (institution_id, code, label, rate_pct) VALUES (%s,'PLR','Prime',7.25)",
        w.bank,
    )
    ref = {"reference": {"code": "PLR", "margin_pct": 1.5}}
    w.refused(lambda: w.submit(w.payload(rate=0.09, fee_structure=ref)), "Price the offer again")
    bid = w.place(rate=0.0875, rate_type="variable", fee_structure=ref)
    assert (
        w.q("SELECT fee_structure -> 'reference' FROM marketplace.bid WHERE id = %s", bid)["label"]
        == "Prime"
    )


def test_improve_once_in_the_clients_favour(w: World) -> None:
    bid = w.place()
    w.four_eyes("bid.improve", False)
    up = lambda **k: w.submit({"bid_id": bid, **k}, "bid.improve")
    w.refused(lambda: up(rate=0.09), "higher rate")
    w.refused(lambda: up(amount_offered=900000), "less money")
    w.refused(lambda: up(rate=0.0875), "Nothing is better")
    w.refused(
        lambda: up(
            rate=0.0874, fee_structure={"fees": [{"label": "New", "type": "fixed", "value": 20000}]}
        ),
        "higher APR",
    )
    w.refused(lambda: up(rate=0.085, rate_valid_days=5), "cannot end sooner")
    up(rate=0.085, rate_valid_days=45)
    row = w.q(
        "SELECT version, rate, rate_valid_days, expires_at FROM marketplace.bid WHERE id = %s", bid
    )
    assert row[0] == 2 and float(row[1]) == 0.085 and row[2] == 45
    v = w.q(
        "SELECT rate, expires_at FROM marketplace.bid_version WHERE bid_id = %s AND version = 2",
        bid,
    )
    assert float(v[0]) == 0.085 and v[1] == row[3]
    w.refused(lambda: up(rate=0.08), "already been improved")


def test_improvement_waits_for_the_second_person_and_the_offer_stays(w: World) -> None:
    bid = w.place()
    w.four_eyes("bid.improve", True)
    a = w.submit({"bid_id": bid, "rate": 0.08}, "bid.improve")
    assert w.q("SELECT version FROM marketplace.bid WHERE id = %s", bid) == 1
    rows = w.q("SELECT change -> 'rows' FROM governance.action WHERE id = %s", a)
    apr = next(r for r in rows if r["field"] == "APR")
    assert apr["before"] == "8.75%" and apr["after"] == "8.00%"
    w.refused(lambda: w.submit({"bid_id": bid, "rate": 0.079}, "bid.improve"), "already waiting")


def _key(w: World) -> str:
    return w.q(
        """INSERT INTO institution.api_key (institution_id, label, key_prefix, key_hash, scopes, active, mc_status, requested_by, expires_at)
                  VALUES (%s,'LOS','fic_live_x',%s,ARRAY['bids:write'],true,'approved',%s,now() + interval '30 days') RETURNING id""",
        w.bank,
        uuid.uuid4().hex * 2,
        w.uid[w.maker],
    )


def test_api_offer_follows_the_four_eyes_switch(w: World) -> None:
    key = _key(w)
    send = lambda p: w.q(
        "SELECT marketplace.submit_for_key(%s,'bid.submit',%s::jsonb)", key, json.dumps(p)
    )
    w.four_eyes("bid.submit", True)
    p = w.payload(idempotency_key="k-1")
    first = send(p)
    assert first["status"] == "pending" and w.q("SELECT count(*) FROM marketplace.bid") == 0
    assert send(p)["action_id"] == first["action_id"]
    w.refused(lambda: send({**p, "rate": 0.05}), "different offer")
    w.q("UPDATE governance.action SET status = 'rejected' WHERE id = %s", first["action_id"])
    w.four_eyes("bid.submit", False)
    done = send(w.payload(idempotency_key="k-2"))
    assert done["status"] == "executed" and done["bid_id"]
    assert w.q("SELECT submitted_via FROM marketplace.bid WHERE id = %s", done["bid_id"]) == "api"


def test_borrower_side_gets_the_real_deadline_and_the_apr(w: World) -> None:
    bid = w.place(rate_valid_days=90)
    d = w.q("SELECT integration.build_bid_payload(%s)", bid)
    assert d["fee_structure"]["quote"]["apr"] == 0.0875
    assert w.q(
        "SELECT %s::timestamptz = bid_window_closes_at + interval '7 days' FROM marketplace.request WHERE id = %s",
        d["expires_at"],
        w.request,
    )


def test_losing_and_withdrawn_offers_say_why(w: World) -> None:
    bid = w.place()
    w.four_eyes("bid.withdraw", False)
    w.submit({"bid_id": bid, "reason": "Repriced"}, "bid.withdraw")
    assert w.q("SELECT closed_reason FROM marketplace.bid WHERE id = %s", bid) == "withdrawn"
