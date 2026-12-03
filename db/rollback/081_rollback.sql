-- Rollback for 081_portal_api_roles.sql. First point DATABASE_URL back at the postgres login
-- and revert service_session() in app/core/db.py (it switches to portal_service), then:
--   DELETE FROM ops.schema_migration WHERE filename = '081_portal_api_roles.sql';
BEGIN;
DO $$
DECLARE s text;
BEGIN
    FOREACH s IN ARRAY ARRAY['audit','autobid','billing','catalog','entitlements','governance',
                             'institution','integration','marketplace','ops','portal_admin','public']
    LOOP
        CONTINUE WHEN NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = s);
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA %I REVOKE ALL ON TABLES FROM portal_service', s);
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA %I REVOKE ALL ON SEQUENCES FROM portal_service', s);
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA %I REVOKE ALL ON FUNCTIONS FROM portal_service', s);
    END LOOP;
END
$$;
DROP OWNED BY portal_service, portal_api;
DROP ROLE portal_api;
DROP ROLE portal_service;
COMMIT;
