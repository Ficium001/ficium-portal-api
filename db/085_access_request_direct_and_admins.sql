-- =============================================================================
-- 085 — Institution applications: straight to the review queue, and any number
--       of administrators at provisioning.
--
-- 1. No email-confirmation step. An application is stored as 'submitted' and
--    Ficium staff see it at once on the portal admin site. Who owns each email
--    is still proven before anything can be used: every administrator gets an
--    invitation and must open it to set a password (ficium-auth), and nothing
--    exists until two Ficium admins approve the provisioning. verified_at now
--    means "email confirmed by the old flow" and may be null for 'submitted'.
--    Applications still waiting for confirmation move to 'submitted'.
-- 2. provisioned_admins: the administrators Ficium created for the bank (name,
--    email, primary), 2 or more. second_admin_* stays the application's own
--    answer (and keeps 082's "two admins" rule for provisioned rows).
-- Rollback: db/rollback/085_rollback.sql.
-- =============================================================================

ALTER TABLE institution.access_request DROP CONSTRAINT access_request_check1;
ALTER TABLE institution.access_request ALTER COLUMN status SET DEFAULT 'submitted';

ALTER TABLE institution.access_request
    ADD COLUMN provisioned_admins jsonb,
    ADD CONSTRAINT access_request_provisioned_admins_shape
        CHECK (provisioned_admins IS NULL
               OR (jsonb_typeof(provisioned_admins) = 'array'
                   AND jsonb_array_length(provisioned_admins) BETWEEN 2 AND 10));

UPDATE institution.access_request
   SET status = 'submitted', verify_token_hash = NULL, verify_expires_at = NULL, updated_at = now()
 WHERE status = 'unverified';

COMMENT ON COLUMN institution.access_request.verified_at IS
  'When the applicant confirmed their email (pre-085 flow only). Null for applications stored directly as submitted.';
COMMENT ON COLUMN institution.access_request.provisioned_admins IS
  'Administrators created at provisioning: [{name, email, primary}], 2-10. Each was invited to set a password.';
