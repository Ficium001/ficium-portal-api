"""A client keeps a request from a bank (contract 1.21.0, db/149), on a real Postgres: to that bank it does not exist,
whichever way it looks, and nothing tells it so."""

# ruff: noqa: E501, F811  (SQL reads better on one line; the fixtures)
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from ficium_contract import validate_event
from sqlalchemy import text

from app import maintenance
from app.api import bids as bids_api
from app.api import integration
from app.core import autobid_engine as eng
from app.core.test_requests import announce
from tests.test_bank_api_story_db import bank  # noqa: F401
from tests.test_bid_flow_db import Flow, _ws, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import d  # noqa: F401
from tests.test_test_requests_db import _offer, kit  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
OTHER = str(uuid.uuid4())


def arrive(d: Flow, rid: str | None = None, seq: int = 1, left_out: list[str] | None = None) -> tuple[str, bool]:
    """As POST /integration/v1/events does it."""
    rid = rid or str(uuid.uuid4())
    now = datetime.now(UTC) - timedelta(minutes=5)       # the test is one transaction, whose now() is a little ago
    data: dict[str, Any] = {
        "request_id": rid, "anon_borrower_id": str(uuid.uuid4()), "product_type": "mortgage", "amount": 3_000_000, "currency": "MUR", "country": "MU",
        "term_months": 240, "decision_deadline": (now + timedelta(days=5)).isoformat().replace("+00:00", "Z"),
        "phase1": {"kyc_verified": True, "gross_monthly_income": 85000}, "created_at": now.isoformat().replace("+00:00", "Z")}
    if left_out:
        data["excluded_institutions"] = left_out
    envelope = {"id": f"evt_{uuid.uuid4().hex}", "type": "request.published", "version": 1, "source": "borrower",
                "occurred_at": data["created_at"], "aggregate_id": rid, "sequence": seq, "data": data}
    validate_event(envelope)
    with bids_api.service_session() as s:
        new = integration._handle_request_published(s, envelope)
        if new:
            announce(s, rid)
    return rid, new


def seen(d: Flow, kit: Any, rid: str) -> dict[str, bool]:
    """Everywhere a bank could come across a request."""
    w = d.w
    out = {"api": rid in {r["request_id"] for r in kit("GET", "/requests")["requests"]},
           "workspace": rid in {str(r["request_id"]) for r in _ws(d, w.maker)["to_price"]}}
    with d.role("authenticated", d.claims(w.maker)) as s:
        out["a person of the bank"] = s.execute(text("SELECT count(*) FROM marketplace.request WHERE id = CAST(:r AS uuid)"), {"r": rid}).scalar() == 1
    out["webhook"] = bool(w.q("SELECT count(*) FROM institution.webhook_delivery WHERE payload::text LIKE %s", f"%{rid}%"))
    out["emails and alerts"] = w.q("SELECT institution.member_sees_request(%s, %s)", w.maker, rid)
    return out


def test_a_bank_left_out_never_comes_across_it(d: Flow, kit: Any) -> None:
    w = d.w
    open_to_all, new = arrive(d, left_out=[OTHER])
    assert new and seen(d, kit, open_to_all) == dict.fromkeys(seen(d, kit, open_to_all), True), "somebody else is left out, not this bank"

    rid, new = arrive(d, left_out=[OTHER, str(w.bank)])
    assert new and seen(d, kit, rid) == dict.fromkeys(seen(d, kit, rid), False)
    assert rid not in json.dumps(kit("GET", "/requests"), default=str)
    assert "leave" not in json.dumps(kit("GET", "/requests"), default=str) and "exclu" not in json.dumps(kit("GET", "/requests"), default=str)

    # It guesses the id: the same answer as for one that is not there.
    offer = {"rate": 0.0875, "rate_type": "fixed", "amount_offered": 3_000_000, "term_months": 240}
    guessed = d.http.post("/v1/bids", json={"request_id": rid, **offer})
    assert guessed.status_code >= 400 and "not found" in guessed.text.lower(), guessed.text
    said = [d.as_(w.maker).http.post(f"/marketplace/requests/{i}/reject", json={}) for i in (rid, uuid.uuid4())]
    assert [(r.status_code, r.json()["detail"]) for r in said] == [(404, "Request not found.")] * 2
    assert w.q("SELECT count(*) FROM marketplace.bid WHERE request_id = %s", rid) == 0


def test_automatic_offers_and_sections_leave_it_alone(d: Flow, kit: Any) -> None:
    w = d.w
    w.q("INSERT INTO autobid.institution_config (institution_id, enabled) VALUES (%s, true) ON CONFLICT (institution_id) DO UPDATE SET enabled = true", w.bank)
    w.q("INSERT INTO entitlements.module (module_code, name, billing_model) VALUES ('AUTOBID', 'Autobid', 'flat') ON CONFLICT DO NOTHING")
    w.q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code, status, valid_from) VALUES (%s, 'AUTOBID', 'active', now() - interval '1 day') ON CONFLICT DO NOTHING", w.bank)
    ours, _ = arrive(d)
    not_ours, _ = arrive(d, left_out=[str(w.bank)])

    def candidates(rid: str) -> list[Any]:
        with d.role("portal_service", None) as s:
            return list(s.execute(text(eng._ELIGIBLE_SQL), {"rid": rid, "pid": w.product, "ptype": "mortgage"}).all())

    assert (len(candidates(ours)), len(candidates(not_ours))) == (1, 0)
    with d.role("portal_service", None) as s:
        swept = {str(r[0]) for r in s.execute(text(eng._SWEEP_SQL)).all()}
    assert ours in swept and not_ours not in swept


def test_let_in_later_it_is_a_new_request_to_that_bank(d: Flow, kit: Any) -> None:
    w = d.w
    rid, _ = arrive(d, left_out=[str(w.bank), OTHER])
    assert not any(seen(d, kit, rid).values())
    _, new = arrive(d, rid, 2, left_out=[OTHER])
    assert not new and all(seen(d, kit, rid).values())
    told = "SELECT count(*) FROM institution.webhook_delivery WHERE payload::text LIKE %s"
    assert w.q(told, f"%{rid}%") == 1
    arrive(d, rid, 3)                       # the other one too: this bank is not told again
    assert w.q(told, f"%{rid}%") == 1
    asked = next(r for r in kit("GET", "/requests")["requests"] if r["request_id"] == rid)
    kit("POST", "/bids", 201, json=_offer(asked))


def test_a_bank_with_an_offer_keeps_it(d: Flow, kit: Any) -> None:
    rid, _ = arrive(d)
    asked = next(r for r in kit("GET", "/requests")["requests"] if r["request_id"] == rid)
    bid = kit("POST", "/bids", 201, json=_offer(asked))["id"]
    arrive(d, rid, 2, left_out=[str(d.w.bank)])
    assert bid in {b["id"] for b in kit("GET", "/bids")["bids"]}
    assert seen(d, kit, rid)["a person of the bank"]


def test_the_banks_to_choose_from_go_out_when_they_change(d: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    w = d.w
    monkeypatch.setattr(maintenance, "service_session", bids_api.service_session)
    last = lambda: w.q("SELECT envelope FROM integration.outbox WHERE type = 'market.institutions' ORDER BY sequence DESC LIMIT 1")  # noqa: E731
    w.q("RESET ROLE")
    assert maintenance._publish_institutions() is True
    validate_event(last())
    mine = next(i for i in last()["data"]["institutions"] if i["institution_id"] == str(w.bank))
    assert mine == {"institution_id": str(w.bank), "name": "Test Bank", "country": "MU", "product_types": ["mortgage"]}
    assert maintenance._publish_institutions() is False, "nothing changed"
    w.q("UPDATE institution.institution SET suspended_at = now() WHERE id = %s", w.bank)
    assert maintenance._publish_institutions() is True
    assert str(w.bank) not in json.dumps(last()["data"])
