-- Rollback 097: the regulator columns go back to free text without a foreign key.
-- Values cleared by 097 ('4e4e', test data) are not restored.
ALTER TABLE institution.access_request DROP CONSTRAINT access_request_regulator_fkey;
DROP INDEX institution.access_request_regulator_fk_idx;
COMMENT ON COLUMN institution.access_request.regulator IS NULL;
ALTER TABLE institution.institution DROP CONSTRAINT institution_regulator_fkey;
DROP INDEX institution.institution_regulator_fk_idx;
COMMENT ON COLUMN institution.institution.regulator IS NULL;
ALTER TABLE institution.institution ALTER COLUMN regulator TYPE character varying(100);
COMMENT ON TABLE catalog.regulator IS NULL;
