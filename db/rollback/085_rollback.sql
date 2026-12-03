-- Rollback 085. Rows stored directly as 'submitted' have no verified_at; the old
-- check would refuse them, so they are stamped with created_at first.
UPDATE institution.access_request SET verified_at = created_at
 WHERE verified_at IS NULL AND status NOT IN ('unverified', 'expired');
ALTER TABLE institution.access_request
    ADD CONSTRAINT access_request_check1
        CHECK (status IN ('unverified', 'expired') OR verified_at IS NOT NULL);
ALTER TABLE institution.access_request ALTER COLUMN status SET DEFAULT 'unverified';
ALTER TABLE institution.access_request
    DROP CONSTRAINT access_request_provisioned_admins_shape,
    DROP COLUMN provisioned_admins;
COMMENT ON COLUMN institution.access_request.verified_at IS NULL;
