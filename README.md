# ficium-portal-api

The banks' side of Ficium. It checks the sign-ins of bank users **and the API keys of bank systems**, enforces RLS, runs the marketplace from offer to booked deal, and exchanges signed messages with the borrower's side.

FastAPI, Python 3.15, Postgres 17. Runs on Railway behind Cloudflare: `portal-api-uat.ficium.net`.

---

## Why this service exists

The Portal's security model lives in the database: RLS policies and `SECURITY DEFINER` functions that resolve the caller through `auth.uid()`. On Supabase, PostgREST injects the verified JWT into `request.jwt.claims` so those work. This service does the **same thing without PostgREST** — it verifies the person's Keycloak token itself, sets `request.jwt.claims`, and runs the existing queries unchanged.

That portability is the point: the same API runs against Supabase (SaaS), a client's managed Postgres, or on-prem Postgres, with no change to the database security layer. See `docs/ADR-001-portable-portal-data-layer.md`.

As of July 2026 the API is also the **institution integration layer** — bank LOS systems, middleware, and internal scripts connect via scoped API keys rather than the browser JWT. This is the foundation for MCB and future bank integrations. See `docs/API-INTEGRATION-GUIDE.md`.

---

## Authentication

Two doors, one per kind of caller. A person's sign-in does not open `/v1`, and a key opens nothing else:

| Auth type | Token format | Who uses it | Resolved by |
|-----------|-------------|-------------|-------------|
| RS256 JWT | `eyJ...` | Portal browser users | The bank's Keycloak realm (its published keys) |
| Institution API key | `fic_live_<64 hex chars>` | Bank LOS, middleware, scripts | `institution.api_key` (SHA-256 lookup) |

**Portal users** (JWT): see `app/core/security.py`: signature, issuer, audience and expiry, and proof of a second factor. Claims injected into DB session via `tenant_session()`.

**API keys** (bank systems, `/v1` only): see `app/core/api_keys.py`. Looked up by SHA-256 hash; approved, not expired, not revoked, bank not suspended. One scope per route (`app/core/scopes.py`). Every refusal is logged with its reason.

**The borrower's side** (`/integration/v1/*`): every message signed, one key for each direction and use. The messages are defined in `ficium-integration`. No database, login or shared secret links the two sides (`tests/test_no_direct_link.py`).

**The admin site** (`/internal/admin/v1/*`): signed calls that also carry a staff member's passkey sign-in.

---

## Endpoints

### Institution — Portal users (Bearer: RS256 JWT)

231 routes in all; on your machine `/docs` lists every one. Where to look:

| Path | What |
|------|------|
| `/health`, `/health/database`, `/health/sign-in` | Alive; and 200, or 503 when the database or the sign-in does not work |
| `/session`, `/institutions/me`, `/members`, `/institution/departments` | Who is signed in, their bank, colleagues and permissions |
| `/marketplace/requests`, `/marketplace/bids`, `/marketplace/my-bids` | Open requests, and the bank's own offers |
| `/v1/autobid` | Rules that make offers by themselves (people only, whatever the prefix says) |
| `/approvals`, `/approval-engine` | What waits for a second person, and the rules for it |
| `/pipelines`, `/pipelines/templates`, `/tasks` | Deals after a client accepts: stages, documents, booking, tasks |
| `/esign`, `/documents`, `/institution/doc-templates` | Signing, the bank's documents, letter templates |
| `/institution/*`, `/products`, `/benefits`, `/controls` | Setup |
| `/notifications`, `/audit` | What happened |

### API keys and webhooks — administrators of a bank

`/api-keys` and `/webhooks` (Setup > Developers in the portal). A second administrator approves each new key, each new endpoint and each change to one, in the Inbox. Every call is logged (`core/call_log.py`), added up by the database (`institution.api_usage`), and the administrators are told when calls start failing (`core/failure_alert.py`). Routes: `/docs`, in development.

### `/v1` — bank systems, with an API key

| Method | Path | Scope | Purpose |
|--------|------|-------|---------|
| `GET`  | `/v1/requests` | `marketplace:read` | Open requests this bank can bid on |
| `GET`  | `/v1/bids` | `bids:read` | The bank's own bids |
| `POST` | `/v1/bids`, `/v1/bids/{bid_id}/improve` | `bids:write` | Place or improve a bid, under the bank's four-eyes switch |
| `GET`  | `/v1/bids/{bid_id}/client` | `clients:read` | Who the client is, once they accepted |
| `GET`  | `/v1/pipeline`, `/v1/pipeline/{loan_id}` | `pipeline:read` | The bank's deals, or one of them in full |
| `PUT`  | `/v1/pipeline/{loan_id}/stages/{stage_id}/advance` | `pipeline:write` | Complete a deal stage |
| `POST` | `/v1/pipeline/{loan_id}/credit-decision` | `pipeline:write` | Record a credit decision |
| `POST`, `PUT` | `/v1/pipeline/{loan_id}/booking` (and `/closure`) | `pipeline:write` | Record, correct or close a booking |
| `GET`  | `/v1/analytics/summary` | `analytics:read` | Totals |

Reference for banks: `/v1/docs` and `/v1/openapi.json` on any environment (open). It is made from the code: a route declares its permission and refusals (`v1/spec.py`) and its answer (`v1/schemas.py`), and `tests/test_reference.py` fails when a field has no description or example. The full reference of every route, `/docs`, is served in development only.

### Other callers

| Path | Caller | Purpose |
|------|--------|---------|
| `POST /integration/v1/events` | The borrower's side | Requests, their changes, messages, answers |
| `POST /integration/v1/acceptances` | The borrower's side | A client accepts an offer. Answered at once |
| `/integration/v1/deal-documents/uploads` | The borrower's side | A document the bank asked for |
| `/internal/admin/v1/*` | The admin site | Banks, licences, settings |
| `POST /access-requests` | The public site, through its API | An institution asks to join |
| `/esign/public/{token}` | A signer, from an email link | The signing page |

---

## Security

Full model in **[SECURITY.md](./SECURITY.md)**. In brief:

- **Tenant isolation** via RLS — enforced by `tenant_session()` which sets JWT
  claims *and* `SET LOCAL ROLE authenticated` (the pooler is `postgres`/BYPASSRLS,
  so the role switch is what actually engages RLS). All tenant tables are
  `ENABLE` + `FORCE ROW LEVEL SECURITY`.
- **Double-blind marketplace** — `marketplace.request` holds only an opaque
  `consumer_id`; PII is revealed only on bid acceptance.
- **Rate limiting** (`core/ratelimit.py`), **SSRF guard** on webhook URLs
  (`core/ssrf.py`), **admin guard** at router level, **RS256-pinned** JWT
  verification, and **allowlist-only** dynamic SQL.
- Adding a tenant-scoped table? See the checklist in SECURITY.md §2.

---

## Webhooks

`app/core/webhooks.py` sends, `app/core/webhook_events.py` is the one list of events. An event is a row in `institution.webhook_delivery`, written by `queue_event()` in the same transaction as the change it reports, so it can neither be lost nor announce something that was rolled back. A worker in each replica sends it: the [Standard Webhooks](https://www.standardwebhooks.com) format, 10 attempts over about three days, the bank told after 30 minutes without success.

To send a new event: add it to the catalogue, call `queue_event(conn, institution_id, "...", {...})` with a service session **before** the commit, and describe it in `docs/API-INTEGRATION-GUIDE.md` (a test compares the three).

---

## Marketplace lifecycle

```
POST /integration/v1/events   (the borrower's side, signed)
  → request.published: stored here without the client's name, banks told, autobid scheduled

POST /v1/bids  (API key path — institution LOS)
  → validate request open + bid window active
  → enforce product_config compliance gate
  → INSERT marketplace.bid, status=submitted
  → 201 live, or 202 while a second person in the bank must approve it

POST /marketplace/bids  (portal JWT path — human operator)
  → governance.submit_for_approval(action='bid.submit')
  → returns pending governance.action id

POST /approvals/{id}/approve  (checker)
  → governance.approve_action()
  → _execute_action('bid.submit') → INSERT marketplace.bid
  → trg_bid_notify fires (pg_net → bid-notify handler)

POST /integration/v1/acceptances   (the borrower's side, signed with its own key; answered at once)
  → marketplace.accept_bid() atomic:
      bid → accepted, others → rejected
      request → accepted + winning_bid_id
      bid_acceptance (who the client is, for the winner only)
      pipeline auto-created from institution template
  → queue webhook: bid.accepted, identity.revealed (winning institution)

PUT /v1/pipeline/{loan_id}/stages/{stage_id}/advance  (API key — LOS)
  → verify pipeline + stage ownership
  → stage: active → completed (or awaiting_approval)
  → activate next stage, or complete pipeline if last
  → queue webhook: pipeline.stage_changed (also when a person moves the stage)

Maintenance loop (in-process, app/maintenance.py; needs MAINTENANCE_CLOSE_EXPIRED_ENABLED=true)
  → marketplace.close_expired_windows()  (advisory lock: one closer across replicas)
  → with live bids: request 'closed' (bids stay alive); none: 'expired'
  → emits request.window_closed to the borrower side via the contract outbox
```

---

## Local development

```bash
pip install -r requirements.txt
pip install -r requirements-dev.txt

cp .env.example .env   # fill in DATABASE_URL, KEYCLOAK_ISSUER, INTEGRATION_*, etc.

uvicorn app.main:app --reload --port 8000
```

Every route: `http://localhost:8000/docs` (with `ENV=development`). The bank API: `/v1/docs`.

### Tests

```bash
pytest                             # without a database: the *_db.py tests are skipped
BID_RULES_DSN=postgresql://postgres:...@localhost:5432/bidrules pytest   # with one, as in CI
```

CI runs ruff + mypy + pytest on every push.

---

## Environment variables

| Variable | Required | Notes |
|---|---|---|
| `DATABASE_URL` | Yes | Institution Supabase transaction pooler (`postgres.<ref>:6543`) |
| `KEYCLOAK_ISSUER` | Yes | The bank realm, e.g. `https://identity-uat.ficium.net/realms/ficium`. Empty: every bank request is refused |
| `KEYCLOAK_STAFF_ISSUER` | For the admin site | The staff realm. Empty: the admin channel is off |
| `INTEGRATION_*` | Yes | The signed messages with the borrower's side (`.env.example`) |
| `ALLOWED_ORIGINS` | On your machine | Sites that may call from a browser besides the portal's own addresses, which are in the code. Leave `ALLOWED_ORIGIN_REGEX` unset |
| `DEPLOYMENT_MODEL` | No | `saas` / `client_cloud` / `on_prem` (default: `saas`) |
| `DB_POOL_MAX` | No | Connections for the whole process (default 10). Half are held by requests, half are for short work inside them |
| `TRUST_CF_CONNECTING_IP` | In production | `true` only where Cloudflare is the one way in. Without it signing evidence and per-address limits see the tunnel, not the caller |
| `RATE_LIMIT_STORE_URL` | With more than one copy | Redis that the copies count rate limits in. Empty: each copy counts on its own |
| `METRICS_TOKEN` | No | Bearer token for `GET /metrics`. Empty: closed |
| `SECRETS_KEY` | **Yes** | Encrypts webhook and decision-engine signing secrets (`core/sealed.py`). `openssl rand -base64 32`. Missing: none can be added and nothing signed is sent |
| `WEBHOOK_QUEUE_ENABLED` | No | `false` stops this process from sending webhooks; events wait (default `true`) |

**Connection rules:**
- Use the **transaction pooler (port 6543)**, not direct (5432)
- Username: `postgres.<project-ref>` (pooler tenant prefix)
- Use **psycopg2** (sync), not asyncpg — asyncpg needs a direct connection
- `SET LOCAL ROLE authenticated` is emitted inside `tenant_session()` to engage RLS — this is required and correct for pgbouncer transaction mode

---

## Project layout

```
app/
  api/
    api_keys.py         A bank's API keys: list, request, replace, revoke, call log
    webhooks.py         A bank's webhooks: list, request, change, pause, test, new secret, log, send again
    v1/
      marketplace.py    The bank API, /v1: requests, bids, totals (deals.py: deals and clients)
      spec.py, schemas.py  How a route is declared, and what each answers
      docs.py           Its reference: /v1/docs, /v1/openapi.json (reference.py, samples.py, site/)
      operations.py     The calls by name, for the screens that show the log
    institutions.py     Institution profile
    members.py          Member + group queries
    groups.py           Group management
    approvals.py        Maker-checker workflow
    marketplace.py      Portal marketplace (human operators)
    catalog.py          Product catalogue
    documents.py        Compliance documents
    benefits.py         Bid benefits
    pipeline.py         Loan pipeline (portal view)
    pipeline_templates.py  Pipeline template settings
    notifications.py    In-portal notifications
    integration.py      Signed messages from the borrower's side (acceptance.py: a client accepts an offer)
    internal_admin.py   Signed calls from the admin site
  core/
    config.py           Pydantic settings (env vars)
    db.py               tenant_session (RLS as the person) / service_session
    security.py         RS256 JWT verification (JWKS cache)
    api_keys.py         Verifying and making API keys (scopes.py: what they can do)
    webhooks.py         The webhook queue and its sender (webhook_events.py: the events)
    call_log.py         The bank API's call log (call_report.py reads it, failure_alert.py watches it)
    client_ip.py        The caller's real address; ratelimit.py: limits per key, person, address
  deps.py               Who is calling: current_claims (people), api_key_claims (systems)
  main.py               App + router wiring
db/
  NNN_*.sql             Every change to the Portal DB, in order. Never edited once applied (db/README.md)
docs/
  ADR-001-portable-portal-data-layer.md
  ADR-002-identity-migration.md
  API-INTEGRATION-GUIDE.md   ← Bank / LOS integration guide
tests/                  *_db.py need a Postgres. INTEGRATION_SETUP.md: the ones on two databases
```

---

## Documentation

| Doc | Scope |
|---|---|
| `ARCHITECTURE.md` | How this service works: a thin shell over the database's own rules |
| `SECURITY.md` | Who may do what, how banks are kept apart, incident notes |
| `DATABASE.md`, `db/README.md` | The Portal DB: building it, changing it |
| `docs/API-INTEGRATION-GUIDE.md`, `docs/AUTOBID_DECISION_API.md` | For banks |
| `docs/ADR-*.md` | Early decisions. The later ones are in `ficium-infra`, `docs/adr` |
| `ficium-docs` | The Knowledge Centre: every table and column, and process flowcharts |

---

## Deployment (Railway)

1. Deploy from GitHub — Railway uses the `Dockerfile`.
2. Set all environment variables above in Railway → Variables.
3. Under Settings → Networking, generate a public domain, port 8000.
4. `GET /health` → `{"status":"ok",...}` confirms liveness.
5. `GET /members/my-access` without a token → `401` confirms auth gate.

**GitHub Actions workflows:**
- `ci.yml` — ruff + mypy + pytest on every push

Uptime is watched by Cloudflare: `GET /health/database` and `/health/sign-in` every minute, with an email to staff (ficium-infra, `uptime.tf`).
