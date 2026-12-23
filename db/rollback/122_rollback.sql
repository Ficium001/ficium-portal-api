-- Undo 122. Every function goes back to its text before it, then the new parts go.
-- Conditions go back to being text on the credit decision (marketplace.credit_decision.conditions):
-- their papers, and what was done to them, are removed. The uploaded files stay in storage.
-- Rules, committee members and cover that two people approved stay in force. Roll the API back first.

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '122 rollback: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

SELECT pg_temp.patch('private.esign_create_envelope(uuid,text,uuid,uuid,text,text,text,timestamptz,uuid,jsonb)',
'p_document_path, p_document_sha256, p_expires_at, p_created_by, v_decision)',
'p_document_path, p_document_sha256, p_expires_at, p_created_by)');
SELECT pg_temp.patch('private.esign_create_envelope(uuid,text,uuid,uuid,text,text,text,timestamptz,uuid,jsonb)',
$b$     document_path, document_sha256, expires_at, created_by, credit_decision_id)
  VALUES$b$,
$a$     document_path, document_sha256, expires_at, created_by)
  VALUES$a$);
SELECT pg_temp.patch('private.esign_create_envelope(uuid,text,uuid,uuid,text,text,text,timestamptz,uuid,jsonb)',
$b$DECLARE v_env uuid; s jsonb; v_decision uuid;
BEGIN
  -- Credit decided in the bank's own system: the deal's latest decision, if it approves (db/122).
  IF p_approval_instance IS NULL THEN
    SELECT latest.id INTO v_decision
      FROM (SELECT cd.id, cd.outcome, lp.status
              FROM marketplace.credit_decision cd JOIN marketplace.loan_pipeline lp ON lp.id = cd.pipeline_id
             WHERE cd.pipeline_id = p_entity_id AND cd.institution_id = p_institution_id
             ORDER BY cd.created_at DESC LIMIT 1) latest
     WHERE latest.outcome IN ('approved', 'approved_with_conditions') AND latest.status IN ('active', 'completed');
  END IF;
  IF p_entity_type IN ('offer_letter','investment_mandate') AND v_decision IS NULL THEN
$b$,
$a$DECLARE v_env uuid; s jsonb;
BEGIN
  IF p_entity_type IN ('offer_letter','investment_mandate') THEN
$a$);
SELECT pg_temp.patch('institution.approve_action(uuid,text)',
$b$in ('four_eyes', 'api_key', 'webhook', 'approval')$b$,
$a$in ('four_eyes', 'api_key', 'webhook')$a$);
SELECT pg_temp.patch('governance.describe_change(text,uuid,jsonb)',
$b$  when 'approval.rule_add', 'approval.member_add', 'approval.member_end', 'approval.cover_add' then
    v_before := governance.describe_approval_change(p_category, p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'four_eyes.disable' then
$b$,
$a$  when 'four_eyes.disable' then
$a$);
SELECT pg_temp.patch('governance.execute(uuid)',
$b$  elsif split_part(a.category, '.', 1) = 'approval' then
    perform institution.apply_approval_change(a);

  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then
$b$,
$a$  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then
$a$);
SELECT pg_temp.patch('governance.submit(text,text,uuid,jsonb,text,text)',
$b$  if split_part(p_category, '.', 1) = 'approval' then
    if not v_ctx.is_admin then
      raise exception 'APPROVAL_REFUSED: Only an administrator can change who approves credit.';
    end if;
    v_t := institution.approval_change_problem(p_category, v_ctx.institution_id, p_payload);
    if v_t is null and exists (select 1 from governance.action a
                                where a.institution_id = v_ctx.institution_id and a.category = p_category
                                  and a.status = 'pending' and a.expires_at > now() and a.payload = p_payload) then
      v_t := 'This is already waiting for another administrator to approve it.';
    end if;
    if v_t is not null then raise exception 'APPROVAL_REFUSED: %', v_t; end if;
  end if;

  if p_category like 'four_eyes.%' then
$b$,
$a$  if p_category like 'four_eyes.%' then
$a$);
SELECT pg_temp.patch('integration.build_deal_documents_payload(uuid)',
'WHERE dd.pipeline_id = lp.id AND r.credit_decision_id IS NULL)',
'WHERE dd.pipeline_id = lp.id)');
SELECT pg_temp.patch('marketplace.ensure_deal_documents(uuid)',
'AND r.institution_id = lp.institution_id AND r.is_active AND r.credit_decision_id IS NULL',
'AND r.institution_id = lp.institution_id AND r.is_active');
SELECT pg_temp.patch('marketplace.deal_document_act(uuid,uuid,text,uuid,text,text,text,text,bigint)',
$b$    RETURN to_jsonb(d) || jsonb_build_object('deal_completed',
      CASE WHEN p_action IN ('verify', 'waive') THEN marketplace.finish_deal(d.pipeline_id) ELSE false END);
$b$,
$a$    RETURN to_jsonb(d);
$a$);
SELECT pg_temp.patch('marketplace.on_facility_approval_resolved()',
$b$      PERFORM marketplace.finish_deal(d.id);
$b$,
$a$      UPDATE marketplace.loan_pipeline
         SET status = 'completed', completed_at = now(), updated_at = now() WHERE id = d.id;
$a$);
SELECT pg_temp.patch('marketplace.record_credit_decision(uuid,uuid,text,jsonb,text,text,timestamptz,text,uuid,uuid)',
$b$            'Credit reference ' || btrim(p_reference) || '.'
              || CASE WHEN v_open > 0 THEN ' Conditions to clear before payout: ' || v_open || '.' ELSE '' END,
$b$,
$a$            'Credit reference ' || btrim(p_reference) || '.',
$a$);
SELECT pg_temp.patch('marketplace.record_credit_decision(uuid,uuid,text,jsonb,text,text,timestamptz,text,uuid,uuid)',
$b$    END IF;
    v_open := marketplace.hold_for_conditions(v_id);
    IF marketplace.finish_deal(d.id) THEN v_deal := 'completed'; END IF;
$b$,
$a$    ELSE
      UPDATE marketplace.loan_pipeline
         SET status = 'completed', completed_at = now(), updated_at = now() WHERE id = d.id;
      v_deal := 'completed';
    END IF;
$a$);
SELECT pg_temp.patch('marketplace.record_credit_decision(uuid,uuid,text,jsonb,text,text,timestamptz,text,uuid,uuid)',
$b$  v_deal  text  := 'active';
  v_open  integer := 0;
$b$,
$a$  v_deal  text  := 'active';
$a$);

DROP TRIGGER conditions_before_completion ON marketplace.loan_pipeline;
DROP FUNCTION marketplace.conditions_before_completion();
DROP FUNCTION marketplace.finish_deal(uuid);
DROP FUNCTION marketplace.hold_for_conditions(uuid);
DROP FUNCTION marketplace.open_conditions(uuid);
DROP FUNCTION institution.apply_approval_change(governance.action);
DROP FUNCTION governance.describe_approval_change(text, uuid, jsonb);
DROP FUNCTION institution.approval_rule_text(jsonb);
DROP FUNCTION institution.approval_change_problem(text, uuid, jsonb);

DELETE FROM marketplace.deal_document_event e USING marketplace.deal_document dd, institution.doc_requirement r
 WHERE e.document_id = dd.id AND r.id = dd.requirement_id AND r.credit_decision_id IS NOT NULL;
DELETE FROM marketplace.deal_document dd USING institution.doc_requirement r
 WHERE r.id = dd.requirement_id AND r.credit_decision_id IS NOT NULL;
DELETE FROM institution.doc_requirement WHERE credit_decision_id IS NOT NULL;
ALTER TABLE institution.doc_requirement DROP COLUMN credit_decision_id;
ALTER TABLE institution.esign_envelope DROP COLUMN credit_decision_id;

GRANT INSERT, UPDATE, DELETE
  ON institution.committee_member, institution.doa_rule, institution.approval_delegation TO authenticated;

UPDATE governance.action SET status = 'cancelled', updated_at = now()
 WHERE category IN ('approval.rule_add', 'approval.member_add', 'approval.member_end', 'approval.cover_add') AND status = 'pending';
DELETE FROM governance.four_eyes_policy
 WHERE category IN ('approval.rule_add', 'approval.member_add', 'approval.member_end', 'approval.cover_add');
DELETE FROM governance.four_eyes_bank_lock
 WHERE category IN ('approval.rule_add', 'approval.member_add', 'approval.member_end', 'approval.cover_add');
DELETE FROM governance.four_eyes_catalog
 WHERE category IN ('approval.rule_add', 'approval.member_add', 'approval.member_end', 'approval.cover_add');
