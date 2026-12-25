# ficium-portal-api — Security Model

Authoritative reference for how this service enforces security. Read alongside
`ARCHITECTURE.md`, `ADR-001` (portable data layer) and `ADR-002` (identity).

---

## 1. Authentication

Two doors, one per kind of caller (`deps.py`). A person's sign-in does not open `/v1`; a key opens nothing else:

| Path | Credential | Verified by | Used by |
|---|---|---|---|
| **Portal JWT** | `Authorization: Bearer <RS256 JWT>` | `core/security.verify_token()` — JWKS lookup, `algorithms=["RS256"]` pinned, `aud` + `iss` + `kid` validated | Human operators in the browser |
| **API key** | `Authorization: Bearer fic_live_<hex>` | `core/api_keys.verify_api_key()` — SHA-256 hash lookup; approved, not expired, not revoked, bank not suspended | Machine-to-machine (institution LOS, scripts) |

- JWTs are **only ever verified**, never issued, here — `ficium-auth` is the sole issuer.
- Algorithm is pinned to RS256; there is no HS256 acceptance path, so algorithm-confusion attacks do not apply.
- API keys: the raw key is never stored, only its SHA-256 hash and its first 17 characters. An administrator asks, a second administrator approves, and one can revoke; it stops at the next call. A key ends after a year at most and is never deleted. Bank sessions cannot write the table: only the functions of db/116 can.

## 2. Tenant Isolation (RLS)

The core control. Every tenant-scoped table has Row Level Security, and the API
enforces it via `core/db.tenant_session()`:

1. `set_config('request.jwt.claims', …)` publishes the verified claims so
   `auth.uid()` / `auth.jwt()` resolve inside policies.
2. `SET LOCAL ROLE authenticated`, so the policies apply. The login itself
   (`portal_api`, db/081) has no rights: a statement without a role fails.

Both are `SET LOCAL` (transaction-scoped), safe under pgbouncer transaction-mode
pooling, and taken again at the start of every transaction of the session.

**Policy pattern:** tenant tables filter on
`institution_id = (SELECT ctx.institution_id FROM institution.current_member_ctx_v2() ctx)`.
Child tables without their own `institution_id` scope via an `EXISTS` join to
their parent (e.g. `pipeline_stage_instance` → `loan_pipeline`).

**RLS is ENABLED and FORCED** on all tenant tables. `FORCE` ensures isolation
even if a query ever runs as the table owner.

> **Do not** add a tenant-scoped table without: (a) an `institution_id` column
> (or a parent link to one), (b) `ENABLE` + `FORCE ROW LEVEL SECURITY`, (c) a
> tenant policy, (d) `GRANT`s to `authenticated`. Migration `006_pipeline_rls.sql`
> is the reference example.

### One bank per copy (`CELL_BANK`)

The first lock, in front of RLS, for environments where every bank has its own copy of this API and its
own database (ficium-infra ADR 0001). `CELL_BANK=mcb` makes a copy serve that bank alone
(`core/cell.py`, `tests/test_one_bank_db.py`):

- the database belongs to the bank (`ops.cell`, db/132) and refuses to store another; the API does not start on
  another bank's database, nor on one that banks share;
- only the bank's own realm is asked who somebody is, whatever address the request came from;
- another bank's API key is unknown, because keys are rows of the database;
- no other bank can be set up there, and applications from new banks are not taken.

Empty: the banks share the copy and its database, and RLS alone keeps them apart.

### `service_session()` — the RLS bypass

Some admin/cross-project operations use `service_session()` (runs as `portal_service`,
RLS bypassed). **Every** such handler MUST filter by `institution_id` explicitly,
or (for `/admin/*`) sit behind the admin guard. The admin router has a
router-level `require_admin_dep` dependency so this can't be forgotten.

## 3. Double-Blind Marketplace

PII never enters the marketplace during bidding:

- `marketplace.request` holds only an opaque `consumer_id` (UUID) and
  `consumer_ref` — **no name, email, phone, or national ID**. Consumer PII lives
  in the separate consumer-app database.
- The `/v1/marketplace/requests` listing exposes only loan attributes
  (product type, amount, term, purpose, Ficium risk tier/score) — never the
  consumer identifier.
- PII is revealed to the winning institution **only on bid acceptance**, via the
  dedicated reveal flow (`004_accept_bid_reveal.sql`).

## 4. Rate Limiting

`core/ratelimit.py`. Three limits, each counting something nobody can forge:

- **600 a minute for each API key and each signed-in person**, counted after the
  credential is verified, so a made-up one never spends a bank's budget;
- **3,000 a minute for each real address**, before anything is verified. The real
  address comes from Cloudflare and is believed only with `TRUST_CF_CONNECTING_IP`
  (`core/client_ip.py`);
- tighter ones on single routes: 60 a minute on placing bids, 30 an hour on signing codes.

A refusal is `429` with `Retry-After`.

> In-memory storage → per-process counters. If portal-api scales past one
> instance, give both a shared storage (`storage_uri="redis://…"`).

## 5. Outbound Request Safety (SSRF)

Institution-registered webhook URLs are validated by `core/ssrf.py`:

- HTTPS required; blocked hostnames (`localhost`, `*metadata*`); literal
  private/loopback/link-local/reserved IPs rejected; hostnames that **resolve**
  to any non-public address rejected (all A/AAAA records checked).
- Enforced at registration (create + update) **and** at every send, which connects to
  the address that was checked, not to the name again (DNS-rebind defence). Redirects
  are not followed.
- Every message is signed over its id, its time and its body, so a copy cannot be
  replayed later or changed.

## 6. Injection Safety

All SQL uses parametrized values. Dynamic `WHERE`/`SET` clauses are built only
from **fixed column allowlists** — user input never reaches the SQL string
itself. Do not interpolate user-supplied identifiers into `text()`.

## 7. Secrets

No secrets in the repo — all read from environment. `.env.example` documents
required vars. Service-role keys and signing material live in Railway/Supabase
config, never committed.

Webhook and decision-engine signing secrets are in the database because Ficium signs
with them. They are encrypted with `SECRETS_KEY`, which is not (`core/sealed.py`,
`docs/platform/SECURITY_MODEL.md` §8).
The log never holds a secret: `core/observability.py` cuts them out, SQL is logged
without its values, and database errors without their row.

---

## Reporting

Security issues → the founder directly, not a public issue. Do not open a public
GitHub issue for a suspected vulnerability.
