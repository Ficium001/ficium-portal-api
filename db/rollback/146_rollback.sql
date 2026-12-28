-- Undo 146: the country is guessed from the currency again. Refuses while that would file a request elsewhere.
DO $do$
DECLARE d text; fn regprocedure;
BEGIN
  IF EXISTS (SELECT 1 FROM marketplace.request r JOIN catalog.country c ON c.code = r.country
              WHERE (SELECT count(*) FROM catalog.country x WHERE x.currency = c.currency AND x.active) > 1) THEN
    RAISE EXCEPTION '146 rollback: there are requests in countries that share a currency';
  END IF;
  fn := 'integration.apply_request_published(jsonb)'::regprocedure; d := pg_get_functiondef(fn);
  d := replace(d, 'home_rate, country)', 'home_rate)');
  d := replace(d, ', d ->> ''country'')', ')');
  EXECUTE replace(d, ' country = EXCLUDED.country,', '');
  fn := 'marketplace.ingest_request(uuid,uuid,text,numeric,integer,numeric,timestamptz,text,timestamptz,jsonb,text,jsonb)'::regprocedure;
  d := pg_get_functiondef(fn);
  d := replace(d, 's.home_rate, s.country INTO v_currency, v_home, v_rate, v_country', 's.home_rate INTO v_currency, v_home, v_rate');
  EXECUTE replace(d, 'v_country := marketplace.request_country(v_country, v_home);',
    'SELECT c.code INTO v_country FROM catalog.country c WHERE c.currency = v_home AND c.active;
  IF v_country IS NULL THEN RAISE EXCEPTION ''No market for currency %'', v_home; END IF;');
END $do$;
DROP FUNCTION marketplace.request_country(text, text);
ALTER TABLE integration.request_shadow DROP COLUMN country;
