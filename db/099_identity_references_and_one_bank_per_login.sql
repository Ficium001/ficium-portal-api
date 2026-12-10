-- =============================================================================
-- 099 — Identity references outside this database; one person, one bank.
--
-- 1. Nine foreign keys pointed bank tables at auth_portal.auth_users, the table of
--    ficium-auth (retired by ADR 0008). Logins now come from Keycloak, whose users
--    are not in that table: on 2026-12-10, 1 of 3 live members was created in
--    Keycloak, so their bids and onboarding writes would be refused. These columns
--    hold an identity subject (a login id from outside this database), so per
--    db/077's rule they get a comment, not a foreign key. The values stay as they
--    are. Dropping the keys also lets auth_portal be dropped when ficium-auth retires.
--
-- 2. One login and one email belong to at most one bank, enforced by the database
--    (the code already refuses a second bank: core/member_context.py and
--    api/approvals.py). Guarded: aborts if live data breaks either rule (none on
--    2026-12-10). In a per-bank cell (TARGET_ARCHITECTURE.md) these hold within the
--    cell; across cells the identity provider keeps the rule.
--
-- 3. ci_readonly loses auth_portal: it could read ficium-auth's password hashes.
--
-- Rollback: db/rollback/099_rollback.sql.
-- =============================================================================

DO $$
BEGIN
  IF EXISTS (SELECT auth_user_id FROM institution.member WHERE auth_user_id IS NOT NULL
              GROUP BY auth_user_id HAVING count(*) > 1) THEN
    RAISE EXCEPTION '099: a login is linked to more than one member: fix the data first';
  END IF;
  IF EXISTS (SELECT lower(email) FROM institution.member WHERE email IS NOT NULL
              GROUP BY lower(email) HAVING count(*) > 1) THEN
    RAISE EXCEPTION '099: an email is used by more than one member: fix the data first';
  END IF;
END $$;

-- 1. Foreign keys to ficium-auth's user table -> documented identity references.
ALTER TABLE institution.institution    DROP CONSTRAINT IF EXISTS institution_compliance_reviewed_by_fkey;
ALTER TABLE institution.institution    DROP CONSTRAINT IF EXISTS institution_suspended_by_fkey;
ALTER TABLE marketplace.bid_event      DROP CONSTRAINT IF EXISTS bid_event_actor_id_fkey;
ALTER TABLE institution.doc_type       DROP CONSTRAINT IF EXISTS doc_type_updated_by_fkey;
ALTER TABLE institution.doc            DROP CONSTRAINT IF EXISTS doc_reviewed_by_staff_fkey;
ALTER TABLE institution.doc            DROP CONSTRAINT IF EXISTS doc_uploaded_by_staff_fkey;
ALTER TABLE institution.onboarding_pref DROP CONSTRAINT IF EXISTS onboarding_pref_submitted_by_fkey;
ALTER TABLE institution.compliance_waiver DROP CONSTRAINT IF EXISTS compliance_waiver_granted_by_fkey;
ALTER TABLE institution.compliance_waiver DROP CONSTRAINT IF EXISTS compliance_waiver_revoked_by_fkey;

COMMENT ON COLUMN institution.institution.compliance_reviewed_by IS
  'Identity subject (login id, outside this database) of the Ficium staff member who reviewed compliance.';
COMMENT ON COLUMN institution.institution.suspended_by IS
  'Identity subject (login id, outside this database) of the Ficium staff member who suspended the bank.';
COMMENT ON COLUMN marketplace.bid_event.actor_id IS
  'Identity subject (login id, outside this database) of whoever caused the event.';
COMMENT ON COLUMN institution.doc_type.updated_by IS
  'Identity subject (login id, outside this database) of the Ficium staff member who approved the last change.';
COMMENT ON COLUMN institution.doc.reviewed_by_staff IS
  'Identity subject (login id, outside this database) of the Ficium staff member who reviewed this document.';
COMMENT ON COLUMN institution.doc.uploaded_by_staff IS
  'Identity subject (login id, outside this database) of the Ficium staff member who uploaded this on the bank''s behalf. That person may not approve it.';
COMMENT ON COLUMN institution.onboarding_pref.submitted_by IS
  'Identity subject (login id, outside this database) of the bank user who submitted these preferences.';
COMMENT ON COLUMN institution.compliance_waiver.granted_by IS
  'Identity subject (login id, outside this database) of the Ficium staff member who granted the waiver.';
COMMENT ON COLUMN institution.compliance_waiver.revoked_by IS
  'Identity subject (login id, outside this database) of the Ficium staff member who revoked the waiver.';

-- 2. One person, one bank.
CREATE UNIQUE INDEX IF NOT EXISTS member_one_bank_per_login
  ON institution.member (auth_user_id) WHERE auth_user_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS member_one_bank_per_email
  ON institution.member (lower(email)) WHERE email IS NOT NULL;
COMMENT ON INDEX institution.member_one_bank_per_login IS 'A login belongs to at most one bank (db/099).';
COMMENT ON INDEX institution.member_one_bank_per_email IS 'An email belongs to at most one bank (db/099).';

-- 3. CI reads no login data.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ci_readonly')
     AND EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'auth_portal') THEN
    REVOKE ALL ON ALL TABLES IN SCHEMA auth_portal FROM ci_readonly;
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA auth_portal FROM ci_readonly;
    REVOKE USAGE ON SCHEMA auth_portal FROM ci_readonly;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'postgres') THEN
      ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA auth_portal REVOKE SELECT ON TABLES FROM ci_readonly;
      ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA auth_portal REVOKE SELECT ON SEQUENCES FROM ci_readonly;
    END IF;
  END IF;
END $$;
