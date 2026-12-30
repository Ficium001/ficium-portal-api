"""Test requests (db/129): a bank tries its set-up without a client.

Ficium's side of a client is played here: the figures a request comes with, and the answer to the
offer. Everything between the two is the real thing. Used by the portal (api/test_requests.py)
and the bank API (api/v1/testing.py), only where TEST_REQUESTS=true.
"""
# ruff: noqa: E501  (SQL and what the reference prints read better on one line)
from __future__ import annotations

import json
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from .acceptance_effects import after_acceptance
from .autobid_rules import INTEREST_PRODUCTS
from .config import settings
from .problems import Problem

Profile = Literal["strong", "average", "weak"]
Answer = Literal["accept", "reject", "cancel"]

# What each profile is made of. Debt is a share of income: today, and the most this request adds.
_PROFILES: dict[str, dict[str, Any]] = {
    "strong": {"risk_tier": "A", "affordability_score": 88, "age": 41, "years_employed": 12, "today": 5, "after": 25,
               "employment_type": "permanent", "income_basis": "payslip_provided"},
    "average": {"risk_tier": "B", "affordability_score": 71, "age": 34, "years_employed": 5, "today": 15, "after": 38,
                "employment_type": "permanent", "income_basis": "payslip_provided"},
    "weak": {"risk_tier": "D", "affordability_score": 39, "age": 23, "years_employed": 1, "today": 30, "after": 62,
             "employment_type": "contract", "income_basis": "told"},
}
# (amount, months) when the caller names none.
_USUAL = {"mortgage": (3_000_000, 240), "leasing": (900_000, 84), "business_loan": (1_500_000, 60),
          "credit_card": (100_000, 36), "savings_plan": (600_000, 60)}
_YEARLY_RATE = 0.10     # only to give the client a believable income


class TestRequestInput(BaseModel):
    __test__ = False    # not a test class, whatever pytest makes of the name
    model_config = ConfigDict(extra="forbid")
    product_type: str = Field(min_length=1, max_length=40, description="One of your products.", examples=["personal_loan"])
    profile: Profile = Field(default="average", description="How good the client looks: `strong` is tier A, `average` B, `weak` D.", examples=["average"])
    amount: float | None = Field(default=None, gt=0, le=1e10, allow_inf_nan=False, description="What the client asks for. Left out: a usual amount.", examples=[250000])
    term_months: int | None = Field(default=None, ge=1, le=480, description="Term in months. Left out: a usual one.", examples=[60])
    joint: bool = Field(default=False, description="Two people ask together. The profile is of both: each earns part of the income.", examples=[False])
    interest_payment: Literal["quarterly", "half_yearly", "yearly", "at_maturity"] | None = Field(default=None, description="Deposits: when the client wants the interest. Left out: at maturity.", examples=["quarterly"])
    open_hours: int = Field(default=72, ge=1, le=168, description="How long you can bid on it.", examples=[72])


class TestAnswerInput(BaseModel):
    __test__ = False
    model_config = ConfigDict(extra="forbid")
    answer: Answer = Field(description="`accept`: the client takes your offer. `reject`: they take another bank's. `cancel`: they no longer want it.", examples=["accept"])


def require_available() -> None:
    if not settings.test_requests:
        raise Problem(404, "not_found", "Test requests are not available in this environment.")


def facts_for(profile: str, amount: float, term_months: int, borrows: bool) -> dict[str, Any]:
    p = _PROFILES[profile]
    out: dict[str, Any] = {
        "ficium_attested": True, "kyc_verified": True, "employment_status": "employed",
        **{k: p[k] for k in ("risk_tier", "age", "years_employed", "employment_type", "income_basis")},
        "income_verified": False}
    if not borrows:
        return {**out, "gross_monthly_income": 85000, "risk_appetite": "moderate", "investment_horizon": "3_5_years"}
    r = _YEARLY_RATE / 12
    instalment = amount * r / (1 - (1 + r) ** -term_months)
    income = round(instalment / (p["after"] - p["today"]) * 100, -2) or 100
    return {**out, "affordability_score": p["affordability_score"], "gross_monthly_income": income,
            "has_existing_loans": True, "existing_monthly_repayment": round(income * p["today"] / 100),
            "dsr_current_pct": p["today"], "dsr_post_pct": p["after"]}


def with_partner(facts: dict[str, Any]) -> dict[str, Any]:
    """The same income and debts, for two people: the first earns 60% and has the debts."""
    income = facts["gross_monthly_income"]
    first = round(income * 0.6, -2) or income
    repaid = facts.get("existing_monthly_repayment", 0)
    partner = {"kyc_verified": True, "age": facts["age"], "employment_status": "employed", "employment_type": "permanent",
               "gross_monthly_income": income - first, "income_basis": "told", "has_existing_loans": False,
               "existing_monthly_repayment": 0, "risk_tier": facts["risk_tier"]}
    joint = {k: facts[k] for k in ("gross_monthly_income", "existing_monthly_repayment", "dsr_current_pct", "dsr_post_pct") if k in facts}
    alone: dict[str, Any] = {k: round(facts[k] * income / first, 1) for k in ("dsr_current_pct", "dsr_post_pct") if k in facts}
    return {**facts, **alone, "gross_monthly_income": first, **({"existing_monthly_repayment": repaid} if repaid else {}),
            "co_applicants": [{"role": "co_applicant", "liability_type": "joint_and_several", "profile": partner}], "joint": joint}


def _partner(request_id: str) -> dict[str, str]:
    ref = request_id[:8].upper()
    return {"role": "co_applicant", "full_name": f"Test Partner {ref}", "email": f"test-{ref.lower()}-2@example.com", "phone": "+000 0000 0001",
            "address": "1 Test Street", "date_of_birth": "1991-01-01", "document_number": f"TESTP{ref}"}


def _client(request_id: str) -> dict[str, str]:
    """Nobody: the address, the number and the document cannot be anyone's."""
    ref = request_id[:8].upper()
    return {"full_name": f"Test Client {ref}", "email": f"test-{ref.lower()}@example.com", "phone": "+000 0000 0000",
            "address": "1 Test Street", "date_of_birth": "1990-01-01", "document_number": f"TEST{ref}"}


def _refusal(e: DBAPIError) -> Problem:
    words = str(getattr(e, "orig", e)).split("\n")[0]
    if words.startswith("TEST_NOT_FOUND"):
        return Problem(404, "not_found", "No test request of yours has this id.")
    if words.startswith("TEST_REFUSED: "):
        return Problem(409, "conflict", words.removeprefix("TEST_REFUSED: "))
    if "OFFER_LAPSED" in words:
        return Problem(409, "conflict", "This offer can no longer be accepted: it has lapsed.")
    if words.startswith("DEAL_TEMPLATE_MISSING"):
        return Problem(409, "conflict", "Your bank has no deal workflow for this product.")
    raise e


def by_member(claims: dict[str, Any]) -> dict[str, Any]:
    return {"actor_id": claims["sub"], "email": claims.get("email"), "role": claims.get("user_role")}


def by_key(claims: dict[str, Any]) -> dict[str, Any]:
    return {"api_key_id": claims["key_id"]}


def _audit(conn: Session, institution_id: str, action: str, request_id: str, actor: dict[str, Any], **more: Any) -> None:
    key = {"api_key_id": actor["api_key_id"]} if "api_key_id" in actor else {}
    conn.execute(text("""
        INSERT INTO audit.event (actor_id, actor_type, actor_email, actor_role, institution_id, action, resource_type, resource_id, outcome, metadata)
        VALUES (CAST(:by AS uuid), :t, :email, :role, CAST(:i AS uuid), :a, 'request', CAST(:r AS uuid), 'success', CAST(:m AS jsonb))
    """), {"by": actor.get("actor_id"), "t": "api" if key else "member", "email": actor.get("email"), "role": actor.get("role"),
           "i": institution_id, "a": action, "r": request_id, "m": json.dumps({**key, **more})})


def made_with(conn: Session, institution_id: str, key: str, body: TestRequestInput) -> str | None:
    """The request this Idempotency-Key made before. Calls of one bank take turns, as in the database."""
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('test_request:' || CAST(CAST(:i AS uuid) AS text)))"), {"i": institution_id})
    was = conn.execute(text("""
        SELECT id::text AS id, params ->> 'app_product_type' AS product, metadata ->> 'sent' AS sent FROM marketplace.request
         WHERE idempotency_key = :k AND test_for = CAST(:i AS uuid)"""), {"k": _stored(institution_id, key), "i": institution_id}).first()
    if was is None:
        return None
    if was.sent != body.model_dump_json():
        raise Problem(409, "conflict", "This Idempotency-Key was already used for a different test request.")
    return str(was.id)


def keep_key(conn: Session, institution_id: str, key: str, body: TestRequestInput, request_id: str) -> None:
    conn.execute(text("""
        UPDATE marketplace.request SET idempotency_key = :k, metadata = metadata || jsonb_build_object('sent', CAST(:s AS text))
         WHERE id = CAST(:r AS uuid)"""), {"k": _stored(institution_id, key), "s": body.model_dump_json(), "r": request_id})


def _stored(institution_id: str, key: str) -> str:
    return f"test:{institution_id}:{key}"


def create(conn: Session, institution_id: str, body: TestRequestInput, actor: dict[str, Any]) -> str:
    """The new request's id. The caller commits, then lets Autobid look at it."""
    usual_amount, usual_term = _USUAL.get(body.product_type, (500_000, 60))
    amount, months = body.amount or usual_amount, body.term_months or usual_term
    borrows = conn.execute(text(
        "SELECT pricing <> 'pays_customer' FROM catalog.product WHERE id = catalog.product_id_for_app_type(:p)"),
        {"p": body.product_type}).scalar()
    facts = facts_for(body.profile, amount, months, bool(borrows))
    if body.product_type in INTEREST_PRODUCTS:
        paid = (body.interest_payment or "at_maturity").replace("half_yearly", "half-yearly").replace("_", " ").capitalize()
        facts["investment_product_answers"] = {"interest_payment": paid}    # in the client app's own words
    try:
        rid = str(conn.execute(text("""
            SELECT marketplace.create_test_request(CAST(:i AS uuid), :p, :a, :t, :h, CAST(:f AS jsonb))
        """), {"i": institution_id, "p": body.product_type, "a": amount, "t": months, "h": body.open_hours,
               "f": json.dumps(with_partner(facts) if body.joint else facts)}).scalar_one())
    except DBAPIError as e:
        raise _refusal(e) from e
    announce(conn, rid)
    _audit(conn, institution_id, "test_request.created", rid, actor, profile=body.profile)
    return rid


def announce(conn: Session, request_id: str, only: list[str] | None = None) -> None:
    """request.new for every live bank that can bid on it: licensed for the product, and in the
    request's own market. The same rule as GET /v1/requests. A test only for its own bank, and
    never a bank the client left out. only: the banks a client let in later."""
    conn.execute(text("""
        SELECT institution.queue_webhook_event(pc.institution_id, 'request.new', jsonb_build_object(
                 'request_id', r.id, 'product_type', r.params ->> 'app_product_type', 'amount', r.amount,
                 'term_months', r.term_months, 'test', r.test_for IS NOT NULL, 'source', 'integration'))
          FROM marketplace.request r
          JOIN institution.product_config pc ON pc.product_id = r.product_id AND pc.enabled
         WHERE r.id = CAST(:r AS uuid) AND institution.is_live(pc.institution_id)
           AND (r.test_for IS NULL OR r.test_for = pc.institution_id)
           AND institution.home_market(pc.institution_id) = r.country
           AND NOT integration.kept_from(pc.institution_id, r.id)
           AND (CAST(:only AS uuid[]) IS NULL OR pc.institution_id = ANY (CAST(:only AS uuid[])))
    """), {"r": request_id, "only": only})


def answer(conn: Session, institution_id: str, request_id: uuid.UUID, how: Answer, actor: dict[str, Any]
           ) -> dict[str, Any]:
    rid = str(request_id)
    was = conn.execute(text("""
        SELECT r.cancellation_reason, r.metadata ? 'co_applicants' AS joint, b.id AS bid_id, b.status AS bid,
               (SELECT lp.id FROM marketplace.loan_pipeline lp WHERE lp.bid_id = b.id) AS loan_id
          FROM marketplace.request r LEFT JOIN marketplace.bid b ON b.request_id = r.id AND b.institution_id = r.test_for
         WHERE r.id = CAST(:r AS uuid) AND r.test_for = CAST(:i AS uuid) FOR UPDATE OF r"""), {"r": rid, "i": institution_id}).first()
    if was and (was.bid == "accepted" if how == "accept" else was.cancellation_reason == f"test: {how}"):
        return {"request_id": rid, "answer": how, "bid_id": was.bid_id, "loan_id": was.loan_id}     # sent again
    try:
        done = conn.execute(text("""
            SELECT marketplace.answer_test_request(CAST(:i AS uuid), CAST(:r AS uuid), :a, CAST(:c AS jsonb))
        """), {"i": institution_id, "r": rid, "a": how, "c": json.dumps({**_client(rid), "co_applicants": [_partner(rid)] if was and was.joint else []})}).scalar_one()
    except DBAPIError as e:
        raise _refusal(e) from e
    if how == "accept":
        after_acceptance(conn, done, rid, str(done["bid_id"]))      # what a real acceptance sets off
    _audit(conn, institution_id, f"test_request.{how}", rid, actor)
    return {"request_id": rid, "answer": how, "bid_id": done.get("bid_id"), "loan_id": done.get("pipeline_id")}
