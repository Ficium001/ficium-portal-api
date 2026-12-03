-- Rollback for 079_ci_readonly_role.sql. Repoint the github-ci secrets first, then:
--   DELETE FROM ops.schema_migration WHERE filename = '079_ci_readonly_role.sql';
BEGIN;
DO $$
DECLARE s text;
BEGIN
    FOREACH s IN ARRAY ARRAY['admin','audit','auth_portal','autobid','billing','catalog',
                             'entitlements','governance','identity','institution',
                             'integration','marketplace','ops','portal_admin','public']
    LOOP
        CONTINUE WHEN NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = s);
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA %I REVOKE ALL ON TABLES FROM ci_readonly', s);
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA %I REVOKE ALL ON SEQUENCES FROM ci_readonly', s);
    END LOOP;
END
$$;
DROP OWNED BY ci_readonly;
DROP ROLE ci_readonly;
COMMIT;
