-- 138 — A request can be in another currency than its market's.
--
-- A client in Mauritius can ask for a deposit in dollars. Until now a request in USD or EUR was refused ("No market
-- for currency") and one in GBP was filed under the United Kingdom. And every limit a bank sets is in its own
-- currency, but was compared with the bare number: USD 10,000 passed as Rs 10,000.
--
--  * marketplace.request.home_rate: value of one unit of the request's currency in its market's currency on the day
--    it was posted (contract 1.16, home_rate). 1 for a request in the market's own currency.
--  * The market comes from the home currency, not from the request's.
--  * Limits per product, the fee's fixed amounts, and the averages other banks' rates go into, count in the bank's
--    own currency. Offers, deals and what people read stay in the request's currency.
--  * A fee with fixed amounts (flat, minimum, maximum or tiers) is worked out and charged in the rule's currency.
--
-- Old API with this database: works as before, for requests in rupees. Deploy this before the borrower app sends others.

CREATE FUNCTION pg_temp.patch_138(p_fn regprocedure, p_from text, p_to text, p_times int DEFAULT 1) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> p_times then
    raise exception '138: anchor not found % time(s) in %: %', p_times, p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

ALTER TABLE integration.request_shadow
  ADD COLUMN home_currency text CHECK (home_currency ~ '^[A-Z]{3}$'),
  ADD COLUMN home_rate numeric CHECK (home_rate > 0);
ALTER TABLE marketplace.request
  ADD COLUMN home_rate numeric NOT NULL DEFAULT 1 CHECK (home_rate > 0);
COMMENT ON COLUMN marketplace.request.home_rate IS
  'Value of one unit of currency in the market''s own currency when posted. amount * home_rate is what limits compare with. 1: own currency.';

-- ---------------------------------------------------------------- limits, in the bank's own currency
CREATE FUNCTION marketplace.bid_limit_problem(p_institution_id uuid, p_product_id uuid, p_rate numeric, p_amount numeric,
                                              p_term integer, p_home_rate numeric) RETURNS text
  LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v text;
BEGIN
  v := marketplace.bid_limit_problem(p_institution_id, p_product_id, p_rate, p_amount * coalesce(p_home_rate, 1), p_term);
  RETURN CASE WHEN p_home_rate <> 1 AND v LIKE 'the amount %' THEN v || ' (converted to your own currency)' ELSE v END;
END $$;
REVOKE ALL ON FUNCTION marketplace.bid_limit_problem(uuid, uuid, numeric, numeric, integer, numeric) FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'portal_service') THEN
    GRANT EXECUTE ON FUNCTION marketplace.bid_limit_problem(uuid, uuid, numeric, numeric, integer, numeric) TO portal_service;
  END IF;
END $$;

DO $mig$
DECLARE fn regprocedure;
BEGIN
  fn := 'marketplace.guard_bid_product_limits()'::regprocedure;
  PERFORM pg_temp.patch_138(fn, 'v_product uuid;', 'v_product uuid; v_home numeric;');
  PERFORM pg_temp.patch_138(fn, 'SELECT product_id INTO v_product FROM', 'SELECT product_id, home_rate INTO v_product, v_home FROM');
  PERFORM pg_temp.patch_138(fn, 'NEW.amount_offered, NEW.term_months)', 'NEW.amount_offered, NEW.term_months, v_home)');

  fn := 'marketplace.guard_bid_allocation_product_limits()'::regprocedure;
  PERFORM pg_temp.patch_138(fn, 'v_institution uuid;', 'v_institution uuid; v_home numeric;');
  PERFORM pg_temp.patch_138(fn, 'SELECT institution_id INTO v_institution FROM marketplace.bid WHERE id = NEW.bid_id;',
    'SELECT b.institution_id, r.home_rate INTO v_institution, v_home
    FROM marketplace.bid b JOIN marketplace.request r ON r.id = b.request_id WHERE b.id = NEW.bid_id;');
  PERFORM pg_temp.patch_138(fn, 'NEW.amount_offered, NEW.term_months)', 'NEW.amount_offered, NEW.term_months, v_home)');

  PERFORM pg_temp.patch_138('marketplace.bid_problem(uuid,text,jsonb,uuid)'::regprocedure,
    '(t ->> ''amount_offered'')::numeric, (t ->> ''term_months'')::int);
  if v is not null then return ''Outside your product limits: ''',
    '(t ->> ''amount_offered'')::numeric, (t ->> ''term_months'')::int, r.home_rate);
  if v is not null then return ''Outside your product limits: ''');

  -- ---------------------------------------------------------------- arriving requests
  fn := 'integration.apply_request_published(jsonb)'::regprocedure;
  PERFORM pg_temp.patch_138(fn, 'allocation_mode, allocations, phase1, created_at, last_event_id, last_sequence)
  VALUES', 'allocation_mode, allocations, phase1, created_at, last_event_id, last_sequence, home_currency, home_rate)
  VALUES');
  PERFORM pg_temp.patch_138(fn, 'p_env ->> ''id'', (p_env ->> ''sequence'')::bigint)',
    'p_env ->> ''id'', (p_env ->> ''sequence'')::bigint, d ->> ''home_currency'', (d ->> ''home_rate'')::numeric)');
  PERFORM pg_temp.patch_138(fn, 'currency = EXCLUDED.currency, term_months',
    'currency = EXCLUDED.currency, home_currency = EXCLUDED.home_currency, home_rate = EXCLUDED.home_rate, term_months');

  fn := 'marketplace.ingest_request(uuid,uuid,text,numeric,integer,numeric,timestamptz,text,timestamptz,jsonb,text,jsonb)'::regprocedure;
  PERFORM pg_temp.patch_138(fn, 'v_currency text; v_country text;', 'v_currency text; v_country text; v_home text; v_rate numeric;');
  PERFORM pg_temp.patch_138(fn, 'v_currency := coalesce((SELECT s.currency FROM integration.request_shadow s WHERE s.request_id = p_app_request_id), ''MUR'');
  SELECT c.code INTO v_country FROM catalog.country c WHERE c.currency = v_currency AND c.active;
  IF v_country IS NULL THEN RAISE EXCEPTION ''No market for currency %'', v_currency; END IF;',
    'SELECT s.currency, s.home_currency, s.home_rate INTO v_currency, v_home, v_rate
    FROM integration.request_shadow s WHERE s.request_id = p_app_request_id;
  v_currency := coalesce(v_currency, ''MUR''); v_home := coalesce(v_home, v_currency);
  SELECT c.code INTO v_country FROM catalog.country c WHERE c.currency = v_home AND c.active;
  IF v_country IS NULL THEN RAISE EXCEPTION ''No market for currency %'', v_home; END IF;
  -- Without a rate no limit could be checked, so the request must not get in.
  IF v_home = v_currency THEN v_rate := 1;
  ELSIF v_rate IS NULL THEN RAISE EXCEPTION ''No rate from % to %'', v_currency, v_home; END IF;');
  PERFORM pg_temp.patch_138(fn, 'id, consumer_id, consumer_ref, product_id, country, currency, amount, term_months,',
    'id, consumer_id, consumer_ref, product_id, country, currency, home_rate, amount, term_months,');
  PERFORM pg_temp.patch_138(fn, 'v_product_id, v_country, v_currency,', 'v_product_id, v_country, v_currency, v_rate,');

  -- ---------------------------------------------------------------- the fee of a booked deal
  SELECT p.oid::regprocedure INTO STRICT fn FROM pg_proc p WHERE p.proname = 'record_loan_booking' AND p.pronamespace = 'marketplace'::regnamespace;
  PERFORM pg_temp.patch_138(fn, '    v_calc     jsonb;', '    v_calc     jsonb;
    v_rate     numeric := 1;     -- to the rule''s currency, where its fixed amounts are');
  -- A tier's amounts are in the rule's currency too.
  PERFORM pg_temp.patch_138(fn, '(v_rule.basis = ''flat'' or', '(v_rule.basis in (''flat'', ''tiered'') or');
  PERFORM pg_temp.patch_138(fn, '        raise exception ''BOOKING_FEE_CURRENCY_MISMATCH'';
    end if;', '        select r.home_rate into v_rate from marketplace.request r join catalog.country c on c.code = r.country
         where r.id = v_deal.request_id and c.currency = v_rule.currency;
        if v_rate is null then raise exception ''BOOKING_FEE_CURRENCY_MISMATCH''; end if;
        v_currency := v_rule.currency;
    end if;');
  PERFORM pg_temp.patch_138(fn, 'jsonb_build_object(''amount'', p_disbursed_amount, ''monthly_amount'', p_monthly_amount,',
    'jsonb_build_object(''amount'', p_disbursed_amount * v_rate, ''monthly_amount'', p_monthly_amount * v_rate,');
  PERFORM pg_temp.patch_138(fn, 'values (p_pipeline_id, v_deal.request_id, p_institution_id, p_disbursed_amount,',
    'values (p_pipeline_id, v_deal.request_id, p_institution_id, p_disbursed_amount * v_rate,');

  -- ---------------------------------------------------------------- market figures: a dollar rate is not a rupee rate
  PERFORM pg_temp.patch_138('integration.build_market_intelligence()'::regprocedure, 'WHERE r.test_for IS NULL AND',
    'WHERE r.test_for IS NULL AND r.home_rate = 1 AND', 2);
END $mig$;
