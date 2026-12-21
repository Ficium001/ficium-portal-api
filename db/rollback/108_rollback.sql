-- Rollback for 108_reference_rates_and_rate_grids.sql.
-- Run only before any rule uses a reference rate or a grid declines a cell
-- (the outcome constraint below refuses existing 'declined_by_rule' rows).
DO $$
DECLARE
  def text := pg_get_functiondef('governance.execute(uuid)'::regprocedure);
  s int := position(E'  elsif a.category = ''product.reference_rate_set'' then\n' IN def);
  e int := position(E'  elsif a.category = ''benefit.delete'' then\n' IN def);
BEGIN
  IF s = 0 THEN RETURN; END IF;
  EXECUTE substr(def, 1, s - 1) || substr(def, e);
END $$;

ALTER TABLE autobid.execution DROP CONSTRAINT IF EXISTS execution_outcome_check;
ALTER TABLE autobid.execution ADD CONSTRAINT execution_outcome_check
  CHECK (outcome = ANY (ARRAY[
    'bid_placed', 'queued_for_approval', 'declined_by_engine', 'no_match',
    'suppressed_guardrail', 'suppressed_exposure', 'skipped_compliance',
    'skipped_product', 'engine_unavailable', 'error']));

DELETE FROM governance.four_eyes_policy WHERE category = 'product.reference_rate_set';
DELETE FROM governance.four_eyes_catalog WHERE category = 'product.reference_rate_set';
DROP TABLE IF EXISTS institution.reference_rate_history;
DROP TABLE IF EXISTS institution.reference_rate;
