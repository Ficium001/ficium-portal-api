-- =============================================================================
-- 088 — ci_readonly may run institution.required_doc_types.
--
-- The nightly go-live check (tests/test_go_live.py) reads institution.compliance
-- as ci_readonly (db/079). That view calls required_doc_types(), which is not
-- executable by PUBLIC, so the check failed with "permission denied for function
-- required_doc_types" ever since CI moved off the postgres login. The function
-- is STABLE and only reads (document types for one bank): nothing new becomes
-- readable that the view did not already promise.
-- Rollback: db/rollback/088_rollback.sql.
-- =============================================================================

GRANT EXECUTE ON FUNCTION institution.required_doc_types(uuid) TO ci_readonly;
