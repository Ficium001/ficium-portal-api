-- Rollback for 083 (re-breaks provisioning while service_session() uses portal_service):
--   DELETE FROM ops.schema_migration WHERE filename = '083_portal_service_auth_columns.sql';
REVOKE INSERT (id, must_change_password) ON auth_portal.auth_users FROM portal_service;
REVOKE SELECT (id) ON auth_portal.auth_audit_events FROM portal_service;
