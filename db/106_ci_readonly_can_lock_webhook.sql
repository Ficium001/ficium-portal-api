-- =============================================================================
-- 106 — The schema-baseline check can dump the schema again.
--
-- db/102 took table-level SELECT on institution.webhook from ci_readonly (it keeps column
-- SELECT on everything but the signing secrets). pg_dump --schema-only still takes ACCESS
-- SHARE on every table it dumps, which needs a table-level privilege, so the schema-baseline
-- workflow failed ("permission denied for table webhook") from 14 Dec 2026.
--
-- Postgres 17: MAINTAIN on a table permits LOCK TABLE without any right to read or change
-- rows. So ci_readonly can lock the table for the dump and still cannot read the secrets.
-- Accepted trade-off: MAINTAIN also allows VACUUM / ANALYZE and stronger locks on this one
-- table, so a leaked CI credential could briefly block it, never read or alter it.
-- Approved by KJ, 16 Dec 2026.
-- =============================================================================

GRANT MAINTAIN ON institution.webhook TO ci_readonly;

DO $$
BEGIN
  IF NOT has_table_privilege('ci_readonly', 'institution.webhook', 'MAINTAIN') THEN
    RAISE EXCEPTION '106 self-test: ci_readonly has no MAINTAIN on institution.webhook';
  END IF;
  IF has_column_privilege('ci_readonly', 'institution.webhook', 'signing_secret', 'SELECT') THEN
    RAISE EXCEPTION '106 self-test: ci_readonly can read institution.webhook.signing_secret';
  END IF;
END $$;
