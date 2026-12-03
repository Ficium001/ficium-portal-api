-- =============================================================================
-- 082 — A bank application names two administrators, not one.
--
-- Every change to a bank's users is platform-locked to four-eyes (members.py
-- _submit -> institution.submit_for_approval): the person who asks can never
-- approve. A bank provisioned with ONE admin can therefore never add anyone,
-- not even its second admin. So the application now names a second
-- administrator, and provisioning creates both (internal_admin
-- institution.provision).
--
-- Columns are nullable so an application can be stored before the second admin
-- is known (staff can supply it when provisioning), but the database refuses
-- to mark an application provisioned without one, and the two emails must
-- differ. Rollback: db/rollback/082_rollback.sql.
-- =============================================================================

ALTER TABLE institution.access_request
    ADD COLUMN second_admin_name  text CHECK (length(btrim(second_admin_name)) BETWEEN 2 AND 200),
    ADD COLUMN second_admin_email text CHECK (length(second_admin_email) BETWEEN 3 AND 254);

ALTER TABLE institution.access_request
    ADD CONSTRAINT access_request_admins_differ
        CHECK (second_admin_email IS NULL OR lower(second_admin_email) <> lower(contact_email)),
    ADD CONSTRAINT access_request_second_admin_complete
        CHECK ((second_admin_name IS NULL) = (second_admin_email IS NULL)),
    ADD CONSTRAINT access_request_provisioned_has_two_admins
        CHECK (status <> 'provisioned' OR second_admin_email IS NOT NULL);

COMMENT ON COLUMN institution.access_request.contact_email IS
  'First administrator of the bank (and the application contact). Becomes the primary admin login on provisioning.';
COMMENT ON COLUMN institution.access_request.second_admin_name IS
  'Second administrator. Needed because user changes are four-eyes: one admin cannot approve their own request.';
COMMENT ON COLUMN institution.access_request.second_admin_email IS
  'Second administrator''s work email. Must differ from contact_email; required before provisioning.';
