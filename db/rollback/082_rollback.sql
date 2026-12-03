-- Rollback for 082_access_request_second_admin.sql. Revert the API first (it reads these columns), then:
--   DELETE FROM ops.schema_migration WHERE filename = '082_access_request_second_admin.sql';
BEGIN;
ALTER TABLE institution.access_request
    DROP CONSTRAINT IF EXISTS access_request_provisioned_has_two_admins,
    DROP CONSTRAINT IF EXISTS access_request_second_admin_complete,
    DROP CONSTRAINT IF EXISTS access_request_admins_differ,
    DROP COLUMN IF EXISTS second_admin_email,
    DROP COLUMN IF EXISTS second_admin_name;
COMMIT;
