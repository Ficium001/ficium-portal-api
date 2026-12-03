-- =============================================================================
-- 080 — ficium_auth: ficium-auth's own least-privilege login (phase 1b, role 3 of 6).
--
-- Source: ficium-auth migrations/003_least_privilege_role.sql (Oct 2026), never
-- applied until now. Carried here because this repo's db/ is the ledger for the
-- Portal DB: schema-baseline dumps auth_portal, so a hand-applied copy would be
-- drift. Content below is 003 verbatim.
--
-- Checked against live on 3 Dec 2026 before applying: auth_portal has no
-- sequences; the only trigger on its tables (set_updated_at) is SECURITY INVOKER
-- and touches only NEW; get_member_module_permissions() is SECURITY DEFINER, so
-- ficium_auth never needs institution.*; sync_member_login_state() is a trigger
-- on institution.member (fired by portal-api, not ficium-auth). The writes the
-- Postgres backend issues (src/core/database_pg.py) all fall inside the grants.
--
-- After applying: set the password in the SQL editor, put DB_URL in Doppler
-- ficium-auth/uat, set AUTH_DB_BACKEND=postgres and DB_SSL_ROOT_CERT, then remove
-- SUPABASE_SERVICE_KEY from ficium-auth. Rollback: db/rollback/080_rollback.sql.
-- Known gap shared by every login on Supabase: PUBLIC may use pg_net (see 079).
-- =============================================================================

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ficium_auth') THEN
    CREATE ROLE ficium_auth NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS
      CONNECTION LIMIT 20;
  END IF;
END $$;

ALTER ROLE ficium_auth SET search_path = auth_portal, pg_catalog;
ALTER ROLE ficium_auth SET statement_timeout = '10s';

REVOKE ALL ON SCHEMA public FROM ficium_auth;
GRANT USAGE ON SCHEMA auth_portal TO ficium_auth;

GRANT SELECT, INSERT, UPDATE, DELETE ON
  auth_portal.auth_users,
  auth_portal.auth_sessions,
  auth_portal.mfa_backup_codes,
  auth_portal.password_reset_tokens,
  auth_portal.email_verification_tokens
TO ficium_auth;
-- Audit is append-only for the service: it may write events, never change or delete them.
GRANT SELECT, INSERT ON auth_portal.auth_audit_events TO ficium_auth;
GRANT SELECT ON auth_portal.ip_allowlist TO ficium_auth;

REVOKE ALL ON FUNCTION auth_portal.get_member_module_permissions(text, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION auth_portal.get_member_module_permissions(text, uuid) TO ficium_auth;
-- Keep the existing callers working while ficium-auth moves over.
GRANT EXECUTE ON FUNCTION auth_portal.get_member_module_permissions(text, uuid) TO service_role;

-- RLS stays on; this role gets its own policies (it does not bypass RLS).
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['auth_users','auth_sessions','mfa_backup_codes',
                           'password_reset_tokens','email_verification_tokens'] LOOP
    EXECUTE format('DROP POLICY IF EXISTS ficium_auth_all ON auth_portal.%I', t);
    EXECUTE format('CREATE POLICY ficium_auth_all ON auth_portal.%I TO ficium_auth '
                   'USING (true) WITH CHECK (true)', t);
  END LOOP;
END $$;

DROP POLICY IF EXISTS ficium_auth_read ON auth_portal.auth_audit_events;
DROP POLICY IF EXISTS ficium_auth_append ON auth_portal.auth_audit_events;
CREATE POLICY ficium_auth_read   ON auth_portal.auth_audit_events FOR SELECT TO ficium_auth USING (true);
CREATE POLICY ficium_auth_append ON auth_portal.auth_audit_events FOR INSERT TO ficium_auth WITH CHECK (true);

DROP POLICY IF EXISTS ficium_auth_read ON auth_portal.ip_allowlist;
CREATE POLICY ficium_auth_read ON auth_portal.ip_allowlist FOR SELECT TO ficium_auth USING (true);
