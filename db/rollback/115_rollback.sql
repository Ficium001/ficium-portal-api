-- Undo 115. Workflows already given to banks are kept (they are the banks' own data now);
-- 114 ignores them unless the bank is licensed for deals through institution.modules.
-- First move any DEALS / DOC_TEMPLATES licence back to institution.modules, or it is lost.
DROP TRIGGER stage_deadline_from_start ON marketplace.pipeline_stage_instance;
DROP FUNCTION marketplace.stage_deadline_from_start();
DROP TRIGGER product_on_needs_workflow ON institution.product_config;
DROP FUNCTION institution.product_on_needs_workflow();
DROP FUNCTION institution.ensure_workflow(uuid, uuid);
DROP TABLE catalog.workflow_preset;

ALTER TABLE institution.pipeline_stage_def ADD COLUMN custom_key text;
UPDATE institution.pipeline_stage_def SET custom_key = 'custom_' || position WHERE stage_key = 'custom';
ALTER TABLE institution.pipeline_stage_def ADD CONSTRAINT chk_custom_key
  CHECK (stage_key <> 'custom'::institution.stage_key_enum OR custom_key IS NOT NULL);

CREATE OR REPLACE FUNCTION marketplace.create_pipeline_from_acceptance(p_request_id uuid, p_bid_id uuid, p_institution_id uuid, p_consumer_id uuid)
 RETURNS uuid
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
declare
  v_template_id uuid;
  v_product_id  uuid;
  v_pipeline_id uuid;
  v_bid         record;
  v_first_stage uuid;
begin
  -- Not licensed for deals: no deal, by design (commercial decision, unchanged).
  if not coalesce((select i.modules from institution.institution i
                    where i.id = p_institution_id), '[]'::jsonb) ? 'pipeline' then
    return null;
  end if;

  -- Idempotent: one deal per accepted bid.
  select id into v_pipeline_id from marketplace.loan_pipeline where bid_id = p_bid_id;
  if found then
    return v_pipeline_id;
  end if;

  select r.product_id into v_product_id from marketplace.request r where r.id = p_request_id;
  v_template_id := marketplace.deal_template_for(p_institution_id, v_product_id);
  if v_template_id is null then
    raise exception using
      errcode = 'P0001',
      message = 'DEAL_TEMPLATE_MISSING: no active deal template with stages for this product';
  end if;

  select amount_offered, rate, term_months into v_bid
    from marketplace.bid where id = p_bid_id;

  insert into marketplace.loan_pipeline (
    request_id, bid_id, institution_id, consumer_id,
    template_id, deal_amount, deal_rate, deal_term_months)
  values (
    p_request_id, p_bid_id, p_institution_id, p_consumer_id,
    v_template_id, v_bid.amount_offered, v_bid.rate, v_bid.term_months)
  returning id into v_pipeline_id;

  insert into marketplace.pipeline_stage_instance (pipeline_id, stage_def_id, position, status, sla_due_at)
  select v_pipeline_id, s.id, s.position, 'pending',
         case when s.sla_hours is null then null else now() + make_interval(hours => s.sla_hours) end
    from institution.pipeline_stage_def s
   where s.template_id = v_template_id and s.is_active;

  update marketplace.pipeline_stage_instance
     set status = 'active', started_at = now()
   where id = (select id from marketplace.pipeline_stage_instance
                where pipeline_id = v_pipeline_id
                order by position limit 1)
  returning id into v_first_stage;

  if v_first_stage is null then  -- unreachable given the resolver; belt and braces
    raise exception 'DEAL_TEMPLATE_MISSING: template % has no active stage', v_template_id;
  end if;

  update marketplace.loan_pipeline set current_stage_id = v_first_stage where id = v_pipeline_id;
  return v_pipeline_id;
end
$function$
;

CREATE OR REPLACE FUNCTION marketplace.bid_market_problem(p_institution uuid, p_request uuid)
 RETURNS text
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
declare r record;
begin
  select rq.country, rq.product_id, p.label, m.status as market, c.name as country_name into r
    from marketplace.request rq
    join catalog.product p on p.id = rq.product_id
    left join catalog.country c on c.code = rq.country
    left join catalog.market_rule m on m.country = rq.country
   where rq.id = p_request;
  if not found then return 'This request was not found.'; end if;
  if r.country is distinct from institution.home_market(p_institution) then
    return 'This request is in a country your bank does not serve on Ficium.';
  end if;
  if r.market is distinct from 'live' then
    return format('Bidding is not open in %s yet.', coalesce(r.country_name, r.country));
  end if;
  if not exists (select 1 from institution.product_config pc
                  where pc.institution_id = p_institution and pc.product_id = r.product_id and pc.enabled) then
    return format('Your bank is not licensed for %s on Ficium. Ask Ficium to switch it on.', r.label);
  end if;
  return null;
end $function$
;

CREATE OR REPLACE FUNCTION marketplace.guard_bid_deal_template()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
declare v_product uuid;
begin
  if coalesce((select i.modules from institution.institution i
                where i.id = new.institution_id), '[]'::jsonb) ? 'pipeline' then
    select r.product_id into v_product from marketplace.request r where r.id = new.request_id;
    if marketplace.deal_template_for(new.institution_id, v_product) is null then
      raise exception using
        errcode = 'P0001',
        message = 'This institution cannot bid on this product yet: set up an active deal '
                  || 'template with at least one stage for it (Setup > Deal templates)';
    end if;
  end if;
  return new;
end
$function$
;

REVOKE EXECUTE ON FUNCTION marketplace.guard_bid_deal_template() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER trg_guard_bid_deal_template BEFORE INSERT ON marketplace.bid
  FOR EACH ROW EXECUTE FUNCTION marketplace.guard_bid_deal_template();

DROP FUNCTION institution.licensed_modules(uuid);
DELETE FROM entitlements.institution_entitlement WHERE module_code IN ('DEALS', 'DOC_TEMPLATES');
DELETE FROM entitlements.module WHERE module_code IN ('DEALS', 'DOC_TEMPLATES');
ALTER TABLE entitlements.module DROP COLUMN portal_module;
