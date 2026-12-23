# Ficium Bank API: integration guide

For the engineers who connect a bank's own systems to Ficium.

- **You call us** (section 2 to 4): read requests, place bids, move deals forward.
- **We call you** (section 5): signed webhooks when something happens.

Every route, field and answer: `<base URL>/v1/docs`. The same as a file for Postman or a client
generator: `<base URL>/v1/openapi.json`. Both are open, no key needed.

| Environment | Base URL |
|---|---|
| UAT | `https://portal-api-uat.ficium.net` |
| Production | Ficium gives it to you at go-live |

---

## 1. Get a key

1. In the portal, an administrator opens **Setup > Institution > API keys**, names the key after the
   system that will use it and picks what it may do.
2. The key (`fic_live_...`) is shown **once**. Put it in your vault. Ficium keeps only a fingerprint
   of it and cannot show it again.
3. A **second administrator** approves it in **Inbox**. Until then it answers `401` and says so.

| Scope | What the key can do |
|---|---|
| `marketplace:read` | See the open requests you can bid on |
| `bids:read` | See your own bids and what became of them |
| `bids:write` | Place and improve bids |
| `pipeline:write` | Complete deal stages, record credit decisions and bookings |
| `analytics:read` | Read your totals |

Use one key per system, with only the scopes it needs. A key works for a year at most; choose less
if your policy asks for it.

**Replace a key** before it ends: create a new one, have it approved, switch your system over, then
revoke the old one. Both work in between, so nothing stops.

**Revoke a key** (one administrator is enough) and it stops at the next call.

---

## 2. Call the API

```http
GET /v1/bids HTTP/1.1
Host: portal-api-uat.ficium.net
Authorization: Bearer fic_live_...
```

Bodies and answers are JSON. Times are UTC (ISO 8601). **Rates are fractions**: `0.0875` is 8.75 %
a year. Amounts are in the request's currency. New fields may be added to an answer at any time, so
ignore the ones you don't know. Anything that would break you goes to `/v2`.

### Errors

```json
{"detail": "This API key does not have the scope bids:write. Create a key with it in Setup > Institution > API keys."}
```

| Status | Meaning | What to do |
|---|---|---|
| `401` | No key, or it is wrong, waiting for approval, expired or revoked. `detail` says which | Fix the key |
| `403` | The key lacks the scope, or your bank is suspended | Don't retry |
| `404` | Not found, or not yours | Don't retry |
| `409` | Refused by a rule: window closed, one offer per request, stage not active | Read `detail` |
| `422` | A field is missing or wrong | Fix the request |
| `429` | Too many calls | Wait `Retry-After` seconds |
| `500` | Our fault | Retry later. The body has a `request_id` |
| `503` | Busy or being updated | Retry after `Retry-After` seconds, or 5 |

Every answer carries an **`X-Request-Id`**. Quote it to Ficium and we find that exact call. You may
send your own in the request (up to 64 letters, digits, `.`, `_` or `-`) and it is kept.

### Limits

600 calls a minute for each key, of which 60 may be new bids and 60 improvements. Answers say
what is left: `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset` (unix seconds).
Webhooks save you from polling.

---

## 3. Bid

```http
GET /v1/requests?product_type=personal_loan&amount_min=50000&limit=20
```

```json
{
  "total": 47, "limit": 20, "offset": 0,
  "requests": [{
    "request_id": "3f8a1b2c-...",
    "product_type": "personal_loan",
    "status": "open",
    "bid_window_closes_at": "2027-01-08T14:00:00+00:00",
    "created_at": "2027-01-05T09:12:44+00:00",
    "allocation_mode": "single",
    "facts": {"product": "personal_loan", "amount": 250000, "term_months": 60, "currency": "MUR",
              "risk_tier": "B", "ficium_score": 712},
    "already_bid": false
  }]
}
```

Only requests you can bid on: your products, your market, still open. The client is anonymous.

```http
POST /v1/bids
Idempotency-Key: los-2027-000123
```

```json
{
  "request_id": "3f8a1b2c-...",
  "rate": 0.0875,
  "rate_type": "fixed",
  "amount_offered": 250000,
  "term_months": 60,
  "rate_valid_days": 30,
  "conditions": "Subject to income verification.",
  "fee_structure": {
    "fees": [
      {"label": "Processing fee", "type": "percent", "value": 1, "when": "upfront"},
      {"label": "Account fee", "type": "fixed", "value": 100, "when": "monthly"}
    ]
  }
}
```

| Answer | Meaning |
|---|---|
| `201 {"status": "submitted", "id": "..."}` | The client has your offer |
| `202 {"status": "pending_approval", "id": null}` | Your bank asks for a second person on offers. Somebody other than the person who asked for the key approves it in **Inbox**; then it is in `GET /v1/bids` |
| `409` or `422` | Refused; `detail` says why |

- **`Idempotency-Key`** (8 to 100 characters, your own reference) makes a retry safe: the same key
  never places a second bid. Always send one.
- **State every fee.** Ficium works out the instalment, total cost and APR from what you send and
  returns them in `fee_structure.quote`. An unknown field in `fee_structure` is refused, because
  the APR would leave it out.
- Optional in `fee_structure`: `"reference": {"code": "PLR", "margin_pct": 1.5}` (one of your own
  reference rates) and `"late_charges": "..."` (required in some markets).

Improve a live bid, for the client's benefit only and before the window closes:
`POST /v1/bids/{id}/improve` with `{"rate": 0.085}`.

---

## 4. Work a deal

A won bid opens a deal. You learn of it from the `bid.accepted` webhook, which names the deal
(`loan_id`) and its first stage (`stage_id`).

| Step | Call |
|---|---|
| A stage is done | `PUT /v1/pipeline/{loan_id}/stages/{stage_id}/advance` with `{"note": "..."}` |
| Your credit system decided | `POST /v1/pipeline/{loan_id}/credit-decision` |
| What a booking needs | `GET /v1/pipeline/{loan_id}/booking/requirements` |
| Booked in core banking | `POST /v1/pipeline/{loan_id}/booking` |
| Correct a booking | `PUT /v1/pipeline/{loan_id}/booking` |
| The account ended | `POST /v1/pipeline/{loan_id}/booking/closure` |

Completing a stage answers with `next_stage_id`, and so does the `pipeline.stage_changed` webhook.
`"status": "awaiting_approval"` means a colleague must approve that stage in the portal first. A
stage with required documents cannot be completed until they are verified there.

```json
{"outcome": "approved_with_conditions", "external_reference": "CR-2027-0042",
 "conditions": ["Proof of income"]}
```

`outcome` is `approved`, `approved_with_conditions` (send `conditions`), `referred_back` or
`declined` (send `reason`).

```json
{"core_reference": "LN-000817", "booked_on": "2027-01-20", "disbursed_amount": 250000}
```

Your totals: `GET /v1/analytics/summary?days=30`.

---

## 5. Receive webhooks

### Set up

1. An administrator opens **Setup > Institution > Webhooks**, enters your address and picks events.
   It must be `https://` with a valid certificate and reachable from the internet.
2. The signing secret (`whsec_...`) is shown **once**. Put it in your vault.
3. A second administrator approves it in **Inbox**. Changing the address or the events is approved
   the same way; the old ones stay in use until then.
4. Press **Send test**. The portal shows what your server answered.

### What arrives

```http
POST /your/path HTTP/1.1
Content-Type: application/json
webhook-id: 0b0e9f1c-6a51-4c8e-9a57-0a4bd5c1e6f2
webhook-timestamp: 1767600000
webhook-signature: v1,K5oZfzN95Z9UVu1EsfQmfVNQhnkZ2pj9o9NDN/H/pI4=

{"event_id":"0b0e9f1c-...","event_type":"bid.accepted","occurred_at":"2027-01-05T08:00:00+00:00","bid_id":"..."}
```

### Check that it is from us

This is the open [Standard Webhooks](https://www.standardwebhooks.com) format, so most languages
have a ready library: give it your secret, the three headers and the **raw** body. By hand:

```python
import base64, hashlib, hmac, time

def from_ficium(secret: str, headers: dict[str, str], body: bytes) -> bool:
    sent_at = headers["webhook-timestamp"]
    if abs(time.time() - int(sent_at)) > 300:           # too old: somebody may be replaying it
        return False
    signed = f"{headers['webhook-id']}.{sent_at}.".encode() + body
    key = base64.b64decode(secret.removeprefix("whsec_"))
    ours = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return any(hmac.compare_digest(s, f"v1,{ours}") for s in headers["webhook-signature"].split())
```

```javascript
const crypto = require("crypto");

function fromFicium(secret, headers, body) {            // body: the raw Buffer, not parsed JSON
  const sentAt = headers["webhook-timestamp"];
  if (Math.abs(Date.now() / 1000 - Number(sentAt)) > 300) return false;
  const key = Buffer.from(secret.replace("whsec_", ""), "base64");
  const ours = "v1," + crypto.createHmac("sha256", key)
    .update(`${headers["webhook-id"]}.${sentAt}.`).update(body).digest("base64");
  return headers["webhook-signature"].split(" ").some(
    (s) => s.length === ours.length && crypto.timingSafeEqual(Buffer.from(s), Buffer.from(ours)));
}
```

The signature header can hold several, separated by spaces: accept the message if one matches.

### Answer

- Answer any **2xx within 15 seconds**. Store the event first and work on it afterwards.
- **Ignore a `webhook-id` you already have**: a retry carries the same one.
- Events can arrive out of order. Trust `occurred_at`, not the order.

### When you don't answer

| | |
|---|---|
| We try again | after 5 s, 5 min, 30 min, 2 h, 5 h, 10 h, 14 h, 20 h and 24 h: 10 attempts in about 3 days |
| After 30 minutes without success | your administrators get a notification and an email |
| After 3 days without success | the endpoint is switched off; they are told again |
| When it answers again | everything that waited is sent at once |
| While it is switched off or paused | events wait up to 7 days |

Every attempt is in the portal under **Setup > Institution > Webhooks > Log**, with your server's
answer, for 90 days.

### Events

Each has `event_id`, `event_type` and `occurred_at`, then:

| Event | When | Fields |
|---|---|---|
| `request.new` | A client posted a request you can bid on | `request_id`, `product_type`, `amount`, `term_months` |
| `request.rejected` | Your bank declined a request | `request_id`, `reason` |
| `bid.accepted` | A client accepted your bid | `bid_id`, `request_id`, `loan_id`, `stage_id`, `deal_amount`, `deal_rate` (a fraction), `deal_term_months` |
| `bid.rejected` | Another bank was chosen, the request closed, or your bid lapsed | `bid_id`, `request_id`, `reason` |
| `identity.revealed` | The client's details are now in the portal | `bid_id`, `request_id`, `loan_id` |
| `pipeline.stage_changed` | A stage was completed or waits for approval, whoever moved it | `loan_id`, `stage_id`, `stage_key`, `new_status`, `pipeline_completed`, `next_stage_id`, `note` |
| `deal.credit_decided` | A credit decision was recorded | `loan_id`, `outcome`, `conditions`, `reason`, `external_reference`, `decided_at`, `deal_status` |
| `deal.booked`, `deal.booking_corrected` | A booking was recorded or corrected | `loan_id`, `core_reference`, `booked_on`, `disbursed_amount`, `disbursed_on`, `monthly_amount`, `term_months` |
| `deal.booking_closed` | A booked account ended | `loan_id`, `core_reference`, `closed_on`, `reason` |
| `deal.closed` | A deal ended without a booking | `loan_id`, `outcome` (`declined` or `withdrawn`), `reason` |
| `approval.requested`, `approval.completed`, `approval.rejected` | An approval started or ended | `instance_id`, `entity_type`, `entity_id` |
| `approval.stage.completed` | One step of it ended | `instance_id`, `seq`, `outcome` |
| `approval.sla.breached` | A step is late | `instance_id`, `stage_id` |
| `approval.escalated` | A late step moved up | `instance_id`, `escalate_to_template_id`, `entity_type`, `entity_id` |
| `approval.withdrawn` | The approval was withdrawn | `instance_id`, `reason`, `actor` |
| `approval.expired` | The approval ran out of time | `instance_id` |
| `esign.completed`, `esign.declined` | A document was signed by all, or refused | `envelope_id`, `entity_type`, `entity_id`, `reason` (refused) |
| `esign.expired` | A document was not signed in time | `envelope_id` |

Ficium never puts a client's name, contact details or documents in an event. `note`, `conditions` and
`reason` are your own colleagues' or systems' words.

---

## 6. Before go-live

- [ ] Keys and secrets are in a vault, one key per system
- [ ] Webhook signatures and timestamps are checked, on the raw body
- [ ] A repeated `webhook-id` changes nothing
- [ ] Bids carry an `Idempotency-Key`
- [ ] `429` and `503` wait for `Retry-After`
- [ ] The end date of each key is in your calendar
- [ ] Your logs keep `X-Request-Id`

Questions: **kishan.jeebun@ficium.net**, with the `X-Request-Id` of the call.
