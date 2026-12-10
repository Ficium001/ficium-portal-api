-- Rollback 099. Restores the nine foreign keys only if every value still exists in
-- auth_portal.auth_users (Keycloak-created logins do not), and ci_readonly's access.
DROP INDEX IF EXISTS institution.member_one_bank_per_login;
DROP INDEX IF EXISTS institution.member_one_bank_per_email;
ALTER TABLE institution.institution ADD CONSTRAINT institution_compliance_reviewed_by_fkey FOREIGN KEY (compliance_reviewed_by) REFERENCES auth_portal.auth_users(id) ON DELETE SET NULL;
ALTER TABLE institution.institution ADD CONSTRAINT institution_suspended_by_fkey FOREIGN KEY (suspended_by) REFERENCES auth_portal.auth_users(id) ON DELETE SET NULL;
ALTER TABLE marketplace.bid_event ADD CONSTRAINT bid_event_actor_id_fkey FOREIGN KEY (actor_id) REFERENCES auth_portal.auth_users(id) ON DELETE SET NULL;
ALTER TABLE institution.doc_type ADD CONSTRAINT doc_type_updated_by_fkey FOREIGN KEY (updated_by) REFERENCES auth_portal.auth_users(id);
ALTER TABLE institution.doc ADD CONSTRAINT doc_reviewed_by_staff_fkey FOREIGN KEY (reviewed_by_staff) REFERENCES auth_portal.auth_users(id);
ALTER TABLE institution.doc ADD CONSTRAINT doc_uploaded_by_staff_fkey FOREIGN KEY (uploaded_by_staff) REFERENCES auth_portal.auth_users(id);
ALTER TABLE institution.onboarding_pref ADD CONSTRAINT onboarding_pref_submitted_by_fkey FOREIGN KEY (submitted_by) REFERENCES auth_portal.auth_users(id) ON DELETE SET NULL;
ALTER TABLE institution.compliance_waiver ADD CONSTRAINT compliance_waiver_granted_by_fkey FOREIGN KEY (granted_by) REFERENCES auth_portal.auth_users(id);
ALTER TABLE institution.compliance_waiver ADD CONSTRAINT compliance_waiver_revoked_by_fkey FOREIGN KEY (revoked_by) REFERENCES auth_portal.auth_users(id);
GRANT USAGE ON SCHEMA auth_portal TO ci_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA auth_portal TO ci_readonly;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA auth_portal TO ci_readonly;
