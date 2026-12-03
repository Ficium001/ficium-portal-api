-- Rollback for 080_ficium_auth_role.sql. First switch ficium-auth back to
-- AUTH_DB_BACKEND=rest (and restore SUPABASE_SERVICE_KEY), then:
--   DELETE FROM ops.schema_migration WHERE filename = '080_ficium_auth_role.sql';
BEGIN;
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['auth_users','auth_sessions','mfa_backup_codes',
                           'password_reset_tokens','email_verification_tokens'] LOOP
    EXECUTE format('DROP POLICY IF EXISTS ficium_auth_all ON auth_portal.%I', t);
  END LOOP;
END $$;
DROP POLICY IF EXISTS ficium_auth_read   ON auth_portal.auth_audit_events;
DROP POLICY IF EXISTS ficium_auth_append ON auth_portal.auth_audit_events;
DROP POLICY IF EXISTS ficium_auth_read   ON auth_portal.ip_allowlist;
DROP OWNED BY ficium_auth;
DROP ROLE ficium_auth;
COMMIT;
