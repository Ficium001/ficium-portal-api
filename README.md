# ficium-portal-api

Portable data API for the Ficium Portal and the Ficium App marketplace. Verifies the sign-ins of bank users **and the API keys of bank systems**, enforces RLS, handles the full marketplace lifecycle (bids, pipeline, webhooks), and serves as the server-to-server bridge between the App and Portal.

Built with FastAPI. Deployed on Railway (`ficium-portal-api-production.up.railway.app`).

---

## Why this service exists

The Portal's security model lives in the database: RLS policies and `SECURITY DEFINER` functions that resolve the caller through `auth.uid()`. On Supabase, PostgREST injects the verified JWT into `request.jwt.claims` so those work. This service does the **same thing without PostgREST** — it verifies the ficium-auth token itself, sets `request.jwt.claims`, and runs the existing queries unchanged.

That portability is the point: the same API runs against Supabase or any other Postgres with no change to the database security layer. See `docs/ADR-001-portable-portal-data-layer.md`.

**On-premise banks do not run this API.** Such a bank keeps its clients in its own database (Oracle, PostgreSQL, SQL Server or MySQL) and runs one small program beside it, `connector/`, which calls this API. This side is `app/core/onprem/`: our database holds references where that bank's client data would be, and the values are put in while an answer goes out. See `connector/README.md` and ficium-infra `docs/adr/0010-on-premise-banks-keep-their-clients-data.md`.

As of July 2026 the API is also the **institution integration layer** — bank LOS systems, middleware, and internal scripts connect via scoped API keys rather than the browser JWT. This is the foundation for MCB and future bank integrations. See `docs/API-INTEGRATION-GUIDE.md`.

---

## Authentication

Two doors, one per kind of caller. A person's sign-in does not open `/v1`, and a key opens nothing else:

| Auth type | Token format | Who uses it | Resolved by |
|-----------|-------------|-------------|-------------|
| RS256 JWT | `eyJ...` | Portal browser users | ficium-auth JWKS (5 min cache) |
| Institution API key | `fic_live_<64 hex chars>` | Bank LOS, middleware, scripts | `institution.api_key` (SHA-256 lookup) |

**Portal users** (JWT): see `app/core/security.py` — JWKS fetched from ficium-auth, `kid` matched, RS256 + `iss`/`aud`/`exp` verified. Claims injected into DB session via `tenant_session()`.

**API keys** (bank systems, `/v1` only): see `app/core/api_keys.py`. Looked up by SHA-256 hash; approved, not expired, not revoked, bank not suspended. One scope per route (`app/core/scopes.py`). Every refusal is logged with its reason.

**Service-to-service** (`/public/*`): `X-Service-Secret` header (constant-time `hmac.compare_digest`). Used by the Ficium App Vercel backend only.

---

## Endpoints

### Institution — Portal users (Bearer: RS256 JWT)

| Method | Path | Purpose |
|--------|------|---------|
| `GET`  | `/health` | Liveness |
| `GET`  | `/institutions/me` | Institution profile + onboarding state |
| `GET`  | `/members/me` | Current member profile |
| `GET`  | `/members/my-group` | My group + module access |
| `GET`  | `/members` | All institution members |
| `GET`  | `/approvals/pending` | Pending maker-checker actions |
| `POST` | `/approvals/submit` | Submit action for approval |
| `POST` | `/approvals/{id}/approve` | Approve (checker) |
| `POST` | `/approvals/{id}/reject` | Reject (checker) |
| `GET`  | `/marketplace/requests` | Open requests (institution view) |
| `GET`  | `/marketplace/my-bids` | Institution's own bids |
| `POST` | `/marketplace/bids` | Submit bid (via maker-checker) |
| `GET`  | `/marketplace/bids/{bid_id}` | Single bid detail |
| `GET`  | `/catalog/products` | Product catalogue |
| `GET`  | `/groups` | Institution groups |
| `GET`  | `/pipeline-templates` | Pipeline template management |
| `GET`  | `/pipeline/{loan_id}` | Active loan pipeline |
| `GET`  | `/notifications` | Institution notifications |
| `GET`  | `/audit` | Audit events |

### API keys and webhooks — administrators of a bank

`/api-keys` and `/webhooks` (Setup > Developers in the portal). A second administrator approves each new key, each new endpoint and each change to one, in the Inbox. Every call is logged (`core/call_log.py`), added up by the database (`institution.api_usage`), and the administrators are told when calls start failing (`core/failure_alert.py`). Routes: `docs/platform/API_REFERENCE.md`.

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

### Public / Service-to-service (X-Service-Secret header)

| Method | Path | Caller | Purpose |
|--------|------|--------|---------|
| `GET`  | `/public/requests/{id}/bids` | Ficium App | Consumer bid list (double-blind) |
| `POST` | `/public/requests/bids/bulk` | Ficium App | Consumer bid list (bulk) |
| `POST` | `/public/requests/{id}/accept-bid` | Vercel `accept-bid.ts` | Phase 2 PII reveal + atomic acceptance |
| `POST` | `/marketplace/sync-requests` | pg_net (App DB) | Ingest new consumer requests |
| `GET`  | `/public/requests/{id}/pipeline` | Ficium App | Borrower-visible pipeline stages |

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
POST /marketplace/sync-requests
  ← called by pg_net (App DB trigger) or pg_cron (5min sweep)
  → pull open requests from App DB
  → enrich with consumer financial snapshot
  → marketplace.ingest_app_request() on Portal DB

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

POST /public/requests/{id}/accept-bid  (s2s from Vercel)
  → ownership check (anon UUID)
  → fetch Phase 2 PII from App DB
  → marketplace.accept_bid() atomic:
      bid → accepted, others → rejected
      request → accepted + winning_bid_id
      bid_acceptance (PII stored on Portal DB)
      pipeline auto-created from institution template
  → queue webhook: bid.accepted, identity.revealed (winning institution)
  → returns institution contact + bid financials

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

cp .env.example .env   # fill in DATABASE_URL, AUTH_*, INTEGRATION_*, etc.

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
| `AUTH_JWKS_URL` | Yes | `https://ficium-auth-production.up.railway.app/.well-known/jwks.json` |
| `AUTH_ISSUER` | Yes | `ficium-auth` |
| `AUTH_AUDIENCE` | Yes | `authenticated` |
| `ALLOWED_ORIGINS` | Yes | Comma-separated CORS origins |
| `ALLOWED_ORIGIN_REGEX` | No | Regex for preview deployments |
| `DEPLOYMENT_MODEL` | No | Shown by `/health` (default: `saas`). Where one bank's data is kept is set per bank: `institution.deployment_model` |
| `DB_POOL_MAX` | No | Connections for the whole process (default 10). Half are held by requests, half are for short work inside them. On-premise banks use up to 4 more, opened when there is one |
| `TRUST_CF_CONNECTING_IP` | In production | `true` only where Cloudflare is the one way in. Without it signing evidence and per-address limits see the tunnel, not the caller |
| `METRICS_TOKEN` | No | Bearer token for `GET /metrics`. Empty: closed |
| `SECRETS_KEY` | **Yes** | Encrypts webhook and decision-engine signing secrets (`core/sealed.py`). `openssl rand -base64 32`. Missing: none can be added and nothing signed is sent |
| `CONNECTOR_SIGNING_KEY` | For on-premise | Signs what goes to on-premise banks' connectors (`core/onprem/`). `openssl rand -base64 32`. Missing: no bank can connect one. To change it: `new,old`; the connectors learn the new one by themselves, and the old one can go a few days later |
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
    admin.py            Ficium admin endpoints
    auth_provision.py   User provisioning
    public.py           Server-to-server (X-Service-Secret)
  core/
    config.py           Pydantic settings (env vars)
    db.py               tenant_session / service_session / app_service_session
    security.py         RS256 JWT verification (JWKS cache)
    api_keys.py         Verifying and making API keys (scopes.py: what they can do)
    webhooks.py         The webhook queue and its sender (webhook_events.py: the events)
    call_log.py         The bank API's call log (call_report.py reads it, failure_alert.py watches it)
    onprem/             On-premise banks: references, the sealed queue to their connectors, their files
    client_ip.py        The caller's real address; ratelimit.py: limits per key, person, address
  deps.py               Who is calling: current_claims (people), api_key_claims (systems)
  main.py               App + router wiring
connector/              The program an on-premise bank runs. Its own package, image and tests
db/
  000_auth_shim.sql     auth.uid()/jwt()/role() (non-Supabase only)
  001_workflow.sql      Workflow helpers
  003_expiry_notify.sql close_expired_windows() + pg_net
  004_accept_bid_reveal.sql  accept_bid() with bid financials
docs/
  ADR-001-portable-portal-data-layer.md
  ADR-002-identity-migration.md
  API-INTEGRATION-GUIDE.md   ← Bank / LOS integration guide
tests/
  test_health.py
  test_api.py           108 HTTP-layer tests
  test_integration.py   DB-level integration tests
  INTEGRATION_SETUP.md
```

---

## Documentation

| Doc | Scope |
|---|---|
| `ARCHITECTURE.md` | This service's architecture — thin shell over the Portal DB's RLS |
| `DESIGN.md` | Why this service exists (ADR-001), endpoint design philosophy |
| `SECURITY.md` | Auth paths, tenant isolation mechanics, incident notes |
| `DATABASE.md` | This service owns no schema — points at `ficium-portal/supabase/migrations/` |
| `docs/platform/` | **Cross-repo platform docs** — full data dictionary (both DBs), full API reference, functional spec, security model. Kept identical across all three repos. |

---

## Deployment (Railway)

1. Deploy from GitHub — Railway uses the `Dockerfile`.
2. Set all environment variables above in Railway → Variables.
3. Under Settings → Networking, generate a public domain, port 8000.
4. `GET /health` → `{"status":"ok",...}` confirms liveness.
5. `GET /members/my-group` without a token → `401` confirms auth gate.

**GitHub Actions workflows:**
- `ci.yml` — ruff + mypy + pytest on every push
- `keepalive.yml` — `GET /health` every 5 min (prevent Railway cold start)
