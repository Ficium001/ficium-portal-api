-- Undo 139. Requests already here keep the two fields: they are only read by the API that knows them.
DO $do$
DECLARE fn text; v text := pg_get_viewdef('integration.v_request_parity'::regclass);
BEGIN
  SELECT pg_get_functiondef(p.oid) INTO STRICT fn FROM pg_proc p
   WHERE p.pronamespace = 'marketplace'::regnamespace AND p.proname = 'ingest_request';
  EXECUTE replace(fn, '
      ''income_currency'', p_phase1 -> ''income_currency'', ''income_amount'', p_phase1 -> ''income_amount'',', '');
  EXECUTE 'CREATE OR REPLACE VIEW integration.v_request_parity AS ' || replace(v,
    ' ''income_currency'', (s.phase1 -> ''income_currency''::text), ''income_amount'', (s.phase1 -> ''income_amount''::text),', '');
END $do$;
