# ruff: noqa: E501, F811 — SQL reads better on one line; `f` is the shared fixture
"""Who vouches for a client's income (db/134): never "checked" because the identity was."""
from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from app.core.autobid_facts import build_facts
from app.core.autobid_rules import matches, validate_predicate
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


def ingest(f: Flow, phase1: dict[str, Any]) -> dict[str, Any]:
    rid = str(uuid.uuid4())
    f.w.q("RESET ROLE")
    f.w.q("""SELECT marketplace.ingest_request(%s, %s, 'mortgage', 1500000, 240, NULL, now() + interval '3 days', 'open', now(), %s::jsonb)""",
          rid, str(uuid.uuid4()), json.dumps(phase1))
    return dict(f.w.q("SELECT metadata FROM marketplace.request WHERE id = %s", rid))


def test_an_old_side_cannot_say_the_income_was_checked(f: Flow) -> None:
    got = ingest(f, {"kyc_verified": True, "income_verified": True, "gross_monthly_income": 45000})
    assert got["kyc_verified"] is True
    assert "income_verified" not in got


def test_the_new_labels_reach_rules_and_the_api(f: Flow) -> None:
    got = ingest(f, {"kyc_verified": True, "income_verified": False, "income_basis": "told",
                     "gross_monthly_income": 45000, "dsr_post_pct": 32.3, "dsr_example_rate": 0.09})
    assert (got["income_verified"], got["income_basis"], got["dsr_example_rate"]) == (False, "told", 0.09)
    facts = build_facts({"metadata": got, "params": {}})
    assert facts["income_basis"] == "told"
    rule = {"field": "income_basis", "op": "in", "value": ["payslip_provided", "checked"]}
    validate_predicate({"all": [{"field": "product", "op": "eq", "value": "mortgage"}, rule]})
    assert not matches(rule, facts)
    assert matches(rule, {**facts, "income_basis": "checked"})


def test_the_currency_of_the_pay_reaches_rules(f: Flow) -> None:
    got = ingest(f, {"gross_monthly_income": 202800, "income_currency": "EUR", "income_amount": 4000, "income_basis": "told"})
    assert (got["income_currency"], got["income_amount"], got["gross_monthly_income"]) == ("EUR", 4000, 202800)
    rule = {"field": "income_currency", "op": "eq", "value": "MUR"}
    validate_predicate({"all": [{"field": "product", "op": "eq", "value": "mortgage"}, rule]})
    facts = build_facts({"metadata": got, "params": {}})
    assert not matches(rule, facts)
    assert matches({**rule, "value": "EUR"}, facts)
    # The copy kept for comparison is made the same way.
    assert "income_currency" in f.w.q("SELECT pg_get_viewdef('integration.v_request_parity'::regclass)")
