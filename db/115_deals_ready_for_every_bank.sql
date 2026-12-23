-- 115 — Deals: ready-made workflows, one licence check, right deadlines, custom stages.
--
-- 1. A bank licensed for Deals but without a workflow could not bid at all, and a new bank
--    started with an empty page. Switching a product on now gives the bank a standard
--    workflow for it (stages, documents, deadlines), which its admins then edit.
-- 2. Deals was licensed only by hand-editing institution.institution.modules. It now goes
--    through entitlements like every other module (admin site, four-eyes, dates, audit).
-- 3. Every stage's deadline was counted from the day the bid was accepted, so later stages
--    were overdue before they began. A deadline now counts from the start of its own stage.
-- 4. Adding a "custom" stage failed: a check wanted custom_key, which nothing ever wrote.

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '115: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

-- ── 1. Licence: one answer to "which portal modules does this bank have?" ─────

ALTER TABLE entitlements.module ADD COLUMN portal_module text UNIQUE;
COMMENT ON COLUMN entitlements.module.portal_module IS
  'The portal module key this licence opens (institution.licensed_modules). NULL: the module checks its entitlement itself.';

INSERT INTO entitlements.module (module_code, name, description, billing_model, portal_module) VALUES
  ('DEALS', 'Deals', 'Accepted offers become deals: stages, documents, credit decision and booking.', 'flat', 'pipeline'),
  ('DOC_TEMPLATES', 'Document templates', 'The bank''s own letters and agreements, filled in from the deal.', 'flat', 'inst:doctemplates')
ON CONFLICT (module_code) DO UPDATE SET portal_module = EXCLUDED.portal_module;

CREATE FUNCTION institution.licensed_modules(p_institution uuid) RETURNS text[]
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
REVOKE EXECUTE ON FUNCTION institution.licensed_modules(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION institution.licensed_modules(uuid) TO portal_service;

-- ── 2. Standard workflows ────────────────────────────────────────────────────

CREATE TABLE catalog.workflow_preset (
  code          text PRIMARY KEY,
  product_code  text UNIQUE,
  pricings      text[] NOT NULL DEFAULT '{}'
                CHECK (pricings <@ ARRAY['instalment_loan','revolving','pays_customer']),
  stages        jsonb NOT NULL CHECK (jsonb_typeof(stages) = 'array' AND jsonb_array_length(stages) > 0),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  CHECK (product_code IS NOT NULL OR pricings <> '{}')
);
COMMENT ON TABLE catalog.workflow_preset IS
  'Standard deal workflows, copied to a bank when a product is switched on (institution.ensure_workflow). A preset for the product wins over one for its pricing. Editing a preset never changes a bank''s copy.';
COMMENT ON COLUMN catalog.workflow_preset.product_code IS
  'catalog.product.code. No foreign key: a new cell applies this file before its products are seeded.';
ALTER TABLE catalog.workflow_preset ENABLE ROW LEVEL SECURITY;
CREATE POLICY workflow_preset_service ON catalog.workflow_preset FOR ALL TO portal_service USING (true) WITH CHECK (true);
CREATE POLICY workflow_preset_ci ON catalog.workflow_preset FOR SELECT TO ci_readonly USING (true);
REVOKE ALL ON catalog.workflow_preset FROM PUBLIC, anon, authenticated;
GRANT SELECT ON catalog.workflow_preset TO ci_readonly;
GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.workflow_preset TO portal_service;

-- hours: time allowed for the stage. two_people: someone else signs it off. credit: the credit
-- decision, recorded from the bank's own credit system until it sets up approval chains here.
-- docs.by: borrower | bank | third_party. docs.type lets a borrower reuse a file they already have.
INSERT INTO catalog.workflow_preset (code, product_code, pricings, stages) VALUES
('home_loan', 'home_loan', '{}', $j$[
  {"key":"credit_docs","label":"Client documents","borrower":"Send your documents","hours":120,
   "about":"Collect and check what the credit team needs.","docs":[
    {"name":"Identity document","by":"borrower","type":"nic"},
    {"name":"Proof of address","by":"borrower","type":"other","max_age":90,"about":"Utility bill or bank letter from the last 3 months."},
    {"name":"Last 3 payslips","by":"borrower","type":"payslip","max_age":90},
    {"name":"Bank statements, last 6 months","by":"borrower","type":"bank_statement","max_age":60},
    {"name":"Employment letter","by":"borrower","type":"employment_letter","max_age":90},
    {"name":"Title deed or sale agreement","by":"borrower","type":"title_deed"}]},
  {"key":"custom","label":"Valuation and title search","borrower":"Property checks","hours":168,
   "about":"Value the property and look for existing charges on it.","docs":[
    {"name":"Valuation report","by":"third_party","type":"valuation_report","max_age":180},
    {"name":"Land registry search","by":"third_party","type":"land_registry_extract","max_age":90}]},
  {"key":"board_approval","label":"Credit decision","borrower":"Credit decision","hours":72,"credit":true,
   "about":"Record the decision and its reference from your credit system.","docs":[]},
  {"key":"offer_letter","label":"Facility letter signed","borrower":"Sign your facility letter","hours":120,"two_people":true,
   "about":"Issue the facility letter and get it signed.","docs":[
    {"name":"Signed facility letter","by":"bank","type":"other"}]},
  {"key":"legal_review","label":"Security and insurance","borrower":"Mortgage registration and insurance","hours":240,"two_people":true,
   "about":"Register the mortgage and confirm the insurance.","docs":[
    {"name":"Registered mortgage deed","by":"third_party","type":"other"},
    {"name":"Life insurance cover","by":"borrower","type":"insurance_policy"},
    {"name":"Property insurance","by":"borrower","type":"insurance_policy"}]},
  {"key":"disbursement","label":"Release of funds","borrower":"Loan paid out","hours":48,"two_people":true,
   "about":"Pay out the loan once every condition is met.","docs":[]}
]$j$),
('business_loan', 'business_loan', '{}', $j$[
  {"key":"credit_docs","label":"Business documents","borrower":"Send your business documents","hours":120,
   "about":"Collect and check what the credit team needs.","docs":[
    {"name":"Business registration certificate","by":"borrower","type":"brn_certificate"},
    {"name":"Accounts, last 2 years","by":"borrower","type":"audited_accounts"},
    {"name":"Business bank statements, last 6 months","by":"borrower","type":"bank_statement","max_age":60},
    {"name":"Identity document of each director","by":"borrower","type":"nic"},
    {"name":"Board resolution to borrow","by":"borrower","type":"other","optional":true}]},
  {"key":"board_approval","label":"Credit decision","borrower":"Credit decision","hours":120,"credit":true,
   "about":"Record the decision and its reference from your credit system.","docs":[]},
  {"key":"offer_letter","label":"Facility letter signed","borrower":"Sign your facility letter","hours":120,"two_people":true,
   "about":"Issue the facility letter and get it signed.","docs":[
    {"name":"Signed facility letter","by":"bank","type":"other"}]},
  {"key":"legal_review","label":"Security","borrower":"Security and guarantees","hours":168,"two_people":true,
   "about":"Put any security or guarantees in place.","docs":[
    {"name":"Security documents","by":"bank","type":"other","about":"Waive it, with a reason, for an unsecured loan."}]},
  {"key":"disbursement","label":"Release of funds","borrower":"Loan paid out","hours":48,"two_people":true,
   "about":"Pay out the loan once every condition is met.","docs":[]}
]$j$),
('credit', NULL, '{instalment_loan,revolving}', $j$[
  {"key":"credit_docs","label":"Client documents","borrower":"Send your documents","hours":72,
   "about":"Collect and check what the credit team needs.","docs":[
    {"name":"Identity document","by":"borrower","type":"nic"},
    {"name":"Proof of address","by":"borrower","type":"other","max_age":90,"about":"Utility bill or bank letter from the last 3 months."},
    {"name":"Last 3 payslips","by":"borrower","type":"payslip","max_age":90},
    {"name":"Bank statements, last 3 months","by":"borrower","type":"bank_statement","max_age":60}]},
  {"key":"board_approval","label":"Credit decision","borrower":"Credit decision","hours":48,"credit":true,
   "about":"Record the decision and its reference from your credit system.","docs":[]},
  {"key":"offer_letter","label":"Agreement signed","borrower":"Sign your agreement","hours":72,"two_people":true,
   "about":"Issue the agreement and get it signed.","docs":[
    {"name":"Signed agreement","by":"bank","type":"other"}]},
  {"key":"disbursement","label":"Funds or card released","borrower":"Funds or card released","hours":24,"two_people":true,
   "about":"Release once every condition is met.","docs":[]}
]$j$),
('savings', NULL, '{pays_customer}', $j$[
  {"key":"credit_docs","label":"Client checks","borrower":"Send your documents","hours":72,
   "about":"Identify the client and where the money comes from.","docs":[
    {"name":"Identity document","by":"borrower","type":"nic"},
    {"name":"Proof of address","by":"borrower","type":"other","max_age":90,"about":"Utility bill or bank letter from the last 3 months."},
    {"name":"Source of funds","by":"borrower","type":"other","about":"Payslip, bank statement or sale agreement showing where the money comes from."}]},
  {"key":"custom","label":"Account opened","borrower":"Your account is opened","hours":48,"two_people":true,
   "about":"Open the account and get the application signed.","docs":[
    {"name":"Signed application form","by":"bank","type":"other"}]},
  {"key":"custom","label":"First payment received","borrower":"Make your first payment","hours":168,
   "about":"Confirm the client's first payment has arrived.","docs":[]}
]$j$);

-- chk_custom_key made every "custom" stage fail; nothing reads or writes the column.
ALTER TABLE institution.pipeline_stage_def DROP CONSTRAINT chk_custom_key, DROP COLUMN custom_key;

CREATE FUNCTION institution.ensure_workflow(p_institution uuid, p_product uuid) RETURNS uuid
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
declare p record; v_stages jsonb; v_id uuid; s record; v_stage uuid; v_name text;
begin
  -- The bank's own choices stand: a workflow for this product (even one it switched off),
  -- or one that covers every product.
  if marketplace.deal_template_for(p_institution, p_product) is not null then return null; end if;
  select code, label, pricing into p from catalog.product where id = p_product;
  if not found or exists (select 1 from institution.pipeline_template t
                           where t.institution_id = p_institution and t.product_code = p.code) then return null; end if;
  select w.stages into v_stages from catalog.workflow_preset w
   where w.product_code = p.code or (w.product_code is null and p.pricing = any (w.pricings))
   order by w.product_code nulls last, w.code limit 1;
  if not found then return null; end if;

  v_name := p.label;
  if exists (select 1 from institution.pipeline_template t where t.institution_id = p_institution and t.name = v_name) then
    v_name := p.label || ' (standard)';
  end if;
  insert into institution.pipeline_template (institution_id, name, description, product_code, is_default)
  values (p_institution, v_name, 'Standard workflow from Ficium. Change it to match how your bank works.', p.code, false)
  returning id into v_id;

  for s in select value as j, ordinality as n from jsonb_array_elements(v_stages) with ordinality loop
    insert into institution.pipeline_stage_def (template_id, institution_id, stage_key, label, description, position, sla_hours,
        requires_maker_checker, requires_documents, approval_route, decision_source, borrower_label, borrower_visible)
    values (v_id, p_institution, (s.j ->> 'key')::institution.stage_key_enum, s.j ->> 'label', s.j ->> 'about', s.n, (s.j ->> 'hours')::int,
        coalesce((s.j ->> 'two_people')::boolean, false), jsonb_array_length(s.j -> 'docs') > 0,
        coalesce((s.j ->> 'credit')::boolean, false), case when (s.j ->> 'credit')::boolean then 'external' else 'internal' end,
        s.j ->> 'borrower', true)
    returning id into v_stage;
    insert into institution.doc_requirement (institution_id, template_id, stage_def_id, name, description, provided_by, mandatory,
                                             position, document_type, max_age_days)
    select p_institution, v_id, v_stage, d.value ->> 'name', d.value ->> 'about', d.value ->> 'by',
           not coalesce((d.value ->> 'optional')::boolean, false), s.n * 100 + d.ordinality,
           d.value ->> 'type', (d.value ->> 'max_age')::int
      from jsonb_array_elements(s.j -> 'docs') with ordinality d;
  end loop;
  return v_id;
end $$;
REVOKE EXECUTE ON FUNCTION institution.ensure_workflow(uuid, uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION institution.ensure_workflow(uuid, uuid) TO portal_service;

CREATE FUNCTION institution.product_on_needs_workflow() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
begin
  perform institution.ensure_workflow(new.institution_id, new.product_id);
  return null;
end $$;
REVOKE EXECUTE ON FUNCTION institution.product_on_needs_workflow() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER product_on_needs_workflow AFTER INSERT OR UPDATE OF enabled ON institution.product_config
  FOR EACH ROW WHEN (NEW.enabled) EXECUTE FUNCTION institution.product_on_needs_workflow();

-- Banks that already have products on.
SELECT institution.ensure_workflow(pc.institution_id, pc.product_id) FROM institution.product_config pc WHERE pc.enabled;

-- ── 3. Deadlines, and the licence check, where deals are made ────────────────

DO $mig$
DECLARE fn regprocedure := 'marketplace.create_pipeline_from_acceptance(uuid,uuid,uuid,uuid)'::regprocedure;
BEGIN
  PERFORM pg_temp.patch(fn, '  if not coalesce((select i.modules from institution.institution i
                    where i.id = p_institution_id), ''[]''::jsonb) ? ''pipeline'' then',
    '  if not (''pipeline'' = any (institution.licensed_modules(p_institution_id))) then');
  -- Until a stage starts, its date is the plan: every earlier stage taking its full time.
  PERFORM pg_temp.patch(fn, 'case when s.sla_hours is null then null else now() + make_interval(hours => s.sla_hours) end',
    'now() + make_interval(hours => (sum(s.sla_hours) over (order by s.position))::int)');
  -- The reason reaches the person pricing the offer, before it is sent (db/111 bid_problem).
  PERFORM pg_temp.patch('marketplace.bid_market_problem(uuid,uuid)'::regprocedure, '  return null;
end',
'  if ''pipeline'' = any (institution.licensed_modules(p_institution))
     and marketplace.deal_template_for(p_institution, r.product_id) is null then
    return format(''Your bank has no deal workflow for %s. An admin can add one in Setup › Workflows.'', r.label);
  end if;
  return null;
end');
END $mig$;
-- Replaced by the line above: trg_guard_bid_market runs bid_market_problem on every bid.
DROP TRIGGER trg_guard_bid_deal_template ON marketplace.bid;
DROP FUNCTION marketplace.guard_bid_deal_template();

CREATE FUNCTION marketplace.stage_deadline_from_start() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
begin
  select now() + make_interval(hours => d.sla_hours) into new.sla_due_at
    from institution.pipeline_stage_def d where d.id = new.stage_def_id;
  return new;
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.stage_deadline_from_start() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER stage_deadline_from_start BEFORE UPDATE OF status ON marketplace.pipeline_stage_instance
  FOR EACH ROW WHEN (OLD.status = 'pending' AND NEW.status = 'active') EXECUTE FUNCTION marketplace.stage_deadline_from_start();

-- ── 4. Self-test ─────────────────────────────────────────────────────────────

DO $$
DECLARE v text;
BEGIN
  SELECT string_agg(pc.institution_id || '/' || p.code, ', ') INTO v
    FROM institution.product_config pc JOIN catalog.product p ON p.id = pc.product_id
   WHERE pc.enabled AND marketplace.deal_template_for(pc.institution_id, pc.product_id) IS NULL;
  IF v IS NOT NULL THEN RAISE EXCEPTION '115 self-test: no workflow for %', v; END IF;
  IF has_function_privilege('authenticated', 'institution.licensed_modules(uuid)', 'EXECUTE')
     OR has_function_privilege('authenticated', 'institution.ensure_workflow(uuid,uuid)', 'EXECUTE')
     OR has_table_privilege('authenticated', 'catalog.workflow_preset', 'SELECT') THEN
    RAISE EXCEPTION '115 self-test: callable or readable by the wrong role';
  END IF;
END $$;
