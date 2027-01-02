# ruff: noqa: E501
"""The Bids endpoints end to end against a real database, as real roles.

Same world as test_bid_rules_db.py. Every request runs in one outer transaction that is
rolled back; the endpoints' own commits land on savepoints. Tenant reads run as
`authenticated` with the caller's claims, so RLS and GRANTs are tested too.
"""

from __future__ import annotations

import contextlib
import json
import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

from app import deps  # noqa: E402
from app.api import approvals, bids  # noqa: E402
from app.api.internal_admin import (  # noqa: E402
    ChannelError,
    _c_institution_set_products,
    _c_market_set,
    _q_institution_products,
    _q_institutions_list,
    _q_markets_list,
)
from app.api.v1 import marketplace as v1  # noqa: E402
from app.core.live import require_live, require_live_api  # noqa: E402
from app.main import app  # noqa: E402
from tests.test_bid_rules_db import DSN, World, _key  # noqa: E402

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


class Flow:
    def __init__(self, w: World, conn: Any) -> None:
        self.w, self.conn = w, conn
        self.http = TestClient(app)

    def claims(self, member: str) -> dict[str, Any]:
        """As core/member_context.py builds them: what their departments open now."""
        admin, modules, role = self.w.q("SELECT a.is_admin, a.modules, m.member_role FROM institution.member m CROSS JOIN LATERAL institution.access_of(m.id) a WHERE m.id = %s", member)
        return {"sub": self.w.uid[member], "institution_id": self.w.bank, "member_id": member, "role": "authenticated",
                "user_role": "institution_admin" if admin else "member", "module_permissions": modules, "member_role": role}

    @contextlib.contextmanager
    def role(self, name: str, claims: dict[str, Any] | None) -> Iterator[Session]:
        s = Session(bind=self.conn, join_transaction_mode="create_savepoint")
        s.execute(text("RESET ROLE"))
        s.execute(text("SELECT set_config('request.jwt.claims', :c, false)"), {"c": json.dumps(claims or {})})
        s.execute(text(f"SET ROLE {name}"))
        try:
            yield s
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()
            self.conn.execute(text("RESET ROLE"))

    def as_(self, member: str) -> Flow:
        c = self.claims(member)

        async def who() -> dict[str, Any]:
            return c

        def tenant() -> Iterator[Session]:
            with self.role("authenticated", c) as s:
                yield s
                s.commit()

        app.dependency_overrides[deps.current_claims] = who
        app.dependency_overrides[deps.tenant_conn] = tenant
        return self

    def as_key(self, key: str) -> Flow:
        async def who() -> dict[str, Any]:
            return {"institution_id": self.w.bank, "scopes": ["bids:write"], "key_id": key, "auth_method": "api_key"}

        app.dependency_overrides[deps.api_key_claims] = who
        return self


@pytest.fixture
def f(monkeypatch: pytest.MonkeyPatch) -> Iterator[Flow]:
    engine = create_engine(DSN.replace("postgresql://", "postgresql+psycopg2://"))
    conn = engine.connect()
    outer = conn.begin()
    try:
        w = World(conn.connection.cursor())
        flow = Flow(w, conn)

        @contextlib.contextmanager
        def service() -> Iterator[Session]:
            back, who = conn.execute(text(
                "SELECT current_user, coalesce(current_setting('request.jwt.claims', true), '{}')")).one()
            with flow.role("portal_service", None) as s:
                yield s
                s.commit()
            conn.execute(text("SELECT set_config('request.jwt.claims', :c, false)"), {"c": who})
            conn.execute(text(f"SET ROLE {back}"))

        for m in (bids, approvals):
            monkeypatch.setattr(m, "service_session", service)
        monkeypatch.setattr(v1, "_svc", service)
        for d in (require_live, require_live_api):
            app.dependency_overrides[d] = lambda: None
        yield flow
    finally:
        app.dependency_overrides.clear()
        outer.rollback()
        conn.close()
        engine.dispose()


def _terms(f: Flow, **over: Any) -> dict[str, Any]:
    return {"request_id": f.w.request, "rate": 0.0875, "rate_type": "fixed", "amount_offered": 1000000,
            "term_months": 240, "rate_valid_days": 30, "conditions": "Life cover needed",
            "fee_structure": {"fees": [{"label": "Processing", "type": "fixed", "value": 5000}]}, **over}


def _ws(f: Flow, member: str) -> dict[str, Any]:
    r = f.as_(member).http.get("/marketplace/workspace")
    assert r.status_code == 200, r.text
    return r.json()


def test_price_approve_improve_win(f: Flow) -> None:
    w = f.w
    w.q("INSERT INTO governance.four_eyes_catalog (category, label, screen, maker_module) VALUES ('bid.improve','Improve','Bids','inst:marketplace') ON CONFLICT DO NOTHING")
    ws = _ws(f, w.maker)
    assert ws["counts"]["to_price"] == 1 and ws["to_price"][0]["licensed"] is True
    assert ws["market"]["currency"] == "MUR" and ws["can"] == {"price": True, "withdraw": True, "approve": False}

    q = f.http.post("/marketplace/quote", json=_terms(f, rate_valid_days=2)).json()
    assert q["problem"] is None and q["terms"]["quote"]["apr"] > 0.0875
    assert any("ends before bidding closes" in x for x in q["warnings"])
    assert f.http.post("/marketplace/quote", json=_terms(f, rate=0)).json()["problem"] is None

    sent = f.http.post("/marketplace/bids", json=_terms(f))
    assert sent.status_code == 200, sent.text
    assert sent.json()["status"] == "pending_approval"
    again = f.http.post("/marketplace/bids", json=_terms(f))
    assert again.status_code == 409 and "already waiting" in again.json()["detail"]

    ws = _ws(f, w.maker)
    assert ws["counts"]["to_price"] == 0 and ws["awaiting"][0]["is_mine"] is True
    fields = {c["field"]: c["after"] for c in ws["awaiting"][0]["changes"]}
    assert fields["Conditions"] == "Life cover needed" and fields["Fees"] == "Processing MUR 5,000.00"

    ok = f.as_(w.checker).http.post(f"/approvals/{sent.json()['action_id']}/approve", json={})
    assert ok.status_code == 200, ok.text
    live = _ws(f, w.maker)["live"][0]
    assert live["can_improve"] is True and live["conditions_text"] == "Life cover needed"

    w.four_eyes("bid.improve", False)
    worse = f.as_(w.maker).http.post(f"/marketplace/bids/{live['id']}/improve", json={"rate": 0.09})
    assert worse.status_code == 409 and "higher rate" in worse.json()["detail"]
    better = f.http.post(f"/marketplace/bids/{live['id']}/improve", json={"rate": 0.085})
    assert better.json()["status"] == "live", better.text

    w.accept(live["id"])
    d = f.http.get(f"/marketplace/bids/{live['id']}").json()
    assert [v["version"] for v in d["versions"]] == [1, 2]
    assert d["timeline"][-1]["kind"] == "won" and d["can"] == {"improve": False, "withdraw": False, "answer": True}
    assert _ws(f, w.maker)["win_rate_pct"] == 100


def test_someone_without_pricing_access(f: Flow) -> None:
    f.as_(f.w.outsider)
    assert f.http.post("/marketplace/quote", json=_terms(f)).status_code == 403
    assert f.http.post("/marketplace/bids", json=_terms(f)).status_code == 403


def test_old_portal_build_gets_the_reason_not_an_error(f: Flow) -> None:
    f.w.q("UPDATE institution.product_config SET enabled = false")
    r = f.as_(f.w.maker).http.post("/approvals/submit", json={
        "action_category": "bid.submit", "resource_type": "institution_bids", "resource_id": None,
        "payload": {**_terms(f), "conditions": {"notes": "x"}}})
    assert r.status_code == 409 and "not licensed" in r.json()["detail"]
    assert _ws(f, f.w.maker)["to_price"][0]["licensed"] is False


def test_api_key_202_then_201(f: Flow) -> None:
    w = f.w
    f.as_key(_key(w))
    head = {"Authorization": "Bearer x", "Idempotency-Key": "abcdefgh1"}
    body = _terms(f)
    r = f.http.post("/v1/bids", json=body, headers=head)
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "pending_approval" and r.json()["id"] is None
    assert f.http.post("/v1/bids", json=body, headers=head).json() == r.json()
    w.q("UPDATE governance.action SET status = 'rejected'")
    w.four_eyes("bid.submit", False)
    r = f.http.post("/v1/bids", json=body, headers={**head, "Idempotency-Key": "abcdefgh2"})
    assert r.status_code == 201 and r.json()["status"] == "submitted", r.text
    bad = f.http.post("/v1/bids", json={**body, "fee_structure": {"processing": 1}}, headers=head)
    assert bad.status_code == 422

def test_a_country_names_its_own_apr_and_old_offers_keep_theirs(f: Flow) -> None:
    w = f.w
    bid = str(w.place(fee_structure={"fees": [{"label": "Fee", "type": "fixed", "value": 5000}]}))
    old = w.q("SELECT fee_structure -> 'quote' FROM marketplace.bid WHERE id = %s", bid)
    assert old["apr_label"] == "APR"
    ctx = {"checker": str(uuid.uuid4()), "maker": str(uuid.uuid4()), "command_id": str(uuid.uuid4())}
    args = {"country": "MU", "apr_label": "Effective annual cost", "apr_note": "All fees counted.",
            "apr_method": "effective", "reason": "Bank of Mauritius wording"}
    with f.role("portal_service", None) as s:
        _c_market_set(s, args, ctx)
        mu = next(m for m in _q_markets_list(s, {}, "x") if m["country"] == "MU")
        assert mu["apr_label"] == "Effective annual cost" and mu["live_offers"] == 1
        for bad in ({"apr_label": "A"}, {"apr_label": "two\nlines"}, {"apr_method": "flat"}, {"country": "mu"}, {"reason": "x"}):
            with pytest.raises(ChannelError):
                _c_market_set(s, {**args, **bad}, ctx)
        with pytest.raises(ChannelError, match="Nothing would change"):
            _c_market_set(s, args, ctx)
        s.commit()

    assert w.q("SELECT fee_structure -> 'quote' FROM marketplace.bid WHERE id = %s", bid) == old
    w.four_eyes("bid.improve", False)
    # A little cheaper is an improvement even though the new method gives a bigger number.
    w.submit({"bid_id": bid, "rate": 0.0874}, "bid.improve")
    new = w.q("SELECT fee_structure -> 'quote' FROM marketplace.bid WHERE id = %s", bid)
    assert new["apr_label"] == "Effective annual cost" and new["apr"] > old["apr"]
    w.refused(lambda: w.q("UPDATE catalog.market_rule SET apr_label = 'x' WHERE country = 'MU'"), "apr_label")


def test_ficium_switches_products_on_and_off_for_a_bank(f: Flow) -> None:
    w = f.w
    code = w.q("SELECT p.code FROM catalog.product p JOIN marketplace.request r ON r.product_id = p.id LIMIT 1")
    other = "test_other_loan"
    w.q("INSERT INTO catalog.product (family_id, code, label, pricing) "
        "SELECT family_id, %s, 'Other Loan', pricing FROM catalog.product WHERE code = %s", other, code)
    bid = str(w.place())
    w.q("UPDATE institution.product_config SET max_rate = 0.5")
    ctx = {"checker": str(uuid.uuid4()), "maker": str(uuid.uuid4()), "command_id": str(uuid.uuid4())}
    args = {"institution_id": w.bank, "enable": [other], "disable": [code], "reason": "Agreed in the pilot terms"}

    def state(s: Session) -> dict[str, Any]:
        return {p["code"]: p for p in _q_institution_products(s, {"institution_id": w.bank}, "x")}

    with f.role("portal_service", None) as s:
        was = state(s)
        assert was[code]["enabled"] and was[code]["live_offers"] == 1 and not was[other]["enabled"]
        for bad in ({"enable": [], "disable": []}, {"enable": [code], "disable": [code]}, {"enable": ["Home Loan"]},
                    {"enable": "home_loan"}, {"enable": [other, other]}, {"enable": ["no_such_product"]},
                    {"enable": [code], "disable": []}, {"reason": "short"}, {"institution_id": str(uuid.uuid4())}):
            with pytest.raises(ChannelError):
                _c_institution_set_products(s, {**args, **bad}, ctx)
        assert state(s) == was, "a refused change must change nothing"
        _c_institution_set_products(s, args, ctx)
        now = state(s)
        assert now[other]["enabled"] and not now[code]["enabled"]
        assert now[code]["has_limits"], "the bank's own limits are kept"
        bank = next(i for i in _q_institutions_list(s, {}, "x") if str(i["institution_id"]) == w.bank)
        assert bank["products_on"] == sum(p["enabled"] for p in now.values())
        s.commit()

    # The client was shown the offer, so it stands; it can no longer be improved.
    assert w.q("SELECT status FROM marketplace.bid WHERE id = %s", bid) == "submitted"
    w.four_eyes("bid.improve", False)
    w.refused(lambda: w.submit({"bid_id": bid, "rate": 0.05}, "bid.improve"), "not licensed")
    assert w.q("SELECT metadata -> 'switched_off' ->> 0 FROM audit.event WHERE action = 'institution.products_set'") == code


def test_a_bank_cannot_license_itself(f: Flow) -> None:
    w = f.w
    member = w.maker
    for sql in ("UPDATE institution.product_config SET enabled = true",
                "DELETE FROM institution.product_config",
                "INSERT INTO institution.product_config (institution_id, product_id) "
                "SELECT institution.current_institution_id(), id FROM catalog.product"):
        with pytest.raises(DBAPIError, match="permission denied"), f.role("authenticated", f.claims(member)) as s:
            s.execute(text(sql))
    with f.role("authenticated", f.claims(member)) as s:
        assert s.execute(text("SELECT count(*) FROM institution.product_config")).scalar_one() == w.q(
            "SELECT count(*) FROM institution.product_config WHERE institution_id = %s", w.bank)
