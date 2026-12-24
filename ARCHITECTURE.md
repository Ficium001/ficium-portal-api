# ficium-portal-api — Architecture

_Last updated: 23 December 2026 (API keys, sessions, webhooks; the rest 1 July 2026)_

The portable data API for the Ficium Portal and the primary integration point for institution bank systems. It verifies ficium-auth RS256 tokens (portal users) and institution API keys (machine-to-machine), enforces RLS, and manages the full marketplace + pipeline lifecycle. For the full platform picture, see `ficium-portal/ARCHITECTURE.md`.

---

## 1. Core idea

The Portal's security model lives in the **database**: RLS policies and `SECURITY DEFINER` functions that resolve the caller through `auth.uid()`. This service replicates PostgREST's behaviour:

1. Verify the caller (RS256 JWT or SHA-256 API key lookup).
2. Open a DB transaction and `set_config('request.jwt.claims', <claims>, true)` + `SET LOCAL ROLE authenticated`.
3. Run the existing queries — RLS enforces tenant isolation unchanged.

No business logic is duplicated from the database; the API is a thin, portable shell around the SQL security layer.

---

## 2. Structure

```
app/
  api/        institutions, members, groups, approvals, marketplace, catalog,
              documents, benefits, pipeline, pipeline_templates, notifications,
              admin, auth_provision, public,
              api_keys, webhooks,          ← key management
              v1/marketplace, v1/docs      ← /v1, the bank API
  core/       config.py, db.py, security.py (JWT),
              api_keys.py (key verification), webhooks.py (queue + sender)
  deps.py     current_claims (people) / api_key_claims (bank systems) / require_scope
  main.py     app + router wiring
db/
  000_auth_shim.sql, 001_workflow.sql, 003_expiry_notify.sql, 004_accept_bid_reveal.sql
docs/
  ADR-001 … ADR-002 … API-INTEGRATION-GUIDE.md
```

---

## 3. Deployment topology

```
┌─────────────────────────────────────────────────────────────────────────────┐
│  Institution LOS / Middleware / Scripts                                      │
│  Bearer: fic_live_<hex>  (API key)                                          │
└─────────────────────────┬───────────────────────────────────────────────────┘
                          │                Bearer: RS256 JWT
                          │        ┌───────────────────────────────────────┐
                          │        │   ficium-portal (Vercel SPA)          │
                          │        │   Browser — human operators           │
                          │        └───────────────┬───────────────────────┘
                          │                        │
                          ▼                        ▼
               ┌──────────────────────────────────────────────────┐
               │              ficium-portal-api                    │
               │              (FastAPI · Railway)                  │
               │                                                   │
               │  /api-keys   /webhooks   /v1/*                   │
               │  api_keys.py — SHA-256 key lookup                │
               │  webhooks.py — queue, signed delivery, retry     │
               │                                                   │
               │  /institutions  /members  /marketplace  etc.      │
               │  security.py — RS256 JWT + JWKS cache            │
               │  deps.py — current_claims / api_key_claims       │
               │  tenant_session() — SET jwt.claims + ROLE        │
               └──────────┬──────────────────────┬───────────────┘
                          │                      │
           psycopg2       │  :6543, TLS          │  HTTPS, HMAC-signed
           tx pooler      ▼                      ▼  (integration contract)
          ┌───────────────────────────┐ ┌────────────────────────────┐
          │  Portal DB (Institution)  │ │  ficium.net (borrower app) │
          │  egwobcajdlragubtkpqp    │ │  /api/internal?op=events   │
          │  ap-southeast-1          │ │  (I2B key)                 │
          │                          │ │                            │
          │  institution.*           │ │  inbound from it:          │
          │   └── api_key            │ │  /integration/v1/events    │
          │   └── webhook            │ │  /integration/v1/acceptances│
          │   └── webhook_delivery   │ │  (B2I / acceptance keys)   │
          │  marketplace.*           │ └────────────────────────────┘
          │  governance.*            │
          │  catalog.*               │
          │  audit.*                 │        ┌────────────────────┐
          └───────────────────────────┘        │   ficium-auth      │
                                               │  (Railway)         │
                          JWKS (5 min cache)◄──┤  /.well-known/     │
                                               │  jwks.json         │
                                               └────────────────────┘
```

There is **no connection to the App DB**. Since October 2026 everything exchanged with the
borrower app goes through the signed integration contract (`ficium-integration`); the old
`APP_DATABASE_URL` pool and the `X-Service-Secret` routes (`/public/requests/*`) are gone.
(`/esign/public/*` is unrelated: the signer ceremony, authorised by an unguessable token.)

---

## 4. Two authentication paths

### 4a. RS256 JWT (portal users)

`app/core/security.py` — `verify_token()`:
1. Decode token header → extract `kid`.
2. Fetch JWKS from ficium-auth (cached 5 min; force-refresh on unknown kid).
3. Verify RS256 signature, `iss=ficium-auth`, `aud=authenticated`, `exp`.
4. Return claims dict. `deps.current_claims()` wraps this as a FastAPI dependency.
5. `tenant_session(claims)` opens DB transaction, runs `SET request.jwt.claims` + `SET LOCAL ROLE authenticated`.

### 4b. Institution API keys (machine-to-machine)

`app/core/api_keys.py` — `verify_api_key()`:
1. Key format: `fic_live_<64 hex chars>` (32 random bytes).
2. SHA-256(raw_key) → lookup in `institution.api_key.key_hash`.
3. Validate: `active=true`, `mc_status='approved'`, `revoked_at IS NULL`, `expires_at > now()`.
4. The bank is not suspended, and `last_used_at` + `last_used_ip` are updated (at most once a minute).
5. Return `{institution_id, scopes, key_id, auth_method="api_key"}`.

`deps.api_key_claims()` accepts keys only and `deps.current_claims()` people only. `deps.require_scope("scope")` names what a `/v1` route needs.

An administrator asks for a key and a second administrator approves it (`institution.request_api_key`, `governance.approve_action`, db/116). Only the SHA-256 hash is stored; the key is shown once.

---

## 5. Three DB session types

| Session | DSN variable | Role | RLS | When used |
|---------|-------------|------|-----|-----------|
| `tenant_session(claims)` | `DATABASE_URL` | `authenticated` | Enforced | All institution data routes (JWT path) |
| `service_session()` | `DATABASE_URL` | `portal_service` | Bypassed | API key routes, webhooks, admin, s2s |

API key routes use `service_session()` with explicit `WHERE institution_id = :iid` filtering from claims — the equivalent of RLS but at the SQL layer, since API keys don't carry JWT claims for `auth.uid()`.

The role lasts for one transaction, so `_session()` takes it again at the start of each one: code that commits and carries on keeps its caller's rights, and the login itself (`portal_api`) has none.

**Nothing may wait for the database on the event loop.** Sessions are synchronous, so routes and helpers that use one are `def` (FastAPI runs them in a thread); `async def` code hands the work over with `run_in_threadpool`, and a `def` route calls an async helper through `core/aio.py`. `tests/test_no_db_on_event_loop.py` checks it. There are two pools, one for the connection a request holds and one for short sessions inside it, so a request never waits for a connection it holds itself.

---

## 6. Webhooks

`app/core/webhooks.py`:

```
queue_event(conn, institution_id, "deal.booked", {...})     in the change's own transaction
  → institution.queue_webhook_event(): one institution.webhook_delivery row per approved endpoint
    that wants the event; status pending

run_forever()                                               every 2 s, on every replica
  → claim(): due rows, FOR UPDATE SKIP LOCKED, leased for 60 s; healthy endpoints first,
             5 at a time per endpoint, 1 while it is failing
  → POST to the address that was just checked (core/ssrf.py), signed over id, time and body
  → finish(): delivered, or next_retry_at (10 attempts in about 3 days)
              30 minutes without success → administrators told; 3 days → switched off, told again
              an endpoint that answers again gets everything that waited at once
  → tidy(): gives up events that waited 7 days for a paused endpoint, drops the log after 90 days
```

A process that dies mid-send loses nothing: its lease ends and another takes the row. The receiver recognises a repeat by `webhook-id`. `bid.rejected` is queued by a trigger on `marketplace.bid`, because bids are closed in the database.

---

## 7. /v1/ versioned public API

All routes under `/v1/` form a stable, versioned contract for institution integrations. Breaking changes will go under `/v2/`. Key design properties:

- API keys only; people use the portal's own routes, where their group's permissions apply
- Scope-gated at the dependency layer (`require_scope`)
- Server-enforced compliance check on bid submission (`product_config` lookup)
- Explicit `WHERE institution_id` filtering throughout (no RLS reliance for API key callers)
- Queues webhooks in the transaction of the change they report
- Its own reference at `/v1/docs` and `/v1/openapi.json`, made from the routes and their models; `/docs` (every route) in development only
- Every answer is built from a model (`v1/schemas.py`): a field that is not in it never leaves
- Every call is logged, added up by hour, and watched: the bank is told when its calls start failing

---

## 8. Marketplace lifecycle

```
New request (borrower app → portal-api):
  borrower app outbox → POST /integration/v1/events  (HMAC, B2I key)
  → request stored in the Portal DB, banks notified, autobid scheduled

Bid submission (API key path — LOS):
  POST /v1/bids
  → compliance gate (product_config check)
  → INSERT marketplace.bid
  → 201, or 202 while a second person in the bank must approve

Bid submission (JWT path — portal human):
  POST /marketplace/bids
  → governance.submit_for_approval()
  POST /approvals/{id}/approve (checker)
  → INSERT marketplace.bid
  → pg_net → bid-notify → Resend email

Bid acceptance (borrower):
  POST /integration/v1/acceptances  (HMAC, acceptance key; synchronous)
  → marketplace.accept_bid() atomic:
      bid → accepted, others → rejected
      request → accepted, bid_acceptance PII row
      pipeline created from institution.pipeline_template
  → queue_event(bid.accepted) → institution webhook

Pipeline advance (LOS):
  PUT /v1/pipeline/{id}/stages/{sid}/advance
  → stage: active → completed
  → next stage: pending → active (or pipeline completed)
  → queue_event(pipeline.stage_changed)

Bid window close:
  Maintenance loop (in-process, app/maintenance.py; needs MAINTENANCE_CLOSE_EXPIRED_ENABLED=true)
  → marketplace.close_expired_windows()
```

---

## 9. Portability (non-Supabase deployments)

An on-premise bank does not get a copy of this service. It runs `connector/` beside its own database,
whatever make that is, and its clients are only there (`app/core/onprem/`, ficium-infra ADR 0010):

```
a client accepts   -> keep.client(): a reference is stored here, the client is queued for the bank, sealed
the connector      -> POST /connector/v1/poll, stores it, says done; our sealed copy is deleted
a screen opens     -> the route answers with references -> FillAnswers asks the connector once -> real values
```

A route that stores something about a client calls `keep.text()`, `keep.file_name()` or `keep.path()`; one that
uses a value here (a letter, an email) calls `filling.fill()`. JSON answers are filled by themselves. If a route
forgets, the database refuses the plain value (`institution.only_references`, db/130).

For a client-cloud Postgres, run `db/000_auth_shim.sql` before Portal migrations. It recreates `auth.uid()`, `auth.jwt()`, `auth.role()`, and the `authenticated`/`anon` roles so RLS policies work unchanged on any Postgres. Do **not** run on Supabase — the platform owns those objects there.

---

## 10. Connection constraints

- **Transaction pooler only (port 6543):** psycopg2 (sync). Supabase blocks direct port 5432 on pooled plans.
- **TLS:** `verify-full` when `DB_SSL_ROOT_CERT` holds Supabase's CA (PEM text or a path); otherwise `require` (encrypted, server not authenticated) and `db_tls_unverified` is logged at start-up. Production must set the CA.
- **Username:** `postgres.<project-ref>` (pooler tenant prefix, not plain `postgres`).
- **`SET LOCAL ROLE authenticated`:** emitted inside `tenant_session()` — required because the pooler connects as `postgres` which carries `BYPASSRLS`. Without this, all RLS policies are silently inert. (This was a critical incident on 30 June 2026 — see `db.py` incident notes.)
- **Sync driver only:** asyncpg requires a direct persistent connection for session setup, which pgbouncer transaction mode doesn't support.
