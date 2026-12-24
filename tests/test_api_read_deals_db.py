# ruff: noqa: E501, F811 — SQL and the shared fixtures
"""A bank's system reads a won deal and its client, instead of somebody typing them in again."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from app import deps
from app.api.v1 import deals
from app.main import app
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import _license, d  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")

CLIENT = {"full_name": "Asha Ramdin", "email": "asha@client.test", "phone": "+230 5555 0101",
          "address": "1 Royal Road, Curepipe", "date_of_birth": "1988-04-12", "document_number": "R1204881234567"}


@pytest.fixture
def key(d: Flow, monkeypatch: pytest.MonkeyPatch) -> Any:
    """key("scope", ...) calls as a bank system holding those scopes."""
    from app.api import bids

    monkeypatch.setattr(deals, "_svc", bids.service_session)
    kid = str(uuid.uuid4())

    def go(*scopes: str, bank: str | None = None) -> Any:
        async def who() -> dict[str, Any]:
            return {"institution_id": bank or d.w.bank, "scopes": list(scopes), "key_id": kid, "auth_method": "api_key"}

        app.dependency_overrides[deps.api_key_claims] = who
        return d.http

    return go


def _offer(d: Flow) -> str:
    return str(d.w.place(conditions={"notes": "Life cover needed"},
                    fee_structure={"fees": [{"label": "Processing", "type": "percent", "value": 1, "when": "upfront"}]}))


def _won(d: Flow, licensed: bool = True) -> str:
    if licensed:
        _license(d)
    bid = _offer(d)
    _accept(d, bid)
    return bid


def _accept(d: Flow, bid: str) -> None:
    d.w.q("UPDATE marketplace.request SET metadata = metadata || %s::jsonb WHERE id = %s", json.dumps({"gross_monthly_income": 85000}), d.w.request)
    d.w.q("SELECT marketplace.accept_bid(%s,%s,%s,%s::jsonb)", d.w.request, bid, d.w.consumer, json.dumps(CLIENT))


def _reads(d: Flow) -> list[Any]:
    d.w.q("RESET ROLE")
    d.w.cur.execute("SELECT actor_type, resource_id::text, metadata FROM audit.event WHERE action = 'client.read' AND institution_id = %s", (d.w.bank,))
    return list(d.w.cur.fetchall())


def test_the_deal_says_everything_but_who(d: Flow, key: Any) -> None:
    bid = _won(d)
    http = key("pipeline:read")
    listed = http.get("/v1/pipeline?status=active").json()
    assert listed["total"] == 1 and listed["deals"][0]["bid_id"] == bid and listed["deals"][0]["stage_key"]
    assert http.get("/v1/pipeline?status=declined").json()["total"] == 0

    r = http.get(f"/v1/pipeline/{listed['deals'][0]['loan_id']}")
    assert r.status_code == 200, r.text
    deal = r.json()
    assert deal["conditions"] == "Life cover needed" and deal["currency"] == "MUR" and deal["deal_term_months"] == 240
    assert deal["fee_structure"]["fees"][0]["label"] == "Processing" and deal["fee_structure"]["quote"]["apr"] > 0.0875
    assert [s["position"] for s in deal["stages"]] == sorted(s["position"] for s in deal["stages"]) and deal["stages"][0]["status"] == "active"
    # What it hands back is what the other calls take.
    assert deal["stage_id"] == deal["stages"][0]["stage_id"]
    assert deal["documents"] and {x["status"] for x in deal["documents"]} == {"required"}
    assert deal["credit_decisions"] == [] and deal["booking"] is None
    for secret in CLIENT.values():
        assert secret not in r.text
    assert _reads(d) == []


@pytest.mark.parametrize("licensed", [True, False])
def test_the_client_is_read_once_they_accept_and_every_read_is_recorded(d: Flow, key: Any, licensed: bool) -> None:
    if licensed:
        _license(d)
    bid = _offer(d)
    assert key("clients:read").get(f"/v1/bids/{bid}/client").status_code == 404
    _accept(d, bid)
    r = key("clients:read").get(f"/v1/bids/{bid}/client")
    assert r.status_code == 200, r.text
    got = r.json()
    assert {k: got[k] for k in CLIENT} == CLIENT and got["facts"]["gross_monthly_income"] == 85000
    assert (got["loan_id"] is not None) is licensed         # a bank without Deals has clients too
    [(actor, about, meta)] = _reads(d)
    assert (actor, about) == ("api", bid) and meta["api_key_id"]
    assert "Asha" not in str(meta)


def test_each_scope_opens_its_own_door_and_no_other_bank(d: Flow, key: Any) -> None:
    bid = _won(d)
    loan = d.w.q("SELECT id::text FROM marketplace.loan_pipeline WHERE bid_id = %s", bid)
    for scopes in (("pipeline:read", "pipeline:write", "bids:read"), ()):
        r = key(*scopes).get(f"/v1/bids/{bid}/client")
        assert r.status_code == 403 and r.json()["error"] == "missing_scope"
    assert key("clients:read").get(f"/v1/pipeline/{loan}").status_code == 403
    other = key("clients:read", "pipeline:read", bank=str(uuid.uuid4()))
    assert other.get(f"/v1/bids/{bid}/client").status_code == 404
    assert other.get(f"/v1/pipeline/{loan}").status_code == 404
    assert other.get("/v1/pipeline").json()["deals"] == []
    assert _reads(d) == []


def test_no_record_no_answer(d: Flow, key: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    bid = _won(d)
    monkeypatch.setattr(deals, "client_ip", lambda _: "not an address")      # the audit row cannot be written
    http = key("clients:read")
    with pytest.raises(Exception, match="invalid input syntax for type inet"):
        http.get(f"/v1/bids/{bid}/client")
