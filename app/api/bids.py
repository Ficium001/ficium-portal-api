"""Bids: one workspace from pricing a request to winning or losing it.

GET  /marketplace/workspace           every stage, sorted, with counts and the bank's market
GET  /marketplace/workspace/history   older won / lost offers, paged
POST /marketplace/quote               what the client would pay, and anything that stops the offer
POST /marketplace/bids                make an offer
POST /marketplace/bids/{id}/improve   better terms, before the window closes
GET  /marketplace/bids/{id}           one offer with every version and who did what
POST /marketplace/bids/{id}/answer    yes or no to a client who accepted it

The rules (licence, limits, market, fees, APR, one improvement, ...) live in the database
(db/111), so the portal, the API and Autobid cannot differ. This module reads, submits
through governance, and turns a refusal into plain words.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core.answers import AnswerBody, record_answer
from ..core.bidding import refusal
from ..core.counter_offer import eligible, repayment_share
from ..core.db import service_session
from ..core.departments import for_bank
from ..core.fees import FeeStructure
from ..core.live import require_live
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import OFFERS, current_claims, require_permission, tenant_conn

router = APIRouter(prefix="/marketplace", tags=["bids"])
_READS = [Depends(require_permission(*OFFERS))]

PAGE = 25


# ── Input ────────────────────────────────────────────────────────────────────


class Split(BaseModel):
    product_type: str = Field(max_length=40)
    amount_offered: float = Field(gt=0)
    rate: float | None = Field(default=None, ge=0, le=1)
    term_months: int | None = Field(default=None, gt=0, le=600)


def stored_conditions(**given: str | None) -> dict[str, str]:
    """What bid.conditions keeps: the words given, and nothing for the ones left empty."""
    return {k: v.strip() for k, v in given.items() if v and v.strip()}


class Terms(BaseModel):
    """Rates are fractions: 0.0875 is 8.75 % a year."""

    rate: float = Field(ge=0, le=1)
    rate_type: Literal["fixed", "variable"] = "fixed"
    amount_offered: float = Field(gt=0)
    term_months: int = Field(gt=0, le=600)
    rate_valid_days: int | None = Field(default=None, ge=1, le=365)
    fee_structure: FeeStructure | None = None
    conditions: str | None = Field(default=None, max_length=2000)
    # Why the amount is lower than the client asked. The client reads it (db/123).
    counter_reason: str | None = Field(default=None, max_length=300)
    allocations: list[Split] | None = Field(default=None, max_length=20)

    def payload(self) -> dict[str, Any]:
        out = self.model_dump(exclude_none=True, exclude={"conditions", "counter_reason"})
        words = stored_conditions(notes=self.conditions, counter_reason=self.counter_reason)
        if words:
            out["conditions"] = words
        return out


class SubmitBody(Terms):
    request_id: uuid.UUID


class ImproveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rate: float | None = Field(default=None, ge=0, le=1, description="Lower yearly rate, as a fraction.", examples=[0.085])
    amount_offered: float | None = Field(default=None, gt=0, description="Higher amount.", examples=[None])
    rate_valid_days: int | None = Field(default=None, ge=1, le=365, description="Longer validity, with one of the others.", examples=[None])
    fee_structure: FeeStructure | None = Field(default=None, description="Lower fees: every fee again, not only the one that changes.", examples=[None])

    def payload(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class QuoteBody(Terms):
    request_id: uuid.UUID | None = None
    bid_id: uuid.UUID | None = None


# ── Helpers ──────────────────────────────────────────────────────────────────


def _iid(claims: dict[str, Any]) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="No institution context.")
    return str(iid)


def _can(claims: dict[str, Any], module: str) -> bool:
    return claims.get("user_role") in INSTITUTION_ADMIN_ROLES or module in (
        claims.get("module_permissions") or []
    )


def _uuid(v: str) -> str:
    try:
        return str(uuid.UUID(v))
    except ValueError:
        raise HTTPException(status_code=404, detail="Offer not found.") from None


def _rows(conn: Session, sql: str, **p: Any) -> list[dict[str, Any]]:
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
    return [dict(r) for r in conn.execute(text(sql), p).mappings().all()]


def conditions_text(v: Any) -> str | None:
    """Conditions are stored as {"notes"} (portal), {"text"} (Autobid) or a string (API)."""
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, dict):
        t = v.get("notes") or v.get("text")
        return str(t).strip() or None if t else None
    return None


def _bid(r: dict[str, Any]) -> dict[str, Any]:
    words = r.get("conditions")
    r["conditions_text"] = conditions_text(words)
    r["counter_reason"] = words.get("counter_reason") if isinstance(words, dict) else None
    if r["status"] in ("rejected", "expired", "withdrawn") and not r.get("closed_reason"):
        r["closed_reason"] = {"rejected": "another_offer", "withdrawn": "withdrawn"}.get(
            r["status"], "no_decision"
        )
    return r


def _submit(
    conn: Session, category: str, rtype: str, rid: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """One action through governance. 'live' = it took effect now; 'pending_approval' = it waits."""
    try:
        aid = conn.execute(
            text(
                """SELECT institution.submit_for_approval(:c, :t, CAST(:rid AS uuid), CAST(:p AS jsonb))"""
            ),
            {"c": category, "t": rtype, "rid": rid, "p": json.dumps(payload)},
        ).scalar()
        state = conn.execute(
            text("SELECT status, control FROM governance.action WHERE id = :a"), {"a": aid}
        ).fetchone()
        bid = conn.execute(
            text("SELECT id FROM marketplace.bid WHERE via_action_id = :a"), {"a": aid}
        ).scalar()
        conn.commit()
    except DBAPIError as exc:
        conn.rollback()
        raise refusal(exc) from exc
    live = state is not None and state.control == "single" and state.status == "approved"
    return {
        "action_id": str(aid),
        "status": "live" if live else "pending_approval",
        "bid_id": str(bid) if bid else None,
    }


# ── Reading ──────────────────────────────────────────────────────────────────

_BID_SQL = """
    SELECT mb.*, lp.id AS pipeline_id,
           EXISTS (SELECT 1 FROM marketplace.identity_disclosure d
                    WHERE d.request_id = mb.request_id)
           -- Items shared from posting (db/113): visible while the request runs.
           OR rc.request_id IS NOT NULL AS identity_disclosed,
           coalesce(marketplace.client_names(ba.full_name, ba.co_applicants), rc.full_name) AS client_name,
           (SELECT q.metadata ? 'co_applicants' FROM marketplace.request q WHERE q.id = mb.request_id) AS joint,
           -- The client took another bank's offer and waits for its answer: this one stays open (db/133).
           (mb.request_status = 'accepted' AND mb.status IN ('submitted', 'under_review')) AS on_hold,
           ba.answer_due_at, ba.answer, ba.answer_reason, ba.answered_at, ba.money, ba.money_amount, ba.money_at,
           -- The tier the offer was made under (db/140).
           CASE WHEN bt.bid_id IS NOT NULL THEN jsonb_build_object('source', bt.source, 'code', bt.code, 'name', bt.name) END AS client_tier,
           rs.section_name, coalesce(rm.full_name, rm.email) AS looked_after_by
      FROM marketplace.my_bids mb
      LEFT JOIN marketplace.loan_pipeline lp ON lp.bid_id = mb.id
      LEFT JOIN marketplace.request_client rc ON rc.request_id = mb.request_id
      LEFT JOIN marketplace.bid_acceptance ba ON ba.bid_id = mb.id
      LEFT JOIN marketplace.bid_tier bt ON bt.bid_id = mb.id
      LEFT JOIN marketplace.request_section rs ON rs.request_id = mb.request_id AND rs.institution_id = mb.institution_id
      LEFT JOIN institution.member rm ON rm.id = rs.owner_id
"""
_STAGE = {
    "live": "mb.status IN ('submitted', 'under_review')",
    "won": "mb.status = 'accepted'",
    "lost": "mb.status IN ('rejected', 'expired', 'withdrawn')",
}

_TO_PRICE_SQL = """
    SELECT r.id AS request_id, r.consumer_ref, rc.full_name AS client_name, r.metadata ? 'co_applicants' AS joint, p.code AS product_code, p.label AS product_label, p.pricing,
           r.amount, r.currency, r.term_months, r.params ->> 'max_rate' AS max_rate, r.ficium_risk_tier,
           r.bid_window_closes_at, r.created_at,
           (pc.product_id IS NOT NULL) AS licensed
      FROM marketplace.request r
      JOIN catalog.product p ON p.id = r.product_id
      LEFT JOIN marketplace.request_client rc ON rc.request_id = r.id
      LEFT JOIN institution.product_config pc
             ON pc.product_id = r.product_id AND pc.enabled AND pc.institution_id = CAST(:iid AS uuid)
     WHERE r.status = 'bidding' AND r.bid_window_opens_at <= now() AND r.bid_window_closes_at > now()
       AND NOT EXISTS (SELECT 1 FROM marketplace.bid b
                        WHERE b.request_id = r.id AND b.institution_id = CAST(:iid AS uuid))
       AND NOT EXISTS (SELECT 1 FROM governance.action a
                        WHERE a.category = 'bid.submit' AND a.status = 'pending' AND a.expires_at > now()
                          AND a.payload ->> 'request_id' = r.id::text)
       AND NOT EXISTS (SELECT 1 FROM marketplace.request_decline d
                        WHERE d.request_id = r.id AND d.institution_id = CAST(:iid AS uuid))
     ORDER BY (pc.product_id IS NOT NULL) DESC, r.bid_window_closes_at
     LIMIT 100
"""

_AWAITING_SQL = """
    SELECT a.id AS action_id, a.category, a.label, a.resource_label, a.change -> 'rows' AS changes,
           a.payload, a.created_at, a.expires_at, m.full_name AS maker_name, a.maker_role,
           (m.auth_user_id = CAST(:sub AS uuid)) AS is_mine, governance.mine_to_decide(a) AS can_decide,
           r.id AS request_id, b.id AS bid_id, r.consumer_ref, rc.full_name AS client_name, p.label AS product_label, p.pricing,
           r.currency, least(a.expires_at, r.bid_window_closes_at) AS decide_by, r.bid_window_closes_at
      FROM governance.action a
      LEFT JOIN institution.member m ON m.id = a.maker_id
      LEFT JOIN marketplace.bid b ON b.id::text = a.payload ->> 'bid_id'
      JOIN marketplace.request r ON r.id::text = coalesce(a.payload ->> 'request_id', b.request_id::text)
      LEFT JOIN marketplace.request_client rc ON rc.request_id = r.id
      JOIN catalog.product p ON p.id = r.product_id
     WHERE a.category IN ('bid.submit', 'bid.improve', 'bid.withdraw')
       AND a.status = 'pending' AND a.expires_at > now()
     ORDER BY least(a.expires_at, r.bid_window_closes_at)
     LIMIT 100
"""

MARKET_SQL = """
    SELECT c.code AS country, c.name AS country_name, c.currency, m.status, m.locale, m.id_document_label,
           m.acceptance_days, m.max_improvements, m.default_validity_days, m.max_validity_days,
           m.apr_method, m.apr_label, m.apr_note, m.disclosure, m.late_charges_required, m.reference_required
      FROM catalog.country c LEFT JOIN catalog.market_rule m ON m.country = c.code
     WHERE c.code = institution.home_market(CAST(:iid AS uuid))
"""


@router.get("/workspace", dependencies=_READS)
def workspace(
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    iid = _iid(claims)
    p = {"iid": iid, "sub": claims.get("sub")}
    counts = (
        conn.execute(
            text("""
        SELECT count(*) FILTER (WHERE status IN ('submitted','under_review')) AS live,
               count(*) FILTER (WHERE status = 'accepted') AS won,
               count(*) FILTER (WHERE status IN ('rejected','expired','withdrawn')) AS lost,
               count(*) FILTER (WHERE status IN ('rejected','expired')) AS decided_against
          FROM marketplace.my_bids""")
        )
        .mappings()
        .first()
    )
    c = dict(counts) if counts else {"live": 0, "won": 0, "lost": 0, "decided_against": 0}
    decided = c["won"] + c.pop("decided_against")
    market = conn.execute(text(MARKET_SQL), {"iid": iid}).mappings().first()
    to_price = _rows(conn, _TO_PRICE_SQL, iid=iid)
    if to_price:
        with service_session() as svc:
            to_price = for_bank(svc, iid, to_price, key="request_id", member=claims.get("member_id"))
    awaiting = _rows(conn, _AWAITING_SQL, sub=p["sub"])
    return {
        "market": dict(market) if market else None,
        "can": {
            "price": _can(claims, "inst:marketplace"),
            "withdraw": _can(claims, "inst:bids"),
            "approve": _can(claims, "inst:bid_approval"),
        },
        "counts": {
            "to_price": sum(1 for r in to_price if r["licensed"]),
            "awaiting": len(awaiting),
            **c,
        },
        # Offers the bank withdrew itself are not a loss to a rival, so they are left out.
        "win_rate_pct": round(100 * c["won"] / decided) if decided else None,
        "to_price": to_price,
        "awaiting": awaiting,
        "live": [
            _bid(r)
            for r in _rows(
                conn, _BID_SQL + " WHERE " + _STAGE["live"] + " ORDER BY mb.accept_by LIMIT 200"
            )
        ],
        **{
            s: [
                _bid(r)
                for r in _rows(
                    conn,
                    _BID_SQL
                    + " WHERE "
                    + _STAGE[s]
                    + " ORDER BY mb.updated_at DESC, mb.id LIMIT :n",
                    n=PAGE,
                )
            ]
            for s in ("won", "lost")
        },
    }


@router.get("/workspace/history", dependencies=_READS)
def history(
    stage: Literal["won", "lost"] = Query(...),
    offset: int = Query(default=0, ge=0, le=100_000),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> list[dict[str, Any]]:
    _iid(claims)
    return [
        _bid(r)
        for r in _rows(
            conn,
            _BID_SQL
            + " WHERE "
            + _STAGE[stage]
            + " ORDER BY mb.updated_at DESC, mb.id LIMIT :n OFFSET :o",
            n=PAGE,
            o=offset,
        )
    ]


_ACTIONS_SQL = """
    SELECT a.id, a.category, a.status, a.control, a.created_at, a.checked_at, a.checker_note, a.maker_role,
           a.label, a.change -> 'rows' AS changes, a.payload ->> 'reason' AS reason,
           mk.full_name AS maker_name, ck.full_name AS checker_name
      FROM governance.action a
      LEFT JOIN institution.member mk ON mk.id = a.maker_id
      LEFT JOIN institution.member ck ON ck.id = a.checker_id
     WHERE (a.category = 'bid.submit' AND a.payload ->> 'request_id' = :rid)
        OR (a.category IN ('bid.improve', 'bid.withdraw') AND a.payload ->> 'bid_id' = :bid)
     ORDER BY a.created_at
"""


def _who(a: dict[str, Any]) -> str:
    name = a["maker_name"] or "A colleague"
    if str(a["maker_role"] or "").startswith("autobid"):
        return "Autobid"
    return (
        f"{a['label'] or 'API'} (key asked for by {name})" if a["maker_role"] == "api_key" else name
    )


def timeline(bid: dict[str, Any], actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What happened to this offer, oldest first, in words a branch manager would use."""
    verb = {
        "bid.submit": ("priced the offer", "Offer sent to the client"),
        "bid.improve": ("improved the offer", "Better terms sent to the client"),
        "bid.withdraw": ("asked to withdraw the offer", "Offer withdrawn"),
    }
    out: list[dict[str, Any]] = []
    for a in actions:
        did, done = verb[a["category"]]
        out.append(
            {
                "at": a["created_at"],
                "kind": a["category"],
                "text": f"{_who(a)} {did}",
                "note": a["reason"],
                "changes": a["changes"],
            }
        )
        if a["status"] == "approved":
            by = (
                "One person, four-eyes is off for this"
                if a["control"] == "single"
                else f"Approved by {a['checker_name'] or 'a colleague'}"
            )
            out.append(
                {
                    "at": a["checked_at"],
                    "kind": "approved",
                    "text": done,
                    "note": " · ".join(x for x in (by, a["checker_note"]) if x),
                }
            )
        elif a["status"] == "rejected":
            out.append(
                {
                    "at": a["checked_at"],
                    "kind": "rejected",
                    "text": f"{a['checker_name'] or 'A colleague'} turned it down",
                    "note": a["checker_note"],
                }
            )
        elif a["status"] == "expired":
            out.append(
                {"at": None, "kind": "expired", "text": "Nobody approved it in time", "note": None}
            )
        elif a["status"] == "pending":
            out.append(
                {"at": None, "kind": "waiting", "text": "Waiting for a second person", "note": None}
            )
    if not any(a["category"] == "bid.submit" for a in actions):
        out.insert(
            0,
            {
                "at": bid["submitted_at"],
                "kind": "approved",
                "text": "Offer sent to the client",
                "note": "Autobid, under your approved rules"
                if bid["submitted_via"] == "autobid"
                else None,
            },
        )
    end = {
        "another_offer": "The client accepted another offer",
        "lapsed": "The offer reached its end date",
        "client_cancelled": "The client cancelled the request",
        "no_decision": "The client did not choose in time",
        "bank_declined": "Your bank said no",
        "client_withdrew": "The client changed their mind",
    }
    if bid["status"] == "accepted":
        out.append(
            {
                "at": bid["updated_at"],
                "kind": "won",
                "text": "The client accepted your offer",
                "note": None,
            }
        )
        if bid.get("answer") == "confirmed":
            out.append({"at": bid["answered_at"], "kind": "approved", "text": "Your bank said yes", "note": None})
    elif bid.get("closed_reason") in end:
        out.append(
            {
                "at": bid["updated_at"],
                "kind": "lost",
                "text": end[bid["closed_reason"]],
                "note": None,
            }
        )
    return out


@router.get("/bids/{bid_id}", dependencies=[Depends(require_permission(*OFFERS, "inst:pipeline"))])
def get_bid(
    bid_id: str,
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    _iid(claims)
    bid_id = _uuid(bid_id)
    found = _rows(conn, _BID_SQL + " WHERE mb.id = CAST(:id AS uuid)", id=bid_id)
    if not found:
        raise HTTPException(status_code=404, detail="Offer not found.")
    bid = _bid(found[0])
    actions = _rows(conn, _ACTIONS_SQL, rid=str(bid["request_id"]), bid=bid_id)
    return {
        **bid,
        "versions": _rows(
            conn,
            """
            SELECT version, rate, rate_type, amount_offered, term_months, fee_structure, expires_at, created_at
              FROM marketplace.bid_version WHERE bid_id = CAST(:id AS uuid) ORDER BY version""",
            id=bid_id,
        ),
        "allocations": _rows(
            conn,
            """
            SELECT p.label AS product_label, a.amount_offered, a.rate, a.term_months
              FROM marketplace.bid_allocation a JOIN catalog.product p ON p.id = a.product_id
             WHERE a.bid_id = CAST(:id AS uuid) ORDER BY p.label""",
            id=bid_id,
        ),
        "benefits": _rows(
            conn,
            """
            SELECT title, value_display, is_guaranteed FROM marketplace.bid_benefit
             WHERE bid_id = CAST(:id AS uuid) ORDER BY is_guaranteed DESC, title""",
            id=bid_id,
        ),
        "timeline": timeline(bid, actions),
        "waiting": next((a["category"] for a in actions if a["status"] == "pending"), None),
        "can": {
            "improve": bool(bid["can_improve"]) and _can(claims, "inst:marketplace"),
            "withdraw": bid["status"] in ("draft", "submitted", "under_review")
            and _can(claims, "inst:bids"),
            "answer": bid["status"] == "accepted" and bid["answer"] is None and _can(claims, "inst:bids"),
        },
    }


@router.post("/bids/{bid_id}/answer")
def answer_bid(
    bid_id: str,
    body: AnswerBody = Body(...),
    claims: dict = Depends(current_claims),
) -> dict[str, Any]:
    """Will the bank lend to the client who accepted this offer? Said once (db/133)."""
    iid = _iid(claims)
    if not _can(claims, "inst:bids"):
        raise HTTPException(status_code=403, detail="You do not have access to answering clients.")
    with service_session() as conn:
        return record_answer(conn, iid, _uuid(bid_id), body, actor=str(claims["sub"]),
                             email=claims.get("email"), role=claims.get("user_role"))


# ── Pricing and sending ──────────────────────────────────────────────────────


@router.post("/quote")
def quote(
    body: QuoteBody = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    """The client's figures for these terms, what stops the offer, and what is worth a second look."""
    iid = _iid(claims)
    if not _can(claims, "inst:marketplace"):
        raise HTTPException(status_code=403, detail="You do not have access to pricing offers.")
    if (body.request_id is None) == (body.bid_id is None):
        raise HTTPException(status_code=422, detail="Give request_id or bid_id.")
    kind = "improve" if body.bid_id else "submit"
    # Read through the caller's own access first: the request must be one they may see.
    req = (
        conn.execute(
            text("""
        SELECT r.id, r.bid_window_closes_at, r.params ->> 'max_rate' AS max_rate, r.amount,
               r.product_id, r.metadata, r.home_rate
          FROM marketplace.request r
         WHERE r.id = coalesce(CAST(:rid AS uuid),
                               (SELECT b.request_id FROM marketplace.bid b WHERE b.id = CAST(:bid AS uuid)))"""),
            {
                "rid": str(body.request_id) if body.request_id else None,
                "bid": str(body.bid_id) if body.bid_id else None,
            },
        )
        .mappings()
        .first()
    )
    if req is None:
        raise HTTPException(status_code=404, detail="Request not found.")
    payload = body.payload()
    payload["bid_id" if body.bid_id else "request_id"] = str(body.bid_id or body.request_id)
    if not body.bid_id:
        payload.pop("bid_id", None)
    terms = None
    limits = None
    with service_session() as svc:
        if kind == "submit":
            limits = (
                svc.execute(
                    text("""
                SELECT pc.min_amount, pc.max_amount, pc.max_repayment_share FROM institution.product_config pc
                 WHERE pc.institution_id = CAST(:i AS uuid) AND pc.product_id = :p AND pc.enabled"""),
                    {"i": iid, "p": req["product_id"]},
                )
                .mappings()
                .first()
            )
        problem = svc.execute(
            text("SELECT marketplace.bid_problem(CAST(:i AS uuid), :k, CAST(:p AS jsonb))"),
            {"i": iid, "k": kind, "p": json.dumps(payload, default=str)},
        ).scalar()
        try:
            with svc.begin_nested():
                terms = svc.execute(
                    text("""
                    SELECT marketplace.bid_terms(CAST(:i AS uuid), CAST(:r AS uuid), :rate, :rt, :amt, :term, CAST(:fs AS jsonb))
                    """),
                    {
                        "i": iid,
                        "r": str(req["id"]),
                        "rate": body.rate,
                        "rt": body.rate_type,
                        "amt": body.amount_offered,
                        "term": body.term_months,
                        "fs": json.dumps(payload.get("fee_structure") or {}),
                    },
                ).scalar()
                dates = (
                    svc.execute(
                        text("""
                    SELECT now() + make_interval(days => coalesce(CAST(:v AS int), m.default_validity_days, 30)) AS ends,
                           r.bid_window_closes_at + make_interval(days => coalesce(m.acceptance_days, 7)) AS last
                      FROM marketplace.request r LEFT JOIN catalog.market_rule m ON m.country = r.country
                     WHERE r.id = CAST(:r AS uuid)"""),
                        {"v": body.rate_valid_days, "r": str(req["id"])},
                    )
                    .mappings()
                    .one()
                )
        except DBAPIError as exc:
            problem = problem or refusal(exc).detail
    warnings: list[str] = []
    if terms is not None:
        if dates["ends"] < req["bid_window_closes_at"]:
            warnings.append(
                "This offer ends before bidding closes. The client may not choose in time."
            )
        max_rate = float(req["max_rate"]) if req["max_rate"] else None
        if max_rate and (terms.get("quote") or {}).get("pricing") != "pays_customer":
            top = max_rate / 100 if max_rate > 1 else max_rate
            if body.rate > top + 1e-9:
                warnings.append(f"The client asked for at most {top * 100:g} %.")
        if body.amount_offered < float(req["amount"]) and not (body.counter_reason or "").strip():
            warnings.append(
                "This is a counter-offer: less than the client asked for. Tell them why."
            )
    return {
        "problem": problem,
        "warnings": warnings,
        "terms": terms,
        "accept_by": min(dates["ends"], dates["last"]) if terms is not None else None,
        "eligible": _eligible(body, req, limits, terms),
        "repayment_share": _share(body, req, terms),
    }


def _share(body: QuoteBody, req: Any, terms: Any) -> float | None:
    """Share of the client's income all repayments take with this offer."""
    q = (terms or {}).get("quote") or {}
    if q.get("pricing") != "instalment_loan":
        return None
    home = float(req["home_rate"])  # income is in the bank's own currency
    return repayment_share(
        amount=body.amount_offered * home,
        rate=body.rate,
        term=body.term_months,
        monthly_fees=float(q.get("monthly_fees") or 0) * home,
        facts=req["metadata"] or {},
    )


def _eligible(body: QuoteBody, req: Any, limits: Any, terms: Any) -> dict[str, Any] | None:
    """The most this client qualifies for at these terms, when that is less than they asked."""
    if limits is None or req["home_rate"] != 1:  # the suggestion is worked out in the bank's own currency
        return None
    q = (terms or {}).get("quote") or {}

    def num(v: Any) -> float | None:
        return float(v) if v is not None else None

    found = eligible(
        asked=float(req["amount"]),
        rate=body.rate,
        term=body.term_months,
        monthly_fees=float(q.get("monthly_fees") or 0),
        facts=req["metadata"] or {},
        min_amount=num(limits["min_amount"]),
        max_amount=num(limits["max_amount"]),
        max_share=num(limits["max_repayment_share"]),
        instalments=q.get("pricing") == "instalment_loan",
    )
    return asdict(found) if found else None


@router.post("/bids", dependencies=[Depends(require_live)])
def submit_bid(
    body: SubmitBody = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    """Send an offer. It waits for a second person unless the bank switched that off in
    Setup > Controls; the answer says which."""
    _iid(claims)
    p = body.payload()
    p["request_id"] = str(body.request_id)
    p["submitted_via"] = "portal"
    return _submit(conn, "bid.submit", "request", p["request_id"], p)


@router.post("/bids/{bid_id}/improve", dependencies=[Depends(require_live)])
def improve_bid(
    bid_id: str,
    body: ImproveBody = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    """Better terms for the client. The offer they already have stays live until this is approved."""
    _iid(claims)
    bid_id = _uuid(bid_id)
    return _submit(conn, "bid.improve", "bid", bid_id, {**body.payload(), "bid_id": bid_id})
