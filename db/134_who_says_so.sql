-- =============================================================================
-- 134 — Who vouches for a client's income (contract 1.15.0; KJ, 25 Dec 2026).
--
-- "income_verified" came from the identity check: banks, and their autobid rules, read "income checked" on
-- incomes nobody had looked at.
--
--  * A request now carries income_basis (told, payslip_provided, checked) and dsr_example_rate, the yearly
--    rate behind "repayments with this loan". Both reach the portal, the API and autobid rules.
--  * income_verified is kept only when income_basis comes with it. Requests already here lose the wrong one.
--
-- An autobid rule that asks for a checked income stops matching until incomes are really checked. That is the
-- point: it was matching on a check that never happened.
-- =============================================================================

CREATE OR REPLACE FUNCTION pg_temp.patched(d text, p_from text, p_to text) RETURNS text LANGUAGE plpgsql AS $$
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '134: anchor not found exactly once: %', left(p_from, 80);
  end if;
  return replace(d, p_from, p_to);
end $$;

DO $do$
declare fn text; v text := pg_get_viewdef('integration.v_request_parity'::regclass);
begin
  select pg_get_functiondef(p.oid) into strict fn from pg_proc p
   where p.pronamespace = 'marketplace'::regnamespace and p.proname = 'ingest_request';
  fn := pg_temp.patched(fn, $a$'income_verified', p_phase1 -> 'income_verified',$a$,
    $b$'income_verified', CASE WHEN p_phase1 ? 'income_basis' THEN p_phase1 -> 'income_verified' END,
      'income_basis', p_phase1 -> 'income_basis', 'dsr_example_rate', p_phase1 -> 'dsr_example_rate',$b$);
  execute fn;
  v := pg_temp.patched(v, $a$'income_verified', (s.phase1 -> 'income_verified'::text),$a$,
    $b$'income_verified', CASE WHEN s.phase1 ? 'income_basis' THEN s.phase1 -> 'income_verified' END,
      'income_basis', s.phase1 -> 'income_basis', 'dsr_example_rate', s.phase1 -> 'dsr_example_rate',$b$);
  execute 'CREATE OR REPLACE VIEW integration.v_request_parity AS ' || v;
end $do$;

UPDATE marketplace.request SET metadata = metadata - 'income_verified'
 WHERE metadata ? 'income_verified' AND NOT metadata ? 'income_basis';
