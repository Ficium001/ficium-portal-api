-- 146 — A request says which country it is for.
--
-- The country was guessed from the currency: SELECT the country that uses it. Where several countries share one (eight
-- use the West African CFA franc, thirty-five the euro) that is whichever row comes first, so a request from Senegal
-- could be shown to the banks of Côte d'Ivoire, and to nobody in Senegal.
--
--  * integration.request_shadow.country: the country in the event (contract 1.19).
--  * It decides. Its currency must be the one the limits are in, or the request does not get in.
--  * An event without a country works as before when one country uses the currency. When several do, it is refused:
--    better no request than one in front of the wrong country's banks.
--
-- Old borrower app with this database: works as before, for requests in Mauritius. Deploy this before it sends a country.

CREATE FUNCTION pg_temp.patch_146(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '146: anchor not found once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

ALTER TABLE integration.request_shadow ADD COLUMN country text CHECK (country ~ '^[A-Z]{2}$');
COMMENT ON COLUMN integration.request_shadow.country IS 'Country the product is wanted in, as sent. Null: an event from before contract 1.19.';

/** The country a request is filed under. Raises when it cannot be told for certain. */
CREATE FUNCTION marketplace.request_country(p_country text, p_home text) RETURNS character(2)
  LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_country character(2); v_currency text; n int;
BEGIN
  IF p_country IS NOT NULL THEN
    SELECT c.code, c.currency INTO v_country, v_currency FROM catalog.country c WHERE c.code = p_country AND c.active;
    IF v_country IS NULL THEN RAISE EXCEPTION 'No market for country %', p_country; END IF;
    IF v_currency IS DISTINCT FROM p_home THEN
      RAISE EXCEPTION 'The limits of a request in % are in %, not %', p_country, v_currency, p_home;
    END IF;
    RETURN v_country;
  END IF;
  SELECT min(c.code), count(*) INTO v_country, n FROM catalog.country c WHERE c.currency = p_home AND c.active;
  IF n = 0 THEN RAISE EXCEPTION 'No market for currency %', p_home; END IF;
  IF n > 1 THEN RAISE EXCEPTION 'More than one country uses %: the request must say which', p_home; END IF;
  RETURN v_country;
END $$;
REVOKE ALL ON FUNCTION marketplace.request_country(text, text) FROM PUBLIC;

DO $mig$
DECLARE fn regprocedure;
BEGIN
  fn := 'integration.apply_request_published(jsonb)'::regprocedure;
  PERFORM pg_temp.patch_146(fn, 'last_sequence, home_currency, home_rate)', 'last_sequence, home_currency, home_rate, country)');
  PERFORM pg_temp.patch_146(fn, '(d ->> ''home_rate'')::numeric)', '(d ->> ''home_rate'')::numeric, d ->> ''country'')');
  PERFORM pg_temp.patch_146(fn, 'home_rate = EXCLUDED.home_rate,', 'home_rate = EXCLUDED.home_rate, country = EXCLUDED.country,');

  fn := 'marketplace.ingest_request(uuid,uuid,text,numeric,integer,numeric,timestamptz,text,timestamptz,jsonb,text,jsonb)'::regprocedure;
  PERFORM pg_temp.patch_146(fn, 'SELECT s.currency, s.home_currency, s.home_rate INTO v_currency, v_home, v_rate',
    'SELECT s.currency, s.home_currency, s.home_rate, s.country INTO v_currency, v_home, v_rate, v_country');
  PERFORM pg_temp.patch_146(fn, 'SELECT c.code INTO v_country FROM catalog.country c WHERE c.currency = v_home AND c.active;
  IF v_country IS NULL THEN RAISE EXCEPTION ''No market for currency %'', v_home; END IF;',
    'v_country := marketplace.request_country(v_country, v_home);');
END $mig$;
