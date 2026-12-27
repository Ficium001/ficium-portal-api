-- Undo 138: requests in rupees only again. Deploy the API from before it first: it reads home_rate.
-- Refuses while a request in another currency is held: its amounts would be read as rupees.
DO $do$
DECLARE d text; fn regprocedure;
BEGIN
  IF EXISTS (SELECT 1 FROM marketplace.request WHERE home_rate <> 1) THEN
    RAISE EXCEPTION '138 rollback: requests in another currency exist';
  END IF;

  fn := 'marketplace.guard_bid_product_limits()'::regprocedure; d := pg_get_functiondef(fn);
  d := replace(d, ' v_home numeric;', ''); d := replace(d, 'SELECT product_id, home_rate INTO v_product, v_home FROM', 'SELECT product_id INTO v_product FROM');
  EXECUTE replace(d, 'NEW.term_months, v_home)', 'NEW.term_months)');

  fn := 'marketplace.guard_bid_allocation_product_limits()'::regprocedure; d := pg_get_functiondef(fn);
  d := replace(d, ' v_home numeric;', '');
  d := replace(d, 'SELECT b.institution_id, r.home_rate INTO v_institution, v_home
    FROM marketplace.bid b JOIN marketplace.request r ON r.id = b.request_id WHERE b.id = NEW.bid_id;',
    'SELECT institution_id INTO v_institution FROM marketplace.bid WHERE id = NEW.bid_id;');
  EXECUTE replace(d, 'NEW.term_months, v_home)', 'NEW.term_months)');

  fn := 'marketplace.bid_problem(uuid,text,jsonb,uuid)'::regprocedure; d := pg_get_functiondef(fn);
  EXECUTE replace(d, '::int, r.home_rate);', '::int);');

  fn := 'integration.apply_request_published(jsonb)'::regprocedure; d := pg_get_functiondef(fn);
  d := replace(d, ', home_currency, home_rate)', ')');
  d := replace(d, ', d ->> ''home_currency'', (d ->> ''home_rate'')::numeric)', ')');
  EXECUTE replace(d, ' home_currency = EXCLUDED.home_currency, home_rate = EXCLUDED.home_rate,', '');

  fn := 'marketplace.ingest_request(uuid,uuid,text,numeric,integer,numeric,timestamptz,text,timestamptz,jsonb,text,jsonb)'::regprocedure;
  d := pg_get_functiondef(fn);
  d := replace(d, ' v_home text; v_rate numeric;', '');
  d := replace(d, 'SELECT s.currency, s.home_currency, s.home_rate INTO v_currency, v_home, v_rate
    FROM integration.request_shadow s WHERE s.request_id = p_app_request_id;
  v_currency := coalesce(v_currency, ''MUR''); v_home := coalesce(v_home, v_currency);
  SELECT c.code INTO v_country FROM catalog.country c WHERE c.currency = v_home AND c.active;
  IF v_country IS NULL THEN RAISE EXCEPTION ''No market for currency %'', v_home; END IF;
  -- Without a rate no limit could be checked, so the request must not get in.
  IF v_home = v_currency THEN v_rate := 1;
  ELSIF v_rate IS NULL THEN RAISE EXCEPTION ''No rate from % to %'', v_currency, v_home; END IF;',
    'v_currency := coalesce((SELECT s.currency FROM integration.request_shadow s WHERE s.request_id = p_app_request_id), ''MUR'');
  SELECT c.code INTO v_country FROM catalog.country c WHERE c.currency = v_currency AND c.active;
  IF v_country IS NULL THEN RAISE EXCEPTION ''No market for currency %'', v_currency; END IF;');
  d := replace(d, 'currency, home_rate, amount,', 'currency, amount,');
  EXECUTE replace(d, 'v_currency, v_rate,', 'v_currency,');

  SELECT p.oid::regprocedure INTO STRICT fn FROM pg_proc p WHERE p.proname = 'record_loan_booking' AND p.pronamespace = 'marketplace'::regnamespace;
  d := pg_get_functiondef(fn);
  d := regexp_replace(d, '\n    v_rate     numeric := 1;[^\n]*', '');
  d := regexp_replace(d, '        select r\.home_rate into v_rate .*?v_currency := v_rule\.currency;\n', '        raise exception ''BOOKING_FEE_CURRENCY_MISMATCH'';' || chr(10));
  d := replace(d, '(v_rule.basis in (''flat'', ''tiered'') or', '(v_rule.basis = ''flat'' or');
  EXECUTE replace(d, ' * v_rate', '');

  fn := 'integration.build_market_intelligence()'::regprocedure; d := pg_get_functiondef(fn);
  EXECUTE replace(d, ' r.home_rate = 1 AND', '');
END $do$;
DROP FUNCTION marketplace.bid_limit_problem(uuid, uuid, numeric, numeric, integer, numeric);
ALTER TABLE marketplace.request DROP COLUMN home_rate;
ALTER TABLE integration.request_shadow DROP COLUMN home_rate, DROP COLUMN home_currency;
