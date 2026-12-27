-- Undo 141. The banks' sections, and who had which request, are lost: take a copy first if a bank uses them.
-- After it, everyone in a bank sees every request again.
DO $do$
DECLARE e record; d text;
BEGIN
  FOR e IN SELECT * FROM (VALUES
    ('governance.execute(uuid)', E'  elsif a.category = ''benefit.delete'' then\n',
     E'  elsif a.category = ''sections.policy_set'' then\n    perform institution.apply_section_policy(a);\n\n  elsif a.category = ''benefit.delete'' then\n'),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''sla.client_contact'' then\n',
     E'  when ''sections.policy_set'' then\n    v_before := governance.describe_sections(p_institution, p);\n    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := nullif(v_before -> ''before'', ''null'');\n\n  when ''sla.client_contact'' then\n'),
    ('marketplace.my_chat_threads(boolean)', E'   WHERE me.products IS NULL OR cardinality(me.products) = 0 OR r.product_id = ANY (me.products)\n',
     E'   WHERE (me.products IS NULL OR cardinality(me.products) = 0 OR r.product_id = ANY (me.products))\n     AND ((SELECT institution.no_section_walls()) OR institution.sees_request(r.id))\n'),
    ('marketplace.queue_request_emails(timestamptz)', E'   WHERE p.new_request_emails = ''at_once'' AND p.active AND p.deactivated_at IS NULL\n',
     E'   WHERE p.new_request_emails = ''at_once'' AND p.active AND p.deactivated_at IS NULL AND institution.member_sees_request(p.id, r.id)\n'),
    ('marketplace.queue_request_emails(timestamptz)', E'       WHERE r.status = ''bidding'' AND r.test_for IS NULL AND r.bid_window_closes_at > p_now\n',
     E'       WHERE r.status = ''bidding'' AND r.test_for IS NULL AND r.bid_window_closes_at > p_now AND institution.member_sees_request(p.id, r.id)\n')
  ) x(fn, was, becomes) LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF (length(d) - length(replace(d, e.becomes, ''))) / length(e.becomes) <> 1 THEN RAISE EXCEPTION '141 rollback: change not found exactly once in %', e.fn; END IF;
    EXECUTE replace(d, e.becomes, e.was);
  END LOOP;
END $do$;
DELETE FROM governance.four_eyes_policy WHERE category = 'sections.policy_set';
DELETE FROM governance.four_eyes_bank_lock WHERE category = 'sections.policy_set';
DELETE FROM governance.four_eyes_catalog WHERE category = 'sections.policy_set';
DROP POLICY section_wall ON marketplace.request;
DROP POLICY section_wall ON marketplace.bid;
DROP POLICY section_wall ON marketplace.loan_pipeline;
DROP POLICY section_wall ON marketplace.bid_acceptance;
DROP POLICY section_wall ON marketplace.identity_disclosure;
DROP POLICY section_wall ON marketplace.bid_tier;
DROP POLICY section_wall ON marketplace.deal_document;
DROP POLICY section_wall ON marketplace.loan_booking;
DROP POLICY section_wall ON marketplace.credit_decision;
DROP POLICY section_wall ON marketplace.deal_task;
DROP POLICY section_wall ON institution.esign_envelope;
DROP POLICY section_wall ON governance.action;
ALTER POLICY marketplace_request_select_own_bids ON marketplace.request USING (EXISTS (SELECT 1
  FROM institution.current_member_ctx_v2() ctx JOIN LATERAL institution.get_institution_bid_request_ids(ctx.institution_id) br(request_id) ON br.request_id = request.id));
DROP TRIGGER request_to_sections ON marketplace.request;
DROP TRIGGER guard_section_offer_ask ON governance.action;
DROP TRIGGER guard_section_offer_approve ON governance.action;
DROP TRIGGER keep_section_answer ON governance.action;
DROP TRIGGER keep_section_answer ON marketplace.bid;
DROP TRIGGER keep_section_answer ON marketplace.request_decline;
DROP TABLE marketplace.request_section_event;
DROP TABLE marketplace.request_section CASCADE;
DROP TABLE institution.member_away CASCADE;
DROP TABLE institution.section_policy CASCADE;
DROP FUNCTION institution.routing_fields(uuid);
DROP FUNCTION institution.routing_facts(uuid, uuid);
DROP FUNCTION institution.route_request(jsonb, jsonb);
DROP FUNCTION institution.condition_problem(jsonb, jsonb);
DROP FUNCTION institution.section_policy_problem(uuid, jsonb);
DROP FUNCTION institution.live_section_policy(uuid);
DROP FUNCTION institution.sections_on(uuid);
DROP FUNCTION institution.section_of(jsonb, text);
DROP FUNCTION institution.in_section(jsonb, uuid);
DROP FUNCTION institution.can_look_after(uuid, uuid);
DROP FUNCTION institution.member_sees_request(uuid, uuid);
DROP FUNCTION institution.no_section_walls();
DROP FUNCTION institution.sees_request(uuid);
DROP FUNCTION institution.sees_deal(uuid);
DROP FUNCTION institution.member_sees_notice(uuid, jsonb);
DROP FUNCTION governance.action_request(jsonb);
DROP FUNCTION institution.my_sections(boolean);
DROP FUNCTION institution.my_other_requests();
DROP FUNCTION institution.decides_on(uuid, uuid);
DROP FUNCTION institution.after_work_hours(timestamptz, numeric, jsonb, text);
DROP FUNCTION institution.tell_section(uuid, jsonb, text, text, uuid);
DROP FUNCTION institution.next_in_section(uuid, jsonb, uuid, uuid);
DROP FUNCTION institution.settle_request(uuid, uuid, boolean, uuid);
DROP FUNCTION institution.place_request(uuid, uuid, boolean);
DROP FUNCTION institution.section_banks_for(uuid);
DROP FUNCTION marketplace.request_to_sections();
DROP FUNCTION institution.request_section(uuid, uuid, uuid);
DROP FUNCTION institution.section_act(uuid, text, uuid, text, text);
DROP FUNCTION institution.reshare(uuid, uuid, uuid);
DROP FUNCTION institution.set_member_away(uuid, boolean, date, boolean);
DROP FUNCTION institution.run_sections();
DROP FUNCTION governance.guard_section_offer();
DROP FUNCTION marketplace.section_answered(uuid, uuid, uuid);
DROP FUNCTION marketplace.keep_section_answer();
DROP FUNCTION governance.section_words(uuid, jsonb, text);
DROP FUNCTION governance.describe_sections(uuid, jsonb);
DROP FUNCTION governance.work_hours_words(jsonb);
DROP FUNCTION institution.apply_section_policy(governance.action);
CREATE OR REPLACE FUNCTION institution.client_tier_fields() RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$ SELECT '[
  {"field": "gross_monthly_income", "kind": "num", "unit": "money", "label": "Monthly income"},
  {"field": "dsr_post_pct", "kind": "num", "unit": "pct", "label": "Share of income for repayments, with this loan"},
  {"field": "dsr_current_pct", "kind": "num", "unit": "pct", "label": "Share of income for repayments, today"},
  {"field": "years_employed", "kind": "num", "unit": "years", "label": "Years in this work"},
  {"field": "ltv_pct", "kind": "num", "unit": "pct", "label": "Loan as a share of the property or vehicle"},
  {"field": "existing_monthly_repayment", "kind": "num", "unit": "money", "label": "Repays each month today"},
  {"field": "employment_status", "kind": "str", "label": "Work", "options": ["employed", "self_employed", "business_owner", "freelance", "retired", "student", "unemployed"]},
  {"field": "employment_type", "kind": "str", "label": "Type of contract", "options": ["permanent", "contract", "temporary"]},
  {"field": "income_basis", "kind": "str", "label": "Proof of income", "options": ["checked", "payslip_provided", "told"]},
  {"field": "income_currency", "kind": "str", "label": "Paid in", "options": ["MUR", "USD", "EUR", "GBP", "ZAR"]},
  {"field": "net_worth_band", "kind": "str", "label": "Net worth", "options": ["> 5M", "1M-5M", "500k-1M", "< 500k", "negative"]},
  {"field": "collateral_type", "kind": "str", "label": "Security", "options": ["residential_property", "land", "vehicle", "business_asset", "none"]},
  {"field": "kyc_verified", "kind": "bool", "label": "Identity confirmed"},
  {"field": "has_existing_loans", "kind": "bool", "label": "Has other loans"}
]'::jsonb $$;
DELETE FROM public.portal_notifications WHERE kind IN ('request_given', 'request_late');
ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind IN (
  'bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced', 'pipeline_approved', 'approval_needed',
  'compliance_expiring', 'system', 'deal_booked', 'deal_closed', 'booking_closed', 'client_message', 'task_assigned', 'task_done',
  'task_late', 'answer_due', 'client_update'));
UPDATE institution.system_group SET module_permissions = array_remove(module_permissions, 'inst:sections');
DELETE FROM entitlements.usage_event WHERE module_code = 'SECTIONS';
DELETE FROM entitlements.institution_entitlement WHERE module_code = 'SECTIONS';
DELETE FROM entitlements.module WHERE module_code = 'SECTIONS';
