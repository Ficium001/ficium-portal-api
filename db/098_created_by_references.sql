-- =============================================================================
-- 098 — The last undocumented actor columns: who "created_by" points at.
--
-- db/077 declared a foreign key on every reference to a row in this database
-- and commented every reference that points outside it. A re-check on
-- 2026-12-06 found 11 uuid created_by columns with neither. They do not all
-- hold the same thing (checked against the code that writes each one):
--
--   member id (a row in this database -> foreign key, per 077's rule)
--     autobid.rule.created_by, institution.pipeline_template.created_by
--   identity subject (claims "sub"; outside this database -> comment)
--     approval_committee, committee_member, approval_template, doa_rule,
--     esign_envelope
--   Ficium staff subject (admin channel checker -> comment)
--     entitlements.institution_entitlement
--   written by ficium-auth (retired with it, ADR 0008 step 4 -> comment)
--     auth_portal.ip_allowlist
--   never written (comment, so nobody starts relying on it)
--     institution.api_key.created_by (the code records requested_by)
--   seeded by migration (comment)
--     institution.system_group.created_by
--
-- ON DELETE RESTRICT for the member keys: who set up an autobid rule or a
-- pipeline template is provenance, and members are deactivated, never deleted.
-- Guarded: aborts if a non-null value is not a member (none on live: all null).
-- Rollback: db/rollback/098_rollback.sql.
-- =============================================================================

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM autobid.rule r WHERE r.created_by IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id = r.created_by))
     OR EXISTS (SELECT 1 FROM institution.pipeline_template t WHERE t.created_by IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id = t.created_by)) THEN
    RAISE EXCEPTION '098: a created_by value is not a member id: fix the data first';
  END IF;
END $$;

-- 1. Member references: foreign keys, each with an index led by the column.
ALTER TABLE autobid.rule
  ADD CONSTRAINT rule_created_by_fkey
  FOREIGN KEY (created_by) REFERENCES institution.member (id) ON DELETE RESTRICT;
CREATE INDEX rule_created_by_fk_idx ON autobid.rule (created_by);
COMMENT ON COLUMN autobid.rule.created_by IS
  'Member (institution.member.id) who created the rule. RESTRICT: provenance; members are deactivated, not deleted (db/098).';

ALTER TABLE institution.pipeline_template
  ADD CONSTRAINT pipeline_template_created_by_fkey
  FOREIGN KEY (created_by) REFERENCES institution.member (id) ON DELETE RESTRICT;
CREATE INDEX pipeline_template_created_by_fk_idx ON institution.pipeline_template (created_by);
COMMENT ON COLUMN institution.pipeline_template.created_by IS
  'Member (institution.member.id) who created the template. RESTRICT: provenance; members are deactivated, not deleted (db/098).';

-- 2. Identity subjects: outside this database.
COMMENT ON COLUMN institution.approval_committee.created_by IS
  'Identity subject (token "sub", = member.auth_user_id) who created the committee. No FK: the identity service owns it (ADR 0008) (db/098).';
COMMENT ON COLUMN institution.committee_member.created_by IS
  'Identity subject (token "sub") who added the committee member. No FK: the identity service owns it (ADR 0008) (db/098).';
COMMENT ON COLUMN institution.approval_template.created_by IS
  'Identity subject (token "sub") who created the template. No FK: the identity service owns it (ADR 0008) (db/098).';
COMMENT ON COLUMN institution.doa_rule.created_by IS
  'Identity subject (token "sub") who created the rule. No FK: the identity service owns it (ADR 0008) (db/098).';
COMMENT ON COLUMN institution.esign_envelope.created_by IS
  'Identity subject (token "sub") who created the envelope. No FK: the identity service owns it (ADR 0008) (db/098).';

-- 3. Ficium staff.
COMMENT ON COLUMN entitlements.institution_entitlement.created_by IS
  'Ficium staff subject who approved the change (admin channel checker, db/055). No FK: staff identities live outside the bank database (db/098).';

-- 4. ficium-auth's own table.
COMMENT ON COLUMN auth_portal.ip_allowlist.created_by IS
  'ficium-auth user who added the entry. No FK; this table leaves the Portal DB with ficium-auth (ADR 0008 step 4) (db/098).';

-- 5. Not written / seeded.
COMMENT ON COLUMN institution.api_key.created_by IS
  'Not written: the code records the requester in requested_by and the approver in approved_by. Do not start using it (db/098).';
COMMENT ON COLUMN institution.system_group.created_by IS
  'Set when the group was seeded by migration; 00000000-0000-0000-0000-000000000000 = system. Groups change by migration only (db/098).';
