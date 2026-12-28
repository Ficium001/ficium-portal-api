-- 143 — Departments: every step of a deal has a department and a person, whatever the product.
--
-- WHY
--   A deal goes through sales, credit, documentation, legal. The bank already sets the steps of each product (db/126), but a
--   step belonged to nobody: anyone who works on deals could finish any of them, and the second look could come from anywhere.
--
-- WHAT
--   1. institution.department_policy: the bank's departments, one row per approved version (departments.policy_set, two people).
--        {"departments": [{"key": "legal", "name": "Legal",
--                          "people": [member ids], "checkers": [member ids], "heads": [member ids],
--                          "give": "head" | "open" | "turn" | "least"}],      turn, least: shared by itself
--         "reassign": "heads" | "checkers",      checkers: they may give a step to someone else too
--         "see":      "all" | "theirs"}          theirs: a deal is seen by who has or had a step of it, and by who made the offer
--   2. A step of a workflow has: a department; whether it runs at the same time as the step before it (alongside); and when it
--      is needed (only_when, the conditions of Sections). A step is skipped only if a condition is known to be false: what is
--      not known never skips a check. The credit decision can't be skipped: who decides is up to the credit approval rules.
--   3. A step of a deal has an owner. In a department only its owner does it, and a checker or head signs it off, never
--      somebody who worked on it. Without a department it is as before; an owner is then only information.
--   4. marketplace.move_on(): the one place that decides what comes next. The portal, the bank's own system, the approval
--      engine and the credit decision all call it.
--   5. marketplace.send_back(): to an earlier step, with a reason. The steps in between stay done, except the credit decision
--      and everything after it: those are taken again. Not once the client has a letter to sign.
--   6. marketplace.step_event: every step of a step, who and why. run_steps(): tells about late steps, replaces who has left.
--
--   7. An add-on: entitlements.module DEPARTMENTS, given to a bank in the admin site. It opens "inst:departments". Workflows, the
--      progress bar and sending back stay in every package. If it ends, what is set up goes on, unchanged; the heads give out the work.
--
-- Loans, savings and investments alike: a workflow belongs to a product. The API before this one runs on it as before.

INSERT INTO entitlements.module (module_code, name, description, billing_model, portal_module) VALUES
  ('DEPARTMENTS', 'Departments', 'Gives each step of a deal to a department and a person, with checkers, sharing of work and results.', 'flat', 'inst:departments');
UPDATE institution.system_group SET module_permissions = array_append(module_permissions, 'inst:departments')
 WHERE slug = 'institution_admin' AND NOT 'inst:departments' = ANY (module_permissions);

-- 1. Tables ------------------------------------------------------------------------
CREATE TABLE institution.department_policy (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  version_no     integer NOT NULL CHECK (version_no > 0),
  policy         jsonb,
  is_live        boolean NOT NULL DEFAULT true,
  via_action_id  uuid REFERENCES governance.action(id),
  live_from      timestamptz NOT NULL DEFAULT now(),
  live_until     timestamptz,
  UNIQUE (institution_id, version_no),
  CHECK (is_live = (live_until IS NULL))
);
CREATE UNIQUE INDEX department_policy_one_live ON institution.department_policy (institution_id) WHERE is_live;
CREATE INDEX department_policy_via_action_idx ON institution.department_policy (via_action_id);
COMMENT ON TABLE institution.department_policy IS 'The departments that work on a bank''s deals, one row per approved version (db/143). policy null: none.';

ALTER TABLE institution.pipeline_stage_def
  ADD COLUMN department_key text, ADD COLUMN alongside boolean NOT NULL DEFAULT false, ADD COLUMN only_when jsonb;
COMMENT ON COLUMN institution.pipeline_stage_def.alongside IS 'Starts together with the step before it.';
COMMENT ON COLUMN institution.pipeline_stage_def.only_when IS 'Conditions on the deal: the step is skipped if one is known to be false. Null: always needed.';

ALTER TABLE marketplace.pipeline_stage_instance
  ADD COLUMN department_key text, ADD COLUMN owner_id uuid REFERENCES institution.member(id) ON DELETE SET NULL, ADD COLUMN owned_at timestamptz,
  ADD COLUMN late_told_at timestamptz, ADD COLUMN skipped_because jsonb;
CREATE INDEX pipeline_stage_instance_owner_idx ON marketplace.pipeline_stage_instance (owner_id);
CREATE INDEX pipeline_stage_instance_open_idx ON marketplace.pipeline_stage_instance (sla_due_at) WHERE status IN ('active', 'awaiting_approval');
COMMENT ON COLUMN marketplace.pipeline_stage_instance.department_key IS 'The department it is with, from the moment it starts.';
ALTER TABLE marketplace.credit_decision ADD COLUMN superseded_at timestamptz;
COMMENT ON COLUMN marketplace.credit_decision.superseded_at IS 'The deal went back before it, so credit decides again (db/143). It allows nothing any more.';

CREATE TABLE marketplace.step_event (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  pipeline_id    uuid NOT NULL REFERENCES marketplace.loan_pipeline(id) ON DELETE CASCADE,
  stage_id       uuid NOT NULL REFERENCES marketplace.pipeline_stage_instance(id) ON DELETE CASCADE,
  what           text NOT NULL CHECK (what IN ('started', 'given', 'taken', 'put_back', 'submitted', 'refused', 'done', 'sent_back', 'reopened', 'skipped', 'late')),
  department_key text,
  owner_id       uuid REFERENCES institution.member(id) ON DELETE SET NULL,
  by_member      uuid REFERENCES institution.member(id) ON DELETE SET NULL,
  reason         text,
  at             timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX step_event_pipeline_idx ON marketplace.step_event (pipeline_id, id);
CREATE INDEX step_event_stage_idx ON marketplace.step_event (stage_id);
CREATE INDEX step_event_institution_idx ON marketplace.step_event (institution_id, at);
CREATE INDEX step_event_owner_idx ON marketplace.step_event (owner_id);
CREATE INDEX step_event_by_idx ON marketplace.step_event (by_member);
COMMENT ON TABLE marketplace.step_event IS 'What happened to each step of a deal, who did it and why. by_member null: the system, or the bank''s own.';

DO $$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['institution.department_policy', 'marketplace.step_event'] LOOP
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY; ALTER TABLE %s FORCE ROW LEVEL SECURITY; GRANT SELECT ON %s TO authenticated, portal_service', t, t, t);
    EXECUTE format('CREATE POLICY own_bank ON %s FOR SELECT TO authenticated USING (institution_id = institution.current_institution_id())', t);
  END LOOP;
END $$;
CREATE POLICY section_wall ON marketplace.step_event AS RESTRICTIVE FOR SELECT TO authenticated
  USING ((SELECT institution.no_section_walls()) OR EXISTS (SELECT 1 FROM marketplace.loan_pipeline l WHERE l.id = pipeline_id));

ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind IN (
  'bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced', 'pipeline_approved', 'approval_needed',
  'compliance_expiring', 'system', 'deal_booked', 'deal_closed', 'booking_closed', 'client_message', 'task_assigned', 'task_done',
  'task_late', 'answer_due', 'client_update', 'request_given', 'request_late', 'step_given', 'step_to_check', 'step_back', 'step_late'));

-- A person hears of a step by email too: that there is one, for which product, never whose.
ALTER TABLE public.portal_email DROP CONSTRAINT portal_email_alert_check;
ALTER TABLE public.portal_email ADD CONSTRAINT portal_email_alert_check CHECK (alert IN (
  'accepted', 'answer_due', 'answer_late', 'client_update', 'new_request', 'new_requests', 'step_given', 'step_to_check', 'step_back', 'step_late'));
CREATE FUNCTION public.queue_step_email() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  INSERT INTO public.portal_email (institution_id, member_id, alert, ref, product)
  SELECT NEW.institution_id, NEW.member_id, NEW.kind, NEW.id::text, p.label
    FROM marketplace.loan_pipeline l JOIN marketplace.request r ON r.id = l.request_id JOIN catalog.product p ON p.id = r.product_id
   WHERE l.id = (NEW.metadata ->> 'pipeline_id')::uuid AND l.institution_id = NEW.institution_id
  ON CONFLICT DO NOTHING;
  RETURN NEW;
EXCEPTION WHEN OTHERS THEN
  RAISE WARNING 'step email not queued: %', SQLERRM;  -- an email never stops a deal
  RETURN NEW;
END $$;
CREATE TRIGGER portal_notifications_step_email AFTER INSERT ON public.portal_notifications FOR EACH ROW
  WHEN (NEW.member_id IS NOT NULL AND NEW.kind IN ('step_given', 'step_to_check', 'step_back', 'step_late')) EXECUTE FUNCTION public.queue_step_email();

-- 2. Departments ---------------------------------------------------------------------
CREATE FUNCTION institution.live_departments(p_institution uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT policy FROM institution.department_policy WHERE institution_id = p_institution AND is_live
$$;
CREATE FUNCTION institution.department_of(p_policy jsonb, p_key text) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT x FROM jsonb_array_elements(p_policy -> 'departments') x WHERE x ->> 'key' = p_key LIMIT 1
$$;
/** Everyone in it, each once. */
CREATE FUNCTION institution.department_people(d jsonb) RETURNS SETOF uuid
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT DISTINCT x::uuid FROM jsonb_array_elements_text((d -> 'people') || (d -> 'checkers') || (d -> 'heads')) x
$$;
CREATE FUNCTION institution.in_department(d jsonb, p_member uuid) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT coalesce((d -> 'people') ? p_member::text OR (d -> 'checkers') ? p_member::text OR (d -> 'heads') ? p_member::text, false)
$$;

/** Can this person work on this deal: in the bank, not view-only, has Deals, and the product is theirs. */
CREATE FUNCTION institution.can_work_on(p_member uuid, p_pipeline uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT m.active AND m.deactivated_at IS NULL AND coalesce(m.member_role, '') <> 'viewer'
           AND (m.is_primary_admin OR coalesce(sg.slug, '') = 'institution_admin'
                OR coalesce(cg.module_permissions, sg.module_permissions, '{}') && ARRAY['inst:pipeline', '*'])
           AND (cg.product_scope IS NULL OR cardinality(cg.product_scope) = 0 OR r.product_id = ANY (cg.product_scope))
      FROM institution.member m JOIN marketplace.loan_pipeline l ON l.id = p_pipeline AND l.institution_id = m.institution_id
      JOIN marketplace.request r ON r.id = l.request_id
      LEFT JOIN institution."group" cg ON cg.id = m.custom_group_id LEFT JOIN institution.system_group sg ON sg.id = m.group_id
     WHERE m.id = p_member), false)
$$;
CREATE FUNCTION institution.is_away(p_member uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT EXISTS (SELECT 1 FROM institution.member_away a JOIN institution.institution i ON i.id = a.institution_id
                  WHERE a.member_id = p_member AND (a.until IS NULL OR a.until >= (now() AT TIME ZONE i.timezone)::date))
$$;

-- 3. When a step is needed ----------------------------------------------------------------
/** What a step can depend on: what a request is sorted by, plus security and the section. */
CREATE FUNCTION institution.step_fields(p_institution uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT institution.routing_fields(p_institution) || '[{"field": "secured", "kind": "bool", "label": "Has security"}]'::jsonb
      || coalesce((SELECT jsonb_build_array(jsonb_build_object('field', 'section', 'kind', 'str', 'label', 'Section', 'options', jsonb_agg(s ->> 'key')))
                     FROM jsonb_array_elements(institution.live_section_policy(p_institution) -> 'sections') s HAVING count(*) > 0), '[]')
$$;
CREATE FUNCTION marketplace.deal_facts(p_pipeline uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT institution.routing_facts(l.institution_id, r.id) || jsonb_strip_nulls(jsonb_build_object(
           'amount', l.deal_amount * coalesce(r.home_rate, 1), 'term_months', l.deal_term_months,
           'section', (SELECT q.section_key FROM marketplace.request_section q WHERE q.request_id = r.id AND q.institution_id = l.institution_id),
           -- Not said is not the same as none.
           'secured', CASE WHEN p.code IN ('home_loan', 'vehicle_loan') OR r.params ->> 'collateral_type' IN ('residential_property', 'land', 'vehicle') THEN true
                           WHEN r.params ->> 'collateral_type' = 'none' THEN false END))
    FROM marketplace.loan_pipeline l JOIN marketplace.request r ON r.id = l.request_id JOIN catalog.product p ON p.id = r.product_id
   WHERE l.id = p_pipeline
$$;
/** A condition of the credit approval waits at this step, so it is needed whatever its own conditions say. */
CREATE FUNCTION marketplace.holds_condition(p_stage uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance i JOIN marketplace.deal_document dd ON dd.pipeline_id = i.pipeline_id
                   JOIN institution.doc_requirement r ON r.id = dd.requirement_id AND r.stage_def_id = i.stage_def_id
                  WHERE i.id = p_stage AND r.credit_decision_id IS NOT NULL AND dd.status NOT IN ('verified', 'waived'))
$$;
/** The conditions known to be false, with what they were tested on: the reason a step is skipped. Null: it is needed. */
CREATE FUNCTION marketplace.not_needed(p_when jsonb, p_facts jsonb) RETURNS jsonb
LANGUAGE sql STABLE SET search_path TO '' AS $$
  SELECT jsonb_agg(c || jsonb_build_object('actual', coalesce(p_facts -> ((c ->> 'field') || '_band'), p_facts -> (c ->> 'field'))) ORDER BY n)
    FROM jsonb_array_elements(nullif(p_when, 'null')) WITH ORDINALITY o(c, n) WHERE institution.client_tier_condition(p_facts, c) IS FALSE
$$;
/** Why this step is left out of its deal, or null. A step still ahead is judged on what is known now, so nobody waits for
    a step, or is asked for a paper, that will not come. */
CREATE FUNCTION marketplace.left_out(p_stage uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT CASE WHEN s.skipped_because IS NOT NULL THEN s.skipped_because
              WHEN s.status = 'pending' AND d.only_when IS NOT NULL AND NOT marketplace.holds_condition(s.id) THEN marketplace.not_needed(d.only_when, marketplace.deal_facts(s.pipeline_id)) END
    FROM marketplace.pipeline_stage_instance s JOIN institution.pipeline_stage_def d ON d.id = s.stage_def_id WHERE s.id = p_stage
$$;
CREATE FUNCTION governance.condition_words(p_fields jsonb, p_when jsonb) RETURNS text
LANGUAGE sql STABLE SET search_path TO '' AS $$
  SELECT string_agg((f ->> 'label') || CASE c ->> 'op'
           WHEN 'gte' THEN ' at least ' || institution.client_tier_number(c ->> 'value', f ->> 'unit')
           WHEN 'lte' THEN ' at most ' || institution.client_tier_number(c ->> 'value', f ->> 'unit')
           WHEN 'between' THEN ' from ' || institution.client_tier_number(c -> 'value' ->> 0, f ->> 'unit') || ' to ' || institution.client_tier_number(c -> 'value' ->> 1, f ->> 'unit')
           WHEN 'eq' THEN CASE WHEN c ->> 'value' = 'true' THEN ': yes' ELSE ': no' END
           ELSE ': ' || (SELECT string_agg(replace(o, '_', ' '), ' or ') FROM jsonb_array_elements_text(c -> 'value') o) END, '; ' ORDER BY n)
    FROM jsonb_array_elements(nullif(p_when, 'null')) WITH ORDINALITY o(c, n) JOIN jsonb_array_elements(p_fields) f ON f ->> 'field' = c ->> 'field'
$$;

-- 4. Who has a step -----------------------------------------------------------------------
CREATE FUNCTION marketplace.step_note(p_stage uuid, p_what text, p_owner uuid, p_by uuid, p_reason text) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $$
  INSERT INTO marketplace.step_event (institution_id, pipeline_id, stage_id, what, department_key, owner_id, by_member, reason)
  SELECT l.institution_id, l.id, s.id, p_what, s.department_key, p_owner, p_by, nullif(btrim(p_reason), '')
    FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id WHERE s.id = p_stage
$$;
/** A notice for these people about one step. No client name: the deal page has it. */
CREATE FUNCTION marketplace.tell_step(p_stage uuid, p_members jsonb, p_kind text, p_title text, p_more text DEFAULT NULL) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $$
  INSERT INTO public.portal_notifications (institution_id, member_id, kind, title, body, link, metadata)
  SELECT l.institution_id, m.id, p_kind, p_title,
         concat_ws(', ', d.label, p.label, 'ref ' || upper(left(l.consumer_id::text, 8))) || coalesce('. ' || p_more, ''),
         '/deals/' || l.id, jsonb_build_object('pipeline_id', l.id, 'stage_id', s.id)
    FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id
    JOIN institution.pipeline_stage_def d ON d.id = s.stage_def_id
    JOIN marketplace.request r ON r.id = l.request_id JOIN catalog.product p ON p.id = r.product_id
    JOIN (SELECT DISTINCT x::uuid AS id FROM jsonb_array_elements_text(p_members) x) w ON true
    JOIN institution.member m ON m.id = w.id AND m.active AND m.deactivated_at IS NULL
   WHERE s.id = p_stage
$$;

/** Who gets a step that starts: who had it, who dealt with this deal in the department, who made the offer, or the next by the
    way the department shares. Null: the head gives it, or somebody takes it. */
CREATE FUNCTION marketplace.next_for_step(p_stage uuid, p_not uuid DEFAULT NULL) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  WITH s AS (SELECT x.*, l.institution_id, l.request_id, l.bid_id, institution.department_of(institution.live_departments(l.institution_id), x.department_key) AS dept
               FROM marketplace.pipeline_stage_instance x JOIN marketplace.loan_pipeline l ON l.id = x.pipeline_id WHERE x.id = p_stage),
  who AS (
    SELECT 1 AS rank, s.owner_id AS id, NULL::bigint AS waiting, NULL::timestamptz AS last_at, 0::bigint AS n FROM s
    UNION ALL SELECT 2, o.owner_id, NULL, NULL, -extract(epoch FROM o.owned_at)::bigint FROM s JOIN marketplace.pipeline_stage_instance o
        ON o.pipeline_id = s.pipeline_id AND o.id <> s.id AND o.department_key = s.department_key
    UNION ALL SELECT 3, q.owner_id, NULL, NULL, 0 FROM s JOIN marketplace.request_section q ON q.request_id = s.request_id AND q.institution_id = s.institution_id
        WHERE NOT EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance o WHERE o.pipeline_id = s.pipeline_id AND o.id <> s.id AND o.started_at IS NOT NULL)
    UNION ALL SELECT 3, m.id, NULL, NULL, 1 FROM s JOIN marketplace.bid b ON b.id = s.bid_id JOIN institution.member m ON m.institution_id = s.institution_id AND b.submitted_by IN (m.id, m.auth_user_id)
        WHERE NOT EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance o WHERE o.pipeline_id = s.pipeline_id AND o.id <> s.id AND o.started_at IS NOT NULL)
    UNION ALL SELECT 4, w.id, CASE WHEN s.dept ->> 'give' = 'least' THEN h.waiting END, h.last_at, w.i
        FROM s CROSS JOIN LATERAL (SELECT x::uuid AS id, i FROM jsonb_array_elements_text(s.dept -> 'people') WITH ORDINALITY o(x, i)) w
        CROSS JOIN LATERAL (SELECT max(o.owned_at) AS last_at, count(*) FILTER (WHERE o.status IN ('active', 'awaiting_approval')) AS waiting
                              FROM marketplace.pipeline_stage_instance o WHERE o.owner_id = w.id) h
       WHERE s.dept ->> 'give' IN ('turn', 'least') AND 'inst:departments' = ANY (institution.licensed_modules(s.institution_id)))
  SELECT who.id FROM who, s
   WHERE s.dept IS NOT NULL AND who.id IS NOT NULL AND who.id IS DISTINCT FROM p_not AND institution.in_department(s.dept, who.id)
     AND institution.can_work_on(who.id, s.pipeline_id) AND NOT institution.is_away(who.id)
   ORDER BY who.rank, who.waiting, who.last_at NULLS FIRST, who.n LIMIT 1
$$;

/** Give a step to whoever is next, and tell them, or tell the department that nobody has it. */
CREATE FUNCTION marketplace.settle_step(p_stage uuid, p_not uuid DEFAULT NULL, p_title text DEFAULT 'A deal step for you', p_kind text DEFAULT 'step_given', p_more text DEFAULT NULL) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE dept jsonb; who uuid; v_inst uuid;
BEGIN
  SELECT l.institution_id, institution.department_of(institution.live_departments(l.institution_id), s.department_key) INTO v_inst, dept
    FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id WHERE s.id = p_stage;
  IF dept IS NULL THEN RETURN; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('departments:' || v_inst, 0));   -- one at a time per bank, so that turns are fair
  who := marketplace.next_for_step(p_stage, p_not);
  UPDATE marketplace.pipeline_stage_instance SET owner_id = who, owned_at = CASE WHEN who IS NOT NULL THEN clock_timestamp() END WHERE id = p_stage;
  IF who IS NOT NULL THEN
    PERFORM marketplace.step_note(p_stage, 'given', who, NULL, NULL);
    PERFORM marketplace.tell_step(p_stage, jsonb_build_array(who), p_kind, p_title, p_more);
  ELSE
    PERFORM marketplace.tell_step(p_stage, CASE WHEN dept ->> 'give' = 'open' THEN (dept -> 'people') || (dept -> 'heads') ELSE dept -> 'heads' END - coalesce(p_not::text, ''),
      p_kind, 'Nobody has this yet in ' || (dept ->> 'name'), p_more);
  END IF;
END $$;

-- 5. The one place that decides what comes next ------------------------------------------------
/** Starts every step whose turn it is, skips those not needed. {next: [ids just started], done: no step is left}. */
CREATE FUNCTION marketplace.move_on(p_pipeline uuid) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE s record; v_started uuid[] := '{}'; v_why jsonb; v_skipped boolean := false;
BEGIN
  LOOP
    -- A step waits for every step before its group; steps of one group run together.
    SELECT g.* INTO s FROM (
        SELECT i.id, i.pipeline_id, i.position, i.status, i.started_at, d.department_key, d.only_when, d.sla_hours,
               count(*) FILTER (WHERE NOT d.alongside) OVER (ORDER BY i.position) AS grp
          FROM marketplace.pipeline_stage_instance i JOIN institution.pipeline_stage_def d ON d.id = i.stage_def_id WHERE i.pipeline_id = p_pipeline) g
     WHERE g.status = 'pending' AND NOT EXISTS (
        SELECT 1 FROM (SELECT i.status, count(*) FILTER (WHERE NOT d.alongside) OVER (ORDER BY i.position) AS grp
                         FROM marketplace.pipeline_stage_instance i JOIN institution.pipeline_stage_def d ON d.id = i.stage_def_id WHERE i.pipeline_id = p_pipeline) b
         WHERE b.grp < g.grp AND b.status NOT IN ('completed', 'skipped'))
     ORDER BY g.position LIMIT 1;
    EXIT WHEN NOT FOUND;
    v_why := marketplace.left_out(s.id);
    IF v_why IS NOT NULL THEN
      v_skipped := true;
      UPDATE marketplace.pipeline_stage_instance SET status = 'skipped', skipped_because = v_why, department_key = s.department_key, updated_at = now() WHERE id = s.id;
      CONTINUE;
    END IF;
    UPDATE marketplace.pipeline_stage_instance
       SET status = 'active', started_at = now(), sla_due_at = now() + make_interval(hours => s.sla_hours), late_told_at = NULL, skipped_because = NULL,
           department_key = s.department_key, updated_at = now() WHERE id = s.id;
    IF s.started_at IS NULL THEN PERFORM marketplace.settle_step(s.id);
    ELSE PERFORM marketplace.settle_step(s.id, NULL, 'Back with you'); END IF;
    v_started := v_started || s.id;
  END LOOP;
  -- The client is not asked for the papers of a step that was skipped.
  IF v_skipped THEN PERFORM integration.publish_deal_documents(p_pipeline); END IF;
  UPDATE marketplace.loan_pipeline l SET current_stage_id = x.id, updated_at = now()
    FROM (SELECT i.id FROM marketplace.pipeline_stage_instance i WHERE i.pipeline_id = p_pipeline AND i.status IN ('active', 'awaiting_approval') ORDER BY i.position LIMIT 1) x
   WHERE l.id = p_pipeline AND l.current_stage_id IS DISTINCT FROM x.id;
  RETURN jsonb_build_object('next', to_jsonb(v_started), 'done', NOT EXISTS (
    SELECT 1 FROM marketplace.pipeline_stage_instance i WHERE i.pipeline_id = p_pipeline AND i.status NOT IN ('completed', 'skipped')));
END $$;

/** Whoever did a step has it, in the records too. */
CREATE FUNCTION marketplace.step_doer() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  IF NEW.owner_id IS NULL AND NEW.submitted_by IS NOT NULL THEN
    SELECT m.id INTO NEW.owner_id FROM institution.member m JOIN marketplace.loan_pipeline l ON l.id = NEW.pipeline_id AND l.institution_id = m.institution_id
     WHERE NEW.submitted_by IN (m.auth_user_id, m.id) LIMIT 1;
    IF NEW.owner_id IS NOT NULL THEN NEW.owned_at := clock_timestamp(); END IF;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER step_doer BEFORE UPDATE OF status ON marketplace.pipeline_stage_instance FOR EACH ROW
  WHEN (NEW.status IN ('awaiting_approval', 'completed') AND OLD.status IS DISTINCT FROM NEW.status) EXECUTE FUNCTION marketplace.step_doer();

/** The history of a step writes itself, whoever moved it; its checkers hear that it waits for them. */
CREATE FUNCTION marketplace.step_history() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_inst uuid; dept jsonb; v_by uuid; v_credit boolean;
BEGIN
  SELECT l.institution_id INTO v_inst FROM marketplace.loan_pipeline l WHERE l.id = NEW.pipeline_id;
  SELECT m.id INTO v_by FROM institution.member m WHERE m.institution_id = v_inst
     AND CASE WHEN NEW.status = 'completed' THEN coalesce(NEW.approved_by, NEW.submitted_by) ELSE NEW.submitted_by END IN (m.auth_user_id, m.id) LIMIT 1;
  IF NEW.status = 'skipped' THEN
    IF NEW.skipped_because IS NOT NULL THEN PERFORM marketplace.step_note(NEW.id, 'skipped', NULL, NULL, NULL); END IF;
  ELSIF NEW.status = 'completed' THEN PERFORM marketplace.step_note(NEW.id, 'done', NEW.owner_id, v_by, NULL);
  ELSIF NEW.status = 'active' AND OLD.status = 'pending' THEN PERFORM marketplace.step_note(NEW.id, 'started', NULL, NULL, NULL);
  ELSIF NEW.status = 'awaiting_approval' THEN
    PERFORM marketplace.step_note(NEW.id, 'submitted', NEW.owner_id, v_by, NULL);
    SELECT d.approval_route INTO v_credit FROM institution.pipeline_stage_def d WHERE d.id = NEW.stage_def_id;
    dept := institution.department_of(institution.live_departments(v_inst), NEW.department_key);
    IF dept IS NOT NULL AND NOT v_credit THEN
      PERFORM marketplace.tell_step(NEW.id, ((dept -> 'checkers') || (dept -> 'heads')) - coalesce(NEW.owner_id::text, '') - coalesce(v_by::text, ''), 'step_to_check', 'A step to check in ' || (dept ->> 'name'));
    END IF;
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER step_history AFTER UPDATE OF status ON marketplace.pipeline_stage_instance FOR EACH ROW
  WHEN (OLD.status IS DISTINCT FROM NEW.status) EXECUTE FUNCTION marketplace.step_history();

-- 6. What one person can do with one step ---------------------------------------------------
/** Shown on the screens and asked again before anything is done. worked: they did it, so they can't check it. */
CREATE FUNCTION marketplace.step_work(p_member uuid, p_stage uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('department_key', x.key, 'department', x.dept ->> 'name', 'owner_id', x.owner_id, 'owner', coalesce(nullif(btrim(o.full_name), ''), o.email),
           'mine', x.owner_id IS NOT NULL AND x.owner_id = p_member, 'reason', x.rejection_reason,
           'can_take', x.able AND x.status = 'active' AND x.owner_id IS NULL AND (x.dept IS NULL OR x.inside),
           'can_give', x.able AND x.status = 'active' AND x.lead,
           'can_put_back', x.able AND x.status = 'active' AND x.owner_id IS NOT NULL AND (x.lead OR x.owner_id = p_member),
           'can_do', x.able AND x.status = 'active' AND (x.dept IS NULL OR x.owner_id = p_member OR (x.owner_id IS NULL AND x.inside)),
           'checker', x.able AND x.status = 'awaiting_approval' AND NOT x.approval_route AND (x.dept IS NULL OR x.checks),
           'worked', x.worked,
           'can_send_back', x.able AND (x.status = 'active' OR (x.status = 'awaiting_approval' AND NOT x.approval_route))
              AND (x.dept IS NULL OR x.checks OR x.owner_id = p_member OR (x.owner_id IS NULL AND x.inside)))
    FROM (SELECT s.*, d.approval_route, y.dept, y.dept ->> 'key' AS key,
                 institution.in_department(y.dept, p_member) AS inside, institution.can_work_on(p_member, l.id) AND l.status = 'active' AS able,
                 coalesce((y.dept -> 'checkers') ? p_member::text OR (y.dept -> 'heads') ? p_member::text, false) AS checks,
                 (y.dept IS NULL OR coalesce((y.dept -> 'heads') ? p_member::text, false) OR me.admin
                   OR (y.pol ->> 'reassign' = 'checkers' AND coalesce((y.dept -> 'checkers') ? p_member::text, false))) AS lead,
                 coalesce(s.submitted_by IN (me.auth_user_id, me.id) OR (y.dept IS NOT NULL AND s.owner_id = p_member)
                   OR EXISTS (SELECT 1 FROM marketplace.step_event e WHERE e.stage_id = s.id AND e.what = 'submitted' AND e.by_member = p_member), false) AS worked
            FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id JOIN institution.pipeline_stage_def d ON d.id = s.stage_def_id
            LEFT JOIN LATERAL (SELECT m.id, m.auth_user_id, m.is_primary_admin OR coalesce(g.slug, '') = 'institution_admin' AS admin
                                 FROM institution.member m LEFT JOIN institution.system_group g ON g.id = m.group_id WHERE m.id = p_member) me ON true
            CROSS JOIN LATERAL (SELECT pol, institution.department_of(pol, s.department_key) AS dept FROM (SELECT institution.live_departments(l.institution_id) AS pol) z) y
           WHERE s.id = p_stage) x
    LEFT JOIN institution.member o ON o.id = x.owner_id
$$;

/** Take, give or put back a step that is being worked on. */
CREATE FUNCTION marketplace.step_act(p_member uuid, p_stage uuid, p_what text, p_to uuid DEFAULT NULL, p_reason text DEFAULT NULL) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE w jsonb; s record; dept jsonb; v_reason text := nullif(btrim(p_reason), '');
BEGIN
  SELECT i.*, l.institution_id INTO s FROM marketplace.pipeline_stage_instance i JOIN marketplace.loan_pipeline l ON l.id = i.pipeline_id
   WHERE i.id = p_stage FOR UPDATE OF l, i;
  IF NOT FOUND THEN RAISE EXCEPTION 'STEP_NOT_FOUND'; END IF;
  w := marketplace.step_work(p_member, p_stage);
  dept := institution.department_of(institution.live_departments(s.institution_id), s.department_key);
  IF s.status <> 'active' THEN RAISE EXCEPTION 'STEP_REFUSED: %', CASE s.status WHEN 'awaiting_approval' THEN 'It waits to be checked. Send it back first.' ELSE 'This step is not open.' END; END IF;
  IF length(v_reason) > 300 THEN RAISE EXCEPTION 'STEP_REFUSED: Keep the reason under 300 characters.'; END IF;
  IF p_what = 'take' THEN
    IF NOT (w ->> 'can_take')::boolean THEN RAISE EXCEPTION 'STEP_REFUSED: %', CASE WHEN s.owner_id = p_member THEN 'You already have it.' WHEN s.owner_id IS NOT NULL THEN (w ->> 'owner') || ' already has it.'
        ELSE coalesce('Only people in ' || (dept ->> 'name') || ' can take it.', 'You can''t work on this deal.') END; END IF;
    UPDATE marketplace.pipeline_stage_instance SET owner_id = p_member, owned_at = clock_timestamp(), updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.step_note(p_stage, 'taken', p_member, p_member, NULL);
  ELSIF p_what = 'give' THEN
    IF NOT (w ->> 'can_give')::boolean THEN RAISE EXCEPTION 'STEP_REFUSED: Only a head of % can give it to someone else.', dept ->> 'name'; END IF;
    IF p_to IS NULL OR (dept IS NOT NULL AND NOT institution.in_department(dept, p_to)) THEN RAISE EXCEPTION 'STEP_REFUSED: Choose someone in %.', coalesce(dept ->> 'name', 'your bank'); END IF;
    IF NOT institution.can_work_on(p_to, s.pipeline_id) OR institution.is_away(p_to) THEN RAISE EXCEPTION 'STEP_REFUSED: They are away, or can''t work on this deal.'; END IF;
    IF s.owner_id = p_to THEN RAISE EXCEPTION 'STEP_REFUSED: They already have it.'; END IF;
    UPDATE marketplace.pipeline_stage_instance SET owner_id = p_to, owned_at = clock_timestamp(), updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.step_note(p_stage, 'given', p_to, p_member, v_reason);
    IF p_to <> p_member THEN PERFORM marketplace.tell_step(p_stage, jsonb_build_array(p_to), 'step_given', 'A deal step for you', v_reason); END IF;
  ELSIF p_what = 'put_back' THEN
    IF NOT (w ->> 'can_put_back')::boolean THEN RAISE EXCEPTION 'STEP_REFUSED: Only the person who has it, or the head, can put it back.'; END IF;
    PERFORM marketplace.step_note(p_stage, 'put_back', NULL, p_member, v_reason);
    UPDATE marketplace.pipeline_stage_instance SET owner_id = NULL, owned_at = NULL, updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.settle_step(p_stage, s.owner_id);
  ELSE RAISE EXCEPTION 'STEP_REFUSED: Unknown action.';
  END IF;
END $$;

-- 7. Sending back ---------------------------------------------------------------------------
/** p_to null: not good enough, back to who did this step. Otherwise to an earlier one. {stage_id, again: the steps to do again}. */
CREATE FUNCTION marketplace.send_back(p_member uuid, p_stage uuid, p_to uuid, p_reason text, p_redo_all boolean DEFAULT false) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE s record; t record; w jsonb; v_reason text := nullif(btrim(p_reason), ''); v_from integer; v_again uuid[]; v_name text; v_owner uuid;
BEGIN
  SELECT i.*, l.institution_id, l.status AS deal_status INTO s FROM marketplace.pipeline_stage_instance i JOIN marketplace.loan_pipeline l ON l.id = i.pipeline_id WHERE i.id = p_stage FOR UPDATE OF l, i;
  IF NOT FOUND THEN RAISE EXCEPTION 'STEP_NOT_FOUND'; END IF;
  IF s.deal_status <> 'active' THEN RAISE EXCEPTION 'STEP_REFUSED: This deal is closed.'; END IF;
  w := marketplace.step_work(p_member, p_stage);
  IF NOT (w ->> 'can_send_back')::boolean THEN RAISE EXCEPTION 'STEP_REFUSED: %', CASE WHEN s.status = 'awaiting_approval' AND NOT (w ->> 'checker')::boolean
      THEN 'It is with its checkers. Withdraw a credit approval before sending the deal back.' ELSE 'Only the people who have this step can send it back.' END; END IF;
  IF v_reason IS NULL OR length(v_reason) NOT BETWEEN 3 AND 500 THEN RAISE EXCEPTION 'STEP_REFUSED: Say why, in 3 to 500 characters. They read it.'; END IF;

  IF p_to IS NULL OR p_to = p_stage THEN
    IF s.status <> 'awaiting_approval' THEN RAISE EXCEPTION 'STEP_REFUSED: Choose an earlier step.'; END IF;
    v_owner := s.owner_id;
    UPDATE marketplace.pipeline_stage_instance SET status = 'active', submitted_by = NULL, submitted_at = NULL, rejection_reason = v_reason, updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.step_note(p_stage, 'refused', v_owner, p_member, v_reason);
    IF v_owner IS NOT NULL THEN PERFORM marketplace.tell_step(p_stage, jsonb_build_array(v_owner), 'step_back', 'Sent back to you', v_reason); END IF;
    RETURN jsonb_build_object('stage_id', p_stage, 'again', '[]'::jsonb);
  END IF;

  CREATE TEMP TABLE IF NOT EXISTS pg_temp.send_back_steps (id uuid, position smallint, status text, credit boolean, grp bigint) ON COMMIT DROP;
  TRUNCATE pg_temp.send_back_steps;
  INSERT INTO pg_temp.send_back_steps SELECT i.id, i.position, i.status::text, d.approval_route, count(*) FILTER (WHERE NOT d.alongside) OVER (ORDER BY i.position)
    FROM marketplace.pipeline_stage_instance i JOIN institution.pipeline_stage_def d ON d.id = i.stage_def_id WHERE i.pipeline_id = s.pipeline_id;
  SELECT x.*, d.label INTO t FROM pg_temp.send_back_steps x JOIN marketplace.pipeline_stage_instance i ON i.id = x.id JOIN institution.pipeline_stage_def d ON d.id = i.stage_def_id WHERE x.id = p_to;
  IF NOT FOUND OR t.status <> 'completed' OR t.grp >= (SELECT x.grp FROM pg_temp.send_back_steps x WHERE x.id = p_stage) THEN
    RAISE EXCEPTION 'STEP_REFUSED: Choose an earlier step that is finished.'; END IF;

  IF EXISTS (SELECT 1 FROM pg_temp.send_back_steps x WHERE x.credit AND x.status = 'awaiting_approval' AND x.grp > t.grp) THEN
    RAISE EXCEPTION 'STEP_REFUSED: Credit approval is going on. Withdraw it before sending the deal back.'; END IF;

  -- From where everything is done again: the step after, if asked; at the latest from the credit decision.
  SELECT CASE WHEN p_redo_all THEN t.grp + 1 ELSE min(x.grp) END INTO v_from FROM pg_temp.send_back_steps x WHERE x.credit AND x.status = 'completed' AND x.grp >= t.grp;
  IF EXISTS (SELECT 1 FROM pg_temp.send_back_steps x WHERE x.credit AND x.status = 'completed' AND x.grp >= t.grp) THEN
    IF EXISTS (SELECT 1 FROM institution.esign_envelope e WHERE e.entity_id = s.pipeline_id AND e.entity_type IN ('offer_letter', 'investment_mandate') AND e.status IN ('sent', 'partially_signed', 'completed')) THEN
      RAISE EXCEPTION 'STEP_REFUSED: The client already has a letter to sign, so credit can''t be decided again. Cancel the letter first, or close the deal.'; END IF;
    UPDATE marketplace.credit_decision c SET superseded_at = now() FROM pg_temp.send_back_steps x
     WHERE c.pipeline_id = s.pipeline_id AND c.superseded_at IS NULL AND x.id = c.stage_instance_id AND x.grp >= t.grp;
    -- Its conditions go with it: the next decision sets its own.
    UPDATE marketplace.deal_document dd SET status = 'waived', review_note = 'Credit decides again.', reviewed_at = now() FROM institution.doc_requirement r
     WHERE r.id = dd.requirement_id AND dd.pipeline_id = s.pipeline_id AND r.credit_decision_id IN (SELECT c.id FROM marketplace.credit_decision c WHERE c.superseded_at IS NOT NULL) AND dd.status NOT IN ('verified', 'waived');
  END IF;
  SELECT coalesce(array_agg(x.id ORDER BY x.position), '{}') INTO v_again FROM pg_temp.send_back_steps x WHERE x.status IN ('completed', 'skipped') AND x.grp >= v_from AND x.id <> p_to;

  UPDATE marketplace.pipeline_stage_instance i SET status = 'pending', submitted_by = NULL, submitted_at = NULL, approved_by = NULL, approved_at = NULL, completed_at = NULL,
         approval_instance_id = NULL, rejection_reason = NULL, skipped_because = NULL, updated_at = now()
    FROM pg_temp.send_back_steps x WHERE x.id = i.id AND (i.id = ANY (v_again) OR (x.grp > t.grp AND x.status IN ('active', 'awaiting_approval')));
  PERFORM marketplace.step_note(p_stage, 'sent_back', NULL, p_member, t.label || ': ' || v_reason);
  UPDATE marketplace.pipeline_stage_instance i SET status = 'active', started_at = now(), completed_at = NULL, submitted_by = NULL, submitted_at = NULL, approved_by = NULL, approved_at = NULL,
         approval_instance_id = NULL, rejection_reason = v_reason, late_told_at = NULL, sla_due_at = now() + make_interval(hours => d.sla_hours), updated_at = now()
    FROM institution.pipeline_stage_def d WHERE i.id = p_to AND d.id = i.stage_def_id;
  PERFORM marketplace.step_note(p_to, 'reopened', NULL, p_member, v_reason);
  PERFORM marketplace.settle_step(p_to, NULL, 'Sent back to you', 'step_back', v_reason);
  UPDATE marketplace.loan_pipeline SET current_stage_id = p_to, updated_at = now() WHERE id = s.pipeline_id;
  RETURN jsonb_build_object('stage_id', p_to, 'again', to_jsonb(v_again));
END $$;

/** Every few minutes: tell about late steps, and find somebody for the steps of who has left. */
CREATE FUNCTION marketplace.run_steps() RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE r record; told int := 0; shared int := 0;
BEGIN
  IF NOT pg_try_advisory_xact_lock(hashtextextended('run_steps', 0)) THEN RETURN NULL; END IF;
  FOR r IN SELECT s.id, s.owner_id, s.department_key, s.sla_due_at < now() AND s.late_told_at IS NULL AS late, l.id AS deal, l.institution_id,
                  institution.department_of(institution.live_departments(l.institution_id), s.department_key) AS dept
             FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active'
            WHERE s.status IN ('active', 'awaiting_approval') ORDER BY s.sla_due_at LIMIT 5000 FOR UPDATE OF s SKIP LOCKED LOOP
    IF r.dept IS NOT NULL AND ((r.owner_id IS NOT NULL AND (NOT institution.in_department(r.dept, r.owner_id) OR NOT institution.can_work_on(r.owner_id, r.deal)))
         OR (r.owner_id IS NULL AND marketplace.next_for_step(r.id) IS NOT NULL)) THEN
      PERFORM marketplace.settle_step(r.id, r.owner_id);
      shared := shared + 1;
      SELECT s.owner_id INTO r.owner_id FROM marketplace.pipeline_stage_instance s WHERE s.id = r.id;
    END IF;
    IF r.late THEN
      UPDATE marketplace.pipeline_stage_instance SET late_told_at = now() WHERE id = r.id;
      PERFORM marketplace.step_note(r.id, 'late', r.owner_id, NULL, NULL);
      IF r.dept IS NOT NULL OR r.owner_id IS NOT NULL THEN
        PERFORM marketplace.tell_step(r.id, coalesce(r.dept -> 'heads', '[]') || coalesce(to_jsonb(r.owner_id), '[]'), 'step_late', 'A deal step is late');
      ELSE
        INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
        VALUES (r.institution_id, 'step_late', 'A deal step is late', 'Nobody has it.', '/deals/' || r.deal, jsonb_build_object('pipeline_id', r.deal, 'stage_id', r.id));
      END IF;
      told := told + 1;
    END IF;
  END LOOP;
  RETURN jsonb_build_object('late', told, 'shared', shared);
END $$;

-- 8. Who sees a deal ----------------------------------------------------------------------------
/** This bank shows a deal only to who works on it. */
CREATE FUNCTION institution.deals_are_theirs(p_institution uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(institution.live_departments(p_institution) ->> 'see' = 'theirs', false)
$$;
CREATE FUNCTION institution.works_on_deal(p_member uuid, p_pipeline uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT EXISTS (SELECT 1 FROM marketplace.deal_task k WHERE k.pipeline_id = p_pipeline AND p_member IN (k.assignee_id, k.asked_by))
      OR EXISTS (SELECT 1 FROM institution.approval_instance i WHERE i.entity_id = p_pipeline AND institution.decides_on(i.id, p_member))
      OR EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id
                  WHERE s.pipeline_id = p_pipeline AND s.started_at IS NOT NULL
                    AND (s.owner_id = p_member OR institution.in_department(institution.department_of(institution.live_departments(l.institution_id), s.department_key), p_member)))
$$;
CREATE OR REPLACE FUNCTION institution.member_sees_request(p_member uuid, p_request uuid) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE m record; pol jsonb; at_ marketplace.request_section%rowtype; s jsonb; v_key text; deal uuid; v_theirs boolean;
BEGIN
  IF p_request IS NULL THEN RETURN NULL; END IF;
  SELECT x.institution_id, x.auth_user_id, (x.is_primary_admin OR coalesce(g.slug, '') = 'institution_admin') AS is_admin INTO m
    FROM institution.member x LEFT JOIN institution.system_group g ON g.id = x.group_id WHERE x.id = p_member;
  IF NOT FOUND THEN RETURN false; END IF;
  pol := institution.live_section_policy(m.institution_id);
  v_theirs := institution.deals_are_theirs(m.institution_id);
  IF (pol IS NULL AND (NOT v_theirs OR m.is_admin)) OR (m.is_admin AND (pol ->> 'admins')::boolean) THEN RETURN true; END IF;
  SELECT l.id INTO deal FROM marketplace.loan_pipeline l WHERE l.request_id = p_request AND l.institution_id = m.institution_id LIMIT 1;
  IF pol IS NULL THEN  -- departments without sections: before it is a deal everyone shares it
    RETURN deal IS NULL OR institution.works_on_deal(p_member, deal)
        OR EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = p_request AND b.institution_id = m.institution_id AND b.submitted_by IN (p_member, m.auth_user_id));
  END IF;
  SELECT * INTO at_ FROM marketplace.request_section x WHERE x.institution_id = m.institution_id AND x.request_id = p_request;
  -- Not sorted: from before, or in the second before it is. Without the add-on nothing is sorted, so the list is shared.
  IF NOT FOUND AND NOT institution.sections_on(m.institution_id) AND NOT (v_theirs AND deal IS NOT NULL) THEN RETURN true; END IF;
  v_key := coalesce(at_.section_key, pol ->> 'default');
  s := institution.section_of(pol, v_key);
  IF at_.owner_id = p_member THEN RETURN true; END IF;
  IF institution.in_section(s, p_member) AND (s ->> 'see' = 'section' OR (s -> 'heads') ? p_member::text OR at_.owner_id IS NULL) THEN RETURN true; END IF;
  IF pol ->> 'others' = 'all' OR (pol ->> 'others' = 'default' AND v_key = pol ->> 'default') THEN
    IF NOT EXISTS (SELECT 1 FROM jsonb_array_elements(pol -> 'sections') x WHERE institution.in_section(x, p_member)) THEN RETURN true; END IF;
  END IF;
  IF deal IS NULL THEN RETURN false; END IF;
  -- Whoever must act on a deal sees it: a step of theirs, something they were asked, or its credit.
  RETURN (pol ->> 'deals' = 'all' AND NOT v_theirs) OR institution.works_on_deal(p_member, deal);
END $$;
CREATE OR REPLACE FUNCTION institution.no_section_walls() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT CASE WHEN p.policy IS NULL THEN c.is_admin OR NOT institution.deals_are_theirs(c.institution_id) ELSE c.is_admin AND (p.policy ->> 'admins')::boolean END
                     FROM institution.current_member_ctx_v2() c LEFT JOIN institution.section_policy p ON p.institution_id = c.institution_id AND p.is_live), true)
$$;
CREATE OR REPLACE FUNCTION institution.my_other_requests() RETURNS SETOF uuid
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE me record; pol jsonb; v_theirs boolean; v_mine text[];
BEGIN
  SELECT * INTO me FROM institution.current_member_ctx_v2();
  pol := institution.live_section_policy(me.institution_id);
  v_theirs := institution.deals_are_theirs(me.institution_id);
  -- Not sorted yet, or from before.
  IF NOT institution.sections_on(me.institution_id) OR pol ->> 'default' = ANY (institution.my_sections(false)) THEN
    RETURN QUERY SELECT r.id FROM marketplace.request r
      WHERE (r.status IN ('open', 'bidding') OR EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = r.id AND b.institution_id = me.institution_id))
        AND NOT EXISTS (SELECT 1 FROM marketplace.request_section q WHERE q.request_id = r.id AND q.institution_id = me.institution_id)
        AND NOT (v_theirs AND EXISTS (SELECT 1 FROM marketplace.loan_pipeline l WHERE l.request_id = r.id AND l.institution_id = me.institution_id));
  END IF;
  -- Without sections, whoever made the offer keeps seeing it.
  IF pol IS NULL THEN
    RETURN QUERY SELECT b.request_id FROM marketplace.bid b WHERE b.institution_id = me.institution_id AND b.submitted_by IN (me.member_id, auth.uid());
  END IF;
  -- Deals: everyone's, or those I work on.
  IF coalesce(pol ->> 'deals', 'all') = 'all' AND NOT v_theirs THEN
    RETURN QUERY SELECT l.request_id FROM marketplace.loan_pipeline l WHERE l.institution_id = me.institution_id;
  ELSE
    SELECT coalesce(array_agg(d ->> 'key'), '{}') INTO v_mine FROM jsonb_array_elements(institution.live_departments(me.institution_id) -> 'departments') d WHERE institution.in_department(d, me.member_id);
    RETURN QUERY SELECT l.request_id FROM marketplace.loan_pipeline l JOIN marketplace.pipeline_stage_instance s ON s.pipeline_id = l.id
                  WHERE l.institution_id = me.institution_id AND s.started_at IS NOT NULL AND (s.owner_id = me.member_id OR s.department_key = ANY (v_mine));
    RETURN QUERY SELECT l.request_id FROM marketplace.deal_task k JOIN marketplace.loan_pipeline l ON l.id = k.pipeline_id
                  WHERE l.institution_id = me.institution_id AND me.member_id IN (k.assignee_id, k.asked_by);
    RETURN QUERY SELECT l.request_id FROM institution.approval_instance i JOIN marketplace.loan_pipeline l ON l.id = i.entity_id AND l.institution_id = i.institution_id
                  WHERE i.institution_id = me.institution_id AND institution.decides_on(i.id, me.member_id);
  END IF;
END $$;

-- 9. Away: the same list for sections and departments --------------------------------------------
CREATE OR REPLACE FUNCTION institution.set_member_away(p_member uuid, p_away boolean, p_until date DEFAULT NULL, p_pass_on boolean DEFAULT false) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE me record; v_all jsonb; r record; n integer := 0;
BEGIN
  SELECT * INTO me FROM institution.current_member_ctx_v2();
  v_all := coalesce(institution.live_section_policy(me.institution_id) -> 'sections', '[]') || coalesce(institution.live_departments(me.institution_id) -> 'departments', '[]');
  IF me.member_id IS NULL OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(v_all) s WHERE institution.in_section(s, p_member) OR institution.in_department(s, p_member)) THEN RAISE EXCEPTION 'SECTION_NOT_FOUND'; END IF;
  IF p_member <> me.member_id AND NOT me.is_admin AND NOT EXISTS (
       SELECT 1 FROM jsonb_array_elements(v_all) s WHERE (s -> 'heads') ? me.member_id::text AND (institution.in_section(s, p_member) OR institution.in_department(s, p_member))) THEN
    RAISE EXCEPTION 'SECTION_REFUSED: Only they, their head or an administrator can say so.'; END IF;
  IF NOT p_away THEN DELETE FROM institution.member_away WHERE member_id = p_member; RETURN 0; END IF;
  IF p_until < current_date THEN RAISE EXCEPTION 'SECTION_REFUSED: Choose a day from today on.'; END IF;
  INSERT INTO institution.member_away (member_id, institution_id, until, set_by) VALUES (p_member, me.institution_id, p_until, me.member_id)
  ON CONFLICT (member_id) DO UPDATE SET until = excluded.until, set_by = excluded.set_by, created_at = now();
  IF p_pass_on THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || me.institution_id, 0));
    FOR r IN SELECT q.request_id, q.section_name FROM marketplace.request_section q JOIN marketplace.request x ON x.id = q.request_id
              WHERE q.institution_id = me.institution_id AND q.owner_id = p_member AND q.offered_at IS NULL AND q.declined_at IS NULL
                AND x.status = 'bidding' AND x.bid_window_closes_at > now() ORDER BY x.bid_window_closes_at LOOP
      INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member, reason) VALUES (me.institution_id, r.request_id, 'put_back', r.section_name, me.member_id, 'Away');
      PERFORM institution.reshare(me.institution_id, r.request_id, p_member);
      n := n + 1;
    END LOOP;
    -- What they sent for checking stays theirs: there is nothing left to do on it.
    FOR r IN SELECT s.id FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active'
              WHERE l.institution_id = me.institution_id AND s.owner_id = p_member AND s.status = 'active' AND s.department_key IS NOT NULL ORDER BY s.sla_due_at LOOP
      PERFORM marketplace.step_note(r.id, 'put_back', NULL, me.member_id, 'Away');
      PERFORM marketplace.settle_step(r.id, p_member);
      n := n + 1;
    END LOOP;
  END IF;
  RETURN n;
END $$;

-- 10. Setting departments up -------------------------------------------------------------------------
/** A step two people sign needs two people in its department. */
CREATE FUNCTION institution.department_too_small(p_policy jsonb, p_key text, p_label text) RETURNS text
LANGUAGE sql STABLE SET search_path TO '' AS $$
  SELECT format('%s has one person, and "%s" needs two: one does it, another checks it.', d ->> 'name', p_label)
    FROM (SELECT institution.department_of(p_policy, p_key) AS d) x WHERE d IS NOT NULL AND (SELECT count(*) FROM institution.department_people(d)) < 2
$$;
CREATE FUNCTION institution.departments_problem(p_institution uuid, p jsonb) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE d jsonb; t text; names text[] := '{}'; keys text[] := '{}'; k text;
BEGIN
  IF p IS NOT NULL AND p <> 'null' THEN
    IF jsonb_typeof(p) <> 'object' OR p - ARRAY['departments', 'reassign', 'see'] <> '{}' OR jsonb_typeof(p -> 'departments') IS DISTINCT FROM 'array' THEN RETURN 'Send the departments.'; END IF;
    IF jsonb_array_length(p -> 'departments') NOT BETWEEN 1 AND 30 THEN RETURN 'Use 1 to 30 departments.'; END IF;
    IF NOT coalesce(p ->> 'reassign' IN ('heads', 'checkers') AND p ->> 'see' IN ('all', 'theirs'), false) THEN RETURN 'Choose who can reassign and who sees a deal.'; END IF;
    FOR d IN SELECT x FROM jsonb_array_elements(p -> 'departments') x LOOP
      IF jsonb_typeof(d) <> 'object' OR d - ARRAY['key', 'name', 'people', 'checkers', 'heads', 'give'] <> '{}' THEN RETURN 'A department has something we don''t know.'; END IF;
      IF NOT coalesce(d ->> 'key' ~ '^[a-z0-9_]{1,30}$', false) OR d ->> 'key' = ANY (keys) THEN RETURN 'Every department needs a key of its own.'; END IF;
      keys := keys || (d ->> 'key');
      t := btrim(coalesce(d ->> 'name', ''));
      IF length(t) NOT BETWEEN 1 AND 40 THEN RETURN 'Give every department a name of up to 40 characters.'; END IF;
      IF lower(t) = ANY (names) THEN RETURN 'Two departments are called ' || t || '.'; END IF;
      names := names || lower(t);
      FOREACH k IN ARRAY ARRAY['people', 'checkers', 'heads'] LOOP
        IF jsonb_typeof(d -> k) IS DISTINCT FROM 'array' OR jsonb_array_length(d -> k) > 500 THEN RETURN t || ': choose its people, checkers and heads.'; END IF;
      END LOOP;
      IF d -> 'heads' = '[]' THEN RETURN t || ': add a head. They give out the work and hear when it is late.'; END IF;
      IF EXISTS (SELECT 1 FROM jsonb_array_elements_text((d -> 'people') || (d -> 'checkers') || (d -> 'heads')) x
                  WHERE NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id::text = x AND m.institution_id = p_institution)) THEN RETURN t || ': someone in it is not in your bank.'; END IF;
      IF NOT coalesce(d ->> 'give' IN ('head', 'open', 'turn', 'least'), false) THEN RETURN t || ': choose how its work is shared.'; END IF;
      IF d ->> 'give' IN ('turn', 'least') THEN
        IF d -> 'people' = '[]' THEN RETURN t || ': add the people who share the work.'; END IF;
      END IF;
    END LOOP;
  END IF;
  -- What the workflows count on. An open step of a department that is gone is then anyone's, as before.
  SELECT string_agg(DISTINCT '"' || s.label || '"', ', ') INTO t FROM institution.pipeline_stage_def s
   WHERE s.institution_id = p_institution AND s.department_key IS NOT NULL AND NOT s.department_key = ANY (keys);
  IF t IS NOT NULL THEN RETURN 'Still used by these steps: ' || t || '. Give them another department first, in Deal workflows.'; END IF;
  SELECT x.said INTO t FROM institution.pipeline_stage_def s CROSS JOIN LATERAL (SELECT institution.department_too_small(p, s.department_key, s.label) AS said) x
   WHERE s.institution_id = p_institution AND s.requires_maker_checker AND NOT s.approval_route AND x.said IS NOT NULL ORDER BY s.label LIMIT 1;
  RETURN t;
END $$;

CREATE FUNCTION governance.department_words(d jsonb) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT concat_ws('. ', d ->> 'name', (SELECT string_agg(g.label || ': ' || g.who, '. ' ORDER BY g.n) FROM (
      SELECT k.n, k.label, string_agg(coalesce(m.full_name, m.email), ', ' ORDER BY coalesce(m.full_name, m.email)) AS who
        FROM (VALUES (1, 'heads', 'Heads'), (2, 'people', 'People'), (3, 'checkers', 'Checkers')) k(n, k, label), jsonb_array_elements_text(d -> k.k) x JOIN institution.member m ON m.id::text = x
       GROUP BY k.n, k.label) g),
    CASE d ->> 'give' WHEN 'turn' THEN 'Given in turn' WHEN 'least' THEN 'Given to who has fewest' WHEN 'open' THEN 'Whoever takes it' WHEN 'head' THEN 'The head gives it' END) WHERE d IS NOT NULL
$$;
CREATE FUNCTION governance.describe_departments(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO 'pg_catalog' AS $$
DECLARE old jsonb := institution.live_departments(p_institution); new jsonb := nullif(p -> 'policy', 'null'); rows jsonb := '[]'; k text; a text; b text;
BEGIN
  IF new IS NULL THEN rows := jsonb_build_array(governance._row('Departments', 'Your departments', 'None: anyone who works on deals can do any step'));
  ELSE
    FOR k IN SELECT s ->> 'key' FROM jsonb_array_elements((new -> 'departments') || coalesce(old -> 'departments', '[]')) WITH ORDINALITY o(s, i) GROUP BY 1 ORDER BY min(i) LOOP
      a := governance.department_words(institution.department_of(old, k)); b := governance.department_words(institution.department_of(new, k));
      IF a IS DISTINCT FROM b THEN rows := rows || governance._row(coalesce(institution.department_of(new, k), institution.department_of(old, k)) ->> 'name', a, coalesce(b, 'Removed')); END IF;
    END LOOP;
    IF old ->> 'reassign' IS DISTINCT FROM new ->> 'reassign' THEN rows := rows || governance._row('Who can reassign a step',
      CASE old ->> 'reassign' WHEN 'heads' THEN 'Heads' WHEN 'checkers' THEN 'Heads and checkers' END, CASE new ->> 'reassign' WHEN 'heads' THEN 'Heads' ELSE 'Heads and checkers' END); END IF;
    IF old ->> 'see' IS DISTINCT FROM new ->> 'see' THEN rows := rows || governance._row('Who sees a deal',
      CASE old ->> 'see' WHEN 'all' THEN 'Everyone who works on deals' WHEN 'theirs' THEN 'Only departments it has reached, and who made the offer' END,
      CASE new ->> 'see' WHEN 'all' THEN 'Everyone who works on deals' ELSE 'Only departments it has reached, and who made the offer' END); END IF;
  END IF;
  IF p ->> 'reason' IS NOT NULL THEN rows := rows || governance._row('Reason', NULL, p ->> 'reason'); END IF;
  RETURN jsonb_build_object('label', 'Departments', 'before', jsonb_build_object('policy', old), 'rows', rows);
END $$;
CREATE FUNCTION institution.apply_departments(a governance.action) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE pol jsonb := nullif(a.payload -> 'policy', 'null'); v_problem text; v_last integer;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtextextended('departments:' || a.institution_id, 0));
  IF pol IS NOT NULL AND NOT 'inst:departments' = ANY (institution.licensed_modules(a.institution_id)) THEN
    RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Departments are not part of your package. Ask Ficium to add them.'; END IF;
  v_problem := institution.departments_problem(a.institution_id, pol);
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %', v_problem; END IF;
  SELECT max(version_no) INTO v_last FROM institution.department_policy WHERE institution_id = a.institution_id;
  IF coalesce(v_last, 0) <> coalesce((a.payload ->> 'based_on')::int, 0) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Your departments changed since this was sent. Refuse it and send it again.'; END IF;
  UPDATE institution.department_policy SET is_live = false, live_until = now() WHERE institution_id = a.institution_id AND is_live;
  INSERT INTO institution.department_policy (institution_id, version_no, policy, via_action_id) VALUES (a.institution_id, coalesce(v_last, 0) + 1, pol, a.id);
END $$;
INSERT INTO governance.four_eyes_catalog (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES ('departments.policy_set', 'Change departments', 'Setup › Departments', true, true, 'It decides who works on a deal and who checks it, so it always needs a second person.', 'inst:departments', 47);

-- 11. The steps of a workflow -----------------------------------------------------------------------
/** What is wrong with the departments, the order or the conditions of these steps, or null. */
CREATE FUNCTION institution.steps_problem(p_institution uuid, p_stages jsonb) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE s record; c jsonb; t text; pol jsonb := institution.live_departments(p_institution); fields jsonb := institution.step_fields(p_institution);
BEGIN
  FOR s IN SELECT x AS j, i, x ->> 'label' AS label, nullif(x -> 'only_when', 'null') AS conditions FROM jsonb_array_elements(p_stages) WITH ORDINALITY o(x, i) LOOP
    IF s.j ->> 'department' IS NOT NULL THEN
      IF institution.department_of(pol, s.j ->> 'department') IS NULL THEN RETURN format('"%s": choose one of your departments.', s.label); END IF;
      IF (s.j ->> 'requires_maker_checker')::boolean AND NOT (s.j ->> 'approval_route')::boolean THEN
        t := institution.department_too_small(pol, s.j ->> 'department', s.label);
        IF t IS NOT NULL THEN RETURN t; END IF;
      END IF;
    END IF;
    IF s.i = 1 AND (s.j ->> 'alongside')::boolean THEN RETURN format('"%s" is the first step, so there is no step before it to run with.', s.label); END IF;
    IF s.conditions IS NOT NULL THEN
      IF (s.j ->> 'approval_route')::boolean THEN RETURN format('"%s": credit is always decided. Who decides, by amount or risk, is set in Credit approval.', s.label); END IF;
      IF jsonb_typeof(s.conditions) <> 'array' OR jsonb_array_length(s.conditions) NOT BETWEEN 1 AND 12 THEN RETURN format('"%s": add 1 to 12 conditions.', s.label); END IF;
      FOR c IN SELECT x FROM jsonb_array_elements(s.conditions) x LOOP
        t := institution.condition_problem(fields, c);
        IF t IS NOT NULL THEN RETURN format('"%s", %s', s.label, t); END IF;
      END LOOP;
    END IF;
  END LOOP;
  IF jsonb_array_length(p_stages) > 0 AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(p_stages) x WHERE nullif(x -> 'only_when', 'null') IS NULL) THEN
    RETURN 'At least one step must always be needed.'; END IF;
  RETURN institution.unknown_net_worth(p_institution, p_stages);
END $$;
CREATE FUNCTION governance.stage_facts(p_institution uuid, s jsonb) RETURNS text[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT governance._stage_facts(s) || array_remove(ARRAY[
    'department: ' || (institution.department_of(institution.live_departments(p_institution), s ->> 'department') ->> 'name'),
    CASE WHEN (s ->> 'alongside')::boolean THEN 'at the same time as the step before it' END,
    'only when: ' || governance.condition_words(institution.step_fields(p_institution), s -> 'only_when')], NULL)
$$;

DO $mig$
DECLARE e record; d text;
BEGIN
  FOR e IN SELECT * FROM (VALUES
    ('institution.workflow_snapshot(uuid)', '''borrower_label'', s.borrower_label, ''borrower_visible'', s.borrower_visible,',
     '''borrower_label'', s.borrower_label, ''borrower_visible'', s.borrower_visible, ''department'', s.department_key, ''alongside'', s.alongside, ''only_when'', s.only_when,', 1),
    ('institution.workflow_change_problem(uuid,jsonb)', E'create a new one.'', v);\n  END IF;\n  RETURN NULL;',
     E'create a new one.'', v);\n  END IF;\n  RETURN institution.steps_problem(p_institution, p -> ''stages'');', 1),
    ('institution.apply_workflow_change(governance.action)', 'requires_maker_checker, requires_documents, approval_route, decision_source, borrower_label, borrower_visible)',
     'requires_maker_checker, requires_documents, approval_route, decision_source, borrower_label, borrower_visible, department_key, alongside, only_when)', 1),
    ('institution.apply_workflow_change(governance.action)', 's.j ->> ''borrower_label'', (s.j ->> ''borrower_visible'')::boolean)',
     's.j ->> ''borrower_label'', (s.j ->> ''borrower_visible'')::boolean, s.j ->> ''department'', coalesce((s.j ->> ''alongside'')::boolean, false), nullif(s.j -> ''only_when'', ''null''))', 1),
    ('institution.apply_workflow_change(governance.action)', 'borrower_label = s.j ->> ''borrower_label'', borrower_visible = (s.j ->> ''borrower_visible'')::boolean',
     'borrower_label = s.j ->> ''borrower_label'', borrower_visible = (s.j ->> ''borrower_visible'')::boolean,
             department_key = s.j ->> ''department'', alongside = coalesce((s.j ->> ''alongside'')::boolean, false), only_when = nullif(s.j -> ''only_when'', ''null'')', 1),
    ('governance.describe_workflow_change(uuid,jsonb)', 'governance._stage_facts(', 'governance.stage_facts(p_institution, ', 4),
    ('governance.execute(uuid)', E'  elsif a.category = ''benefit.delete'' then\n',
     E'  elsif a.category = ''departments.policy_set'' then\n    perform institution.apply_departments(a);\n\n  elsif a.category = ''benefit.delete'' then\n', 1),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''sla.client_contact'' then\n',
     E'  when ''departments.policy_set'' then\n    v_before := governance.describe_departments(p_institution, p);\n    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := nullif(v_before -> ''before'', ''null'');\n\n  when ''sla.client_contact'' then\n', 1),
    -- What moves a deal: all through move_on.
    ('marketplace.create_pipeline_from_acceptance(uuid,uuid,uuid,uuid)', E'  update marketplace.pipeline_stage_instance\n     set status = ''active'', started_at = now()\n   where id = (select id from marketplace.pipeline_stage_instance\n                where pipeline_id = v_pipeline_id\n                order by position limit 1)\n  returning id into v_first_stage;\n',
     E'  perform marketplace.move_on(v_pipeline_id);\n  select current_stage_id into v_first_stage from marketplace.loan_pipeline where id = v_pipeline_id;\n', 1),
    ('marketplace.create_pipeline_from_acceptance(uuid,uuid,uuid,uuid)', E'  update marketplace.loan_pipeline set current_stage_id = v_first_stage where id = v_pipeline_id;\n', '', 1),
    ('marketplace.on_facility_approval_resolved()', E'    SELECT id INTO v_next FROM marketplace.pipeline_stage_instance\n     WHERE pipeline_id = s.pipeline_id AND position > s.position AND status = ''pending''\n     ORDER BY position LIMIT 1;\n    IF v_next IS NOT NULL THEN\n      UPDATE marketplace.pipeline_stage_instance\n         SET status = ''active'', started_at = now(), updated_at = now() WHERE id = v_next;\n      UPDATE marketplace.loan_pipeline SET current_stage_id = v_next, updated_at = now() WHERE id = d.id;\n    ELSE\n      PERFORM marketplace.finish_deal(d.id);\n    END IF;\n',
     E'    PERFORM marketplace.move_on(d.id);\n    PERFORM marketplace.finish_deal(d.id);\n', 1),
    ('marketplace.on_facility_approval_resolved()', E'pipeline_id = d.id AND status = ''pending''', E'pipeline_id = d.id AND status IN (''pending'', ''active'', ''awaiting_approval'')', 1),
    ('marketplace.record_credit_decision(uuid,uuid,text,jsonb,text,text,timestamptz,text,uuid,uuid)', E'    SELECT id INTO v_next FROM marketplace.pipeline_stage_instance\n     WHERE pipeline_id = d.id AND position > s.position AND status = ''pending''\n     ORDER BY position LIMIT 1;\n    IF v_next IS NOT NULL THEN\n      UPDATE marketplace.pipeline_stage_instance\n         SET status = ''active'', started_at = now(), updated_at = now() WHERE id = v_next;\n      UPDATE marketplace.loan_pipeline SET current_stage_id = v_next, updated_at = now()\n       WHERE id = d.id;\n    END IF;\n    v_open := marketplace.hold_for_conditions(v_id);\n',
     E'    v_open := marketplace.hold_for_conditions(v_id);   -- before the next steps: one that waits for a condition is not skipped\n    v_next := (marketplace.move_on(d.id) -> ''next'' ->> 0)::uuid;\n', 1),
    ('marketplace.record_credit_decision(uuid,uuid,text,jsonb,text,text,timestamptz,text,uuid,uuid)', E'pipeline_id = d.id AND status = ''pending''', E'pipeline_id = d.id AND status IN (''pending'', ''active'', ''awaiting_approval'')', 1),
    -- A step that was not needed says nothing to the client.
    ('integration.build_deal_progress_payload(uuid)', 'psi.pipeline_id = lp.id AND psd.borrower_visible)', 'psi.pipeline_id = lp.id AND psd.borrower_visible AND marketplace.left_out(psi.id) IS NULL)', 1),
    ('integration.build_deal_documents_payload(uuid)', 'WHERE dd.pipeline_id = lp.id AND r.credit_decision_id IS NULL)',
     'WHERE dd.pipeline_id = lp.id AND r.credit_decision_id IS NULL
         AND NOT EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance psi WHERE psi.pipeline_id = lp.id AND psi.stage_def_id = r.stage_def_id AND marketplace.left_out(psi.id) IS NOT NULL))', 1),
    -- A credit decision that was taken back opens nothing.
    ('private.esign_create_envelope(uuid,text,uuid,uuid,text,text,text,timestamp with time zone,uuid,jsonb)', 'WHERE cd.pipeline_id = p_entity_id AND cd.institution_id = p_institution_id',
     'WHERE cd.pipeline_id = p_entity_id AND cd.institution_id = p_institution_id AND cd.superseded_at IS NULL', 1),
    ('private.esign_create_envelope(uuid,text,uuid,uuid,text,text,text,timestamp with time zone,uuid,jsonb)', E'       AND status = ''approved'';',
     E'       AND status = ''approved''\n       AND NOT EXISTS (SELECT 1 FROM marketplace.credit_decision cd WHERE cd.approval_instance_id = p_approval_instance AND cd.superseded_at IS NOT NULL);', 1)
  ) x(fn, was, becomes, times) LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF (length(d) - length(replace(d, e.was, ''))) / length(e.was) <> e.times THEN RAISE EXCEPTION '143: anchor not found % time(s) in %: %', e.times, e.fn, left(e.was, 60); END IF;
    EXECUTE replace(d, e.was, e.becomes);
  END LOOP;
END $mig$;
-- It moved a deal by itself, by the next number, and nothing calls it any more.
DROP FUNCTION marketplace.advance_pipeline_stage(uuid, uuid, uuid, text, boolean);

-- 12. Who may call what -----------------------------------------------------------------------
DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('institution.live_departments', 'institution.department_of', 'institution.department_people', 'institution.in_department', 'institution.can_work_on', 'institution.is_away',
              'institution.step_fields', 'marketplace.deal_facts', 'marketplace.not_needed', 'marketplace.holds_condition', 'marketplace.left_out', 'governance.condition_words', 'marketplace.step_note', 'marketplace.tell_step', 'marketplace.next_for_step', 'marketplace.settle_step',
              'marketplace.move_on', 'marketplace.step_doer', 'marketplace.step_history', 'marketplace.step_work', 'marketplace.step_act', 'marketplace.send_back', 'marketplace.run_steps', 'institution.deals_are_theirs',
              'institution.works_on_deal', 'institution.department_too_small', 'institution.departments_problem', 'governance.department_words', 'governance.describe_departments', 'institution.apply_departments',
              'institution.steps_problem', 'governance.stage_facts', 'public.queue_step_email') LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION %s TO portal_service', f, f);
  END LOOP;
END $$;
