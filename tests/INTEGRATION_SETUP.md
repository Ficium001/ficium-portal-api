# Integration tests

`test_integration.py`, `test_golden_path.py` and `test_golden_path_two_sides.py` create banks,
people and deals. They run on two throwaway databases on your own machine, built from code.

**Never on live, and never with a live password.** `tests/throwaway.py` stops the run if either
connection string names another machine.

## Run them

You need Docker, `psql`, and a checkout of `Ficium001/ficium` next to this one.

```bash
docker run -d --name portal-db -e POSTGRES_PASSWORD=local -p 5432:5432 postgres:17-alpine
docker run -d --name app-db -e POSTGRES_PASSWORD=local -p 54321:5432 supabase/postgres:17.6.1.121

export PORTAL_DB_DSN=postgresql://postgres:local@localhost:5432/postgres
export APP_DB_DSN=postgresql://supabase_admin:local@localhost:54321/postgres

python scripts/migrate.py --apply --fresh
psql "$PORTAL_DB_DSN" -v ON_ERROR_STOP=1 -f db/reference/reference.sql

(cd ../ficium && python scripts/app_schema_baseline.py build "$APP_DB_DSN" \
  --upto "$(ls supabase/migrations | grep -E '^20[0-9]{12}_' | sort | tail -1 | sed 's/.sql$//')")
psql "$APP_DB_DSN" -v ON_ERROR_STOP=1 -f tests/sql/supabase_auth_functions.sql

make test-integration
docker rm -f portal-db app-db
```

## In GitHub

`.github/workflows/integration-tests.yml` does the same on every pull request, on every push to
`main` and daily at 06:00 UTC. That job has no secrets. The questions that are about live
(migrations applied, API roles' rights, banks ready to bid) are separate jobs with a login that
can only read (`ci_readonly`, db/119).

## What each test proves

| Test | Guards against |
|---|---|
| `test_connection_role_does_not_bypass_rls_in_authenticated` | RLS being silently disabled — the most critical regression |
| `test_member_context_resolves` | The keystone auth function breaking (would break all RLS policies) |
| `test_member_sees_only_own_tenant` | Cross-tenant data leakage (proven with two test institutions) |
| `test_catalog_readable_under_authenticated` | The silent deny-all bug that would empty every dropdown |
| `test_institution_can_submit_own_bid` | Bid submission being broken (was the case before migration 13) |
| `test_cross_tenant_bid_blocked` | An institution bidding as a different bank |
| `test_submit_then_approve_by_different_member` | The institution maker-checker being broken (was the case before migration 12c) |
| `test_maker_cannot_approve_own_action` | Four-eyes control regression |
| `test_product_resolver_covers_all_app_types` | Catalog sync failing silently for unknown product types |
| `test_ingest_is_idempotent` | Duplicate marketplace requests from retried syncs |
| `test_sync_requests_actually_ingests_via_real_endpoint` | The real `sync-requests` endpoint silently failing every row (invalid SQL, cascading transaction abort) while still returning HTTP 200 — the Jun 28 - Jul 17 outage |
| `test_client_sees_only_own_rows` | Cross-client PII leakage |
| `test_kyc_settings_locked_to_admin` | The KYC config world-read/write vulnerability (was live before fix) |
| `test_kyc_settings_visible_to_admin` | Admin being locked out of their own config |
| `test_client_cannot_create_request_as_another` | Identity spoofing on request creation |
| `test_no_bank_is_signed_in_on_a_reused_connection` | Service work failing on a connection a bank member used before (db/120) |
| `test_golden_path` | One deal from request to booking, for a bank that decides credit in its own system and one that uses its own committee |
| `test_golden_path_two_sides` | The same deal with the client app's own database on the other side |
