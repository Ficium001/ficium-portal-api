-- =============================================================================
-- 091 — institution.user_display_name: who did it, by name (phase B2, step 1).
--
-- Screens show "recorded by" / "uploaded by" / "approved by" next to credit
-- decisions, bookings, deal documents and API keys. Those names came from
-- portal_admin.get_user_display_name, which only reads the legacy
-- portal_admin.admin_users table — empty since admin moved to the Neon admin
-- DB — so every name was blank. The people who act on a bank's deals are that
-- bank's members, so the name comes from institution.member.
--
-- Design:
--   * Scoped by institution: (institution_id, auth_user_id). A member of
--     another bank never resolves, even through the service role.
--   * SECURITY INVOKER: under a tenant session RLS on institution.member
--     applies as well, so this can never show more than the caller may read.
--   * Name, falling back to the member's email; NULL when not a member
--     (e.g. a borrower upload), exactly as before.
--
-- Additive only: apply BEFORE deploying the portal-api change that calls it.
-- db/092 then drops the legacy admin subsystem, after that deploy.
-- Rollback: db/rollback/091_rollback.sql.
-- =============================================================================

CREATE FUNCTION institution.user_display_name(p_institution_id uuid, p_auth_user_id uuid)
  RETURNS text
  LANGUAGE sql STABLE
  SET search_path = ''
AS $$
  SELECT coalesce(nullif(btrim(m.full_name), ''), m.email)
    FROM institution.member m
   WHERE m.institution_id = p_institution_id
     AND m.auth_user_id   = p_auth_user_id
   LIMIT 1
$$;
COMMENT ON FUNCTION institution.user_display_name(uuid, uuid) IS
  'Display name (full name, else email) of a member of the given bank; NULL when the user is not its member. Security invoker: RLS on institution.member still applies (db/091).';
REVOKE ALL ON FUNCTION institution.user_display_name(uuid, uuid) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION institution.user_display_name(uuid, uuid)
  TO authenticated, portal_service, ci_readonly;
