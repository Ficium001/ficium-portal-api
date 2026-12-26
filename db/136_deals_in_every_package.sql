-- 136 — Deals is in every package.
--
-- Ficium's fee is recorded when a bank books a deal (db/058). Deals was a module given bank by bank
-- (db/115), so a bank without it could win a client and leave no deal to book, and no fee.
--
--  * entitlements.module.in_every_package: every bank has the module from its first day, whatever its
--    own entitlement says. Set for Deals. Only a migration changes it.
--  * institution.licensed_modules counts those modules. Everything that asks whether a bank has Deals
--    asks it already: the API, the function that opens a deal, the check on an offer and the nightly
--    check.
--  * A deal always opens. If the bank switched its workflow off after making an offer, the client could
--    not accept that offer at all. The deal now runs on the workflow the bank had.
--
-- An offer accepted earlier by a bank that did not have Deals has no deal. The nightly check reports
-- it from now on (R8, db/125).

-- A module without a portal_module checks its own entitlement and would not see this column.
ALTER TABLE entitlements.module ADD COLUMN in_every_package boolean NOT NULL DEFAULT false
  CONSTRAINT in_every_package_opens_the_portal CHECK (NOT in_every_package OR portal_module IS NOT NULL);
COMMENT ON COLUMN entitlements.module.in_every_package IS
  'Every bank has this module, whatever its own entitlement says. Only a migration changes it.';
UPDATE entitlements.module SET in_every_package = true WHERE module_code = 'DEALS';

CREATE OR REPLACE FUNCTION institution.licensed_modules(p_institution uuid) RETURNS text[]
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
  select array(
    -- A new bank's modules start as {}, not [].
    select x.key from institution.institution i, jsonb_array_elements_text(
             case when jsonb_typeof(i.modules) = 'array' then i.modules else '[]'::jsonb end) x(key)
     where i.id = p_institution
    union
    select m.portal_module from institution.institution i
      cross join entitlements.module m
      left join entitlements.institution_entitlement e on e.institution_id = i.id and e.module_code = m.module_code
     where i.id = p_institution and m.portal_module is not null
       and (m.in_every_package
            or (e.status in ('active', 'trial') and e.valid_from <= now() and (e.valid_to is null or e.valid_to > now())))
    order by 1)
$$;
COMMENT ON FUNCTION institution.licensed_modules(uuid) IS
  'Portal modules a bank has: those in every package, institution.modules, and its live entitlements. Use this, not institution.modules.';

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '136: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

SELECT pg_temp.patch('marketplace.create_pipeline_from_acceptance(uuid,uuid,uuid,uuid)',
'  v_template_id := marketplace.deal_template_for(p_institution_id, v_product_id);
',
'  v_template_id := marketplace.deal_template_for(p_institution_id, v_product_id);
  if v_template_id is null then
    -- Switched off after the offer was made. The client can still accept, so the deal runs on it.
    select t.id into v_template_id
      from institution.pipeline_template t
     where t.institution_id = p_institution_id
       and (t.product_code is null
            or t.product_code = (select p.code from catalog.product p where p.id = v_product_id))
       and exists (select 1 from institution.pipeline_stage_def s where s.template_id = t.id and s.is_active)
     order by (t.product_code is not null) desc, t.updated_at desc
     limit 1;
  end if;
');

DO $$
DECLARE v text;
BEGIN
  IF NOT EXISTS (SELECT 1 FROM entitlements.module WHERE module_code = 'DEALS' AND portal_module = 'pipeline' AND in_every_package) THEN
    RAISE EXCEPTION '136 self-test: Deals is not in every package';
  END IF;
  SELECT string_agg(i.name, ', ') INTO v FROM institution.institution i
   WHERE NOT ('pipeline' = ANY (institution.licensed_modules(i.id)));
  IF v IS NOT NULL THEN RAISE EXCEPTION '136 self-test: no Deals for %', v; END IF;
END $$;
