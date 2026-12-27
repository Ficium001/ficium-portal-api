-- 139 — The currency a client is paid in, next to the income banks already get.
--
-- A client paid in euros can now ask for a loan in euros (borrower app, contract 1.17). gross_monthly_income stays in
-- the market's own currency, so every share of income is worked out as before. The bank also reads which currency the pay
-- is in, and how much: when it isn't the loan's, repayments move with the exchange rate.
--
-- Old API with this database: works as before. Deploy this before the borrower app sends the new fields:
-- until then they are dropped.
CREATE FUNCTION pg_temp.patch_139(d text, p_from text, p_to text) RETURNS text LANGUAGE plpgsql AS $$
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '139: anchor not found exactly once: %', left(p_from, 80);
  end if;
  return replace(d, p_from, p_to);
end $$;

DO $mig$
DECLARE fn text; v text := pg_get_viewdef('integration.v_request_parity'::regclass);
BEGIN
  SELECT pg_get_functiondef(p.oid) INTO STRICT fn FROM pg_proc p
   WHERE p.pronamespace = 'marketplace'::regnamespace AND p.proname = 'ingest_request';
  EXECUTE pg_temp.patch_139(fn, '''gross_monthly_income'', p_phase1 -> ''gross_monthly_income'',',
    '''gross_monthly_income'', p_phase1 -> ''gross_monthly_income'',
      ''income_currency'', p_phase1 -> ''income_currency'', ''income_amount'', p_phase1 -> ''income_amount'',');
  EXECUTE 'CREATE OR REPLACE VIEW integration.v_request_parity AS ' || pg_temp.patch_139(v,
    '''gross_monthly_income'', (s.phase1 -> ''gross_monthly_income''::text),',
    '''gross_monthly_income'', (s.phase1 -> ''gross_monthly_income''::text), ''income_currency'', (s.phase1 -> ''income_currency''::text), ''income_amount'', (s.phase1 -> ''income_amount''::text),');
END $mig$;
