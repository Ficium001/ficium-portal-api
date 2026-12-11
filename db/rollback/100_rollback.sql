-- Rollback of 100: give `authenticated` back EXECUTE on the seven marketplace functions.
DO $$
DECLARE f regprocedure;
BEGIN
  FOR f IN
    SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname = 'marketplace' AND p.prosecdef
       AND p.proname IN ('accept_bid', 'advance_pipeline_stage', 'close_expired_windows',
                         'create_pipeline_from_acceptance', 'guard_bid_compliance',
                         'ingest_app_request', 'relist_request')
  LOOP
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO authenticated', f);
  END LOOP;
END $$;
DELETE FROM ops.schema_migration WHERE filename = '100_marketplace_definers_not_for_authenticated.sql';
