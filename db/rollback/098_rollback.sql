-- Rollback 098: drop the two member foreign keys and their indexes, and clear the comments.
ALTER TABLE autobid.rule DROP CONSTRAINT rule_created_by_fkey;
DROP INDEX autobid.rule_created_by_fk_idx;
ALTER TABLE institution.pipeline_template DROP CONSTRAINT pipeline_template_created_by_fkey;
DROP INDEX institution.pipeline_template_created_by_fk_idx;
COMMENT ON COLUMN autobid.rule.created_by IS NULL;
COMMENT ON COLUMN institution.pipeline_template.created_by IS NULL;
COMMENT ON COLUMN institution.approval_committee.created_by IS NULL;
COMMENT ON COLUMN institution.committee_member.created_by IS NULL;
COMMENT ON COLUMN institution.approval_template.created_by IS NULL;
COMMENT ON COLUMN institution.doa_rule.created_by IS NULL;
COMMENT ON COLUMN institution.esign_envelope.created_by IS NULL;
COMMENT ON COLUMN entitlements.institution_entitlement.created_by IS NULL;
COMMENT ON COLUMN auth_portal.ip_allowlist.created_by IS NULL;
COMMENT ON COLUMN institution.api_key.created_by IS NULL;
COMMENT ON COLUMN institution.system_group.created_by IS NULL;
