-- Undo 147. Countries and currencies added there stay: rows may point at them. Deploy the API from before first.
-- Refuses while something needs what it takes away.
DO $do$
DECLARE d text; fn regprocedure;
BEGIN
  IF EXISTS (SELECT 1 FROM catalog.market_rule WHERE status = 'live' AND country <> 'MU')
     OR EXISTS (SELECT 1 FROM institution.institution i WHERE institution.home_market(i.id) IS DISTINCT FROM 'MU')
     OR EXISTS (SELECT 1 FROM billing.commission_rule WHERE currency <> 'MUR') THEN
    RAISE EXCEPTION '147 rollback: there are banks, fees or open countries outside Mauritius';
  END IF;
  fn := 'institution.required_doc_types(uuid)'::regprocedure; d := pg_get_functiondef(fn);
  EXECUTE replace(d, '
     and (dt.countries is null or institution.home_market(i.id)::text = any (dt.countries))', '');
  FOR fn IN SELECT p.oid::regprocedure FROM pg_proc p WHERE p.pronamespace = 'marketplace'::regnamespace
             AND p.proname IN ('record_loan_booking', 'record_booking_closure', 'booking_fee_inputs') LOOP
    EXECUTE replace(pg_get_functiondef(fn), 'institution.today(p_institution_id)', '(now() at time zone ''Indian/Mauritius'')::date');
  END LOOP;
  fn := 'marketplace.accept_bid(uuid,uuid,uuid,jsonb)'::regprocedure; d := pg_get_functiondef(fn);
  EXECUTE replace(d, '(select i.answer_days from institution.institution i where i.id = v_inst_id),
                             (select i.timezone from institution.institution i where i.id = v_inst_id))',
    '(select i.answer_days from institution.institution i where i.id = v_inst_id))');
  SELECT p.oid::regprocedure INTO STRICT fn FROM pg_proc p WHERE p.proname = 'set_commission_rule' AND p.pronamespace = 'billing'::regnamespace;
  d := replace(pg_get_functiondef(fn), 'approved_by, currency)', 'approved_by)');
  EXECUTE replace(d, 'p_checker, coalesce(institution.home_currency(p_institution_id), ''MUR''))', 'p_checker)');
  fn := 'marketplace.bid_terms(uuid,uuid,numeric,text,numeric,integer,jsonb)'::regprocedure;
  d := replace(pg_get_functiondef(fn), 'select rq.country, rq.currency, p.pricing,', 'select rq.country, p.pricing,');
  EXECUTE replace(d, ', catalog.decimals(r.currency));', ');');
  fn := 'marketplace.bid_problem(uuid,text,jsonb,uuid)'::regprocedure;
  EXECUTE replace(pg_get_functiondef(fn), ', catalog.decimals(r.currency));', ');');
  d := pg_get_functiondef('marketplace.bid_quote(text,numeric,numeric,integer,jsonb,text,integer)'::regprocedure);
  EXECUTE replace(replace(d, ', p_decimals integer)', ')'), ', p_decimals)', ', 2)');
END $do$;
REVOKE ALL ON FUNCTION marketplace.bid_quote(text, numeric, numeric, integer, jsonb, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION marketplace.bid_quote(text, numeric, numeric, integer, jsonb, text) TO authenticated, portal_service;
DROP FUNCTION marketplace.bid_quote(text, numeric, numeric, integer, jsonb, text, integer);
DROP TRIGGER start_in_own_time ON institution.institution;
DROP FUNCTION institution.start_in_own_time(), institution.today(uuid), institution.home_currency(uuid), catalog.decimals(text);
ALTER TABLE institution.institution ALTER COLUMN timezone SET DEFAULT 'Indian/Mauritius';
ALTER TABLE institution.doc_type DROP COLUMN countries;
ALTER TABLE catalog.country DROP COLUMN timezone;
