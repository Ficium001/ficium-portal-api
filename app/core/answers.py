"""A bank's yes or no to a client who accepted its offer, from the portal or its own system.

The rules are in marketplace.answer_acceptance() (db/133). This module checks the input, writes the
audit entry and the webhook in the same transaction, and turns a refusal into plain words.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from .webhooks import queue_event

Reason = Literal[
    "repayments_too_high",
    "information_unconfirmed",
    "repayment_history",
    "client_unreachable",
    "other",
]


class AnswerBody(BaseModel):
    answer: Literal["confirmed", "declined"] = Field(
        description="`confirmed`: you go ahead, and the client's other offers close. "
        "`declined`: you can't, and the client can take another offer at once.",
        examples=["confirmed"],
    )
    reason: Reason | None = Field(
        default=None,
        description="Needed for `declined`, not allowed otherwise. The client sees it in words.",
        examples=[None],
    )

    @model_validator(mode="after")
    def _reason_goes_with_no(self) -> AnswerBody:
        if (self.answer == "declined") != (self.reason is not None):
            raise ValueError("Give a reason with declined, and none with confirmed.")
        return self


_REFUSED = {
    "ANSWER_NOT_FOUND": (404, "No client has accepted this offer."),
    "ANSWER_GIVEN": (409, "This client already has an answer."),
    "ANSWER_INVALID": (422, "Give a reason with declined, and none with confirmed."),
}


def record_answer(
    conn: Session,
    institution_id: str,
    bid_id: str,
    body: AnswerBody,
    *,
    actor: str | None,
    email: str | None,
    role: str | None,
) -> dict[str, Any]:
    before = conn.execute(
        text(
            "SELECT answer FROM marketplace.bid_acceptance "
            "WHERE bid_id = CAST(:b AS uuid) AND institution_id = CAST(:i AS uuid)"
        ),
        {"b": bid_id, "i": institution_id},
    ).scalar()
    try:
        state = dict(
            conn.execute(
                text(
                    "SELECT marketplace.answer_acceptance(CAST(:b AS uuid), CAST(:i AS uuid), "
                    ":a, :r, CAST(:by AS uuid))"
                ),
                {"b": bid_id, "i": institution_id, "a": body.answer, "r": body.reason, "by": actor},
            ).scalar_one()
        )
    except DBAPIError as exc:
        conn.rollback()
        for code, (status, detail) in _REFUSED.items():
            if code in str(getattr(exc, "orig", exc)):
                raise HTTPException(status_code=status, detail=detail) from exc
        raise
    if before is None:  # a repeat changes nothing and says nothing twice
        request_id = conn.execute(
            text("SELECT request_id::text FROM marketplace.bid WHERE id = CAST(:b AS uuid)"),
            {"b": bid_id},
        ).scalar()
        conn.execute(
            text("""
            INSERT INTO audit.event (id, occurred_at, actor_id, actor_type, actor_email, actor_role,
                                     institution_id, action, resource_type, resource_id, outcome,
                                     metadata)
            VALUES (gen_random_uuid(), now(), CAST(:by AS uuid), 'member', :email, :role,
                    CAST(:i AS uuid),
                    :action, 'bid', CAST(:b AS uuid), 'success', CAST(:m AS jsonb))"""),
            {
                "by": actor,
                "email": email,
                "role": role,
                "i": institution_id,
                "b": bid_id,
                "action": f"acceptance.{body.answer}",
                "m": json.dumps({"reason": body.reason}),
            },
        )
        queue_event(
            conn,
            institution_id,
            "bid.answered",
            {
                "bid_id": bid_id,
                "request_id": request_id,
                "answer": body.answer,
                "reason": body.reason,
            },
        )
    conn.commit()
    return state
