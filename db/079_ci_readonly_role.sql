-- =============================================================================
-- 079 — ci_readonly: the database login for read-only CI checks.
--
-- Until now every CI job (schema-baseline, reconcile, canary, migrate --check)
-- connected with the full `postgres` credential, so a leaked GitHub secret could
-- rewrite production data. These jobs only read. This role can read every
-- Ficium-owned table and write nothing (phase 1b, docs/SECRETS_REGISTRY.md
-- "github-ci").
--
--   LOGIN, no password   Created unusable. The owner sets the password in the
--                        Supabase SQL editor; it never passes through git or chat.
--   BYPASSRLS            reconcile and canary count rows across all banks; under
--                        RLS they would silently see zero. It reads past RLS, it
--                        cannot write: no INSERT/UPDATE/DELETE/TRUNCATE is granted.
--   read only            default_transaction_read_only = on, as a second lock.
--   limits               5 connections, 120 s per statement.
--   default privileges   Tables and sequences that postgres creates later in these
--                        schemas are readable automatically: adding a table never
--                        needs a CI grant.
--
-- Not for the integration test suites: those write test rows and switch role.
-- They use PORTAL_DB_TEST_DSN / APP_DB_TEST_DSN (integration-tests.yml).
-- Known gap (Supabase platform default, not fixable from our role): schema `net`
-- and its table net.http_request_queue are usable and writable by PUBLIC (owned
-- by supabase_admin). Like every login, this role could queue an outbound HTTP
-- request through pg_net. Closed when pg_net is removed (phase 5: jobs move to a
-- worker). Still far narrower than the postgres credential CI used before.
-- Rollback: db/rollback/079_rollback.sql.
-- =============================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ci_readonly') THEN
        CREATE ROLE ci_readonly LOGIN BYPASSRLS NOINHERIT CONNECTION LIMIT 5;
    END IF;
END
$$;

ALTER ROLE ci_readonly SET default_transaction_read_only = on;
ALTER ROLE ci_readonly SET statement_timeout = '120s';

COMMENT ON ROLE ci_readonly IS
  'Read-only login for CI checks (schema-baseline, reconcile, canary, migrate --check). Password set by hand in the Supabase SQL editor, held in Doppler github-ci. Writes nothing. See db/079.';

-- The Ficium-owned schemas (the same list scripts/schema_baseline.py dumps).
DO $$
DECLARE
    s text;
BEGIN
    FOREACH s IN ARRAY ARRAY['admin','audit','auth_portal','autobid','billing','catalog',
                             'entitlements','governance','identity','institution',
                             'integration','marketplace','ops','portal_admin','public']
    LOOP
        CONTINUE WHEN NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = s);
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO ci_readonly', s);
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO ci_readonly', s);
        EXECUTE format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA %I TO ci_readonly', s);
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA %I GRANT SELECT ON TABLES TO ci_readonly', s);
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA %I GRANT SELECT ON SEQUENCES TO ci_readonly', s);
    END LOOP;
END
$$;
