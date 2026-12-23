-- 122 — Origination controls: conditions hold the payout, two people change who approves credit,
--       and a credit decision made in the bank's own system lets the offer letter out.
--
-- 1. "Approved with conditions" stored the conditions as text that nothing read, and the deal went
--    on to payout. Each condition is now a required paper of its deal, on the payout stage, so the
--    checklist, its second person and its history (db/027) apply. A deal cannot complete while one
--    is open. Deals already approved with conditions and still open are caught up below.
-- 2. One administrator could seat a committee member, add an approval rule or let someone vote for
--    a colleague, alone and with no trace. These are requests now, like every other sensitive
--    change (governance.action): a second administrator approves, unless the bank switched that
--    control off in Setup > Controls. Bank sessions no longer write the three tables directly.
-- 3. The offer letter needed an approval in Ficium's engine, so a deal whose credit is decided in
--    the bank's own system (db/029, the default workflow) could never send one. The decision
--    recorded on the deal opens the same gate, and the envelope keeps which one it was.
--
-- The other two faults fixed with this file need no database change: see app/deps.py
-- (require_permission) and app/core/doa.py (facility).

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '122: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

-- ── 1. Credit conditions ─────────────────────────────────────────────────────

ALTER TABLE institution.doc_requirement
  ADD COLUMN credit_decision_id uuid REFERENCES marketplace.credit_decision(id) ON DELETE RESTRICT;
CREATE INDEX doc_requirement_credit_decision_id_fk_idx ON institution.doc_requirement (credit_decision_id);
COMMENT ON COLUMN institution.doc_requirement.credit_decision_id IS
  'Set: a condition of this credit decision, asked of its deal only. NULL: a document of the workflow, asked of every deal.';

CREATE FUNCTION marketplace.open_conditions(p_pipeline uuid) RETURNS integer
LANGUAGE sql STABLE SET search_path TO '' AS $$
  SELECT count(*)::int
    FROM marketplace.deal_document dd
    JOIN institution.doc_requirement r ON r.id = dd.requirement_id
   WHERE dd.pipeline_id = p_pipeline AND r.credit_decision_id IS NOT NULL
     AND dd.status NOT IN ('verified', 'waived')
$$;
COMMENT ON FUNCTION marketplace.open_conditions(uuid) IS
  'Conditions of the deal''s credit decision that nobody has verified or waived yet.';

-- Where a condition waits: the first payout stage still to do, else the last stage still to do.
-- When the credit decision was the last stage, it stays there and the deal stays open (finish_deal).
CREATE FUNCTION marketplace.hold_for_conditions(p_decision uuid) RETURNS integer
LANGUAGE plpgsql SET search_path TO '' AS $$
DECLARE
  c          marketplace.credit_decision%ROWTYPE;
  v_template uuid;
  v_stage    uuid;
  n          integer;
BEGIN
  SELECT * INTO c FROM marketplace.credit_decision
   WHERE id = p_decision AND outcome = 'approved_with_conditions';
  IF NOT FOUND OR EXISTS (SELECT 1 FROM institution.doc_requirement r WHERE r.credit_decision_id = c.id) THEN
    RETURN 0;
  END IF;
  SELECT lp.template_id, psi.stage_def_id INTO v_template, v_stage
    FROM marketplace.loan_pipeline lp
    JOIN marketplace.pipeline_stage_instance psi ON psi.pipeline_id = lp.id
    JOIN institution.pipeline_stage_def d ON d.id = psi.stage_def_id
   WHERE lp.id = c.pipeline_id
     AND (psi.status IN ('pending', 'active', 'awaiting_approval') OR psi.id = c.stage_instance_id)
   ORDER BY psi.id = c.stage_instance_id, d.stage_key = 'disbursement' DESC,
            CASE WHEN d.stage_key = 'disbursement' THEN psi.position ELSE -psi.position END
   LIMIT 1;

  WITH condition AS (
    SELECT btrim(t.value) AS words, t.ordinality AS n
      FROM jsonb_array_elements_text(c.conditions) WITH ORDINALITY t
  ), asked AS (
    INSERT INTO institution.doc_requirement
        (institution_id, template_id, stage_def_id, name, description, provided_by, mandatory, position,
         credit_decision_id)
    SELECT c.institution_id, v_template, v_stage,
           CASE WHEN char_length(words) <= 120 THEN words ELSE left(words, 117) || '...' END,
           CASE WHEN char_length(words) <= 120
                THEN 'Condition of the credit approval, reference ' || c.external_reference || '.'
                ELSE left(words, 500) END,
           'bank', true, condition.n, c.id
      FROM condition WHERE words <> ''
    RETURNING id
  )
  INSERT INTO marketplace.deal_document (pipeline_id, requirement_id, institution_id)
  SELECT c.pipeline_id, asked.id, c.institution_id FROM asked;
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END $$;
COMMENT ON FUNCTION marketplace.hold_for_conditions(uuid) IS
  'Turns the conditions of a credit decision into required papers of its deal. Returns how many. Safe to call twice.';

CREATE FUNCTION marketplace.finish_deal(p_pipeline uuid) RETURNS boolean
LANGUAGE plpgsql SET search_path TO '' AS $$
BEGIN
  UPDATE marketplace.loan_pipeline lp
     SET status = 'completed', completed_at = now(), updated_at = now()
   WHERE lp.id = p_pipeline AND lp.status = 'active' AND marketplace.open_conditions(lp.id) = 0
     AND NOT EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance s
                      WHERE s.pipeline_id = lp.id AND s.status NOT IN ('completed', 'skipped'));
  RETURN FOUND;
END $$;
COMMENT ON FUNCTION marketplace.finish_deal(uuid) IS
  'Completes the deal if no stage and no credit condition is left. True when it did.';

-- Whatever completes a deal (a person, the bank''s API key, an approval), this has the last word.
CREATE FUNCTION marketplace.conditions_before_completion() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  IF marketplace.open_conditions(NEW.id) > 0 THEN RAISE EXCEPTION 'DEAL_CONDITIONS_OPEN'; END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER conditions_before_completion BEFORE UPDATE OF status ON marketplace.loan_pipeline
  FOR EACH ROW WHEN (NEW.status = 'completed' AND OLD.status <> 'completed')
  EXECUTE FUNCTION marketplace.conditions_before_completion();

SELECT pg_temp.patch(
'marketplace.record_credit_decision(uuid,uuid,text,jsonb,text,text,timestamptz,text,uuid,uuid)',
$a$  v_deal  text  := 'active';
$a$,
$b$  v_deal  text  := 'active';
  v_open  integer := 0;
$b$);
SELECT pg_temp.patch(
'marketplace.record_credit_decision(uuid,uuid,text,jsonb,text,text,timestamptz,text,uuid,uuid)',
$a$    ELSE
      UPDATE marketplace.loan_pipeline
         SET status = 'completed', completed_at = now(), updated_at = now() WHERE id = d.id;
      v_deal := 'completed';
    END IF;
$a$,
$b$    END IF;
    v_open := marketplace.hold_for_conditions(v_id);
    IF marketplace.finish_deal(d.id) THEN v_deal := 'completed'; END IF;
$b$);
SELECT pg_temp.patch(
'marketplace.record_credit_decision(uuid,uuid,text,jsonb,text,text,timestamptz,text,uuid,uuid)',
$a$            'Credit reference ' || btrim(p_reference) || '.',
$a$,
$b$            'Credit reference ' || btrim(p_reference) || '.'
              || CASE WHEN v_open > 0 THEN ' Conditions to clear before payout: ' || v_open || '.' ELSE '' END,
$b$);

SELECT pg_temp.patch('marketplace.on_facility_approval_resolved()',
$a$      UPDATE marketplace.loan_pipeline
         SET status = 'completed', completed_at = now(), updated_at = now() WHERE id = d.id;
$a$,
$b$      PERFORM marketplace.finish_deal(d.id);
$b$);

-- Clearing the last condition finishes a deal that has no stage left to do.
SELECT pg_temp.patch('marketplace.deal_document_act(uuid,uuid,text,uuid,text,text,text,text,bigint)',
$a$    RETURN to_jsonb(d);
$a$,
$b$    RETURN to_jsonb(d) || jsonb_build_object('deal_completed',
      CASE WHEN p_action IN ('verify', 'waive') THEN marketplace.finish_deal(d.pipeline_id) ELSE false END);
$b$);

-- A condition belongs to one deal: never copied to the workflow's other deals, never sent to the client.
SELECT pg_temp.patch('marketplace.ensure_deal_documents(uuid)',
  'AND r.institution_id = lp.institution_id AND r.is_active',
  'AND r.institution_id = lp.institution_id AND r.is_active AND r.credit_decision_id IS NULL');
SELECT pg_temp.patch('integration.build_deal_documents_payload(uuid)',
  'WHERE dd.pipeline_id = lp.id)',
  'WHERE dd.pipeline_id = lp.id AND r.credit_decision_id IS NULL)');

SELECT marketplace.hold_for_conditions(c.id)
  FROM marketplace.credit_decision c
  JOIN marketplace.loan_pipeline lp ON lp.id = c.pipeline_id
 WHERE c.outcome = 'approved_with_conditions' AND lp.status = 'active';

-- ── 2. Who approves credit ───────────────────────────────────────────────────

INSERT INTO governance.four_eyes_catalog
  (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES
  ('approval.rule_add',   'Add an approval rule',          'Setup › Credit approval', true, false, NULL, 'inst:approvals', 62),
  ('approval.member_add', 'Add someone to a committee',    'Setup › Credit approval', true, false, NULL, 'inst:approvals', 63),
  ('approval.member_end', 'Take someone off a committee',  'Setup › Credit approval', true, false, NULL, 'inst:approvals', 64),
  ('approval.cover_add',  'Let someone decide for a colleague', 'Setup › Credit approval', true, false, NULL, 'inst:approvals', 65);

-- Why a change cannot be made, or NULL. Asked when it is requested and again when it is approved:
-- days can pass between the two.
CREATE FUNCTION institution.approval_change_problem(p_category text, p_institution uuid, p jsonb) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_name text;
BEGIN
  IF p_category = 'approval.member_add' THEN
    IF NOT EXISTS (SELECT 1 FROM institution.approval_committee c
                    WHERE c.id = (p ->> 'committee_id')::uuid AND c.institution_id = p_institution AND c.status = 'active') THEN
      RETURN 'This committee does not exist.';
    END IF;
    SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) INTO v_name FROM institution.member m
     WHERE m.auth_user_id = (p ->> 'member_id')::uuid AND m.institution_id = p_institution AND m.active;
    IF NOT FOUND THEN RETURN 'This person is not an active member of your team.'; END IF;
    IF EXISTS (SELECT 1 FROM institution.committee_member cm
                WHERE cm.committee_id = (p ->> 'committee_id')::uuid AND cm.member_id = (p ->> 'member_id')::uuid
                  AND (cm.valid_to IS NULL OR cm.valid_to >= current_date)) THEN
      RETURN v_name || ' is already on this committee.';
    END IF;
    IF (p ->> 'valid_to')::date < greatest((p ->> 'valid_from')::date, current_date) THEN
      RETURN 'This membership would be over before it starts.';
    END IF;

  ELSIF p_category = 'approval.member_end' THEN
    IF NOT EXISTS (SELECT 1 FROM institution.committee_member cm
                     JOIN institution.approval_committee c ON c.id = cm.committee_id AND c.institution_id = p_institution
                    WHERE cm.id = (p ->> 'seat_id')::uuid AND (cm.valid_to IS NULL OR cm.valid_to >= current_date)) THEN
      RETURN 'This person is no longer on the committee.';
    END IF;

  ELSIF p_category = 'approval.rule_add' THEN
    IF NOT EXISTS (SELECT 1 FROM institution.approval_template t
                    WHERE t.id = (p ->> 'template_id')::uuid AND t.institution_id = p_institution
                      AND t.entity_type = p ->> 'entity_type' AND t.status = 'active') THEN
      RETURN 'Choose an active approval chain made for this kind of decision.';
    END IF;
    IF EXISTS (SELECT 1 FROM institution.doa_rule r
                WHERE r.institution_id = p_institution AND r.entity_type = p ->> 'entity_type'
                  AND r.priority = (p ->> 'priority')::int) THEN
      RETURN format('Another rule already has priority %s. Choose a different number.', p ->> 'priority');
    END IF;

  ELSIF p_category = 'approval.cover_add' THEN
    IF (SELECT count(*) FROM institution.member m
         WHERE m.auth_user_id IN ((p ->> 'from_member')::uuid, (p ->> 'to_member')::uuid)
           AND m.institution_id = p_institution AND m.active) <> 2 THEN
      RETURN 'Choose two different, active members of your team.';
    END IF;
    IF (p ->> 'valid_to')::timestamptz <= greatest((p ->> 'valid_from')::timestamptz, now()) THEN
      RETURN 'This cover would be over before it starts.';
    END IF;

  ELSE
    RETURN 'Unknown change.';
  END IF;
  RETURN NULL;
END $$;

-- The conditions of a rule, in words, for the person who approves it.
CREATE FUNCTION institution.approval_rule_text(c jsonb) RETURNS text
LANGUAGE sql STABLE SET search_path TO '' AS $$
  SELECT coalesce(nullif(concat_ws('; ',
    CASE WHEN c ? 'amount_min' AND c ? 'amount_max'
           THEN format('amount %s to %s', to_char((c ->> 'amount_min')::numeric, 'FM999,999,999,999,990'),
                                          to_char((c ->> 'amount_max')::numeric, 'FM999,999,999,999,990'))
         WHEN c ? 'amount_min' THEN 'amount from ' || to_char((c ->> 'amount_min')::numeric, 'FM999,999,999,999,990')
         WHEN c ? 'amount_max' THEN 'amount up to ' || to_char((c ->> 'amount_max')::numeric, 'FM999,999,999,999,990') END,
    'currency ' || (c ->> 'currency'),
    'risk tier ' || (SELECT string_agg(t, ' or ' ORDER BY t) FROM jsonb_array_elements_text(c -> 'risk_tiers') t),
    (SELECT string_agg(coalesce(cp.label, t), ' or ' ORDER BY t) FROM jsonb_array_elements_text(c -> 'product_types') t
       LEFT JOIN catalog.product cp ON cp.code = t),
    CASE (c ->> 'secured')::boolean WHEN true THEN 'secured' WHEN false THEN 'unsecured' END,
    'up to ' || (c ->> 'tenor_months_max') || ' months'), ''), 'everything')
$$;

-- What the second administrator is shown (governance.describe_change).
CREATE FUNCTION governance.describe_approval_change(p_category text, p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
  v_label  text;
  v_before jsonb;
  v_rows   jsonb;
  s        record;
  v_day    constant text := 'FMDD Mon YYYY';
BEGIN
  IF p_category IN ('approval.member_add', 'approval.member_end') THEN
    IF p_category = 'approval.member_add' THEN
      SELECT c.id, c.name, p ->> 'role' AS role, (p ->> 'is_voting')::boolean AS votes, (p ->> 'member_id')::uuid AS person,
             (p ->> 'valid_from')::date AS starts, (p ->> 'valid_to')::date AS ends INTO STRICT s
        FROM institution.approval_committee c WHERE c.id = (p ->> 'committee_id')::uuid AND c.institution_id = p_institution;
    ELSE
      SELECT c.id, c.name, cm.role, cm.is_voting AS votes, cm.member_id AS person,
             cm.valid_from AS starts, cm.valid_to AS ends INTO STRICT s
        FROM institution.committee_member cm JOIN institution.approval_committee c ON c.id = cm.committee_id
       WHERE cm.id = (p ->> 'seat_id')::uuid AND c.institution_id = p_institution;
      v_before := jsonb_build_object('committee_id', s.id, 'member_id', s.person, 'role', s.role, 'is_voting', s.votes);
    END IF;
    v_label := s.name || ': ' || coalesce(institution.user_display_name(p_institution, s.person), 'unknown person');
    v_rows := jsonb_build_array(
      governance._row('Committee', null, s.name),
      governance._row('Person', null, institution.user_display_name(p_institution, s.person)),
      governance._row('Role', null, initcap(replace(s.role, '_', ' ')) || CASE WHEN s.votes THEN '' ELSE ', no vote' END));
    IF p_category = 'approval.member_add' THEN
      v_rows := v_rows || governance._row('From', null, to_char(greatest(s.starts, current_date), v_day))
                       || governance._row('Until', null, to_char(s.ends, v_day));
    ELSE
      v_rows := v_rows || governance._row('On the committee', 'Since ' || to_char(s.starts, v_day), 'Removed');
    END IF;
    IF s.votes THEN
      v_rows := v_rows || (SELECT governance._row('People who vote', n::text,
                                    (n + CASE WHEN p_category = 'approval.member_add' THEN 1 ELSE -1 END)::text)
                             FROM (SELECT count(*) AS n FROM institution.committee_member cm
                                    WHERE cm.committee_id = s.id AND cm.is_voting
                                      AND (cm.valid_to IS NULL OR cm.valid_to >= current_date)) x);
    END IF;

  ELSIF p_category = 'approval.rule_add' THEN
    v_label := 'Approval rule ' || (p ->> 'priority');
    v_rows := jsonb_build_array(
      governance._row('For', null, CASE p ->> 'entity_type' WHEN 'facility' THEN 'Credit approval of a deal'
                                     ELSE initcap(replace(p ->> 'entity_type', '_', ' ')) END),
      governance._row('When', null, institution.approval_rule_text(coalesce(p -> 'conditions', '{}'))),
      governance._row('Goes to', null, (SELECT t.name FROM institution.approval_template t
                                         WHERE t.id = (p ->> 'template_id')::uuid AND t.institution_id = p_institution)),
      governance._row('Checked before', null, (
        SELECT string_agg(format('rule %s, to %s', r.priority, t.name), '; ' ORDER BY r.priority)
          FROM institution.doa_rule r JOIN institution.approval_template t ON t.id = r.template_id
         WHERE r.institution_id = p_institution AND r.entity_type = p ->> 'entity_type'
           AND r.status = 'active' AND r.priority > (p ->> 'priority')::int)));

  ELSE
    v_label := 'Cover for ' || coalesce(institution.user_display_name(p_institution, (p ->> 'from_member')::uuid), 'unknown person');
    v_rows := jsonb_build_array(
      governance._row('Decides', null, institution.user_display_name(p_institution, (p ->> 'to_member')::uuid)),
      governance._row('For', null, institution.user_display_name(p_institution, (p ->> 'from_member')::uuid)),
      governance._row('From', null, to_char(greatest((p ->> 'valid_from')::timestamptz, now()), v_day || ' HH24:MI TZ')),
      governance._row('Until', null, to_char((p ->> 'valid_to')::timestamptz, v_day || ' HH24:MI TZ')),
      governance._row('Only for', null, nullif(p ->> 'scope', 'all')),
      governance._row('Reason', null, p ->> 'reason'));
  END IF;
  RETURN jsonb_build_object('label', v_label, 'before', v_before, 'rows', v_rows);
END $$;

-- Makes an approved change. These tables name people by login id; a request names them by member id.
CREATE FUNCTION institution.apply_approval_change(a governance.action) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
  p         constant jsonb := a.payload;
  v_problem constant text := institution.approval_change_problem(a.category, a.institution_id, a.payload);
  v_maker   constant uuid := (SELECT m.auth_user_id FROM institution.member m WHERE m.id = a.maker_id);
  v_checker constant uuid := (SELECT m.auth_user_id FROM institution.member m WHERE m.id = coalesce(a.checker_id, a.maker_id));
BEGIN
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'APPROVAL_REFUSED: %', v_problem; END IF;

  IF a.category = 'approval.member_add' THEN
    INSERT INTO institution.committee_member (committee_id, member_id, role, is_voting, valid_from, valid_to, created_by)
    VALUES ((p ->> 'committee_id')::uuid, (p ->> 'member_id')::uuid, p ->> 'role', (p ->> 'is_voting')::boolean,
            greatest((p ->> 'valid_from')::date, current_date), (p ->> 'valid_to')::date, v_maker);

  ELSIF a.category = 'approval.member_end' THEN
    -- A membership counts to the end of its last day, so it ends yesterday: the person cannot vote
    -- this afternoon. One that began today, or has yet to, goes; the request keeps the record.
    DELETE FROM institution.committee_member WHERE id = (p ->> 'seat_id')::uuid AND valid_from >= current_date;
    IF NOT FOUND THEN
      UPDATE institution.committee_member SET valid_to = current_date - 1 WHERE id = (p ->> 'seat_id')::uuid;
    END IF;

  ELSIF a.category = 'approval.rule_add' THEN
    INSERT INTO institution.doa_rule (institution_id, entity_type, priority, conditions, template_id, created_by)
    VALUES (a.institution_id, p ->> 'entity_type', (p ->> 'priority')::int, coalesce(p -> 'conditions', '{}'),
            (p ->> 'template_id')::uuid, v_maker);

  ELSE
    INSERT INTO institution.approval_delegation
        (institution_id, from_member, to_member, scope, reason, valid_from, valid_to, approved_by)
    VALUES (a.institution_id, (p ->> 'from_member')::uuid, (p ->> 'to_member')::uuid, coalesce(p ->> 'scope', 'all'),
            p ->> 'reason', greatest((p ->> 'valid_from')::timestamptz, now()), (p ->> 'valid_to')::timestamptz, v_checker);
  END IF;
END $$;

SELECT pg_temp.patch('governance.submit(text,text,uuid,jsonb,text,text)',
$a$  if p_category like 'four_eyes.%' then
$a$,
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
$b$);

SELECT pg_temp.patch('governance.execute(uuid)',
$a$  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then
$a$,
$b$  elsif split_part(a.category, '.', 1) = 'approval' then
    perform institution.apply_approval_change(a);

  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then
$b$);

SELECT pg_temp.patch('governance.describe_change(text,uuid,jsonb)',
$a$  when 'four_eyes.disable' then
$a$,
$b$  when 'approval.rule_add', 'approval.member_add', 'approval.member_end', 'approval.cover_add' then
    v_before := governance.describe_approval_change(p_category, p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'four_eyes.disable' then
$b$);

SELECT pg_temp.patch('institution.approve_action(uuid,text)',
  $a$in ('four_eyes', 'api_key', 'webhook')$a$, $b$in ('four_eyes', 'api_key', 'webhook', 'approval')$b$);

REVOKE INSERT, UPDATE, DELETE, TRUNCATE
  ON institution.committee_member, institution.doa_rule, institution.approval_delegation FROM authenticated;

-- ── 3. The offer letter and a credit decision made elsewhere ─────────────────

ALTER TABLE institution.esign_envelope
  ADD COLUMN credit_decision_id uuid REFERENCES marketplace.credit_decision(id) ON DELETE RESTRICT;
CREATE INDEX esign_envelope_credit_decision_id_fk_idx ON institution.esign_envelope (credit_decision_id);
COMMENT ON COLUMN institution.esign_envelope.credit_decision_id IS
  'The bank''s own credit decision that let this out. NULL when an approval in Ficium did (approval_instance_id), or none was needed.';

SELECT pg_temp.patch('private.esign_create_envelope(uuid,text,uuid,uuid,text,text,text,timestamptz,uuid,jsonb)',
$a$DECLARE v_env uuid; s jsonb;
BEGIN
  IF p_entity_type IN ('offer_letter','investment_mandate') THEN
$a$,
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
$b$);
SELECT pg_temp.patch('private.esign_create_envelope(uuid,text,uuid,uuid,text,text,text,timestamptz,uuid,jsonb)',
$a$     document_path, document_sha256, expires_at, created_by)
  VALUES$a$,
$b$     document_path, document_sha256, expires_at, created_by, credit_decision_id)
  VALUES$b$);
SELECT pg_temp.patch('private.esign_create_envelope(uuid,text,uuid,uuid,text,text,text,timestamptz,uuid,jsonb)',
  'p_document_path, p_document_sha256, p_expires_at, p_created_by)',
  'p_document_path, p_document_sha256, p_expires_at, p_created_by, v_decision)');

-- ── Who may call what ────────────────────────────────────────────────────────

REVOKE EXECUTE ON FUNCTION
  marketplace.open_conditions(uuid), marketplace.hold_for_conditions(uuid), marketplace.finish_deal(uuid),
  marketplace.conditions_before_completion(), institution.approval_change_problem(text, uuid, jsonb),
  institution.approval_rule_text(jsonb), governance.describe_approval_change(text, uuid, jsonb),
  institution.apply_approval_change(governance.action)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION
  marketplace.open_conditions(uuid), marketplace.hold_for_conditions(uuid), marketplace.finish_deal(uuid)
  TO portal_service;

-- ── Self-test ────────────────────────────────────────────────────────────────

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['institution.committee_member', 'institution.doa_rule', 'institution.approval_delegation'] LOOP
    IF has_table_privilege('authenticated', t, 'INSERT, UPDATE, DELETE') THEN
      RAISE EXCEPTION '122 self-test: bank sessions can still write %', t;
    END IF;
  END LOOP;
  IF EXISTS (SELECT 1 FROM marketplace.credit_decision c JOIN marketplace.loan_pipeline lp ON lp.id = c.pipeline_id
              WHERE c.outcome = 'approved_with_conditions' AND lp.status = 'active'
                AND NOT EXISTS (SELECT 1 FROM institution.doc_requirement r WHERE r.credit_decision_id = c.id)) THEN
    RAISE EXCEPTION '122 self-test: an open deal still has conditions nobody is asked for';
  END IF;
END $$;
