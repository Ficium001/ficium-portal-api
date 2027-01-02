"""Autobid engine pieces that need no database: facts, the bank decision contract,
engine helpers, and the per-bank setting validation."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from app.api.autobid import _DEFAULTS, validate_config
from app.core import autobid_decision, sealed
from app.core.autobid_decision import parse_answer, sign
from app.core.autobid_engine import active_rules, caps_allow, pick_rule
from app.core.autobid_facts import build_facts, request_object

ROW: dict[str, Any] = {
    "id": "11111111-1111-4111-8111-111111111111",
    "product_type": "personal_loan",
    "amount": Decimal("500000.00"),
    "term_months": 60,
    "currency": "MUR",
    "status": "bidding",
    "bid_window_closes_at": datetime(2026, 12, 1, tzinfo=UTC),
    "created_at": datetime(2026, 11, 26, tzinfo=UTC),
    "allocation_mode": None,
    "ficium_risk_tier": None,
    "ficium_score": None,
    "params": {"collateral_type": "none", "ltv_pct": "0"},
    "metadata": {
        "risk_tier": "b",
        "risk_score": "71",
        "kyc_verified": True,
        "income_verified": "true",
        "gross_monthly_income": "85,000",
        "dsr_post_pct": "32%",
        "age": 38,
        "employment_status": "employed",
        "employer": "MUST NOT LEAK",
        "years_employed": "x",
    },
    "consumer_id": "22222222-2222-4222-8222-222222222222",
}


# ── facts ───────────────────────────────────────────────────────────────────


def test_facts_are_coerced_and_minimal() -> None:
    f = build_facts(ROW)
    assert (
        f["product"] == "personal_loan" and f["amount"] == 500000 and isinstance(f["amount"], int)
    )
    assert f["risk_tier"] == "B" and f["ficium_score"] == 71
    assert (
        f["income_verified"] is True
        and f["gross_monthly_income"] == 85000
        and f["dsr_post_pct"] == 32
    )
    assert "years_employed" not in f  # unreadable value left out, never guessed
    assert "employer" not in f


def test_request_object_never_carries_borrower_ids() -> None:
    body = json.dumps(request_object(ROW), default=str)
    assert "22222222" not in body and "MUST NOT LEAK" not in body
    assert request_object(ROW)["status"] == "open"


# ── the bank's decision engine ──────────────────────────────────────────────


def test_signature_is_hmac_over_timestamp_and_body() -> None:
    body = b'{"a":1}'
    sig = sign("s3cret", 1700000000, body)
    t, v1 = sig.split(",")
    expected = hmac.new(b"s3cret", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert t == "t=1700000000" and v1 == f"v1={expected}"


BID = {"decision": "bid", "rate_pct": 9, "amount": 1, "term_months": 12, "fees": []}


def test_parse_bid_and_decline() -> None:
    a = parse_answer(
        {
            "decision": "bid",
            "rate_pct": 10.5,
            "amount": 400000,
            "term_months": 48,
            "fees": [],
            "reference": "LOS-9",
        },
        500000,
    )
    assert (
        a.decision == "bid"
        and a.rate_type == "fixed"
        and a.rate_valid_days == 14
        and a.reference == "LOS-9"
    )
    d = parse_answer({"decision": "decline", "reason_code": "POLICY_DTI"}, 500000)
    assert d.decision == "decline" and d.reason == "POLICY_DTI"


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"decision": "maybe"},
        {**BID, "rate_pct": 0},
        {**BID, "amount": 600000},  # more than asked
        {**BID, "term_months": 481},
        {**BID, "rate_type": "tracker"},
        {**BID, "rate_valid_days": 0},
        {k: v for k, v in BID.items() if k != "fees"},  # says nothing about fees
        {**BID, "fees": [{"label": "Fee", "type": "percent", "value": 1, "when": "monthly"}]},
        {**BID, "fees": [{"label": "Processing", "value": 1}]},
        {**BID, "late_charges": ""},
        {**BID, "reference_rate": {"code": "PLR"}},
    ],
)
def test_bad_answers_are_unavailable(payload: Any) -> None:
    a = parse_answer(payload, 500000)
    assert a.decision == "unavailable" and a.reason


def test_an_answer_carries_every_term() -> None:
    a = parse_answer(
        {
            **BID,
            "fees": [{"label": "Processing", "type": "percent", "value": 1}],
            "late_charges": "2% a year",
            "reference_rate": {"code": "PLR", "margin_pct": 1.5},
        },
        500000,
    )
    assert a.decision == "bid" and a.late_charges == "2% a year"
    assert a.fees == [{"label": "Processing", "type": "percent", "value": 1.0, "when": "upfront"}]
    assert a.reference_rate == {"code": "PLR", "margin_pct": 1.5}


def test_ask_refuses_private_address_without_calling(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **k: called.append("x"))
    a = autobid_decision.ask(
        "https://127.0.0.1/decide", "s", 1000, "iid", request_object(ROW), None
    )
    assert a.decision == "unavailable" and "address refused" in (a.reason or "") and not called


def test_ask_signs_and_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(autobid_decision, "validate_webhook_url", lambda url: None)

    def fake_post(
        self: httpx.Client, url: str, content: bytes, headers: dict[str, str]
    ) -> httpx.Response:
        seen.update(url=url, body=content, headers=headers)
        return httpx.Response(
            200,
            json={**BID, "rate_pct": 9.5, "amount": 450000, "term_months": 60},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    a = autobid_decision.ask(
        "https://engine.bank.example/decide",
        sealed.seal("k", sealed.engine_owner("iid")),
        2000,
        "iid",
        request_object(ROW),
        None,
        decision_id="d-1",
    )
    assert a.decision == "bid" and a.amount == 450000 and a.status_code == 200
    h = seen["headers"]
    assert h["Ficium-Decision-Id"] == "d-1" and h["Ficium-Event"] == "autobid.decision_request"
    ts = int(h["Ficium-Signature"].split(",")[0][2:])
    assert h["Ficium-Signature"] == sign("k", ts, seen["body"])
    sent = json.loads(seen["body"])
    assert (
        sent["contract"] == "autobid.decision.v1" and sent["request"]["facts"]["amount"] == 500000
    )


def _ask() -> autobid_decision.EngineAnswer:
    secret = sealed.seal("k", sealed.engine_owner("i"))
    return autobid_decision.ask("https://e.example", secret, 1000, "i", request_object(ROW), None)


def test_ask_non_2xx_and_timeouts_are_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autobid_decision, "validate_webhook_url", lambda url: None)
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda self, url, **k: httpx.Response(503, request=httpx.Request("POST", url)),
    )
    assert (
        _ask().reason
        == "HTTP 503"
    )

    def boom(self: httpx.Client, url: str, **k: Any) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(httpx.Client, "post", boom)
    a = _ask()
    assert a.decision == "unavailable" and "ReadTimeout" in (a.reason or "")


# ── engine helpers ──────────────────────────────────────────────────────────


def test_expired_rules_are_dropped() -> None:
    now = datetime(2026, 11, 26, 12, tzinfo=UTC)
    rows = [
        {"guardrails": {"expires_at": "2026-11-25"}},
        {"guardrails": {"expires_at": "2026-12-01T00:00:00+00:00"}},
        {"guardrails": {}},
        {"guardrails": {"expires_at": "nonsense"}},
    ]
    assert len(active_rules(rows, now)) == 2


def test_pick_rule_uses_priority() -> None:
    t = datetime(2026, 11, 1, tzinfo=UTC)
    rows = [
        {
            "rule_id": "r1",
            "rule_version_id": "v1",
            "priority": 50,
            "approved_at": t,
            "predicate": {"field": "product", "op": "eq", "value": "personal_loan"},
        },
        {
            "rule_id": "r2",
            "rule_version_id": "v2",
            "priority": 10,
            "approved_at": t + timedelta(days=1),
            "predicate": {"field": "product", "op": "in", "value": ["personal_loan", "mortgage"]},
        },
    ]
    assert pick_rule(rows, build_facts(ROW))["rule_id"] == "r2"  # type: ignore[index]


def test_caps() -> None:
    assert caps_allow(0, 0, 100, 1, 1000) is None
    assert "bid limit" in (caps_allow(1, 0, 100, 1, 1000) or "")
    assert "amount limit" in (caps_allow(0, 950, 100, 5, 1000) or "")


# ── per-bank setting validation ─────────────────────────────────────────────


def _cfg(**kw: Any) -> dict[str, Any]:
    return {**_DEFAULTS, **kw}


def test_rules_mode_needs_no_engine() -> None:
    validate_config(_cfg(enabled=True))


@pytest.mark.parametrize(
    "kw,msg",
    [
        ({"decision_mode": "external"}, "decision engine"),
        ({"engine_failure_mode": "use_rule"}, "rules_then_external"),
        ({"approval_mode": "auto"}, "approval_mode"),
        ({"max_bids_per_day": 0}, "max_bids_per_day"),
        ({"max_amount_per_day": -1}, "max_amount_per_day"),
        ({"product_codes": ["personal_unsecured"]}, "product_codes"),
        ({"product_codes": []}, "product_codes"),
        ({"engine_timeout_ms": 20000}, "engine_timeout_ms"),
        (
            {"decision_mode": "external", "engine_url": "http://bank.example/decide"},
            "engine_url refused",
        ),
        (
            {"decision_mode": "external", "engine_url": "https://10.0.0.5/decide"},
            "engine_url refused",
        ),
    ],
)
def test_bad_configs(kw: dict[str, Any], msg: str) -> None:
    with pytest.raises(HTTPException) as e:
        validate_config(_cfg(**kw))
    assert msg in str(e.value.detail)


# ── Auto-bids store the rate as a fraction, like every other bid ────────────────

def test_pre_approved_auto_bid_sends_rate_as_fraction(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager

    from app.core import autobid_engine as eng
    from app.core.autobid_rules import PricedBid
    from app.core.bidding import BidResult

    sent: dict[str, Any] = {}

    @contextmanager
    def fake_session() -> Any:
        class _Conn:
            def commit(self) -> None: ...
            def rollback(self) -> None: ...
            def execute(self, *a: Any, **k: Any) -> Any:
                raise AssertionError("unexpected query")

        yield _Conn()

    def fake_place_bid(conn: Any, bid: Any) -> BidResult:
        sent["rate"], sent["via"] = bid.rate, bid.submitted_via
        return BidResult(id="bid-1", status="submitted", submitted_at=None)

    monkeypatch.setattr(eng, "service_session", fake_session)
    monkeypatch.setattr(eng, "_lock_exposure", lambda conn, iid: (0, 0.0))
    monkeypatch.setattr(eng, "_log", lambda conn, rid, o: None)
    monkeypatch.setattr(eng, "_bump_exposure", lambda *a, **k: None)
    monkeypatch.setattr(eng, "record_usage", lambda *a, **k: None)
    monkeypatch.setattr(eng, "place_bid", fake_place_bid)
    cfg = {"institution_id": "inst-1", "max_bids_per_day": 10, "max_amount_per_day": 1e9,
           "approval_mode": "pre_approved"}
    priced = PricedBid(rate_pct=11.9, rate_type="fixed", amount=100000.0, term_months=60,
                       rate_valid_days=14, conditions=None)
    o = eng._act(cfg, "req-1", priced, {"name": "r"}, {}, {})
    assert o.outcome == "bid_placed"
    assert sent == {"rate": pytest.approx(0.119), "via": "autobid"}


# ── rate grids and reference rates in the engine (db/108) ──────────────────


def _decide_with(monkeypatch: pytest.MonkeyPatch, action: dict[str, Any],
                 refs: dict[str, float]) -> Any:
    from contextlib import contextmanager

    from app.core import autobid_engine as eng

    rule = {"rule_id": "r1", "name": "grid", "priority": 1, "rule_version_id": "v1",
            "version_no": 1, "approved_at": datetime(2026, 12, 1, tzinfo=UTC),
            "submitted_by": None,
            "predicate": {"field": "product", "op": "eq", "value": "personal_loan"},
            "action": action,
            "guardrails": {"max_bids_per_day": 10, "max_amount_per_day": 1e9}}

    @contextmanager
    def fake_session() -> Any:
        class _Res:
            def mappings(self) -> Any:
                return self

            def all(self) -> list[dict[str, Any]]:
                return [rule]

        class _Conn:
            def execute(self, *a: Any, **k: Any) -> Any:
                return _Res()

        yield _Conn()

    acted: dict[str, Any] = {}

    def fake_act(cfg: Any, rid: Any, priced: Any, rule: Any, ids: Any, detail: Any,
                 test: bool) -> Any:
        acted["priced"], acted["detail"] = priced, detail
        return eng.Outcome(str(cfg["institution_id"]), "bid_placed", detail=detail)

    monkeypatch.setattr(eng, "service_session", fake_session)
    monkeypatch.setattr(eng, "for_bank", lambda conn, iid, rows: [
        {**r, "client_tier": None, "department": None} for r in rows])
    monkeypatch.setattr(eng, "_can_bid", lambda conn, iid: (True, []))
    monkeypatch.setattr(eng, "reference_rates", lambda conn, iid: refs)
    monkeypatch.setattr(eng, "bank_limits", lambda conn, iid, products: {})
    monkeypatch.setattr(eng, "_rule_usage_today", lambda conn, iid, rid: (0, 0.0))
    monkeypatch.setattr(eng, "_act", fake_act)
    cfg = {"institution_id": "inst-1", "decision_mode": "rules", "approval_mode": "pre_approved",
           "version": 1}
    req = {**ROW, "metadata": {**ROW["metadata"], "risk_tier": "B"}}
    return eng.decide_for_bank(cfg, req, datetime(2026, 12, 2, tzinfo=UTC)), acted


GRID = {
    "grid": {"amount_bands": [0, 1_000_000], "term_bands": [0, 48],
             "rates": {"B": [[1.5, None], [1.0, 1.25]]}},
    "reference": {"code": "PLR"},
    "rate_type": "fixed", "amount": {"mode": "requested"}, "term": {"mode": "requested"},
    "rate_valid_days": 14,
}


def test_engine_logs_grid_decline_as_its_own_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    # 500k over 60 months, tier B -> band (0, 48+) -> empty cell
    o, acted = _decide_with(monkeypatch, GRID, {"PLR": 7.0})
    assert o.outcome == "declined_by_rule" and not acted
    assert o.detail["pricing"]["term_band"] == "48+ months"


def test_engine_prices_reference_plus_margin_and_records_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    g = json.loads(json.dumps(GRID))
    g["grid"]["rates"]["B"][0][1] = 2.0
    o, acted = _decide_with(monkeypatch, g, {"PLR": 7.0})
    assert o.outcome == "bid_placed"
    assert acted["priced"].rate_pct == 9.0
    why = acted["detail"]["pricing"]
    assert why["reference_code"] == "PLR" and why["margin_pct"] == 2.0 and why["rate_pct"] == 9.0


def test_engine_without_reference_rate_is_an_error_not_a_bid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    g = json.loads(json.dumps(GRID))
    g["grid"]["rates"]["B"][0][1] = 2.0
    o, acted = _decide_with(monkeypatch, g, {})
    assert o.outcome == "error" and not acted
    assert "PLR" in o.detail["reason"]
