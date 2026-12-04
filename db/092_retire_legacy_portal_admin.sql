-- =============================================================================
-- 092 — Retire the legacy portal_admin admin subsystem (phase B2).
--
-- Ficium staff administration moved to the Neon admin DB (ficium-admin) and
-- ficium-auth logins; portal-api reaches the Portal DB for staff only through
-- the signed admin command channel (db/055), with four-eyes and audit. The
-- older in-database admin model was left behind and is dead:
--   tables     portal_admin.admin_users (0 rows), admin_roles (5 seed rows),
--              admin_sessions, admin_dual_control_actions, admin_audit_log (0)
--   functions  public.get_admin_{audit,dual_control,me,metrics,roles,sessions,
--              users}, public.detect_portal_user_type, and in portal_admin:
--              is_admin, has_permission, my_role_slug, my_permissions,
--              admin_{submit,approve,reject}_dual_control,
--              _execute_dual_control_action, expire_dual_control_actions,
--              check_failed_logins, get_institutions, get_my_group,
--              get_user_groups, get_user_display_name
--   Nothing calls any of them: no app code in any repo, no cron job, and the
--   only database callers are each other (checked live 2026-12-04).
--
-- What used them, and what replaces it:
--   * audit.event audit_insert: "or portal_admin.is_admin()" removed (always
--     false). Same rule otherwise: service_role, or the member's own bank.
--   * audit.event audit_admin_select, governance.action
--     governance_platform_select / _update: dropped. They only admitted a
--     portal_admin admin (none exist); staff read audit and act on governance
--     through the admin command channel. 0 platform-scope governance rows.
--   * institution.doc.reviewed_by (FK to admin_users): dropped. Always NULL;
--     the reviewer is reviewed_by_staff (db/055). Its only writer was the bank
--     endpoint POST /documents/{id}/review, removed in the same change — it let
--     any bank admin approve any bank's document, without audit or four-eyes.
--   * portal_admin.get_user_display_name: replaced by
--     institution.user_display_name (db/091).
--
-- Kept for phase B3 (still live, moving out of portal_admin):
--   portal_admin.user_groups, commission_event, set_updated_at,
--   update_group_modules.
--
-- Order: apply AFTER the portal-api deploy that stops reading these objects.
-- Guarded: aborts unless every dropped table is empty (admin_roles holds only
-- its 5 seed roles) and doc.reviewed_by is unused. Self-verifying.
-- Rollback: db/rollback/092_rollback.sql (generated from db/baseline).
-- =============================================================================

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM portal_admin.admin_users)
     OR EXISTS (SELECT 1 FROM portal_admin.admin_sessions)
     OR EXISTS (SELECT 1 FROM portal_admin.admin_dual_control_actions)
     OR EXISTS (SELECT 1 FROM portal_admin.admin_audit_log) THEN
    RAISE EXCEPTION '092: legacy portal_admin tables hold data: move it deliberately first';
  END IF;
  IF EXISTS (SELECT 1 FROM institution.doc WHERE reviewed_by IS NOT NULL) THEN
    RAISE EXCEPTION '092: institution.doc.reviewed_by is in use';
  END IF;
  IF EXISTS (SELECT 1 FROM governance.action WHERE scope = 'platform') THEN
    RAISE EXCEPTION '092: platform-scope governance actions exist';
  END IF;
END $$;

-- 1. Policies that called the legacy admin checks.
DROP POLICY audit_admin_select ON audit.event;
DROP POLICY audit_insert ON audit.event;
CREATE POLICY audit_insert ON audit.event FOR INSERT TO authenticated WITH CHECK (
  (SELECT auth.role()) = 'service_role'
  OR institution_id = (SELECT ctx.institution_id
                         FROM institution.current_member_ctx()
                              ctx(member_id, institution_id, is_admin, member_role, modules))
);
COMMENT ON POLICY audit_insert ON audit.event IS
  'A member writes audit events for its own bank only; service_role for any (db/092).';
DROP POLICY governance_platform_select ON governance.action;
DROP POLICY governance_platform_update ON governance.action;

-- 2. The legacy reviewer column (its FK and index go with it).
ALTER TABLE institution.doc DROP COLUMN reviewed_by;

-- 3. Public wrappers (nothing calls them).
DROP FUNCTION public.get_admin_audit(integer, text, text);
DROP FUNCTION public.get_admin_dual_control(text);
DROP FUNCTION public.get_admin_me();
DROP FUNCTION public.get_admin_metrics();
DROP FUNCTION public.get_admin_roles();
DROP FUNCTION public.get_admin_sessions(boolean);
DROP FUNCTION public.get_admin_users(text);
DROP FUNCTION public.detect_portal_user_type(uuid);

-- 4. Tables, children first (FKs: audit_log -> sessions, dual_control -> users, ...).
--    Their own RLS policies, rules and triggers go with them.
DROP TABLE portal_admin.admin_audit_log;
DROP TABLE portal_admin.admin_dual_control_actions;
DROP TABLE portal_admin.admin_sessions;
DROP TABLE portal_admin.admin_users;   -- its triggers go with it
DROP TABLE portal_admin.admin_roles;

-- 5. portal_admin functions, callers before callees (the tables' policies used them).
DROP FUNCTION portal_admin.admin_approve_dual_control(uuid, text);
DROP FUNCTION portal_admin.admin_reject_dual_control(uuid, text);
DROP FUNCTION portal_admin.admin_submit_dual_control(text, text, text, text, uuid, text, jsonb, jsonb);
DROP FUNCTION portal_admin._execute_dual_control_action(uuid);
DROP FUNCTION portal_admin.expire_dual_control_actions();
DROP FUNCTION portal_admin.get_institutions();
DROP FUNCTION portal_admin.get_my_group();
DROP FUNCTION portal_admin.get_user_groups();
DROP FUNCTION portal_admin.get_user_display_name(uuid);
DROP FUNCTION portal_admin.my_permissions();
DROP FUNCTION portal_admin.my_role_slug();
DROP FUNCTION portal_admin.has_permission(text);
DROP FUNCTION portal_admin.is_admin();
DROP FUNCTION portal_admin.check_failed_logins();

-- 6. Verify: nothing left points at what was dropped.
DO $$
DECLARE
  v text;
BEGIN
  SELECT string_agg(p.oid::regprocedure::text, ', ') INTO v
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
   WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
     AND p.prosrc ~ '(admin_users|admin_roles|admin_sessions|admin_dual_control_actions|admin_audit_log|portal_admin\.(is_admin|has_permission|my_role_slug|get_user_display_name))';
  IF v IS NOT NULL THEN
    RAISE EXCEPTION '092: functions still reference the legacy admin model: %', v;
  END IF;
  SELECT string_agg(schemaname || '.' || tablename || '.' || policyname, ', ') INTO v
    FROM pg_policies
   WHERE coalesce(qual, '') || coalesce(with_check, '') ~ 'portal_admin\.(is_admin|has_permission)';
  IF v IS NOT NULL THEN
    RAISE EXCEPTION '092: policies still reference the legacy admin checks: %', v;
  END IF;
END $$;
