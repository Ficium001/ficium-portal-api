-- =============================================================================
-- 094 — Drop the portal_admin schema (phase B3, step 2).
--
-- db/092 removed the legacy admin model; db/093 moved user_groups to
-- institution.system_group and commission_event to billing.commission_event,
-- leaving two read-only views so the portal-api build running during that
-- switch kept working. The build that uses the new names is now deployed, so
-- the views and the schema go, with four enum types the legacy admin model
-- left behind (unused: checked live 2026-12-04) and the schema's default
-- privileges.
--
-- Order: apply AFTER the portal-api change from the same phase is deployed.
-- Guarded: refuses if the schema holds anything but the views and those types.
-- Rollback: db/rollback/094_rollback.sql.
-- =============================================================================

DO $$
DECLARE
  v text;
BEGIN
  SELECT string_agg(c.relname || ':' || c.relkind::text, ', ') INTO v
    FROM pg_class c
   WHERE c.relnamespace = 'portal_admin'::regnamespace
     AND NOT (c.relkind = 'v' AND c.relname IN ('user_groups', 'commission_event'));
  IF v IS NOT NULL THEN
    RAISE EXCEPTION '094: portal_admin holds more than the transitional views: %', v;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace = 'portal_admin'::regnamespace) THEN
    RAISE EXCEPTION '094: portal_admin still holds functions';
  END IF;
  SELECT string_agg(t.typname, ', ') INTO v
    FROM pg_type t
   WHERE t.typnamespace = 'portal_admin'::regnamespace
     AND t.typrelid = 0 AND t.typelem = 0
     AND t.typname NOT IN ('action_risk', 'admin_user_status', 'audit_outcome', 'dual_control_status');
  IF v IS NOT NULL THEN
    RAISE EXCEPTION '094: portal_admin holds unexpected types: %', v;
  END IF;
END $$;

DROP VIEW portal_admin.user_groups;
DROP VIEW portal_admin.commission_event;
-- Enum types of the legacy admin model (db/092): no column, function or object uses them.
DROP TYPE portal_admin.action_risk;
DROP TYPE portal_admin.admin_user_status;
DROP TYPE portal_admin.audit_outcome;
DROP TYPE portal_admin.dual_control_status;
ALTER DEFAULT PRIVILEGES IN SCHEMA portal_admin REVOKE ALL ON TABLES FROM ci_readonly, portal_service;
ALTER DEFAULT PRIVILEGES IN SCHEMA portal_admin REVOKE ALL ON SEQUENCES FROM ci_readonly, portal_service;
ALTER DEFAULT PRIVILEGES IN SCHEMA portal_admin REVOKE ALL ON FUNCTIONS FROM portal_service;
DROP SCHEMA portal_admin;
