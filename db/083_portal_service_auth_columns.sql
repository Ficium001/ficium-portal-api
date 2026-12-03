-- =============================================================================
-- 083 — portal_service: the auth_portal columns 081 missed.
--
-- 081 granted portal_service column-level access to ficium-auth's tables from a
-- review of approvals.py and members.py. Two statements needed more, and both
-- broke once service_session() switched to portal_service (#165):
--   internal_admin.py _create_bank_admin   INSERT auth_users (id, must_change_password, ...)
--                                          -> provisioning a bank, institution.invite_admin
--   members.py login history               SELECT auth_audit_events.id
-- Still never: password_hash or mfa_secret reads, deletes, or any other table.
-- tests/test_portal_service_grants.py now compares every auth_portal statement
-- in app/ with these grants, so a missing column fails CI instead of production.
-- =============================================================================

GRANT INSERT (id, must_change_password) ON auth_portal.auth_users TO portal_service;
GRANT SELECT (id) ON auth_portal.auth_audit_events TO portal_service;
