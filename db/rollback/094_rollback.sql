-- Rollback 094: recreate the portal_admin schema as db/093 left it: grants,
-- default privileges, the four legacy enum types (as db/baseline had them) and
-- the two transitional read-only views.

CREATE SCHEMA portal_admin;
GRANT USAGE ON SCHEMA portal_admin TO authenticated, service_role, ci_readonly, portal_service;
ALTER DEFAULT PRIVILEGES IN SCHEMA portal_admin GRANT SELECT ON TABLES TO ci_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA portal_admin GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO portal_service;
ALTER DEFAULT PRIVILEGES IN SCHEMA portal_admin GRANT SELECT ON SEQUENCES TO ci_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA portal_admin GRANT SELECT, UPDATE, USAGE ON SEQUENCES TO portal_service;
ALTER DEFAULT PRIVILEGES IN SCHEMA portal_admin GRANT EXECUTE ON FUNCTIONS TO portal_service;

CREATE TYPE portal_admin.action_risk AS ENUM (
    'low',
    'medium',
    'high',
    'critical'
);
CREATE TYPE portal_admin.admin_user_status AS ENUM (
    'active',
    'locked',
    'suspended',
    'pending_mfa',
    'deactivated'
);
CREATE TYPE portal_admin.audit_outcome AS ENUM (
    'success',
    'rejected',
    'failed',
    'blocked',
    'expired',
    'logged'
);
CREATE TYPE portal_admin.dual_control_status AS ENUM (
    'pending',
    'approved',
    'rejected',
    'expired',
    'cancelled',
    'executed'
);

CREATE VIEW portal_admin.user_groups WITH (security_invoker = true) AS
  SELECT * FROM institution.system_group;
CREATE VIEW portal_admin.commission_event WITH (security_invoker = true) AS
  SELECT * FROM billing.commission_event;
COMMENT ON VIEW portal_admin.user_groups IS 'Transitional (db/093): use institution.system_group. Dropped by db/094.';
COMMENT ON VIEW portal_admin.commission_event IS 'Transitional (db/093): use billing.commission_event. Dropped by db/094.';
REVOKE ALL ON portal_admin.user_groups, portal_admin.commission_event FROM PUBLIC;
GRANT SELECT ON portal_admin.user_groups TO authenticated, portal_service, ci_readonly;
GRANT SELECT ON portal_admin.commission_event TO portal_service, ci_readonly;
