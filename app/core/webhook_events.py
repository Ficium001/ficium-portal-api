# ruff: noqa: E501  (sentences read better on one line)
"""The webhook event catalog: the one list of events a bank can subscribe to.

Used by:
  - POST and PUT /webhooks (app/api/webhooks.py): an endpoint may only name these.
  - GET /webhooks/events: the portal's Webhooks screen lists these (it used to keep
    its own copy, which fell behind: banks could not pick any deal.* event).
  - /v1/docs/events (app/api/v1/reference.py): each event with a sample.
  - tests/test_webhook_events.py: every event the code dispatches must be here,
    so an event can never be sent that nobody is able to subscribe to.

Payload contract for every event: {"event_id", "event_type", "occurred_at", ...fields}.
Documented in docs/API-INTEGRATION-GUIDE.md ("Events").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# What each field is, once: (example, description). The ids are those of the reference's examples.
FIELDS: dict[str, tuple[Any, str]] = {
    "request_id": ("3f8a1b2c-5d4e-4f60-9a71-0b2c3d4e5f60", "The client's request."),
    "bid_id": ("9c1d7e2a-8b3f-4c5d-a6e7-1f2a3b4c5d6e", "Your bid."),
    "loan_id": ("77aa4c10-2b9d-4e8f-b1c3-5d6e7f809a1b", "The deal."),
    "stage_id": ("e763c843-e64f-4d09-af02-74058f99455c", "The stage."),
    "next_stage_id": ("515b96d5-e035-4d42-87bb-75070733b87b", "The stage that is active now, or null."),
    "stage_key": ("credit_docs", "What kind of stage it is."),
    "new_status": ("completed", "`completed`, `awaiting_approval`, or `active` when it was sent back to be done again."),
    "pipeline_completed": (False, "That was the last stage."),
    "note": ("Documents checked in LOS", "The note given with it, or null."),
    "product_type": ("personal_loan", "Product type."),
    "amount": (250000, "Amount asked for."),
    "term_months": (60, "Term in months."),
    "test": (False, "True for a test request of your own."),
    "answer": ("confirmed", "Your bank's answer."),
    "reason": ("Outside our lending policy", "Why, in the words of your colleague or system."),
    "deal_amount": (250000, "Amount agreed."),
    "deal_rate": (0.085, "Yearly rate agreed, as a fraction."),
    "deal_term_months": (60, "Term agreed, in months."),
    "outcome": ("approved_with_conditions", "`approved`, `approved_with_conditions`, `referred_back` or `declined`."),
    "conditions": (["Proof of income"], "Conditions of the approval."),
    "external_reference": ("CR-2027-0042", "The reference in your credit system."),
    "decided_at": ("2027-01-12T15:20:00Z", "When it was decided."),
    "deal_status": ("active", "Where the deal stands now."),
    "core_reference": ("LN-000817", "The account in your core banking system."),
    "booked_on": ("2027-01-20", "Booking date."),
    "disbursed_amount": (250000, "Amount paid out."),
    "disbursed_on": ("2027-01-20", "Date paid out, or null."),
    "monthly_amount": (None, "Regular contribution, for savings and investment plans, or null."),
    "closed_on": ("2027-06-30", "When the account ended."),
    "instance_id": ("5a2f0c1e-7b64-4c38-9d0a-1e2f3a4b5c6d", "The approval."),
    "entity_type": ("facility", "What is being approved or signed."),
    "entity_id": ("77aa4c10-2b9d-4e8f-b1c3-5d6e7f809a1b", "Its id."),
    "seq": (1, "Which step, from 1."),
    "escalate_to_template_id": ("c0a8012e-3d4f-4a5b-8c6d-7e8f90a1b2c3", "The approval route it moved to."),
    "actor": ("b1946ac9-2f4e-4d3c-9a8b-0c1d2e3f4a5b", "Who withdrew it."),
    "envelope_id": ("d41d8cd9-8f00-4b20-a980-0998ecf8427e", "The signing envelope."),
}


@dataclass(frozen=True)
class WebhookEvent:
    key: str
    group: str
    label: str
    description: str
    fields: tuple[str, ...]
    # Where a field means something else than usual in this event: (example, description).
    here: dict[str, tuple[Any, str]] = field(default_factory=dict)

    def field_of(self, name: str) -> tuple[Any, str]:
        return self.here.get(name) or FIELDS[name]

    def sample(self) -> dict[str, Any]:
        return {name: self.field_of(name)[0] for name in self.fields}


_BOOKED = ("loan_id", "core_reference", "booked_on", "disbursed_amount", "disbursed_on", "monthly_amount", "term_months")
_TERM_OR_NONE = {"term_months": (None, "Term booked, when it differs from the deal, or null.")}

CATALOG: tuple[WebhookEvent, ...] = (
    # Marketplace
    WebhookEvent("request.new", "Marketplace", "New request",
                 "A client posted a request you can bid on.",
                 ("request_id", "product_type", "amount", "term_months", "test")),
    WebhookEvent("request.rejected", "Marketplace", "Request declined",
                 "Your bank declined a request.",
                 ("request_id", "reason")),
    WebhookEvent("bid.accepted", "Marketplace", "Bid accepted",
                 "A client accepted your bid.",
                 ("bid_id", "request_id", "loan_id", "stage_id", "deal_amount", "deal_rate", "deal_term_months"),
                 {"stage_id": (FIELDS["stage_id"][0], "The deal's first stage.")}),
    WebhookEvent("bid.rejected", "Marketplace", "Bid not accepted",
                 "Another bank was chosen, the request closed, or your bid lapsed.",
                 ("bid_id", "request_id", "reason"),
                 {"reason": ("another_offer", "`another_offer`, `lapsed`, `client_cancelled`, `no_decision`, "
                                              "`bank_declined` (you said no) or `client_withdrew`.")}),
    WebhookEvent("bid.answered", "Marketplace", "Answer given to a client",
                 "Your bank said yes or no to a client who accepted its bid.",
                 ("bid_id", "request_id", "answer", "reason"),
                 {"answer": ("confirmed", "`confirmed` or `declined`."),
                  "reason": (None, "Why it was declined, or null.")}),
    WebhookEvent("identity.revealed", "Marketplace", "Identity revealed",
                 "The client's details can be read, in the portal and with the API.",
                 ("bid_id", "request_id", "loan_id")),
    # Deals
    WebhookEvent("pipeline.stage_changed", "Deals", "Deal stage changed",
                 "A stage was completed or waits for approval, whoever moved it.",
                 ("loan_id", "stage_id", "stage_key", "new_status", "pipeline_completed", "next_stage_id", "note")),
    WebhookEvent("deal.credit_decided", "Deals", "Credit decision recorded",
                 "A credit decision was recorded on a deal.",
                 ("loan_id", "outcome", "conditions", "reason", "external_reference", "decided_at", "deal_status"),
                 {"reason": (None, "Why it was referred back or declined, or null.")}),
    WebhookEvent("deal.booked", "Deals", "Loan booked",
                 "The booking was recorded.", _BOOKED, _TERM_OR_NONE),
    WebhookEvent("deal.booking_corrected", "Deals", "Booking corrected",
                 "A recorded booking was corrected.", _BOOKED, _TERM_OR_NONE),
    WebhookEvent("deal.booking_closed", "Deals", "Loan closed",
                 "A booked account ended.",
                 ("loan_id", "core_reference", "closed_on", "reason"),
                 {"reason": ("Client repaid early", "Why the account ended.")}),
    WebhookEvent("deal.closed", "Deals", "Deal closed",
                 "A deal ended without a booking.",
                 ("loan_id", "outcome", "reason"),
                 {"outcome": ("declined", "`declined` or `withdrawn`.")}),
    # Approvals (approval engine)
    WebhookEvent("approval.requested", "Approvals", "Approval requested",
                 "Something was sent for approval and waits at its first step.",
                 ("instance_id", "entity_type", "entity_id")),
    WebhookEvent("approval.stage.completed", "Approvals", "Approval step completed",
                 "One step of an approval ended.",
                 ("instance_id", "seq", "outcome"),
                 {"outcome": ("approved", "`approved` or `rejected`.")}),
    WebhookEvent("approval.sla.breached", "Approvals", "Approval overdue",
                 "A step is late.",
                 ("instance_id", "stage_id"),
                 {"stage_id": ("0f9e8d7c-6b5a-4433-9221-100ffeeddccb", "The step that is late.")}),
    WebhookEvent("approval.escalated", "Approvals", "Approval escalated",
                 "A late step moved up.",
                 ("instance_id", "escalate_to_template_id", "entity_type", "entity_id")),
    WebhookEvent("approval.completed", "Approvals", "Approved",
                 "Every step approved.",
                 ("instance_id", "entity_type", "entity_id")),
    WebhookEvent("approval.rejected", "Approvals", "Rejected",
                 "An approval was rejected.",
                 ("instance_id", "entity_type", "entity_id")),
    WebhookEvent("approval.withdrawn", "Approvals", "Withdrawn",
                 "An approval was withdrawn before a decision.",
                 ("instance_id", "reason", "actor"),
                 {"reason": ("Sent by mistake", "Why it was withdrawn.")}),
    WebhookEvent("approval.expired", "Approvals", "Approval expired",
                 "The approval ran out of time.",
                 ("instance_id",)),
    # E-signature
    WebhookEvent("esign.completed", "E-signature", "Document signed",
                 "Everybody signed.",
                 ("envelope_id", "entity_type", "entity_id"),
                 {"entity_type": ("offer_letter", "What was signed.")}),
    WebhookEvent("esign.declined", "E-signature", "Signature declined",
                 "A signer refused to sign.",
                 ("envelope_id", "entity_type", "entity_id", "reason"),
                 {"entity_type": ("offer_letter", "What was to be signed."),
                  "reason": ("I need to read it again", "What the signer said, or null.")}),
    WebhookEvent("esign.expired", "E-signature", "Signing expired",
                 "Not everybody signed in time.",
                 ("envelope_id",)),
)

BY_KEY: dict[str, WebhookEvent] = {e.key: e for e in CATALOG}
WEBHOOK_EVENTS: frozenset[str] = frozenset(BY_KEY)
