# ficium-portal-api — Installation

---

## Prerequisites

- Python 3.15
- A Postgres 17 database: any empty one (below), or UAT's through Doppler
- A Keycloak realm to sign in with: UAT's, or your own from `ficium-identity`

---

## Local setup

```bash
# 1. Clone and install
git clone https://github.com/Ficium001/ficium-portal-api.git
cd ficium-portal-api
pip install -r requirements.txt
pip install -r requirements-dev.txt   # includes ruff, mypy, pytest

# 2. Configure
cp .env.example .env
```

Fill in `.env`:

```
DATABASE_URL=postgresql://postgres.<institution-ref>:<pw>@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres
DB_SSL_ROOT_CERT=<Supabase CA: PEM text or a path>   # production: TLS verify-full
KEYCLOAK_ISSUER=https://identity-uat.ficium.net/realms/ficium
ALLOWED_ORIGINS=http://localhost:5173   # the portal you run beside this; its real addresses are in the code
DEPLOYMENT_MODEL=saas
```

```bash
# 3. Run
uvicorn app.main:app --reload --port 8000

# 4. Verify
curl http://localhost:8000/health
# → {"status":"ok","env":"development","model":"saas"}
```

---

## DB migrations (non-Supabase only)

On Supabase SaaS, skip `000_auth_shim.sql` — Supabase provides `auth.*` natively.

For on-prem or client-cloud Postgres:

```bash
PORTAL_DB_DSN=postgresql://... python scripts/migrate.py --apply --fresh
```

It applies everything in `db/` in order, the `auth.*` helpers included, and records each file. More in `db/README.md`.

---

## Running tests

```bash
pytest                           # all tests
pytest tests/test_health.py      # health check only
pytest tests/test_integration.py # needs running DB (set DATABASE_URL)
```

CI: ruff + mypy + pytest run on every push to any branch via `.github/workflows/ci.yml`.

---

## Connection troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `could not translate host name` | Wrong pooler host | Copy exact string from Supabase dashboard (region-specific) |
| `password authentication failed` | Wrong username | Must be `postgres.<project-ref>`, not `postgres` |
| `SSL connection required` | Missing SSL param | Add `?sslmode=require` to DSN |
| `too many connections` | Using direct port | Use pooler port 6543, not 5432 |
| Every request answers 401 | `KEYCLOAK_ISSUER` empty or wrong, or Keycloak down | `GET /health/sign-in` answers 503 when it is Keycloak |

---

## Railway deployment

1. Connect GitHub repo `Ficium001/ficium-portal-api` to Railway
2. Railway auto-detects `Dockerfile` and builds
3. Set all environment variables in Railway project settings
4. Set target port to **8000** under Settings → Networking
5. Generate a public domain
6. Confirm: `GET /health` → `200`, `GET /members/my-group` without token → `401`

**Auto-deploy:** Railway deploys on every push to `main`.

**No App DB secrets.** Nothing on the borrower side calls this service directly any more: the App DB reaches it only through the integration contract (its own outbox and dispatcher, see `ficium-integration`), so no Vault secret on the App project points here.
