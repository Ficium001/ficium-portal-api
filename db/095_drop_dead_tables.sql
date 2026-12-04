-- =============================================================================
-- 095 — Drop six tables nothing uses (phase B4).
--
-- Each is empty on live, has no foreign key pointing at it, and is named by
-- no view, function, trigger, publication or app code in any repo (checked
-- 2026-12-04). Only stale docs mention them.
--
--   institution.kyb_document           Early bank KYB upload model. Superseded by
--                                      institution.doc + doc_type (db/087).
--   institution.institution_sla_config Per-bank SLA overrides. Never wired up;
--                                      pipeline SLAs come from pipeline_stage_def.
--   catalog.product_document           Early product config tables, never filled.
--   catalog.product_eligibility        Products are configured through
--   catalog.product_parameter          catalog.product and institution.product_config.
--   public._identity_migration_log     Log of the one-off identity backfill
--                                      (ADR-002), finished long ago; the script
--                                      that wrote it is removed in the same change.
--
-- Their RLS policies, indexes and outgoing foreign keys go with them.
-- Guarded: aborts if any of them holds a row. Independent of app deploys.
-- Rollback: db/rollback/095_rollback.sql (generated from db/baseline).
-- =============================================================================

DO $$
DECLARE
  t text;
  n bigint;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'institution.kyb_document', 'institution.institution_sla_config',
    'catalog.product_document', 'catalog.product_eligibility', 'catalog.product_parameter',
    'public._identity_migration_log']
  LOOP
    EXECUTE format('SELECT count(*) FROM %s', t) INTO n;
    IF n > 0 THEN
      RAISE EXCEPTION '095: % holds % row(s): move or drop them deliberately first', t, n;
    END IF;
  END LOOP;
END $$;

DROP TABLE institution.kyb_document;
DROP TABLE institution.institution_sla_config;
DROP TABLE catalog.product_document;
DROP TABLE catalog.product_eligibility;
DROP TABLE catalog.product_parameter;
DROP TABLE public._identity_migration_log;
