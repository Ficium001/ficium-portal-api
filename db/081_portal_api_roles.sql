-- =============================================================================
-- 081 — portal_api login and portal_service role (phase 1b, role 6 of 6).
--
-- portal-api logs in as `postgres`, which owns every table and bypasses RLS.
-- tenant_session() already switches to `authenticated` per request (RLS on);
-- service_session() just keeps postgres's full power. After this file and the
-- matching app/core/db.py change, the login itself holds nothing:
--
--   portal_api      LOGIN, NOINHERIT, no table rights of its own. Can only
--                   SET ROLE to one of the two below; a query that forgets to
--                   pick one fails instead of running as the owner.
--   authenticated   (Supabase role, unchanged) bank users, RLS enforced.
--   portal_service  NOLOGIN, BYPASSRLS. What service_session() becomes: reads
--                   and writes Ficium tables, runs Ficium functions. Cannot
--                   change structure (no DDL, no TRUNCATE, owns nothing).
--
-- Why not Supabase's `service_role`: it has no rights on 10 of these schemas
-- (checked 3 Dec 2026), so the Supabase service key cannot reach bank data
-- through PostgREST. Granting it all of this would widen that key.
--
-- auth_portal (ficium-auth's tables) is column-level, only what app/ uses:
-- members.py reads is_active and login history; approvals.py provisions a login
-- with a temporary password and resets it; internal_admin.py checks an email is
-- free. portal_service can SET a password hash but never READ one, and never
-- sees mfa_secret or tokens. Removed with auth_portal itself (Keycloak, phase 2).
--
-- Default privileges: tables, sequences and functions created later in these
-- schemas are usable by portal_service automatically.
-- Rollout: apply this; deploy the service_session() change (still logged in as
-- postgres, so CI exercises every service path under portal_service); then
-- point DATABASE_URL at portal_api. Rollback: db/rollback/081_rollback.sql.
-- =============================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'portal_service') THEN
        CREATE ROLE portal_service NOLOGIN BYPASSRLS NOINHERIT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'portal_api') THEN
        CREATE ROLE portal_api LOGIN NOINHERIT NOBYPASSRLS CONNECTION LIMIT 40;
    END IF;
END
$$;

COMMENT ON ROLE portal_service IS
  'portal-api background and platform work (service_session). BYPASSRLS, DML on Ficium schemas, no DDL. Reached only by SET ROLE from portal_api (and postgres during rollout). See db/081.';
COMMENT ON ROLE portal_api IS
  'portal-api database login. Holds nothing itself: SET ROLE authenticated (requests) or portal_service (background). Password set by hand in the SQL editor, held in Doppler ficium-portal-api. See db/081.';

ALTER ROLE portal_api SET statement_timeout = '30s';

-- Who may switch to what. postgres keeps the right during the rollout.
GRANT authenticated  TO portal_api WITH INHERIT FALSE, SET TRUE;
GRANT portal_service TO portal_api WITH INHERIT FALSE, SET TRUE;
GRANT portal_service TO postgres   WITH INHERIT FALSE, SET TRUE;

-- portal_service: the Ficium schemas.
DO $$
DECLARE
    s text;
BEGIN
    FOREACH s IN ARRAY ARRAY['audit','autobid','billing','catalog','entitlements','governance',
                             'institution','integration','marketplace','ops','portal_admin','public']
    LOOP
        CONTINUE WHEN NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = s);
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO portal_service', s);
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO portal_service', s);
        EXECUTE format('GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA %I TO portal_service', s);
        EXECUTE format('GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA %I TO portal_service', s);
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA %I GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO portal_service', s);
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA %I GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO portal_service', s);
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA %I GRANT EXECUTE ON FUNCTIONS TO portal_service', s);
    END LOOP;
END
$$;

-- portal_service: ficium-auth's tables, exact columns only.
GRANT USAGE ON SCHEMA auth_portal TO portal_service;
GRANT SELECT (id, institution_id, email, username, is_active)
   ON auth_portal.auth_users TO portal_service;
GRANT INSERT (institution_id, email, username, role, password_hash, is_active,
              email_verified, created_at, updated_at)
   ON auth_portal.auth_users TO portal_service;
GRANT UPDATE (password_hash, must_change_password, updated_at)
   ON auth_portal.auth_users TO portal_service;
GRANT SELECT (user_id, event_type, event_metadata, ip_address, user_agent, outcome, created_at)
   ON auth_portal.auth_audit_events TO portal_service;

-- Functions running in a service session may read request claims through auth.uid()/auth.jwt()
-- (NULL there). Supabase owns schema auth and postgres cannot grant on it, so portal_service
-- inherits that from `authenticated` instead. No widening: portal_service already holds more
-- than authenticated on every Ficium table, and SET FALSE means it cannot become authenticated.
GRANT authenticated TO portal_service WITH INHERIT TRUE, SET FALSE;
