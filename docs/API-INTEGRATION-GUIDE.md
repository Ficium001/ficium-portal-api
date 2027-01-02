# Ficium Bank API: integration guide

For the engineers who connect a bank's own systems to Ficium.

- **You call us**: read requests, place bids, move deals forward.
- **We call you**: signed webhooks when something happens.

| Environment | Base URL |
|---|---|
| UAT | `https://portal-api-uat.ficium.net` |
| Production | Ficium gives it to you at go-live |

<!-- The site at /v1/docs shows the guide up to here on its first page. -->

This guide is also at `<base URL>/v1/docs`, with every call, field and event, samples in five
languages and a form to try each call. As a file for Postman or a client generator:
`<base URL>/v1/openapi.json`. Both are open, no key needed.

---

## Get a key

1. In the portal, an administrator opens **Developers > API keys**, names the key after the
   system that will use it and picks what it may do.
2. The key (`fic_live_...`) is shown **once**. Put it in your vault. Ficium keeps only a fingerprint
   of it and cannot show it again.
3. A **second administrator** approves it in **Approvals**. Until then it answers `401` and says so.

| Scope | What the key can do |
|---|---|
| `marketplace:read` | See the open requests you can bid on |
| `bids:read` | See your own bids and what became of them |
| `bids:write` | Place and improve bids |
| `pipeline:read` | Read your deals: terms, stages, documents asked for, credit decisions, bookings |
| `clients:read` | Read who the client is, once they accepted your bid. **Personal data** |
| `pipeline:write` | Complete deal stages, record credit decisions and bookings |
| `tests:write` | Create test requests and answer as their client (UAT only) |
| `analytics:read` | Read your totals |

Use one key per system, with only the scopes it needs. A key works for a year at most; choose less
if your policy asks for it.

**Replace a key** before it ends: press **Replace** next to it. The new one may do the same, is shown
once and is approved like any other. From then **both work** for as long as you chose (1, 7 or 30
days), so you can switch over without a gap. Your administrators are told 30 days and again 7 days
before a key ends.

**Revoke a key** (one administrator is enough) and it stops at the next call.

---

## Call the API

```http
GET /v1/bids HTTP/1.1
Host: portal-api-uat.ficium.net
Authorization: Bearer fic_live_...
```

Bodies and answers are JSON. Times are UTC (ISO 8601). **Rates are fractions**: `0.0875` is 8.75 %
a year. Amounts are in the request's currency. New fields may be added to an answer at any time, so
ignore the ones you don't know. Anything that would break you goes to `/v2`.

### Read long lists

Requests, bids and deals come newest first, up to 100 at a time (`limit`). While `next_cursor` is not
null there is more: send it as `cursor`, with the same filters. New rows meanwhile don't move your
place, so nothing is missed or read twice.

To keep a copy up to date, ask only for what changed:

```http
GET /v1/pipeline?updated_since=2027-01-05T00:00:00Z
```

You get what is new or changed since then, oldest change first. Next time, start five minutes before
your last run began, and overwrite what you have by its id: something may come twice, never too late.

### Send it again

When a connection drops you don't know whether a call worked. Send it again: the same call does
nothing twice, and you get the first answer.

- **Bids and test requests** need your own reference in `Idempotency-Key` for that.
- **Stages, credit decisions, bookings and closures** need nothing: the deal itself shows it was done.

The same call with other values is refused with `conflict`.

### Find a call

Every answer carries an **`X-Request-Id`**, the same as `request_id` in an error. Your administrators
find that call in the portal under **Developers > API calls**: time, address, answer, reason and what
to do, for 90 days, including calls with a key that no longer works. Request bodies and query values
are not kept. Quote the id to Ficium and we find the call too. You may
send your own in the request (up to 64 letters, digits, `.`, `_` or `-`) and it is kept.

### When calls start failing

Your administrators get a notification and an email when a quarter of your calls fail over ten
minutes, or over an hour if you make few. They can change that share, or switch it off, under
**Developers > API overview**. `not_found` and `conflict` don't count: they are answers about your data.

### Limits

600 calls a minute for each key, of which 60 may be new bids and 60 improvements. Answers say
what is left: `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset` (unix seconds).
Webhooks save you from polling.

---

## Errors

Every error, on every route, has the same shape:

```json
{"error": "missing_scope",
 "detail": "This API key does not have the scope bids:write. Create a key with it under Developers > API keys.",
 "request_id": "6f1f0f7e2c0d4b7c9a5e8b3d1c2a4f60"}
```

Let your code act on `error`: a code never changes its meaning. `detail` is for people and may be
reworded. New codes may be added, so treat one you don't know by its status.

| `error` | Status | What it means | What to do |
|---|---|---|---|
| `missing_api_key` | 401 | No API key was sent. | Send `Authorization: Bearer fic_live_...` with every call. |
| `invalid_api_key` | 401 | We do not know this key. | Check that all of it was copied, and nothing else. |
| `api_key_not_approved` | 401 | The key waits for approval. | A second administrator approves it in the portal, under Approvals. |
| `api_key_rejected` | 401 | The key was not approved. | Create a new one. |
| `api_key_expired` | 401 | The key has ended. | Create a new one. Next time replace it before it ends: both work while you switch. |
| `api_key_revoked` | 401 | An administrator stopped this key. | Create a new one for this system. |
| `not_an_api_key` | 403 | A portal sign-in was sent, not an API key. | Create a key in the portal, under API keys. |
| `institution_suspended` | 403 | Your institution is suspended. | Contact Ficium. |
| `institution_not_live` | 403 | Your institution is not live on Ficium yet. | Requests and bids open once Ficium approves it. |
| `missing_scope` | 403 | The key does not have this permission. | Create a key with the permission that the message names. |
| `forbidden` | 403 | Not allowed for your institution. | Contact Ficium if you expected this to work. |
| `not_found` | 404 | It does not exist, or is not yours. | Check the id, and that it comes from the same environment. |
| `unknown_address` | 404 | There is no such address. | Compare it with the reference, letter by letter. |
| `method_not_allowed` | 405 | This address does not take this method. | The message says which it takes. |
| `conflict` | 409 | Not possible in the current state. | The message says why. Read the bid or the deal again before you retry. |
| `invalid_input` | 422 | Something is missing or wrong. | The message and `fields` name what to correct. The same call will fail again. |
| `rate_limited` | 429 | Too many calls. | Try again after the seconds in `Retry-After`. Webhooks save you from polling. |
| `internal_error` | 500 | Our fault. | Try again later. If it stays, send Ficium the `request_id`. |
| `unavailable` | 503 | Ficium is busy. | Try again after the seconds in `Retry-After`. |
| `channel_paused` | 503 | Ficium has paused the bank API. | Try again after the seconds in `Retry-After`. |

With `invalid_input` you also get `fields`: `[{"field": "rate", "message": "..."}]`.

---

## Bid

Read the requests you can bid on: your products, your market, still open. The client is anonymous.

```http
GET /v1/requests?product_type=personal_loan&amount_min=50000&limit=20
```

```json
{
  "total": 47, "limit": 20, "next_cursor": "bnwyMDI3...",
  "requests": [{
    "request_id": "3f8a1b2c-...",
    "product_type": "personal_loan",
    "status": "open",
    "bid_window_closes_at": "2027-01-08T14:00:00Z",
    "created_at": "2027-01-05T09:12:44Z",
    "updated_at": "2027-01-05T09:12:44Z",
    "allocation_mode": null,
    "client_tier": {"source": "bank", "code": "B", "name": "Strong"},
    "department": {"key": "retail", "name": "Retail", "owner": "Anjali Doe"},
    "section": {"key": "retail", "name": "Retail", "owner": "Anjali Doe"},
    "facts": {"product": "personal_loan", "amount": 250000, "term_months": 60, "currency": "MUR",
              "risk_tier": "B", "ficium_score": 712},
    "already_bid": false
  }]
}
```

`client_tier` is yours when your bank set its own tiers (Setup › Client tiers), otherwise Ficium's.
`GET /v1/bids` gives the tier each bid was made under; it never changes afterwards.
`department` is where the request went inside your bank, and who looks after it, if you send requests to departments. `section` is the same, under its older name.

Then place your bid:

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
| `202 {"status": "pending_approval", "id": null}` | Your bank asks for a second person on offers. Somebody other than the person who asked for the key approves it in **Approvals**; then it is in `GET /v1/bids` |
| `409` or `422` | Refused; `detail` says why |

- **Counter-offer**: when the client doesn't qualify for the amount they asked, send a lower
  `amount_offered`, and say why in `counter_reason` (up to 300 characters). The client reads both.
- **`Idempotency-Key`** (8 to 100 characters, your own reference) makes a retry safe: the same key
  never places a second bid. Always send one.
- **State every fee.** Ficium works out the instalment, total cost and APR from what you send and
  returns them in `fee_structure.quote`. An unknown field in `fee_structure` is refused, because
  the APR would leave it out.
- Optional in `fee_structure`: `"reference": {"code": "PLR", "margin_pct": 1.5}` (one of your own
  reference rates) and `"late_charges": "..."` (required in some markets).

Improve a live bid, for the client's benefit only and before the window closes:
`POST /v1/bids/{bid_id}/improve` with `{"rate": 0.085}`.

**When a client accepts**, answer by the date the client sees: `POST /v1/bids/{bid_id}/answer` with
`{"answer": "confirmed"}`, or `{"answer": "declined", "reason": "repayments_too_high"}`. If you run the deal on Ficium,
your credit decision answers for you. After a no you can no longer read who the client is.

---

## Work a deal

A won bid opens a deal. You learn of it from the `bid.accepted` webhook, which names the deal
(`loan_id`) and its first stage (`stage_id`).

**Open the client and the loan in your own systems** without typing anything again:

| Read | Call | Scope |
|---|---|---|
| The deal: accepted terms and fees, stages, documents, decisions, booking | `GET /v1/pipeline/{loan_id}` | `pipeline:read` |
| Your deals, newest first (`?status=active`) | `GET /v1/pipeline` | `pipeline:read` |
| The client: name, contact details, date of birth, ID number, and the figures they gave | `GET /v1/bids/{bid_id}/client` | `clients:read` |

```json
{"bid_id": "9c1d...", "request_id": "3f8a...", "loan_id": "77aa...", "revealed_at": "2027-01-06T09:30:00Z",
 "full_name": "...", "email": "...", "phone": "...", "address": "...", "date_of_birth": "1988-04-12",
 "document_label": "NIC", "document_number": "...",
 "facts": {"product": "personal_loan", "amount": 250000, "gross_monthly_income": 85000}}
```

The client's call answers `404` until they accept, and takes 60 reads a minute for each key. Give `clients:read` only to the system that opens the account, keep the answer out of your
logs, and expect every read in your audit log. Files the client uploaded are read in the portal.

Then move the deal forward:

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
`declined` (send `reason`). Each condition becomes a required document on the payout stage, so
that stage answers `409`, naming what is open, until your staff verify or waive it in the portal.

```json
{"core_reference": "LN-000817", "booked_on": "2027-01-20", "disbursed_amount": 250000}
```

Your totals: `GET /v1/analytics/summary?days=30`.

---

## Receive webhooks

### Set up

1. An administrator opens **Developers > Webhooks**, enters your address and picks events.
   It must be `https://` with a valid certificate and reachable from the internet.
2. The signing secret (`whsec_...`) is shown **once**. Put it in your vault.
3. A second administrator approves it in **Approvals**. Changing the address or the events is approved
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

**Replace the secret**: press **New secret** on the endpoint. It is shown once. For the time you
choose, every message is signed with both, so nothing is lost while you switch. If the old one
leaked, choose "Stop it now". One administrator is enough.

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

Every event is in the portal under **Developers > Events**, with what we sent and your server's last
answer, for 90 days. **Send again** there repeats one event, and on the endpoint all that were never
delivered. The `webhook-id` stays the same.

### Events

Each has `event_id`, `event_type` and `occurred_at`, then:

| Event | When | Fields |
|---|---|---|
| `request.new` | A client posted a request you can bid on | `request_id`, `product_type`, `amount`, `term_months`, `test` (true for your own test request) |
| `request.rejected` | Your bank declined a request | `request_id`, `reason` |
| `bid.accepted` | A client accepted your bid | `bid_id`, `request_id`, `loan_id`, `stage_id`, `deal_amount`, `deal_rate` (a fraction), `deal_term_months` |
| `bid.rejected` | Another bank was chosen, the request closed, or your bid lapsed | `bid_id`, `request_id`, `reason` |
| `bid.answered` | Your bank said yes or no to a client who accepted its bid | `bid_id`, `request_id`, `answer`, `reason` |
| `identity.revealed` | The client's details can be read, in the portal and with `GET /v1/bids/{bid_id}/client` | `bid_id`, `request_id`, `loan_id` |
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

## Test without a client

In UAT you play the client yourself, so you can run your integration from the request to the booking
as often as you like. In the portal: **Setup > Test requests**. By API, with the `tests:write` scope:

1. `POST /v1/test-requests` makes a request that looks like a client's: `strong`, `average` or `weak`.
   Your webhook gets `request.new`, and your Autobid rules look at it.
2. Bid on it as you would on any other.
3. `POST /v1/test-requests/{request_id}/answer` with `accept` starts the deal and sends `bid.accepted`
   and `identity.revealed`, with an invented client to read. `reject` and `cancel` send `bid.rejected`.
4. Move the deal through its stages and record the booking.

Only your bank sees these requests. They carry `"test": true`, their reference starts with `TEST-`, no
client is told, no fee is charged and no market figure counts them. They do count towards your own
limits, reports and Autobid's daily caps. You can have 50 open at a time.

---

## Before go-live

- [ ] A test request went from `request.new` to a booking without anyone touching it

- [ ] Keys and secrets are in a vault, one key per system
- [ ] Webhook signatures and timestamps are checked, on the raw body
- [ ] A repeated `webhook-id` changes nothing
- [ ] Bids carry an `Idempotency-Key`
- [ ] A call that got no answer is sent again
- [ ] Lists are read until `next_cursor` is null
- [ ] `429` and `503` wait for `Retry-After`
- [ ] Your code acts on `error`, not on `detail`
- [ ] You have replaced a key and a webhook secret once, in UAT
- [ ] Your logs keep `X-Request-Id`

Questions: **kishan.jeebun@ficium.net**, with the `X-Request-Id` of the call.
