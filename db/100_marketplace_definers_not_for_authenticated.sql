-- =============================================================================
-- 100 — Owner-rights marketplace functions are not callable by bank sessions.
--
-- Seven SECURITY DEFINER functions in marketplace (accept_bid, advance_pipeline_stage,
-- close_expired_windows, create_pipeline_from_acceptance, guard_bid_compliance,
-- ingest_app_request, relist_request) carried EXECUTE for `authenticated`, the role
-- every bank session runs as (core/db.py tenant_session). Five take the acting
-- consumer, bank or user as a parameter, so a bank session that could run SQL would
-- act as anyone. Not exploitable today: the marketplace schema is not exposed by the
-- Supabase API and portal-api calls them only from service_session() as
-- portal_service (checked 2026-12-11). This removes the unneeded right (least
-- privilege), as flagged by the Knowledge Centre lint.
--
-- portal_service, service_role and postgres keep their own explicit grants. Trigger
-- functions are not affected by EXECUTE at run time.
--
-- Rollback: db/rollback/100_rollback.sql.
-- =============================================================================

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
    EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM authenticated, PUBLIC', f);
    IF NOT has_function_privilege('portal_service', f, 'EXECUTE') THEN
      RAISE EXCEPTION '100: portal_service has no EXECUTE on %; grant it before revoking', f;
    END IF;
  END LOOP;
END $$;

-- No owner-rights marketplace function may stay callable by a bank session.
DO $$
DECLARE bad text;
BEGIN
  SELECT string_agg(p.oid::regprocedure::text, ', ') INTO bad
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
   WHERE n.nspname = 'marketplace' AND p.prosecdef
     AND has_function_privilege('authenticated', p.oid, 'EXECUTE');
  IF bad IS NOT NULL THEN RAISE EXCEPTION '100: still callable by authenticated: %', bad; END IF;
END $$;
