"""The webhook event catalog: the one list of events a bank can subscribe to.

Used by:
  - POST and PUT /webhooks (app/api/webhooks.py): an endpoint may only name these.
  - GET /webhooks/events: the portal's Webhooks screen lists these (it used to keep
    its own copy, which fell behind: banks could not pick any deal.* event).
  - tests/test_webhook_events.py: every event the code dispatches must be here,
    so an event can never be sent that nobody is able to subscribe to.

Payload contract for every event: {"event_id", "event_type", "occurred_at", ...fields}.
Documented in docs/API-INTEGRATION-GUIDE.md ("Webhook events").
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class WebhookEvent:
    key: str
    group: str
    label: str
    description: str


CATALOG: tuple[WebhookEvent, ...] = (
    # Marketplace
    WebhookEvent("request.new", "Marketplace", "New request",
                 "A borrower posted a financing request matching your products."),
    WebhookEvent("request.rejected", "Marketplace", "Request declined",
                 "Your institution declined a request."),
    WebhookEvent("bid.accepted", "Marketplace", "Bid accepted",
                 "A borrower accepted your bid."),
    WebhookEvent("bid.rejected", "Marketplace", "Bid not accepted",
                 "Another bank was chosen, the request closed, or your bid lapsed."),
    WebhookEvent("identity.revealed", "Marketplace", "Identity revealed",
                 "The borrower's identity is available after your bid was accepted."),
    # Deals
    WebhookEvent("pipeline.stage_changed", "Deals", "Deal stage changed",
                 "A deal's pipeline stage advanced or completed."),
    WebhookEvent("deal.credit_decided", "Deals", "Credit decision recorded",
                 "A credit decision was recorded on a deal."),
    WebhookEvent("deal.booked", "Deals", "Loan booked",
                 "The loan was booked in your core system."),
    WebhookEvent("deal.booking_corrected", "Deals", "Booking corrected",
                 "A recorded booking was corrected."),
    WebhookEvent("deal.booking_closed", "Deals", "Loan closed",
                 "A booked loan was closed (repaid early, written off, ...)."),
    WebhookEvent("deal.closed", "Deals", "Deal closed",
                 "A deal was closed."),
    # Approvals (approval engine)
    WebhookEvent("approval.requested", "Approvals", "Approval requested",
                 "Something was sent for approval and waits at its first stage."),
    WebhookEvent("approval.stage.completed", "Approvals", "Approval stage completed",
                 "One stage of an approval finished (approved or rejected)."),
    WebhookEvent("approval.sla.breached", "Approvals", "Approval overdue",
                 "An approval stage passed its deadline."),
    WebhookEvent("approval.escalated", "Approvals", "Approval escalated",
                 "An overdue approval went to its escalation route."),
    WebhookEvent("approval.completed", "Approvals", "Approved",
                 "Every stage approved."),
    WebhookEvent("approval.rejected", "Approvals", "Rejected",
                 "An approval was rejected."),
    WebhookEvent("approval.withdrawn", "Approvals", "Withdrawn",
                 "An approval was withdrawn before a decision."),
    WebhookEvent("approval.expired", "Approvals", "Approval expired",
                 "No decision before the deadline."),
    # E-signature
    WebhookEvent("esign.completed", "E-signature", "Document signed",
                 "Every party signed."),
    WebhookEvent("esign.declined", "E-signature", "Signature declined",
                 "A signer declined to sign."),
    WebhookEvent("esign.expired", "E-signature", "Signing expired",
                 "Not every party signed before the deadline."),
)

WEBHOOK_EVENTS: frozenset[str] = frozenset(e.key for e in CATALOG)
