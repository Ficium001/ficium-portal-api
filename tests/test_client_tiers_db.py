# ruff: noqa: E501, F811 — SQL reads better on one line; `a` is the shared fixture
"""A bank sorts clients by its own tiers (db/140), on a real database: from the rules it writes to the
offer, the approval, the report and what its own systems read."""
from __future__ import annotations

import copy
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.api import approval_engine, autobid, client_tiers, marketplace
from app.api import test_requests as test_requests_api
from app.core import autobid_engine as eng
from app.core import entitlements, member_context
from app.core.autobid_facts import build_facts
from app.core.client_tiers import FICIUM_TIERS, starter, tiers_named, unknown_tiers
from tests.test_bid_flow_db import Flow, _ws, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import _win, d  # noqa: F401
from tests.test_origination_controls_db import (  # noqa: F401
    _access,
    _approve,
    _chain,
    _ok,
    _refused,
    _rule,
    _shown,
    _to,
    a,
    o,
)

needs_db = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
URL = "/institution/client-tiers"


def _c(field: str, op: str, value: Any) -> dict[str, Any]:
    return {"field": field, "op": op, "value": value}


POLICY: dict[str, Any] = {
    "tiers": [{"code": "A", "name": "Private"}, {"code": "B", "name": "Preferred"}, {"code": "C", "name": "Mass market"}],
    "criteria": [{"products": ["mortgage"], "rules": {
        "A": [_c("gross_monthly_income", "gte", 150000), _c("dsr_post_pct", "lte", 35)],
        "B": [_c("gross_monthly_income", "gte", 60000), _c("employment_type", "in", ["permanent"])],
        "C": [_c("dsr_post_pct", "between", [0, 50])],
    }}],
}
RICH = {"gross_monthly_income": 200000, "dsr_post_pct": 30, "employment_type": "permanent", "risk_tier": "C"}


@pytest.fixture
def t(a: Flow, monkeypatch: pytest.MonkeyPatch) -> Flow:
    from app.api import bids

    for m in (client_tiers, marketplace, approval_engine, autobid, eng, test_requests_api):
        monkeypatch.setattr(m, "service_session", bids.service_session)
    monkeypatch.setattr(entitlements, "resolve_entitlement", lambda iid, module: None)     # the bank has every module
    _access(a, maker=["inst:marketplace", "inst:bids", "inst:pipeline", "inst:approvals", "inst:products", "inst:autobid"],
            checker=["inst:bid_approval", "inst:products", "inst:pipeline", "inst:approvals"])
    return a


def _says(t: Flow, **facts: Any) -> None:
    t.w.q("RESET ROLE")
    t.w.q("UPDATE marketplace.request SET metadata = %s WHERE id = %s", json.dumps(facts), t.w.request)


def _put(t: Flow, policy: Any = POLICY, who: str = "maker", **more: Any) -> Any:
    return t.as_(getattr(t.w, who)).http.put(URL, json={"policy": policy, **more})


def _live(t: Flow, policy: Any = POLICY) -> None:
    asked = _ok(_put(t, policy))
    _ok(_approve(t, "checker", asked))


def _tier(t: Flow, request: str | None = None) -> dict[str, Any]:
    t.w.q("RESET ROLE")
    return t.w.q("SELECT institution.client_tier(%s, %s)", t.w.bank, request or t.w.request)


@needs_db
def test_two_people_set_the_tiers_and_everyone_reads_them(t: Flow) -> None:
    w = t.w
    _says(t, **RICH)
    start = _ok(t.as_(w.maker).http.get(URL))
    assert start["live"] is None and start["can_change"] and start["products"] == ["mortgage"]
    assert _tier(t)["source"] == "ficium" and _tier(t)["code"] == "C"

    seen = _ok(t.http.post(URL + "/preview", json={"policy": POLICY}))
    assert seen["requests_checked"] == 1 and [x["count"] for x in seen["tiers"]] == [1, 0, 0] and seen["unclassified"] == 0
    assert seen["sample"][0]["was"]["code"] == "C" and seen["sample"][0]["now"]["name"] == "Private"

    asked = _ok(_put(t, reason="Our credit policy"))
    assert asked["pending"] and _tier(t)["source"] == "ficium", "nothing moves before the second person"
    _refused(_put(t), 409, "already waits")
    assert _ok(t.http.get(URL))["pending"]["reason"] == "Our credit policy"
    shown = _shown(t, asked)
    assert shown["Client tiers"] == ("Ficium's tier, A to D", "Your own")
    assert shown["Tier A"] == (None, "Private. Home loan: Monthly income at least 150,000; Share of income for repayments, with this loan at most 35%")
    assert shown["Tier B"][1].endswith("Type of contract: permanent") and shown["Tier C"][1].endswith("from 0% to 50%")
    assert shown["What it does"][1].startswith("Of 1 requests in the last 90 days: Private 1, Preferred 0, Mass market 0, in no tier 0.")
    assert _approve(t, "maker", asked).status_code >= 400, "never your own change"
    _ok(_approve(t, "checker", asked))

    tier = _tier(t)
    assert (tier["source"], tier["code"], tier["name"], tier["version_no"]) == ("bank", "A", "Private", 1)
    row = next(r for r in _ok(t.as_(w.maker).http.get("/marketplace/requests")) if str(r["id"]) == w.request)
    assert row["client_tier"]["name"] == "Private" and "facts" not in row["client_tier"] and row["ficium_risk_tier"] is None
    assert _ws(t, w.maker)["to_price"][0]["client_tier"]["code"] == "A"
    history = _ok(t.http.get(URL + "/history"))
    assert [(h["version_no"], h["is_live"], h["reason"]) for h in history] == [(1, True, "Our credit policy")]


@needs_db
def test_why_a_client_is_not_in_a_better_tier(t: Flow) -> None:
    _live(t)
    _says(t, gross_monthly_income="85,000", employment_type="permanent", dsr_post_pct="42%")
    tier = _tier(t)
    assert tier["code"] == "B" and [m["code"] for m in tier["missed"]] == ["A"]
    assert [(c["field"], c["actual"]) for c in tier["missed"][0]["failed"]] == [("gross_monthly_income", 85000), ("dsr_post_pct", 42)]
    assert [c["field"] for c in tier["met"]] == ["gross_monthly_income", "employment_type"]
    _says(t, dsr_post_pct=80)
    tier = _tier(t)
    assert tier["covered"] and tier["code"] is None and len(tier["missed"]) == 3
    assert tier["missed"][0]["failed"][0]["actual"] is None, "not known never counts as met"


@needs_db
def test_an_offer_keeps_the_tier_it_was_made_under(t: Flow) -> None:
    w = t.w
    _live(t)
    _says(t, **RICH)
    pid = _win(t)
    w.q("RESET ROLE")
    bid = w.q("SELECT bid_id FROM marketplace.loan_pipeline WHERE id = %s", pid)
    kept = lambda: w.q("SELECT code, name, version_no, source FROM marketplace.bid_tier WHERE bid_id = %s", bid)  # noqa: E731
    assert kept() == ("A", "Private", 1, "bank")
    # The bank renames and tightens; the client's figures change too.
    later = copy.deepcopy(POLICY)
    later["tiers"][0]["name"] = "Black"
    later["criteria"][0]["rules"]["A"][0]["value"] = 900000
    _live(t, later)
    assert _tier(t)["code"] == "B" and kept() == ("A", "Private", 1, "bank")
    from app.core.deal_report import _client, read

    with client_tiers.service_session() as svc:
        lines = dict(_client(read(svc, w.bank, str(pid)).deal).facts)
    assert lines["Client tier"] == "Private (A, version 1)"


@needs_db
def test_credit_approval_reads_the_same_tiers(t: Flow) -> None:
    w = t.w
    _live(t)
    _says(t, dsr_post_pct=90)       # in none of the bank's tiers
    w.q("UPDATE institution.pipeline_stage_def SET decision_source = 'internal'")
    w.q("UPDATE institution.member SET member_role = 'checker' WHERE id = %s", w.checker)
    _rule(t, 10, '{"risk_tiers": ["C"]}', _chain(t, "Weakest"))
    _rule(t, 9999, "{}", _chain(t, "Everything else"))
    pid = _win(t)
    credit = _to(t, pid, "board_approval")
    _ok(t.as_(w.maker).http.post(f"/pipelines/{pid}/stages/{credit['id']}/advance", json={}))
    chain, seen = w.q("SELECT t.name, i.entity_snapshot FROM institution.approval_instance i "
                      "JOIN institution.approval_template t ON t.id = i.template_id WHERE i.entity_id = %s", pid)
    assert chain == "Weakest" and seen["risk_tier"] is None, "a client in no tier goes the careful way"
    rule = {"entity_type": "facility", "priority": 11, "conditions": {"risk_tiers": ["D"]}, "template_id": str(uuid.uuid4())}
    _refused(t.as_(w.maker).http.post("/approval-engine/doa-rules", json=rule), 422, "Your bank has no tier D. Its tiers are A, B, C.")


def _offer_rule(t: Flow, action: dict[str, Any], predicate: Any = None, name: str = "Homes") -> None:
    w = t.w
    w.q("RESET ROLE")
    rule = w.q("INSERT INTO autobid.rule (institution_id, name, status, created_by) VALUES (%s, %s, 'active', %s) RETURNING id", w.bank, name, w.maker)
    version = w.q("INSERT INTO autobid.rule_version (rule_id, institution_id, version_no, predicate, action, guardrails, submitted_by, approved_by, approved_at) "
                  "VALUES (%s, %s, 1, %s, %s, %s, %s, %s, now()) RETURNING id", rule, w.bank, json.dumps(predicate or _c("amount", "gte", 1)), json.dumps(action),
                  json.dumps({"max_bids_per_day": 10, "max_amount_per_day": 1e9}), w.maker, w.checker)
    w.q("UPDATE autobid.rule SET current_version_id = %s, live_version_id = %s WHERE id = %s", version, version, rule)


def _run(t: Flow) -> eng.Outcome:
    with eng.service_session() as s:
        req = eng.load_request(s, t.w.request)
    assert req
    return eng.decide_for_bank(
        {"institution_id": t.w.bank, "decision_mode": "rules", "approval_mode": "pre_approved", "version": 1,
         "max_bids_per_day": 10, "max_amount_per_day": 1e9, "changed_by": t.w.maker}, req, datetime.now(UTC))


GRID = {"grid": {"amount_bands": [0], "term_bands": [0], "rates": {"A": [[5.5]], "B": [[6.5]], "C": [[8]]}},
        "rate_type": "fixed", "amount": {"mode": "requested"}, "term": {"mode": "requested"}, "rate_valid_days": 14}


@needs_db
def test_automatic_offers_price_by_the_banks_own_tiers(t: Flow) -> None:
    _live(t)
    _offer_rule(t, GRID)
    _says(t, **RICH)        # Ficium says C, the bank says A
    o = _run(t)
    assert o.outcome == "bid_placed" and o.detail["rate_pct"] == 5.5 and o.detail["client_tier"]["name"] == "Private"
    assert t.w.q("SELECT code FROM marketplace.bid_tier WHERE bid_id = %s", o.bid_id) == "A"


@needs_db
def test_a_client_in_no_tier_is_left_to_a_person(t: Flow) -> None:
    _live(t)
    # This rule names no tier, so without the check it would bid on anyone.
    _offer_rule(t, {**{k: v for k, v in GRID.items() if k != "grid"}, "rate_pct": 7})
    _says(t, dsr_post_pct=90, risk_tier="A")
    o = _run(t)
    assert o.outcome == "no_match" and "a person decides" in o.detail["reason"]
    seen = _ok(t.as_(t.w.maker).http.post("/v1/autobid/rules/preview", json={"predicate": _c("product", "eq", "mortgage"), "action": {**GRID, "grid": GRID["grid"]}, "days": 90}))
    assert seen["would_bid"] == 0, "the preview does as the engine does"


@needs_db
def test_rules_can_only_name_tiers_the_bank_has(t: Flow) -> None:
    _live(t)
    vocabulary = _ok(t.as_(t.w.maker).http.get("/v1/autobid/config"))["vocabulary"]
    assert vocabulary["risk_tiers"] == ["A", "B", "C"] and vocabulary["tier_names"]["B"] == "Preferred"
    grid = {**GRID, "grid": {**GRID["grid"], "rates": {**GRID["grid"]["rates"], "D": [[9]]}}}
    r = t.http.post("/v1/autobid/rules/preview", json={"predicate": _c("product", "eq", "mortgage"), "action": grid, "days": 90})
    _refused(r, 422, "Your bank has no tier D.")


@needs_db
def test_the_approver_is_told_which_rules_change(t: Flow) -> None:
    _offer_rule(t, {**GRID, "grid": {**GRID["grid"], "rates": {"A": [[5]], "D": [[9]]}}}, name="Home loan grid")
    _rule(t, 10, '{"risk_tiers": ["A"]}', _chain(t, "Light check"))
    does = _shown(t, _ok(_put(t)))["What it does"][1]
    assert "Automatic offer rules that name tiers and will read these: Home loan grid." in does
    assert "Credit approval rules that name tiers and will read these: #10 Light check." in does
    assert "Home loan grid names tier D, which will no longer exist." in does


@needs_db
def test_back_to_ficiums_tier_and_what_is_refused(t: Flow) -> None:
    _refused(_put(t, None), 409, "already use Ficium's tier")
    _live(t)
    _refused(_put(t), 409, "Nothing changed")
    asked = _ok(_put(t, None))
    assert _shown(t, asked)["Client tiers"] == ("Your own", "Ficium's tier, A to D")
    _ok(_approve(t, "checker", asked))
    _says(t, risk_tier="B")
    assert _tier(t)["source"] == "ficium" and _tier(t)["code"] == "B"
    assert _ok(t.as_(t.w.maker).http.get(URL))["live"] is None
    t.w.q("UPDATE institution.member SET is_primary_admin = false WHERE id = %s", t.w.outsider)
    assert _put(t, who="outsider").status_code == 403


@needs_db
@pytest.mark.parametrize(("change", "why"), [
    (lambda p: p["tiers"][1].update(name="private"), "same name"),
    (lambda p: p["tiers"][1].update(name=" "), "name of up to 40"),
    (lambda p: p["tiers"].reverse(), "lettered A, B, C"),
    (lambda p: p["criteria"][0].update(products=["fixed_deposit"]), "loans, cards and overdrafts"),
    (lambda p: p["criteria"].append(p["criteria"][0]), "in two sets of rules"),
    (lambda p: p["criteria"][0]["rules"].update(D=[]), "no tier D"),
    (lambda p: p["criteria"][0]["rules"].update(A=[]), "Only the last tier can take everyone else"),
    (lambda p: p["criteria"][0].update(rules={}), "at least one tier"),
    (lambda p: p["criteria"][0]["rules"]["A"].append(_c("age", "gte", 30)), "unknown condition"),
    (lambda p: p["criteria"][0]["rules"]["A"].append(_c("ltv_pct", "gte", "80")), "enter a number"),
    (lambda p: p["criteria"][0]["rules"]["A"].append(_c("ltv_pct", "between", [90, 80])), "lower one"),
    (lambda p: p["criteria"][0]["rules"]["A"].append(_c("kyc_verified", "eq", "yes")), "choose yes or no"),
    (lambda p: p["criteria"][0]["rules"]["A"].append(_c("employment_status", "in", ["astronaut"])), "choose from the list"),
    (lambda p: p["criteria"][0]["rules"]["A"].append({"field": "ltv_pct", "op": "gte"}), "enter a number"),
    (lambda p: p["criteria"][0]["rules"].update(A="all"), "up to 12 conditions"),
])
def test_a_policy_that_cannot_work_is_refused_in_words(t: Flow, change: Any, why: str) -> None:
    p = copy.deepcopy(POLICY)
    change(p)
    _refused(_put(t, p), 422, why)


@needs_db
def test_the_approval_checks_again(t: Flow) -> None:
    """Whatever was sent to governance.submit directly is checked when it takes effect."""
    w = t.w
    w.as_member(w.maker)
    w.q("SET LOCAL ROLE authenticated")
    action = w.q("SELECT institution.submit_for_approval('product.client_tiers_set', 'client_tiers', NULL, %s)", json.dumps({"policy": {"tiers": []}}))
    w.q("RESET ROLE")
    _refused(_approve(t, "checker", {"action_id": str(action)}), 409, "tiers and their criteria")


@needs_db
def test_another_bank_reads_nothing(t: Flow) -> None:
    _live(t)
    _says(t, **RICH)
    _win(t)
    with t.role("authenticated", {"sub": str(uuid.uuid4()), "institution_id": str(uuid.uuid4()), "role": "authenticated"}) as s:
        for table in ("institution.client_tiers", "marketplace.bid_tier"):
            assert s.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0
    for sql in ("SELECT institution.client_tier(gen_random_uuid(), gen_random_uuid())",
                "UPDATE institution.client_tiers SET is_live = false", "DELETE FROM marketplace.bid_tier"):
        with pytest.raises(DBAPIError, match="permission denied"):
            with t.role("authenticated", member_context.member_claims({"sub": t.w.uid[t.w.maker]})) as s:
                s.execute(text(sql))
    assert t.w.q("SELECT count(*) FROM marketplace.bid_tier WHERE institution_id = %s", t.w.bank) == 1


FACT_ROWS: list[tuple[dict[str, Any], dict[str, Any]]] = [
    ({"gross_monthly_income": "85,000", "kyc_verified": "yes", "years_employed": 2.5, "employment_status": " employed "}, {"ltv_pct": "80%"}),
    ({"gross_monthly_income": "about 5", "kyc_verified": "maybe", "has_existing_loans": "no", "dsr_post_pct": None}, {"ltv_pct": True}),
    ({"has_existing_loans": False, "income_currency": "", "net_worth_band": "> 5M", "existing_monthly_repayment": 0}, {"collateral_type": "land"}),
]


@needs_db
@pytest.mark.parametrize(("metadata", "params"), FACT_ROWS)
def test_tiers_and_automatic_offers_read_the_same_facts(f: Flow, metadata: dict[str, Any], params: dict[str, Any]) -> None:
    ours = f.w.q("SELECT institution.client_tier_facts(%s, %s)", json.dumps(metadata), json.dumps(params))
    names = {x["field"] for x in f.w.q("SELECT institution.client_tier_fields()")}
    theirs = {k: v for k, v in build_facts({"metadata": metadata, "params": params}).items() if k in names}
    assert ours == theirs


@needs_db
@pytest.mark.parametrize("sold", [["mortgage", "personal_loan", "credit_card", "fixed_deposit"], ["overdraft"], []])
def test_the_starting_point_is_usable(f: Flow, sold: list[str]) -> None:
    doc = starter(sold)
    assert f.w.q("SELECT institution.client_tiers_problem(%s)", json.dumps(doc)) is None
    good = {"kyc_verified": True, "dsr_post_pct": 20, "dsr_current_pct": 10, "years_employed": 9, "income_basis": "payslip_provided", "ltv_pct": 60}
    for g in doc["criteria"]:
        for p in g["products"]:
            place = lambda facts: f.w.q("SELECT institution.classify_client(%s, %s, %s) ->> 'code'", json.dumps(doc), p, json.dumps(facts))  # noqa: B023, E731
            assert place(good) == "A" and place({**good, "income_basis": "told"}) == "B" and place({}) is None


def test_the_tiers_a_rule_names() -> None:
    predicate = {"all": [_c("amount", "gte", 1), {"not": _c("risk_tier", "in", ["D", "E"])}, {"any": [_c("risk_tier", "lte", "B")]}]}
    assert tiers_named(predicate, GRID) == {"A", "B", "C", "D", "E"}
    assert tiers_named(_c("amount", "gte", 1), {"rate_by_tier": {"A": 5}}) == {"A"}
    assert tiers_named(_c("amount", "gte", 1), {"grid": {"rates": {"ANY": [[5]]}}}) == set()
    assert unknown_tiers(FICIUM_TIERS, {"A", "D"}) is None
    assert unknown_tiers(FICIUM_TIERS, {"E"}) == "Your bank has no tier E. Its tiers are A, B, C, D."


@needs_db
def test_the_preview_reads_only_what_the_person_can_see(t: Flow) -> None:
    """The figures come from a service session; which requests count is still decided for the person."""
    rule = {"predicate": _c("product", "eq", "mortgage"), "action": {**{k: v for k, v in GRID.items() if k != "grid"}, "rate_pct": 7}, "days": 90}
    t.w.q("INSERT INTO institution.product_config (institution_id, product_id, enabled) VALUES (%s, %s, true) ON CONFLICT DO NOTHING", t.w.bank, t.w.product)
    http = t.as_(t.w.maker).http
    assert _ok(http.post("/v1/autobid/rules/preview", json=rule))["would_bid"] == 1
    t.w.q("RESET ROLE")
    t.w.q("UPDATE marketplace.request SET country = 'IN', currency = 'INR' WHERE id = %s", t.w.request)    # another market
    assert _ok(http.post("/v1/autobid/rules/preview", json=rule))["requests_checked"] == 0
    assert _ok(http.post(URL + "/preview", json={"policy": POLICY}))["requests_checked"] == 0
