# Ficium API Integration Guide

_For institution engineering teams (MCB and future partners)_  
_Last updated: 1 July 2026_

---

## Overview

Ficium exposes a versioned REST API at `https://ficium-portal-api-production.up.railway.app/v1/` that lets your internal systems interact with the marketplace programmatically — without a human logging into the portal.

Typical integration patterns:

- **LOS (Loan Origination System)** polls `/v1/requests` for new borrower requests matching your product range, then submits bids via `POST /v1/bids`.
- **Core banking** receives `bid.accepted` webhook events when a borrower accepts your offer, triggers internal loan file creation.
- **Workflow system** calls `PUT /v1/pipeline/.../advance` as each internal stage completes, keeping Ficium's pipeline in sync.
- **Analytics / reporting** pulls `/v1/analytics/summary` on schedule.

---

## 1. Getting an API key

API keys are managed in the Ficium Portal under **Settings → API Keys**.

1. A portal admin (maker) creates a key, specifying a label and the required scopes.
2. A second portal admin (checker) approves the key — maker-checker is enforced, the same user cannot create and approve.
3. The raw key (`fic_live_<64 hex chars>`) is shown **once** at creation. Copy it to your vault (AWS Secrets Manager, HashiCorp Vault, etc.) immediately.
4. The key is now active.

**Key rotation** — to rotate: create a new key, approve it, update your systems, then revoke the old key. There is no grace period.

**Scopes** — request only the scopes your integration needs:

| Scope | What it allows |
|-------|---------------|
| `marketplace:read` | Browse open borrower requests |
| `bids:read` | View your submitted bids |
| `bids:write` | Submit bids |
| `pipeline:read` | View pipeline status |
| `pipeline:write` | Advance pipeline stages |
| `analytics:read` | Pull performance metrics |
| `documents:write` | Upload documents to pipeline stages |

---

## 2. Making requests

All API calls use `Authorization: Bearer <api_key>`:

```http
GET /v1/requests?product_type=personal_loan&amount_min=50000&amount_max=500000
Authorization: Bearer fic_live_a3b4c5d6e7f8...
Content-Type: application/json
```

Base URL: `https://ficium-portal-api-production.up.railway.app`

OpenAPI spec (Swagger UI): `https://ficium-portal-api-production.up.railway.app/docs`

---

## 3. Core workflows

### 3a. Browse and bid on requests

```bash
# 1. Get open requests your institution is eligible to bid on
GET /v1/requests?product_type=personal_loan&limit=20

# Response
{
  "total": 47,
  "requests": [
    {
      "id": "3f8a1b2c-...",
      "product_type": "personal_loan",
      "amount_requested": 250000,
      "term_months": 60,
      "purpose": "home_improvement",
      "ficium_risk_tier": "B",
      "ficium_score": 712,
      "bid_window_closes_at": "2026-07-03T14:00:00Z",
      "already_bid": false
    }
  ]
}

# 2. Submit a bid. Rates are fractions: 0.0875 is 8.75 % a year.
POST /v1/bids
Idempotency-Key: los-2026-000123        # 8 to 100 characters; makes a retry safe
{
  "request_id": "3f8a1b2c-...",
  "rate": 0.0875,
  "rate_type": "fixed",
  "amount_offered": 250000,
  "term_months": 60,
  "rate_valid_days": 30,
  "conditions": "Subject to satisfactory credit check and income verification.",
  "fee_structure": {
    "fees": [
      {"label": "Processing fee", "type": "percent", "value": 1, "when": "upfront"},
      {"label": "Account fee", "type": "fixed", "value": 100, "when": "monthly"}
    ],
    "reference": {"code": "PLR", "margin_pct": 1.5},   # optional; one of your active reference rates
    "late_charges": "2 % a year on the late amount"    # optional; required in some markets
  }
}

# 201: the client has the offer
{"id": "bid-uuid", "action_id": "...", "status": "submitted"}

# 202: your bank asks for a second person on offers (Setup > Controls). Somebody other than
# the person who asked for the API key approves it in the portal; then it is in GET /v1/bids.
{"id": null, "action_id": "...", "status": "pending_approval"}

# 409 / 422: refused, with the reason in "detail"

# 3. Improve a live bid (better for the client only, before the window closes)
POST /v1/bids/{id}/improve
{"rate": 0.085}
```

Ficium works out the monthly repayment, total cost and APR from the rate, amount, term and
fees, and returns them in `fee_structure.quote` on `GET /v1/bids`. State every fee: an
unknown field in `fee_structure` is refused, because the APR would leave it out.

### 3b. Advance a pipeline stage

When your LOS completes an internal stage (e.g. credit check done, offer letter issued), call:

```bash
PUT /v1/pipeline/{loan_id}/stages/{stage_id}/advance
{
  "note": "Credit assessment completed. Score: 712. Approved."
}

# Response
{
  "loan_id": "...",
  "stage_id": "...",
  "stage_key": "credit_docs",
  "status": "completed",
  "pipeline_completed": false,
  "next_stage_id": "..."
}
```

Get `loan_id` and `stage_id` from the `bid.accepted` webhook payload (see section 4).

### 3c. Pull analytics

```bash
GET /v1/analytics/summary?days=30

{
  "period_days": 30,
  "bids": {
    "total_bids": 42,
    "accepted_bids": 11,
    "rejected_bids": 18,
    "pending_bids": 13,
    "avg_rate": 9.12,
    "avg_amount": 187500,
    "total_accepted_value": 2062500,
    "acceptance_rate_pct": 26.2
  },
  "pipelines": {
    "total_pipelines": 11,
    "completed_pipelines": 3,
    "active_pipelines": 8,
    "avg_deal_amount": 187500,
    "avg_deal_rate": 8.84,
    "avg_completion_days": 18.5
  }
}
```

---

## 4. Receiving webhooks

Register your endpoint in the Ficium Portal under **Settings → Webhooks**.

Ficium sends a signed HTTP POST to your endpoint for each event. **Verify the signature before processing.**

### Signature verification

```python
import hmac
import hashlib

def verify_ficium_webhook(body: bytes, signature_header: str, signing_secret: str) -> bool:
    """
    signature_header is the value of X-Ficium-Signature-256.
    signing_secret is the value shown when you registered the webhook.
    """
    expected = "sha256=" + hmac.new(
        signing_secret.encode(),
        body,
        hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header)
```

```javascript
const crypto = require('crypto');

function verifyFiciumWebhook(bodyBuffer, signatureHeader, signingSecret) {
  const expected = 'sha256=' + crypto
    .createHmac('sha256', signingSecret)
    .update(bodyBuffer)
    .digest('hex');
  return crypto.timingSafeEqual(
    Buffer.from(expected),
    Buffer.from(signatureHeader)
  );
}
```

### Webhook headers

```
X-Ficium-Event: bid.accepted
X-Ficium-Delivery: <uuid>          # unique per delivery attempt
X-Ficium-Timestamp: 1751366400    # unix epoch — reject if > 5 min old
X-Ficium-Signature-256: sha256=<hex>
Content-Type: application/json
```

### Event catalog

Subscribe to any of these when you register a webhook (`event_types`). The list is also
served by `GET /webhooks/events` (what the portal's Webhooks screen shows) and is defined
once in `app/core/webhook_events.py`. Every payload starts with `event_id` and `event_type`.

| Group | Events |
|---|---|
| Marketplace | `request.new`, `request.rejected`, `bid.accepted`, `bid.rejected`, `identity.revealed` |
| Deals | `pipeline.stage_changed`, `deal.credit_decided`, `deal.booked`, `deal.booking_corrected`, `deal.booking_closed`, `deal.closed` |
| Approvals | `approval.requested`, `approval.stage.completed`, `approval.sla.breached`, `approval.escalated`, `approval.completed`, `approval.rejected`, `approval.withdrawn`, `approval.expired` |
| E-signature | `esign.completed`, `esign.declined`, `esign.expired` |

**Approval and e-signature events** are sent within about a minute of the change (they
are read from the approval engine's outbox). Their fields:

| Event | Fields after `event_id`, `event_type` |
|---|---|
| `approval.requested`, `approval.completed`, `approval.rejected` | `instance_id`, `entity_type`, `entity_id` |
| `approval.stage.completed` | `instance_id`, `seq`, `outcome` (`approved` / `rejected`) |
| `approval.sla.breached` | `instance_id`, `stage_id` |
| `approval.escalated` | `instance_id`, `escalate_to_template_id`, `entity_type`, `entity_id` |
| `approval.withdrawn` | `instance_id`, `reason`, `actor` |
| `approval.expired` | `instance_id` |
| `esign.completed` | `envelope_id`, `entity_type`, `entity_id` |
| `esign.declined` | `envelope_id`, `entity_type`, `entity_id`, `reason` |
| `esign.expired` | `envelope_id` |

`entity_type` is what was approved or signed (`loan_pipeline` = a deal; `entity_id` is
then the deal id).

### Event payloads

**`bid.accepted`** — fired when a borrower accepts your bid:
```json
{
  "event_id": "uuid",
  "event_type": "bid.accepted",
  "bid_id": "uuid",
  "request_id": "uuid",
  "loan_id": "uuid",
  "deal_amount": 250000,
  "deal_rate": 8.75,
  "deal_term_months": 60,
  "institution_id": "uuid"
}
```

**`pipeline.stage_changed`** — fired when a stage is advanced (including by your LOS):
```json
{
  "event_id": "uuid",
  "event_type": "pipeline.stage_changed",
  "loan_id": "uuid",
  "stage_id": "uuid",
  "stage_key": "credit_docs",
  "previous_status": "in_progress",
  "new_status": "completed",
  "pipeline_completed": false,
  "next_stage_id": "uuid"
}
```

**`bid.rejected`** — fired when a bid expires or the request closes without acceptance:
```json
{
  "event_id": "uuid",
  "event_type": "bid.rejected",
  "bid_id": "uuid",
  "request_id": "uuid",
  "reason": "request_expired"
}
```

### Responding to webhooks

Return HTTP 2xx within the timeout (default 30s). Any non-2xx or timeout is treated as a failure. Ficium retries with exponential backoff: 5s → 25s → 125s (3 attempts). After 10 consecutive failures your webhook endpoint is auto-disabled; reset it in the portal.

**Idempotency** — use `X-Ficium-Delivery` as an idempotency key. The same delivery may be retried multiple times.

---

## 5. Replay protection

Check `X-Ficium-Timestamp` on every request. Reject if the timestamp is more than 5 minutes old:

```python
import time

def is_timestamp_valid(timestamp_header: str, tolerance_seconds: int = 300) -> bool:
    try:
        ts = int(timestamp_header)
        return abs(time.time() - ts) <= tolerance_seconds
    except (ValueError, TypeError):
        return False
```

---

## 6. Error responses

All errors return standard JSON:

```json
{
  "detail": "API key missing required scope: bids:write"
}
```

| Status | Meaning |
|--------|---------|
| `401` | Missing, invalid, expired, or revoked API key |
| `403` | Key valid but missing required scope |
| `404` | Resource not found |
| `409` | Business logic conflict (bid window closed, duplicate bid, stage not in_progress) |
| `422` | Validation error (missing or invalid fields) |
| `503` | Upstream DB unavailable (retry with backoff) |

---

## 7. Rate limits

No hard rate limits are enforced in the current release. Please keep polling intervals to at least 60 seconds for `/v1/requests`. Use webhooks instead of polling wherever possible.

---

## 8. Environments

| Environment | Base URL |
|-------------|---------|
| Production | `https://ficium-portal-api-production.up.railway.app` |
| Sandbox | _(coming soon — contact Ficium)_ |

---

## 9. Support

Technical integration support: **kishan.jeebun@ficium.net**

OpenAPI spec: `GET /openapi.json` (machine-readable, importable into Postman/Insomnia)
