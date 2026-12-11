-- =============================================================================
-- 101 — Retire ficium-auth's login schema (ADR 0008 step 4, approved by KJ 11 Dec 2026).
--
-- Bank users and staff sign in through Keycloak; portal-api no longer reads or writes
-- auth_portal (tests/test_portal_service_grants.py) and the ficium-auth service is
-- removed. db/099 already moved every identity reference out of this database, so
-- nothing outside auth_portal points into it (checked live 2026-12-11: no foreign
-- keys, views or functions, only the trigger below).
--
--   1. The trigger that copied member.active / email into auth_portal.auth_users goes.
--      (Keycloak follows member.active through core/identity_sync.py.)
--   2. auth_portal is RENAMED to _retired_auth_portal_20261211, not dropped, and nobody
--      keeps any right on it. Hard drop by a later file on or after 2027-01-11, as with
--      db/022 -> db/068. Its rows are test accounts only (no real users yet).
--   3. ficium-auth's database login can no longer sign in.
--
-- Rollback: db/rollback/101_rollback.sql.
-- =============================================================================

DROP TRIGGER IF EXISTS trg_member_sync_login_state ON institution.member;
DROP FUNCTION IF EXISTS institution.sync_member_login_state();

DO $$
DECLARE r text;
BEGIN
  IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'auth_portal') THEN
    FOR r IN SELECT rolname FROM pg_roles
              WHERE rolname IN ('ficium_auth', 'portal_service', 'ci_readonly',
                                'authenticated', 'anon', 'service_role')
    LOOP
      EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA auth_portal FROM %I', r);
      EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA auth_portal FROM %I', r);
      EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA auth_portal FROM %I', r);
      EXECUTE format('REVOKE ALL ON SCHEMA auth_portal FROM %I', r);
    END LOOP;
    ALTER SCHEMA auth_portal RENAME TO _retired_auth_portal_20261211;
    COMMENT ON SCHEMA _retired_auth_portal_20261211 IS
      'ficium-auth login data, retired 2026-12-11 (db/101, ADR 0008). Hard drop on or after 2027-01-11.';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ficium_auth') THEN
    ALTER ROLE ficium_auth NOLOGIN;
  END IF;
END $$;
