-- Undoes 134. Requests keep what they carry: a wrong "income checked" does not come back.
CREATE OR REPLACE FUNCTION pg_temp.patched(d text, p_from text, p_to text) RETURNS text LANGUAGE plpgsql AS $$
begin
  if position(p_from in d) = 0 then raise exception '134 rollback: anchor not found: %', left(p_from, 80); end if;
  return replace(d, p_from, p_to);
end $$;
DO $do$
declare fn text; v text := pg_get_viewdef('integration.v_request_parity'::regclass);
begin
  select pg_get_functiondef(p.oid) into strict fn from pg_proc p
   where p.pronamespace = 'marketplace'::regnamespace and p.proname = 'ingest_request';
  execute pg_temp.patched(fn, $b$'income_verified', CASE WHEN p_phase1 ? 'income_basis' THEN p_phase1 -> 'income_verified' END,
      'income_basis', p_phase1 -> 'income_basis', 'dsr_example_rate', p_phase1 -> 'dsr_example_rate',$b$,
    $a$'income_verified', p_phase1 -> 'income_verified',$a$);
  v := regexp_replace(v, $r$'income_verified',\s*CASE\s+WHEN \(s\.phase1 \? 'income_basis'::text\) THEN \(s\.phase1 -> 'income_verified'::text\)\s+ELSE NULL::jsonb\s+END, 'income_basis', \(s\.phase1 -> 'income_basis'::text\), 'dsr_example_rate', \(s\.phase1 -> 'dsr_example_rate'::text\),$r$,
    $a$'income_verified', (s.phase1 -> 'income_verified'::text),$a$);
  if v like '%dsr_example_rate%' then raise exception '134 rollback: the parity view did not change'; end if;
  execute 'CREATE OR REPLACE VIEW integration.v_request_parity AS ' || v;
end $do$;
