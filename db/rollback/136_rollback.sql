-- Undo 136: Deals is given bank by bank again. Deploy the API from before it first: it reads the column.
DO $do$
DECLARE d text := pg_get_functiondef('marketplace.create_pipeline_from_acceptance(uuid,uuid,uuid,uuid)'::regprocedure);
        v text := regexp_replace(d, '  if v_template_id is null then\n    -- Switched off after the offer was made\..*?\n  end if;\n', '');
BEGIN
  IF v = d THEN RAISE EXCEPTION '136 rollback: the workflow fallback was not found'; END IF;
  EXECUTE v;
END $do$;
CREATE OR REPLACE FUNCTION institution.licensed_modules(p_institution uuid) RETURNS text[]
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
  select array(
    -- A new bank's modules start as {}, not [].
    select x.key from institution.institution i, jsonb_array_elements_text(
             case when jsonb_typeof(i.modules) = 'array' then i.modules else '[]'::jsonb end) x(key)
     where i.id = p_institution
    union
    select m.portal_module from entitlements.institution_entitlement e
      join entitlements.module m on m.module_code = e.module_code
     where e.institution_id = p_institution and m.portal_module is not null
       and e.status in ('active', 'trial') and e.valid_from <= now() and (e.valid_to is null or e.valid_to > now())
    order by 1)
$$;
COMMENT ON FUNCTION institution.licensed_modules(uuid) IS
  'Portal modules a bank is licensed for: institution.modules plus its live entitlements. Use this, not institution.modules.';
ALTER TABLE entitlements.module DROP COLUMN in_every_package;
