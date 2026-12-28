-- Undo 143. The banks' departments, who had which step, and the history of every step are lost: take a copy first.
-- First bring the API back to the version before it. A step skipped because its deal did not need it stays skipped.
-- Refuses while a deal has two steps running at once: before 143 the second would never be finished.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active'
              WHERE s.status IN ('active', 'awaiting_approval') GROUP BY s.pipeline_id HAVING count(*) > 1) THEN
    RAISE EXCEPTION '143 rollback: finish the steps that run at the same time first'; END IF;
END $$;
DROP TRIGGER step_doer ON marketplace.pipeline_stage_instance;
DROP TRIGGER step_history ON marketplace.pipeline_stage_instance;

-- The functions as they were in 142.
CREATE OR REPLACE FUNCTION institution.workflow_snapshot(p_template uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  WITH doc AS (
    SELECT r.stage_def_id, jsonb_agg(jsonb_build_object(
             'id', r.id, 'name', r.name, 'description', r.description, 'provided_by', r.provided_by,
             'mandatory', r.mandatory, 'document_type', r.document_type, 'max_age_days', r.max_age_days)
             ORDER BY r.position, r.name, r.id) AS docs
      FROM institution.doc_requirement r
     WHERE r.template_id = p_template AND r.is_active AND r.credit_decision_id IS NULL
     GROUP BY r.stage_def_id)
  SELECT jsonb_build_object(
    'name', t.name, 'description', t.description, 'is_active', t.is_active,
    'documents', coalesce((SELECT d.docs FROM doc d WHERE d.stage_def_id IS NULL), '[]'::jsonb),
    'stages', coalesce((
      SELECT jsonb_agg(jsonb_build_object(
               'id', s.id, 'stage_key', s.stage_key, 'label', s.label, 'description', s.description,
               'sla_hours', s.sla_hours, 'requires_maker_checker', s.requires_maker_checker,
               'approval_route', s.approval_route, 'decision_source', s.decision_source,
               'borrower_label', s.borrower_label, 'borrower_visible', s.borrower_visible,
               'documents', coalesce((SELECT d.docs FROM doc d WHERE d.stage_def_id = s.id), '[]'::jsonb))
               ORDER BY s.position)
        FROM institution.pipeline_stage_def s WHERE s.template_id = t.id), '[]'::jsonb))
    FROM institution.pipeline_template t WHERE t.id = p_template
$function$;
CREATE OR REPLACE FUNCTION institution.workflow_change_problem(p_institution uuid, p jsonb)
 RETURNS text
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_id      constant uuid := (p ->> 'template_id')::uuid;
  v_product text := p ->> 'product_code';
  v_now     jsonb;
  v         text;
BEGIN
  IF v_id IS NULL THEN
    IF v_product IS NOT NULL AND NOT EXISTS (SELECT 1 FROM catalog.product c WHERE c.code = v_product AND c.active) THEN
      RETURN 'This product does not exist.';
    END IF;
    v_now := '{"stages": [], "documents": []}';
  ELSE
    SELECT t.product_code INTO v_product FROM institution.pipeline_template t
     WHERE t.id = v_id AND t.institution_id = p_institution;
    IF NOT FOUND THEN RETURN 'This workflow does not exist.'; END IF;
    v_now := institution.workflow_snapshot(v_id);
    IF md5(v_now::text) IS DISTINCT FROM p ->> 'version' THEN
      RETURN 'This workflow changed since you opened it. Refresh the page and make your changes again.';
    END IF;
    IF p - ARRAY['template_id', 'version'] = v_now THEN RETURN 'Nothing has changed.'; END IF;
  END IF;

  IF EXISTS (SELECT 1 FROM institution.pipeline_template t
              WHERE t.institution_id = p_institution AND t.id IS DISTINCT FROM v_id
                AND lower(btrim(t.name)) = lower(btrim(p ->> 'name'))) THEN
    RETURN format('Another workflow is already called "%s".', p ->> 'name');
  END IF;

  IF (p ->> 'is_active')::boolean THEN
    IF jsonb_array_length(p -> 'stages') = 0 THEN RETURN 'Add at least one stage before using this workflow.'; END IF;
    SELECT t.name INTO v FROM institution.pipeline_template t
     WHERE t.institution_id = p_institution AND t.is_active AND t.id IS DISTINCT FROM v_id
       AND t.product_code IS NOT DISTINCT FROM v_product LIMIT 1;
    IF FOUND THEN RETURN format('"%s" is already in use for the same product. Stop using it first.', v); END IF;
  END IF;

  -- Ids must come from this workflow, each once.
  IF EXISTS (SELECT 1 FROM (SELECT s ->> 'id' AS id FROM jsonb_array_elements(p -> 'stages') s) n
              WHERE n.id IS NOT NULL GROUP BY n.id
             HAVING count(*) > 1 OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(v_now -> 'stages') o WHERE o ->> 'id' = n.id))
     OR EXISTS (SELECT 1 FROM institution.workflow_documents(p) n
              WHERE n.id IS NOT NULL GROUP BY n.id
             HAVING count(*) > 1 OR NOT EXISTS (SELECT 1 FROM institution.workflow_documents(v_now) o WHERE o.id = n.id)) THEN
    RETURN 'A stage or document here is not part of this workflow. Refresh the page and try again.';
  END IF;

  SELECT o ->> 'label' INTO v FROM jsonb_array_elements(v_now -> 'stages') o
   WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'stages') s WHERE s ->> 'id' = o ->> 'id')
     AND EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance i WHERE i.stage_def_id = (o ->> 'id')::uuid) LIMIT 1;
  IF FOUND THEN
    RETURN format('Deals already use the stage "%s", so it can''t be removed. Rename it, or stop using this workflow and create a new one.', v);
  END IF;
  RETURN NULL;
END $function$;
CREATE OR REPLACE FUNCTION institution.apply_workflow_change(a governance.action)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  p         constant jsonb := a.payload;
  v_id      uuid := (p ->> 'template_id')::uuid;
  v_problem text;
  v_stage   uuid;
  s record; d record;
  v_docs    jsonb := '[]';       -- every document with the id of its stage, new stages included
BEGIN
  PERFORM 1 FROM institution.pipeline_template t WHERE t.id = v_id AND t.institution_id = a.institution_id FOR UPDATE;
  v_problem := institution.workflow_change_problem(a.institution_id, p);
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'WORKFLOW_REFUSED: %', v_problem; END IF;

  IF v_id IS NULL THEN
    IF p ->> 'product_code' IS NULL THEN
      UPDATE institution.pipeline_template SET is_default = false WHERE institution_id = a.institution_id AND is_default;
    END IF;
    INSERT INTO institution.pipeline_template (institution_id, name, description, product_code, is_default, is_active, created_by)
    VALUES (a.institution_id, p ->> 'name', p ->> 'description', p ->> 'product_code', p ->> 'product_code' IS NULL,
            (p ->> 'is_active')::boolean, a.maker_id)
    RETURNING id INTO v_id;
    UPDATE governance.action SET resource_id = v_id WHERE id = a.id;   -- the history finds it
  ELSE
    UPDATE institution.pipeline_template
       SET name = p ->> 'name', description = p ->> 'description', is_active = (p ->> 'is_active')::boolean, updated_at = now()
     WHERE id = v_id;
  END IF;

  -- Out of the checklist first: deals that already collected one keep it (db/027).
  UPDATE institution.doc_requirement r SET is_active = false, updated_at = now()
   WHERE r.template_id = v_id AND r.is_active AND r.credit_decision_id IS NULL
     AND NOT EXISTS (SELECT 1 FROM institution.workflow_documents(p) x WHERE x.id = r.id::text);
  DELETE FROM institution.pipeline_stage_def x
   WHERE x.template_id = v_id
     AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'stages') j WHERE j ->> 'id' = x.id::text);

  -- A position is unique at every moment: make room before giving out the new ones.
  UPDATE institution.pipeline_stage_def SET position = -position WHERE template_id = v_id;
  FOR s IN SELECT value AS j, ordinality AS n FROM jsonb_array_elements(p -> 'stages') WITH ORDINALITY LOOP
    IF s.j ->> 'id' IS NULL THEN
      INSERT INTO institution.pipeline_stage_def (template_id, institution_id, stage_key, label, description, position, sla_hours,
          requires_maker_checker, requires_documents, approval_route, decision_source, borrower_label, borrower_visible)
      VALUES (v_id, a.institution_id, (s.j ->> 'stage_key')::institution.stage_key_enum, s.j ->> 'label', s.j ->> 'description', s.n,
          (s.j ->> 'sla_hours')::int, (s.j ->> 'requires_maker_checker')::boolean, jsonb_array_length(s.j -> 'documents') > 0,
          (s.j ->> 'approval_route')::boolean, s.j ->> 'decision_source', s.j ->> 'borrower_label', (s.j ->> 'borrower_visible')::boolean)
      RETURNING id INTO v_stage;
    ELSE
      v_stage := (s.j ->> 'id')::uuid;
      UPDATE institution.pipeline_stage_def
         SET stage_key = (s.j ->> 'stage_key')::institution.stage_key_enum, label = s.j ->> 'label', description = s.j ->> 'description',
             position = s.n, sla_hours = (s.j ->> 'sla_hours')::int,
             requires_maker_checker = (s.j ->> 'requires_maker_checker')::boolean,
             requires_documents = jsonb_array_length(s.j -> 'documents') > 0,
             approval_route = (s.j ->> 'approval_route')::boolean, decision_source = s.j ->> 'decision_source',
             borrower_label = s.j ->> 'borrower_label', borrower_visible = (s.j ->> 'borrower_visible')::boolean
       WHERE id = v_stage AND template_id = v_id;
    END IF;
    SELECT v_docs || coalesce(jsonb_agg(x.value || jsonb_build_object('stage', v_stage, 'n', s.n * 100 + x.ordinality)), '[]')
      INTO v_docs FROM jsonb_array_elements(s.j -> 'documents') WITH ORDINALITY x;
  END LOOP;
  SELECT v_docs || coalesce(jsonb_agg(x.value || jsonb_build_object('stage', NULL, 'n', 100000 + x.ordinality)), '[]')
    INTO v_docs FROM jsonb_array_elements(p -> 'documents') WITH ORDINALITY x;

  FOR d IN SELECT value AS j FROM jsonb_array_elements(v_docs) LOOP
    IF d.j ->> 'id' IS NULL THEN
      INSERT INTO institution.doc_requirement (institution_id, template_id, stage_def_id, name, description, provided_by, mandatory,
                                               position, document_type, max_age_days)
      VALUES (a.institution_id, v_id, (d.j ->> 'stage')::uuid, d.j ->> 'name', d.j ->> 'description', d.j ->> 'provided_by',
              (d.j ->> 'mandatory')::boolean, (d.j ->> 'n')::int, d.j ->> 'document_type', (d.j ->> 'max_age_days')::int);
    ELSE
      -- Only what changed: each update of a document is told to the clients of its open deals.
      UPDATE institution.doc_requirement r
         SET stage_def_id = (d.j ->> 'stage')::uuid, name = d.j ->> 'name', description = d.j ->> 'description',
             provided_by = d.j ->> 'provided_by', mandatory = (d.j ->> 'mandatory')::boolean, position = (d.j ->> 'n')::int,
             document_type = d.j ->> 'document_type', max_age_days = (d.j ->> 'max_age_days')::int, updated_at = now()
       WHERE r.id = (d.j ->> 'id')::uuid AND r.template_id = v_id
         AND (r.stage_def_id, r.name, r.description, r.provided_by, r.mandatory, r.position, r.document_type, r.max_age_days)
             IS DISTINCT FROM ((d.j ->> 'stage')::uuid, d.j ->> 'name', d.j ->> 'description', d.j ->> 'provided_by',
                               (d.j ->> 'mandatory')::boolean, (d.j ->> 'n')::int, d.j ->> 'document_type', (d.j ->> 'max_age_days')::int);
    END IF;
  END LOOP;
END $function$;
CREATE OR REPLACE FUNCTION governance.describe_workflow_change(p_institution uuid, p jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_id     constant uuid := (p ->> 'template_id')::uuid;
  t        record;
  v_now    jsonb;                -- NULL for a new workflow
  o        jsonb;                -- what is there, empty for a new one
  v_code   text := p ->> 'product_code';
  v_label  text;
  v_rows   jsonb := '[]';
  r        record;
  a        text; b text; n int;
  f1       text[]; f2 text[];
BEGIN
  IF v_id IS NOT NULL THEN
    SELECT x.name, x.product_code INTO STRICT t FROM institution.pipeline_template x
     WHERE x.id = v_id AND x.institution_id = p_institution;
    v_now := institution.workflow_snapshot(v_id);
    v_code := t.product_code; v_label := t.name;
  ELSE
    v_label := p ->> 'name';
  END IF;
  o := coalesce(v_now, '{"stages": [], "documents": []}');

  IF v_now IS NULL THEN
    v_rows := v_rows || governance._row('New workflow for', NULL,
      coalesce((SELECT c.label FROM catalog.product c WHERE c.code = v_code), 'Every product without its own workflow'));
  END IF;
  IF o ->> 'name' IS DISTINCT FROM p ->> 'name' THEN
    v_rows := v_rows || governance._row('Name', o ->> 'name', p ->> 'name'); END IF;
  IF o ->> 'description' IS DISTINCT FROM p ->> 'description' THEN
    v_rows := v_rows || governance._row('Description', o ->> 'description', coalesce(p ->> 'description', 'None')); END IF;
  IF (o ->> 'is_active') IS DISTINCT FROM (p ->> 'is_active') THEN
    v_rows := v_rows || governance._row('In use', CASE (o ->> 'is_active')::boolean WHEN true THEN 'Yes' WHEN false THEN 'No' END,
                                        CASE WHEN (p ->> 'is_active')::boolean THEN 'Yes' ELSE 'No' END); END IF;

  -- The two changes that matter most come before the detail.
  SELECT string_agg('"' || (s ->> 'label') || '"', ', ') INTO a FROM jsonb_array_elements(o -> 'stages') s WHERE (s ->> 'approval_route')::boolean;
  SELECT string_agg('"' || (s ->> 'label') || '"', ', ') INTO b FROM jsonb_array_elements(p -> 'stages') s WHERE (s ->> 'approval_route')::boolean;
  IF b IS NULL AND (a IS NOT NULL OR (v_now IS NULL
       AND NOT EXISTS (SELECT 1 FROM catalog.product c WHERE c.code = v_code AND c.pricing = 'pays_customer'))) THEN
    v_rows := v_rows || governance._row('Credit decision', 'At ' || a, 'None: deals reach payout without a credit decision');
  END IF;
  IF (o ->> 'is_active')::boolean AND NOT (p ->> 'is_active')::boolean
     AND 'pipeline' = ANY (institution.licensed_modules(p_institution)) THEN
    SELECT string_agg(c.label, ', ' ORDER BY c.label) INTO a
      FROM institution.product_config pc JOIN catalog.product c ON c.id = pc.product_id
     WHERE pc.institution_id = p_institution AND pc.enabled AND (v_code IS NULL OR c.code = v_code)
       AND NOT EXISTS (SELECT 1 FROM institution.pipeline_template x
                        WHERE x.institution_id = p_institution AND x.is_active AND x.id <> v_id
                          AND (x.product_code IS NULL OR x.product_code = c.code)
                          AND EXISTS (SELECT 1 FROM institution.pipeline_stage_def s WHERE s.template_id = x.id AND s.is_active));
    IF a IS NOT NULL THEN
      v_rows := v_rows || governance._row('Offers on ' || a, 'Allowed', 'Stopped until another workflow covers it');
    END IF;
  END IF;

  FOR r IN SELECT s.value AS now, w.value AS was FROM jsonb_array_elements(p -> 'stages') WITH ORDINALITY s
             LEFT JOIN jsonb_array_elements(o -> 'stages') w ON w.value ->> 'id' = s.value ->> 'id' ORDER BY s.ordinality LOOP
    IF r.was IS NULL THEN
      v_rows := v_rows || governance._row('Stage added', NULL, array_to_string(governance._stage_facts(r.now), ' · '));
    ELSIF r.now - 'documents' <> r.was - 'documents' THEN
      -- The kind of stage only matters to a reader when it is what changed.
      f1 := governance._stage_facts(r.was) || ('kind: ' || replace(r.was ->> 'stage_key', '_', ' '));
      f2 := governance._stage_facts(r.now) || ('kind: ' || replace(r.now ->> 'stage_key', '_', ' '));
      v_rows := v_rows || governance._row('Stage "' || (r.was ->> 'label') || '"', governance._only_in(f1, f2), governance._only_in(f2, f1));
    END IF;
  END LOOP;
  FOR r IN SELECT w.value AS was FROM jsonb_array_elements(o -> 'stages') w
            WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'stages') s WHERE s ->> 'id' = w.value ->> 'id') LOOP
    v_rows := v_rows || governance._row('Stage removed', array_to_string(governance._stage_facts(r.was), ' · '), 'Removed');
  END LOOP;

  -- Stages that stay, in their old and new order.
  SELECT string_agg(w.value ->> 'label', ' → ' ORDER BY w.ordinality) INTO a FROM jsonb_array_elements(o -> 'stages') WITH ORDINALITY w
   WHERE EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'stages') s WHERE s ->> 'id' = w.value ->> 'id');
  SELECT string_agg(w.value ->> 'label', ' → ' ORDER BY s.ordinality) INTO b FROM jsonb_array_elements(p -> 'stages') WITH ORDINALITY s
    JOIN jsonb_array_elements(o -> 'stages') w ON w.value ->> 'id' = s.value ->> 'id';
  IF a IS DISTINCT FROM b THEN v_rows := v_rows || governance._row('Order of stages', a, b); END IF;

  FOR r IN SELECT d.doc AS now, d.stage_label AS now_at, w.doc AS was, w.stage_label AS was_at, d.stage_id IS DISTINCT FROM w.stage_id
                  OR (d.stage_label IS NOT NULL AND d.stage_id IS NULL) AS moved
             FROM institution.workflow_documents(p) d
             LEFT JOIN institution.workflow_documents(o) w ON w.id = d.id ORDER BY d.n LOOP
    IF r.was IS NULL THEN
      v_rows := v_rows || governance._row('Document added', NULL, array_to_string(governance._document_facts(r.now, r.now_at), ' · '));
    ELSIF r.now <> r.was OR r.moved THEN
      f1 := governance._document_facts(r.was, r.was_at); f2 := governance._document_facts(r.now, r.now_at);
      v_rows := v_rows || governance._row('Document "' || (r.was ->> 'name') || '"',
        governance._only_in(f1, f2), governance._only_in(f2, f1));
    END IF;
  END LOOP;
  FOR r IN SELECT w.doc AS was, w.stage_label AS was_at FROM institution.workflow_documents(o) w
            WHERE NOT EXISTS (SELECT 1 FROM institution.workflow_documents(p) d WHERE d.id = w.id) ORDER BY w.n LOOP
    v_rows := v_rows || governance._row('Document removed', array_to_string(governance._document_facts(r.was, r.was_at), ' · '), 'No longer asked for');
  END LOOP;

  SELECT count(*) INTO n FROM marketplace.loan_pipeline lp WHERE lp.template_id = v_id AND lp.status = 'active';
  IF n > 0 THEN
    v_rows := v_rows || governance._row('Open deals', NULL, n || CASE n WHEN 1 THEN ' deal follows' ELSE ' deals follow' END
      || ' this workflow. Changed stages and documents apply to it; new, removed or moved stages apply to new deals only');
  END IF;
  RETURN jsonb_build_object('label', v_label, 'before', v_now, 'rows', v_rows);
END $function$;
CREATE OR REPLACE FUNCTION governance.execute(p_action_id uuid)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
declare
  a governance.action%rowtype;
  v_target governance.four_eyes_catalog%rowtype;
  v_field  text;
  v_n      int;
begin
  select * into a from governance.action where id = p_action_id;
  if not found then raise exception 'Action % not found', p_action_id; end if;

  if a.category = 'four_eyes.disable' then
    foreach v_field in array governance.four_eyes_targets(a.payload) loop
      select * into v_target from governance.four_eyes_catalog where category = v_field;
      if not found then raise exception 'Unknown control %', v_field; end if;
      if governance.four_eyes_locked(a.institution_id, v_field) then
        raise exception 'Four-eyes on % is locked by the platform', v_target.label;
      end if;
      insert into governance.four_eyes_policy (institution_id, category, enabled, changed_by, via_action_id)
      values (a.institution_id, v_field, false, a.checker_id, a.id)
      on conflict (institution_id, category) do update
        set enabled = false, changed_by = excluded.changed_by,
            changed_at = now(), via_action_id = excluded.via_action_id;
    end loop;

  elsif a.category = 'user.update' then
    v_field := a.payload ->> 'field';
    if v_field is null or v_field not in ('full_name', 'email', 'member_role') then
      raise exception 'Invalid field %', v_field;
    end if;
    if v_field = 'member_role'
       and (a.payload ->> 'value') not in ('maker', 'checker', 'viewer', 'analyst') then
      raise exception 'Invalid role %', a.payload ->> 'value';
    end if;
    execute format('update institution.member set %I = $1, updated_at = now()
                     where id = $2 and institution_id = $3', v_field)
      using a.payload ->> 'value', (a.payload ->> 'member_id')::uuid, a.institution_id;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Member not found'; end if;

  elsif a.category in ('user.deactivate', 'user.reactivate') then
    update institution.member
       set active = (a.category = 'user.reactivate'),
           deactivated_at = case when a.category = 'user.deactivate' then now() else null end,
           activated_at   = case when a.category = 'user.reactivate' then now() else activated_at end,
           updated_at = now()
     where id = (a.payload ->> 'member_id')::uuid and institution_id = a.institution_id;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Member not found'; end if;

  elsif a.category = 'user.reset_password' then
    if not exists (select 1 from institution.member m
                    where m.id = (a.payload ->> 'member_id')::uuid
                      and m.institution_id = a.institution_id
                      and m.auth_user_id is not null
                      and not m.is_primary_admin) then
      raise exception 'Member not found, not yet signed up, or primary admin';
    end if;
    return;

  elsif a.category = 'benefit.create' then
    if nullif(a.payload ->> 'cat_id', '') is null then
      raise exception 'A benefit needs a category';
    end if;
    insert into institution.benefit (
      institution_id, product_id, cat_id, title, description, value_display,
      value_amount, value_unit, is_guaranteed, conditions, valid_from, valid_until,
      is_active, created_by)
    values (
      a.institution_id,
      nullif(a.payload ->> 'product_id', '')::uuid,
      (a.payload ->> 'cat_id')::uuid,
      a.payload ->> 'title',
      nullif(a.payload ->> 'description', ''),
      nullif(a.payload ->> 'value_display', ''),
      nullif(a.payload ->> 'value_amount', '')::numeric,
      nullif(a.payload ->> 'value_unit', ''),
      coalesce((a.payload ->> 'is_guaranteed')::boolean, false),
      nullif(a.payload ->> 'conditions', ''),
      nullif(a.payload ->> 'valid_from', '')::date,
      nullif(a.payload ->> 'valid_until', '')::date,
      true,
      a.maker_id);

  elsif a.category = 'benefit.update' then
    update institution.benefit
       set product_id    = nullif(a.payload ->> 'product_id', '')::uuid,
           cat_id        = coalesce(nullif(a.payload ->> 'cat_id', '')::uuid, cat_id),
           title         = coalesce(nullif(a.payload ->> 'title', ''), title),
           description   = nullif(a.payload ->> 'description', ''),
           value_display = nullif(a.payload ->> 'value_display', ''),
           value_amount  = nullif(a.payload ->> 'value_amount', '')::numeric,
           value_unit    = nullif(a.payload ->> 'value_unit', ''),
           is_guaranteed = coalesce((a.payload ->> 'is_guaranteed')::boolean, is_guaranteed),
           conditions    = nullif(a.payload ->> 'conditions', ''),
           valid_from    = nullif(a.payload ->> 'valid_from', '')::date,
           valid_until   = nullif(a.payload ->> 'valid_until', '')::date,
           is_active     = coalesce((a.payload ->> 'is_active')::boolean, is_active),
           updated_at    = now()
     where id = (a.payload ->> 'benefit_id')::uuid and institution_id = a.institution_id;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Benefit not found'; end if;

  elsif a.category = 'product.limits_update' then
    if (a.payload -> 'limits' ->> 'min_rate')::numeric > (a.payload -> 'limits' ->> 'max_rate')::numeric
       or (a.payload -> 'limits' ->> 'min_amount')::numeric > (a.payload -> 'limits' ->> 'max_amount')::numeric
       or (a.payload -> 'limits' ->> 'min_term_months')::int > (a.payload -> 'limits' ->> 'max_term_months')::int then
      raise exception 'A minimum is above its maximum';
    end if;
    update institution.product_config
       set min_rate        = (a.payload -> 'limits' ->> 'min_rate')::numeric,
           max_rate        = (a.payload -> 'limits' ->> 'max_rate')::numeric,
           min_amount      = (a.payload -> 'limits' ->> 'min_amount')::numeric,
           max_amount      = (a.payload -> 'limits' ->> 'max_amount')::numeric,
           min_term_months = (a.payload -> 'limits' ->> 'min_term_months')::int,
           max_term_months = (a.payload -> 'limits' ->> 'max_term_months')::int,
           max_repayment_share = case when a.payload -> 'limits' ? 'max_repayment_share'
                                      then (a.payload -> 'limits' ->> 'max_repayment_share')::numeric
                                      else max_repayment_share end,
           updated_at      = now()
     where institution_id = a.institution_id
       and product_id = (a.payload -> 'limits' ->> 'product_id')::uuid
       and enabled;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Product not licensed for this institution'; end if;

  elsif a.category = 'security.policy_update' then
    if institution.security_policy_problem(a.payload -> 'policy') is not null then
      raise exception 'Security policy refused: %',
        institution.security_policy_problem(a.payload -> 'policy');
    end if;
    update institution.institution
       set security_policy = a.payload -> 'policy', updated_at = now()
     where id = a.institution_id and keycloak_realm is not null;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'This bank does not have its own sign-in yet'; end if;

  elsif a.category = 'product.reference_rate_set' then
    insert into institution.reference_rate
      (institution_id, code, label, rate_pct, is_active, effective_from, via_action_id)
    values (a.institution_id,
            a.payload -> 'reference_rate' ->> 'code',
            a.payload -> 'reference_rate' ->> 'label',
            (a.payload -> 'reference_rate' ->> 'rate_pct')::numeric,
            coalesce((a.payload -> 'reference_rate' ->> 'is_active')::boolean, true),
            now(), a.id)
    on conflict (institution_id, code) do update
       set label          = excluded.label,
           rate_pct       = excluded.rate_pct,
           is_active      = excluded.is_active,
           effective_from = excluded.effective_from,
           via_action_id  = excluded.via_action_id,
           updated_at     = now();
    insert into institution.reference_rate_history
      (institution_id, code, label, rate_pct, is_active, effective_from, via_action_id)
    select r.institution_id, r.code, r.label, r.rate_pct, r.is_active, r.effective_from, a.id
      from institution.reference_rate r
     where r.institution_id = a.institution_id
       and r.code = a.payload -> 'reference_rate' ->> 'code';

  elsif a.category = 'sla.client_contact' then
    if not (a.payload ? 'days') then raise exception 'Say how many business days, or null for none'; end if;
    update institution.institution
       set client_contact_days = (a.payload ->> 'days')::smallint, updated_at = now()
     where id = a.institution_id;

  elsif a.category = 'product.client_tiers_set' then
    perform institution.apply_client_tiers(a);

  elsif a.category = 'sections.policy_set' then
    perform institution.apply_section_policy(a);

  elsif a.category = 'product.net_worth_set' then
    perform institution.apply_net_worth_ranges(a);

  elsif a.category = 'benefit.delete' then
    update institution.benefit set is_active = false, updated_at = now()
     where id = (a.payload ->> 'benefit_id')::uuid and institution_id = a.institution_id;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Benefit not found'; end if;

  elsif a.category = 'workflow.change' then
    perform institution.apply_workflow_change(a);

  elsif split_part(a.category, '.', 1) = 'approval' then
    perform institution.apply_approval_change(a);

  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then
    perform institution.apply_integration_action(a);

  else
    perform institution._execute_action(p_action_id);
  end if;

  update governance.action
     set execution_status = 'executed', executed_at = now(), updated_at = now()
   where id = p_action_id;
end
$function$;
CREATE OR REPLACE FUNCTION governance.describe_change(p_category text, p_institution uuid, p_payload jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
declare
  p jsonb := coalesce(p_payload, '{}'::jsonb);
  m institution.member%rowtype;
  g institution."group"%rowtype;
  b institution.benefit%rowtype;
  v_label text;
  v_before jsonb;
  v_rows jsonb := '[]'::jsonb;
  k text; v text; ov text;
  added text; removed text;
  fld_names constant jsonb := '{"full_name":"Name","email":"Email","member_role":"Role"}';
  ben_names constant jsonb := '{"title":"Title","cat_id":"Category","product_id":"Product","description":"Description",
    "value_display":"Value shown","value_amount":"Amount","value_unit":"Unit","is_guaranteed":"Guaranteed",
    "conditions":"Conditions","valid_from":"Valid from","valid_until":"Valid until","is_active":"Active"}';
  ben_keys constant text[] := array['title','cat_id','product_id','description','value_display','value_amount',
    'value_unit','is_guaranteed','conditions','valid_from','valid_until','is_active'];
  n int;
begin
  if p_category in ('user.update','user.assign_group','user.deactivate','user.reactivate','user.reset_password') then
    select * into m from institution.member where id = (p->>'member_id')::uuid and institution_id = p_institution;
    if not found then raise exception 'member not found'; end if;
    v_label := coalesce(nullif(m.full_name, ''), m.email);
  end if;

  case p_category
  when 'user.create' then
    v_label := coalesce(nullif(btrim(concat_ws(' ', p->>'first_name', p->>'last_name')), ''), p->>'email');
    v_rows := jsonb_build_array(
      governance._row('Name', null, btrim(concat_ws(' ', p->>'first_name', p->>'last_name'))),
      governance._row('Email', null, p->>'email'),
      governance._row('Username', null, p->>'username'),
      governance._row('Role', null, p->>'member_role'),
      governance._row('Group', null, governance._group_label(p->>'custom_group_id')));

  when 'user.update' then
    k := p->>'field';
    ov := case k when 'full_name' then m.full_name when 'email' then m.email when 'member_role' then m.member_role end;
    v_before := jsonb_build_object(k, ov);
    v_rows := jsonb_build_array(governance._row(coalesce(fld_names->>k, k), ov, p->>'value'));

  when 'user.assign_group' then
    v_before := jsonb_build_object('custom_group_id', m.custom_group_id, 'member_role', m.member_role);
    v_rows := jsonb_build_array(
      governance._row('Group', governance._group_label(m.custom_group_id::text), governance._group_label(p->>'custom_group_id')),
      governance._row('Role', m.member_role, coalesce(p->>'member_role', m.member_role)));

  when 'user.deactivate', 'user.reactivate' then
    v_before := jsonb_build_object('active', m.active);
    v_rows := jsonb_build_array(governance._row('Access',
      case when m.active then 'Active' else 'Deactivated' end,
      case when p_category = 'user.reactivate' then 'Active' else 'Deactivated: can no longer sign in' end));

  when 'user.reset_password' then
    v_before := jsonb_build_object('active', m.active, 'email', m.email);
    v_rows := jsonb_build_array(
      governance._row('Password', 'Current password', 'New temporary password, shown once to the approver'),
      governance._row('Email', m.email, m.email));

  when 'group.create' then
    v_label := p->>'label';
    v_rows := jsonb_build_array(
      governance._row('Name', null, p->>'label'),
      governance._row('Description', null, nullif(p->>'description', '')),
      governance._row('Access', null, governance._modules(p->'module_permissions')),
      governance._row('Products', null, governance._products(p->'product_scope')));

  when 'group.update_modules', 'group.delete' then
    select * into g from institution."group" where id = (p->>'group_id')::uuid and institution_id = p_institution;
    if not found then raise exception 'group not found'; end if;
    v_label := g.label;
    v_before := jsonb_build_object('module_permissions', (select coalesce(jsonb_agg(x order by x), '[]') from unnest(g.module_permissions) x),
                                 'product_scope', to_jsonb(g.product_scope));
    if p_category = 'group.delete' then
      select count(*) into n from institution.member where custom_group_id = g.id;
      v_rows := jsonb_build_array(
        governance._row('Group', g.label, 'Deleted'),
        governance._row('Members in it', n::text, case when n > 0 then n::text || ' (must be moved first)' else '0' end),
        governance._row('Access it gave', governance._modules(v_before->'module_permissions'), null));
    else
      select string_agg(governance._module_label(x), ', ' order by governance._module_label(x)) into added
        from jsonb_array_elements_text(coalesce(p->'module_permissions', '[]')) x
       where not (x = any (coalesce(g.module_permissions, '{}')));
      select string_agg(governance._module_label(x), ', ' order by governance._module_label(x)) into removed
        from unnest(coalesce(g.module_permissions, '{}')) x
       where not (coalesce(p->'module_permissions', '[]') ? x);
      v_rows := jsonb_build_array(governance._row('Access', governance._modules(v_before->'module_permissions'), governance._modules(p->'module_permissions')));
      if added is not null then v_rows := v_rows || governance._row('Access added', null, added); end if;
      if removed is not null then v_rows := v_rows || governance._row('Access removed', removed, null); end if;
      if p ? 'product_scope' then
        v_rows := v_rows || governance._row('Products', governance._products(to_jsonb(g.product_scope)), governance._products(p->'product_scope'));
      end if;
    end if;

  when 'benefit.create' then
    v_label := p->>'title';
    v_rows := jsonb_build_array(
      governance._row('Title', null, p->>'title'),
      governance._row('Category', null, (select c.label from institution.benefit_cat c where c.id::text = p->>'cat_id')),
      governance._row('Product', null, coalesce((select pr.label from catalog.product pr where pr.id::text = p->>'product_id'), 'All products')),
      governance._row('Value shown', null, nullif(p->>'value_display', '')),
      governance._row('Amount', null, nullif(concat_ws(' ', p->>'value_amount', p->>'value_unit'), '')),
      governance._row('Guaranteed', null, case when (p->>'is_guaranteed')::boolean then 'Yes' else 'No' end),
      governance._row('Valid', null, concat_ws(' to ', coalesce(p->>'valid_from', 'now'), coalesce(p->>'valid_until', 'no end date'))),
      governance._row('Conditions', null, nullif(p->>'conditions', '')),
      governance._row('Description', null, nullif(p->>'description', '')));

  when 'benefit.update', 'benefit.delete' then
    select * into b from institution.benefit where id = (p->>'benefit_id')::uuid and institution_id = p_institution;
    if not found then raise exception 'benefit not found'; end if;
    v_label := b.title;
    v_before := (select jsonb_object_agg(key, value) from jsonb_each(to_jsonb(b)) where key = any (ben_keys));
    if p_category = 'benefit.delete' then
      v_rows := jsonb_build_array(governance._row('Benefit', b.title, 'Removed: no longer offered with new bids'));
    else
      foreach k in array ben_keys loop
        continue when not (p ? k);
        ov := v_before->>k; v := p->>k;
        continue when ov is not distinct from v;
        if k = 'cat_id' then
          ov := (select c.label from institution.benefit_cat c where c.id::text = ov);
          v  := (select c.label from institution.benefit_cat c where c.id::text = v);
        elsif k = 'product_id' then
          ov := coalesce((select pr.label from catalog.product pr where pr.id::text = ov), 'All products');
          v  := coalesce((select pr.label from catalog.product pr where pr.id::text = v), 'All products');
        elsif k in ('is_guaranteed', 'is_active') then
          ov := case when ov::boolean then 'Yes' else 'No' end; v := case when v::boolean then 'Yes' else 'No' end;
        end if;
        v_rows := v_rows || governance._row(ben_names->>k, ov, v);
      end loop;
      if jsonb_array_length(v_rows) = 0 then v_rows := jsonb_build_array(governance._row('Changes', null, 'No field changes')); end if;
    end if;

  when 'bid.submit', 'bid.improve' then
    v_before := governance.describe_bid(p_institution, split_part(p_category, '.', 2), p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'api_key.create', 'webhook.create', 'webhook.update' then
    v_before := governance.describe_integration(p_category, p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'bid.withdraw' then
    select jsonb_build_object('status', bd.status, 'rate', bd.rate, 'amount_offered', bd.amount_offered, 'term_months', bd.term_months)
      into v_before from marketplace.bid bd where bd.id = (p->>'bid_id')::uuid and bd.institution_id = p_institution;
    if v_before is null then raise exception 'bid not found'; end if;
    v_label := 'Offer on request ' || (select left(bd.request_id::text, 8) from marketplace.bid bd where bd.id = (p->>'bid_id')::uuid);
    v_rows := jsonb_build_array(
      governance._row('Offer', format('%s at %s%% for %s months (%s)', (select rq.currency || ' ' || to_char((v_before->>'amount_offered')::numeric, 'FM999,999,999,990.00')
                         from marketplace.bid bd join marketplace.request rq on rq.id = bd.request_id where bd.id = (p->>'bid_id')::uuid),
                       to_char((v_before->>'rate')::numeric * 100, 'FM990.00'), v_before->>'term_months', v_before->>'status'),
                      'Withdrawn: the client no longer sees it'),
      governance._row('Reason', null, p->>'reason'));

  when 'product.client_tiers_set' then
    v_before := governance.describe_client_tiers(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'sections.policy_set' then
    v_before := governance.describe_sections(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'product.net_worth_set' then
    v_before := governance.describe_net_worth(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'sla.client_contact' then
    v_label := 'Client contact time';
    select jsonb_build_object('days', i.client_contact_days) into v_before
      from institution.institution i where i.id = p_institution;
    v_rows := jsonb_build_array(governance._row('Clients are told',
      institution.contact_time_text((v_before ->> 'days')::int), institution.contact_time_text((p ->> 'days')::int)));

  when 'approval.rule_add', 'approval.member_add', 'approval.member_end', 'approval.cover_add' then
    v_before := governance.describe_approval_change(p_category, p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'workflow.change' then
    v_before := governance.describe_workflow_change(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'four_eyes.disable' then
    n := 0;
    for k in select unnest(governance.four_eyes_targets(p)) loop
      select c.label into v from governance.four_eyes_catalog c where c.category = k;
      v_rows := v_rows || governance._row('Second approval for "' || coalesce(v, k) || '"',
        case when governance.four_eyes_required(p_institution, k) then 'On' else 'Off' end,
        'Off: one person can do it alone');
      v_label := coalesce(v, k);
      n := n + 1;
    end loop;
    v_before := jsonb_build_object('categories', to_jsonb(governance.four_eyes_targets(p)));
    v_label := case when n = 1 then 'Control: ' || v_label
                    else 'Controls: ' || n || ' switched off together' end;

  else
    for k, v in select key, value #>> '{}' from jsonb_each(p) where jsonb_typeof(value) in ('string','number','boolean') loop
      continue when k in ('institution_id', 'submitted_via');
      v_rows := v_rows || governance._row(initcap(replace(k, '_', ' ')), null, v);
    end loop;
  end case;

  select coalesce(jsonb_agg(r), '[]') into v_rows from jsonb_array_elements(v_rows) r
   where coalesce(r->>'before', r->>'after') is not null;
  return jsonb_build_object('label', v_label, 'before', v_before, 'rows', v_rows, 'described', true);
exception when others then
  select coalesce(jsonb_agg(governance._row(initcap(replace(key, '_', ' ')), null, value #>> '{}')), '[]') into v_rows
    from jsonb_each(p) where jsonb_typeof(value) in ('string','number','boolean') and key not in ('institution_id','submitted_via');
  return jsonb_build_object('label', null, 'before', null, 'rows', v_rows, 'described', false, 'error', sqlerrm);
end $function$;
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
  if not ('pipeline' = any (institution.licensed_modules(p_institution_id))) then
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
         now() + make_interval(hours => (sum(s.sla_hours) over (order by s.position))::int)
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
$function$;
CREATE OR REPLACE FUNCTION marketplace.on_facility_approval_resolved()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'marketplace', 'institution', 'public', 'pg_temp'
AS $function$
DECLARE
  s        marketplace.pipeline_stage_instance%ROWTYPE;
  d        marketplace.loan_pipeline%ROWTYPE;
  v_next   uuid;
  v_reason text;
  v_esc    uuid;
  v_new    uuid;
BEGIN
  SELECT * INTO s FROM marketplace.pipeline_stage_instance
   WHERE approval_instance_id = NEW.id FOR UPDATE;
  IF NOT FOUND THEN RETURN NEW; END IF;
  SELECT * INTO d FROM marketplace.loan_pipeline WHERE id = s.pipeline_id FOR UPDATE;
  -- Deal already closed (e.g. declined while in approval), or stage moved on.
  IF d.status <> 'active' OR s.status <> 'awaiting_approval' THEN RETURN NEW; END IF;

  IF NEW.status = 'approved' THEN
    UPDATE marketplace.pipeline_stage_instance
       SET status = 'completed', approved_at = now(), completed_at = now(), updated_at = now()
     WHERE id = s.id;
    SELECT id INTO v_next FROM marketplace.pipeline_stage_instance
     WHERE pipeline_id = s.pipeline_id AND position > s.position AND status = 'pending'
     ORDER BY position LIMIT 1;
    IF v_next IS NOT NULL THEN
      UPDATE marketplace.pipeline_stage_instance
         SET status = 'active', started_at = now(), updated_at = now() WHERE id = v_next;
      UPDATE marketplace.loan_pipeline SET current_stage_id = v_next, updated_at = now() WHERE id = d.id;
    ELSE
      PERFORM marketplace.finish_deal(d.id);
    END IF;
    INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
    VALUES (d.institution_id, 'pipeline_approved', 'Credit approval granted',
            'The facility was approved and the deal moved to its next stage.',
            '/deals/' || d.id, jsonb_build_object('pipeline_id', d.id, 'approval_instance_id', NEW.id));

  ELSIF NEW.status = 'rejected' THEN
    SELECT a.comment INTO v_reason
      FROM institution.approval_action a
      JOIN institution.approval_stage_instance si ON si.id = a.stage_instance_id
     WHERE si.instance_id = NEW.id AND a.action = 'reject'
     ORDER BY a.created_at DESC LIMIT 1;
    UPDATE marketplace.pipeline_stage_instance
       SET status = 'blocked', rejection_reason = v_reason, updated_at = now() WHERE id = s.id;
    UPDATE marketplace.pipeline_stage_instance
       SET status = 'skipped', updated_at = now()
     WHERE pipeline_id = d.id AND status = 'pending';
    UPDATE marketplace.loan_pipeline
       SET status = 'declined', closed_reason = COALESCE(v_reason, 'Credit approval rejected.'),
           closed_at = now(), updated_at = now()
     WHERE id = d.id;
    INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
    VALUES (d.institution_id, 'deal_closed', 'Credit approval rejected',
            'The facility was rejected and the deal is declined.',
            '/deals/' || d.id, jsonb_build_object('pipeline_id', d.id, 'approval_instance_id', NEW.id));

  ELSIF NEW.status = 'escalated' THEN
    SELECT sd.escalate_to_template_id INTO v_esc
      FROM institution.approval_stage_instance si
      JOIN institution.approval_stage_def sd ON sd.id = si.stage_def_id
     WHERE si.instance_id = NEW.id AND si.status = 'expired'
     ORDER BY si.seq DESC LIMIT 1;
    IF v_esc IS NOT NULL THEN
      v_new := institution.approvals_route(NEW.institution_id, 'facility', NEW.entity_id,
                 NEW.entity_maker_id, NEW.entity_snapshot, v_esc, NEW.doa_rule_id);
      UPDATE marketplace.pipeline_stage_instance
         SET approval_instance_id = v_new, updated_at = now() WHERE id = s.id;
      INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
      VALUES (d.institution_id, 'approval_needed', 'Credit approval escalated',
              'The approval passed its deadline and was escalated.',
              '/deals/' || d.id, jsonb_build_object('pipeline_id', d.id, 'approval_instance_id', v_new));
    ELSE
      UPDATE marketplace.pipeline_stage_instance
         SET status = 'active', updated_at = now() WHERE id = s.id;
    END IF;

  ELSE  -- expired, withdrawn: back to the officer to resubmit
    UPDATE marketplace.pipeline_stage_instance
       SET status = 'active', updated_at = now() WHERE id = s.id;
    INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
    VALUES (d.institution_id, 'approval_needed',
            CASE NEW.status WHEN 'expired' THEN 'Credit approval expired' ELSE 'Credit approval withdrawn' END,
            'Resubmit the facility for credit approval from the deal.',
            '/deals/' || d.id, jsonb_build_object('pipeline_id', d.id, 'approval_instance_id', NEW.id));
  END IF;
  RETURN NEW;
END $function$;
CREATE OR REPLACE FUNCTION marketplace.record_credit_decision(p_pipeline_id uuid, p_institution_id uuid, p_outcome text, p_conditions jsonb, p_reason text, p_reference text, p_decided_at timestamp with time zone, p_source text, p_actor uuid, p_api_key uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path TO 'marketplace', 'institution', 'public', 'pg_temp'
AS $function$
DECLARE
  d       marketplace.loan_pipeline%ROWTYPE;
  s       record;
  v_next  uuid;
  v_id    uuid;
  v_conds jsonb := COALESCE(p_conditions, '[]'::jsonb);
  v_deal  text  := 'active';
  v_open  integer := 0;
BEGIN
  IF p_source NOT IN ('portal', 'api') THEN RAISE EXCEPTION 'CREDIT_SOURCE_INVALID'; END IF;
  IF p_outcome NOT IN ('approved', 'approved_with_conditions', 'referred_back', 'declined') THEN
    RAISE EXCEPTION 'CREDIT_OUTCOME_INVALID';
  END IF;
  IF p_reference IS NULL OR char_length(btrim(p_reference)) NOT BETWEEN 1 AND 64 THEN
    RAISE EXCEPTION 'CREDIT_REFERENCE_INVALID';
  END IF;
  IF jsonb_typeof(v_conds) <> 'array' THEN RAISE EXCEPTION 'CREDIT_CONDITIONS_INVALID'; END IF;
  IF p_outcome = 'approved_with_conditions' AND jsonb_array_length(v_conds) = 0 THEN
    RAISE EXCEPTION 'CREDIT_CONDITIONS_REQUIRED';
  END IF;
  IF p_outcome <> 'approved_with_conditions' AND jsonb_array_length(v_conds) > 0 THEN
    RAISE EXCEPTION 'CREDIT_CONDITIONS_UNEXPECTED';
  END IF;
  IF p_outcome IN ('declined', 'referred_back')
     AND (p_reason IS NULL OR char_length(btrim(p_reason)) < 5) THEN
    RAISE EXCEPTION 'CREDIT_REASON_REQUIRED';
  END IF;
  IF p_decided_at IS NOT NULL AND p_decided_at > now() + interval '5 minutes' THEN
    RAISE EXCEPTION 'CREDIT_DATE_INVALID';
  END IF;

  SELECT * INTO d FROM marketplace.loan_pipeline
   WHERE id = p_pipeline_id AND institution_id = p_institution_id FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'CREDIT_DEAL_NOT_FOUND'; END IF;
  IF d.status <> 'active' THEN RAISE EXCEPTION 'CREDIT_DEAL_NOT_ACTIVE'; END IF;
  IF p_decided_at IS NOT NULL AND p_decided_at < d.created_at THEN
    RAISE EXCEPTION 'CREDIT_DATE_INVALID';
  END IF;

  SELECT psi.id, psi.position, psd.decision_source INTO s
    FROM marketplace.pipeline_stage_instance psi
    JOIN institution.pipeline_stage_def psd ON psd.id = psi.stage_def_id
   WHERE psi.pipeline_id = d.id AND psi.status = 'active' AND psd.approval_route
   ORDER BY psi.position LIMIT 1
   FOR UPDATE OF psi;
  IF NOT FOUND THEN RAISE EXCEPTION 'CREDIT_STAGE_NOT_ACTIVE'; END IF;
  IF s.decision_source <> 'external' THEN RAISE EXCEPTION 'CREDIT_STAGE_INTERNAL'; END IF;

  INSERT INTO marketplace.credit_decision
      (pipeline_id, institution_id, stage_instance_id, source, outcome, conditions,
       reason, external_reference, decided_at, recorded_by, api_key_id)
  VALUES (d.id, d.institution_id, s.id, p_source, p_outcome, v_conds,
          NULLIF(btrim(p_reason), ''), btrim(p_reference), COALESCE(p_decided_at, now()),
          p_actor, p_api_key)
  RETURNING id INTO v_id;

  IF p_outcome IN ('approved', 'approved_with_conditions') THEN
    UPDATE marketplace.pipeline_stage_instance
       SET status = 'completed', approved_at = now(), completed_at = now(),
           rejection_reason = NULL, updated_at = now()
     WHERE id = s.id;
    SELECT id INTO v_next FROM marketplace.pipeline_stage_instance
     WHERE pipeline_id = d.id AND position > s.position AND status = 'pending'
     ORDER BY position LIMIT 1;
    IF v_next IS NOT NULL THEN
      UPDATE marketplace.pipeline_stage_instance
         SET status = 'active', started_at = now(), updated_at = now() WHERE id = v_next;
      UPDATE marketplace.loan_pipeline SET current_stage_id = v_next, updated_at = now()
       WHERE id = d.id;
    END IF;
    v_open := marketplace.hold_for_conditions(v_id);
    IF marketplace.finish_deal(d.id) THEN v_deal := 'completed'; END IF;
    INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
    VALUES (d.institution_id, 'pipeline_approved',
            CASE p_outcome WHEN 'approved' THEN 'Credit approved'
                           ELSE 'Credit approved with conditions' END,
            'Credit reference ' || btrim(p_reference) || '.'
              || CASE WHEN v_open > 0 THEN ' Conditions to clear before payout: ' || v_open || '.' ELSE '' END,
            '/deals/' || d.id, jsonb_build_object('pipeline_id', d.id, 'credit_decision_id', v_id));

  ELSIF p_outcome = 'referred_back' THEN
    UPDATE marketplace.pipeline_stage_instance
       SET rejection_reason = btrim(p_reason), updated_at = now() WHERE id = s.id;
    INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
    VALUES (d.institution_id, 'approval_needed', 'Credit referred back', btrim(p_reason),
            '/deals/' || d.id, jsonb_build_object('pipeline_id', d.id, 'credit_decision_id', v_id));

  ELSE
    UPDATE marketplace.pipeline_stage_instance
       SET status = 'blocked', rejection_reason = btrim(p_reason), updated_at = now()
     WHERE id = s.id;
    UPDATE marketplace.pipeline_stage_instance
       SET status = 'skipped', updated_at = now()
     WHERE pipeline_id = d.id AND status = 'pending';
    UPDATE marketplace.loan_pipeline
       SET status = 'declined', closed_reason = btrim(p_reason), closed_at = now(),
           closed_by = p_actor, updated_at = now()
     WHERE id = d.id;
    v_deal := 'declined';
    INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
    VALUES (d.institution_id, 'deal_closed', 'Credit declined', btrim(p_reason),
            '/deals/' || d.id, jsonb_build_object('pipeline_id', d.id, 'credit_decision_id', v_id));
  END IF;

  RETURN jsonb_build_object(
    'id', v_id, 'pipeline_id', d.id, 'stage_id', s.id, 'outcome', p_outcome,
    'conditions', v_conds, 'reason', NULLIF(btrim(p_reason), ''),
    'external_reference', btrim(p_reference),
    'decided_at', COALESCE(p_decided_at, now()), 'source', p_source,
    'deal_status', v_deal, 'next_stage_id', v_next);
END $function$;
CREATE OR REPLACE FUNCTION integration.build_deal_progress_payload(p_pipeline_id uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog', 'integration'
AS $function$
  SELECT jsonb_build_object(
    'pipeline_id', lp.id, 'request_id', lp.request_id, 'bid_id', lp.bid_id,
    'status', lp.status::text,
    'deal', jsonb_build_object('amount', lp.deal_amount, 'rate', lp.deal_rate, 'term_months', lp.deal_term_months),
    'started_at', lp.started_at, 'completed_at', lp.completed_at, 'updated_at', now(),
    'stages', coalesce((
      SELECT jsonb_agg(jsonb_build_object(
          'position', row_number, 'label', label, 'status', status,
          'started_at', started_at, 'completed_at', completed_at, 'due_at', sla_due_at) ORDER BY row_number)
        FROM (SELECT row_number() OVER (ORDER BY psi.position) AS row_number,
                     coalesce(nullif(psd.borrower_label, ''), psd.label) AS label,
                     psi.status::text AS status, psi.started_at, psi.completed_at, psi.sla_due_at
                FROM marketplace.pipeline_stage_instance psi
                JOIN institution.pipeline_stage_def psd ON psd.id = psi.stage_def_id
               WHERE psi.pipeline_id = lp.id AND psd.borrower_visible) v), '[]'::jsonb))
  FROM marketplace.loan_pipeline lp
  WHERE lp.id = p_pipeline_id AND lp.bid_id IS NOT NULL;
$function$;
CREATE OR REPLACE FUNCTION integration.build_deal_documents_payload(p_pipeline_id uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog', 'integration'
AS $function$
  SELECT jsonb_build_object(
    'pipeline_id', lp.id, 'request_id', lp.request_id, 'bid_id', lp.bid_id, 'updated_at', now(),
    'documents', coalesce((
      SELECT jsonb_agg(jsonb_build_object(
          'requirement_id', r.id, 'name', r.name, 'description', r.description,
          'provided_by', r.provided_by, 'mandatory', r.mandatory, 'stage_label', sd.label,
          'status', dd.status,
          'review_note', CASE WHEN dd.status IN ('rejected','waived') THEN dd.review_note END,
          'document_type', r.document_type, 'max_age_days', r.max_age_days)
        ORDER BY r.position, r.name)
        FROM marketplace.deal_document dd
        JOIN institution.doc_requirement r ON r.id = dd.requirement_id
        LEFT JOIN institution.pipeline_stage_def sd ON sd.id = r.stage_def_id
       WHERE dd.pipeline_id = lp.id AND r.credit_decision_id IS NULL), '[]'::jsonb))
  FROM marketplace.loan_pipeline lp
  WHERE lp.id = p_pipeline_id AND lp.bid_id IS NOT NULL;
$function$;
CREATE OR REPLACE FUNCTION private.esign_create_envelope(p_institution_id uuid, p_entity_type text, p_entity_id uuid, p_approval_instance uuid, p_title text, p_document_path text, p_document_sha256 text, p_expires_at timestamp with time zone, p_created_by uuid, p_signers jsonb)
 RETURNS uuid
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'institution', 'public'
AS $function$
DECLARE v_env uuid; s jsonb; v_decision uuid;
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
    PERFORM 1 FROM approval_instance
     WHERE id = p_approval_instance AND institution_id = p_institution_id
       AND status = 'approved';
    IF NOT FOUND THEN RAISE EXCEPTION 'ESIGN_APPROVAL_NOT_GRANTED'; END IF;
  END IF;

  INSERT INTO esign_envelope
    (institution_id, entity_type, entity_id, approval_instance_id, title,
     document_path, document_sha256, expires_at, created_by, credit_decision_id)
  VALUES (p_institution_id, p_entity_type, p_entity_id, p_approval_instance, p_title,
          p_document_path, p_document_sha256, p_expires_at, p_created_by, v_decision)
  RETURNING id INTO v_env;

  FOR s IN SELECT * FROM jsonb_array_elements(p_signers) LOOP
    INSERT INTO esign_signer
      (envelope_id, party, sign_order, display_name, email, user_ref, token_sha256)
    VALUES (v_env, s->>'party', (s->>'sign_order')::int, s->>'display_name',
            s->>'email', NULLIF(s->>'user_ref','')::uuid, s->>'token_sha256');
  END LOOP;

  PERFORM institution.esign_append_event(v_env, NULL, 'created',
    jsonb_build_object('document_sha256', p_document_sha256));
  RETURN v_env;
END $function$;
CREATE OR REPLACE FUNCTION institution.member_sees_request(p_member uuid, p_request uuid)
 RETURNS boolean
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE m record; pol jsonb; at_ marketplace.request_section%rowtype; s jsonb; v_key text; deal uuid;
BEGIN
  IF p_request IS NULL THEN RETURN NULL; END IF;
  SELECT x.institution_id, x.auth_user_id, (x.is_primary_admin OR coalesce(g.slug, '') = 'institution_admin') AS is_admin INTO m
    FROM institution.member x LEFT JOIN institution.system_group g ON g.id = x.group_id WHERE x.id = p_member;
  IF NOT FOUND THEN RETURN false; END IF;
  pol := institution.live_section_policy(m.institution_id);
  IF pol IS NULL OR (m.is_admin AND (pol ->> 'admins')::boolean) THEN RETURN true; END IF;
  SELECT * INTO at_ FROM marketplace.request_section x WHERE x.institution_id = m.institution_id AND x.request_id = p_request;
  -- Not sorted: from before, or in the second before it is. Without the add-on nothing is sorted, so the list is shared.
  IF NOT FOUND AND NOT institution.sections_on(m.institution_id) THEN RETURN true; END IF;
  v_key := coalesce(at_.section_key, pol ->> 'default');
  s := institution.section_of(pol, v_key);
  IF at_.owner_id = p_member THEN RETURN true; END IF;
  IF institution.in_section(s, p_member) AND (s ->> 'see' = 'section' OR (s -> 'heads') ? p_member::text OR at_.owner_id IS NULL) THEN RETURN true; END IF;
  IF pol ->> 'others' = 'all' OR (pol ->> 'others' = 'default' AND v_key = pol ->> 'default') THEN
    IF NOT EXISTS (SELECT 1 FROM jsonb_array_elements(pol -> 'sections') x WHERE institution.in_section(x, p_member)) THEN RETURN true; END IF;
  END IF;
  SELECT l.id INTO deal FROM marketplace.loan_pipeline l WHERE l.request_id = p_request AND l.institution_id = m.institution_id LIMIT 1;
  IF deal IS NULL THEN RETURN false; END IF;
  -- Whoever must act on a deal sees it: asked to do something on it, or to decide on its credit.
  RETURN pol ->> 'deals' = 'all'
      OR EXISTS (SELECT 1 FROM marketplace.deal_task k WHERE k.pipeline_id = deal AND p_member IN (k.assignee_id, k.asked_by))
      OR EXISTS (SELECT 1 FROM institution.approval_instance i WHERE i.entity_id = deal AND i.institution_id = m.institution_id AND institution.decides_on(i.id, p_member));
END $function$;
CREATE OR REPLACE FUNCTION institution.no_section_walls()
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT coalesce((SELECT p.policy IS NULL OR (c.is_admin AND (p.policy ->> 'admins')::boolean)
                     FROM institution.current_member_ctx_v2() c LEFT JOIN institution.section_policy p ON p.institution_id = c.institution_id AND p.is_live), true)
$function$;
CREATE OR REPLACE FUNCTION institution.my_other_requests()
 RETURNS SETOF uuid
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE me record; pol jsonb;
BEGIN
  SELECT * INTO me FROM institution.current_member_ctx_v2();
  pol := institution.live_section_policy(me.institution_id);
  -- Not sorted yet, or from before.
  IF NOT institution.sections_on(me.institution_id) OR pol ->> 'default' = ANY (institution.my_sections(false)) THEN
    RETURN QUERY SELECT r.id FROM marketplace.request r
      WHERE (r.status IN ('open', 'bidding') OR EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = r.id AND b.institution_id = me.institution_id))
        AND NOT EXISTS (SELECT 1 FROM marketplace.request_section q WHERE q.request_id = r.id AND q.institution_id = me.institution_id);
  END IF;
  -- Deals: everyone's, or those I must act on.
  IF pol ->> 'deals' = 'all' THEN
    RETURN QUERY SELECT l.request_id FROM marketplace.loan_pipeline l WHERE l.institution_id = me.institution_id;
  ELSE
    RETURN QUERY SELECT l.request_id FROM marketplace.deal_task k JOIN marketplace.loan_pipeline l ON l.id = k.pipeline_id
                  WHERE l.institution_id = me.institution_id AND me.member_id IN (k.assignee_id, k.asked_by);
    RETURN QUERY SELECT l.request_id FROM institution.approval_instance i JOIN marketplace.loan_pipeline l ON l.id = i.entity_id AND l.institution_id = i.institution_id
                  WHERE i.institution_id = me.institution_id AND institution.decides_on(i.id, me.member_id);
  END IF;
END $function$;
CREATE OR REPLACE FUNCTION institution.set_member_away(p_member uuid, p_away boolean, p_until date DEFAULT NULL::date, p_pass_on boolean DEFAULT false)
 RETURNS integer
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE me record; pol jsonb; r record; n integer := 0;
BEGIN
  SELECT * INTO me FROM institution.current_member_ctx_v2();
  pol := institution.live_section_policy(me.institution_id);
  IF me.member_id IS NULL OR pol IS NULL OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(pol -> 'sections') s WHERE institution.in_section(s, p_member)) THEN RAISE EXCEPTION 'SECTION_NOT_FOUND'; END IF;
  IF p_member <> me.member_id AND NOT me.is_admin AND NOT EXISTS (
       SELECT 1 FROM jsonb_array_elements(pol -> 'sections') s WHERE (s -> 'heads') ? me.member_id::text AND institution.in_section(s, p_member)) THEN
    RAISE EXCEPTION 'SECTION_REFUSED: Only they, their head of section or an administrator can say so.'; END IF;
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
  END IF;
  RETURN n;
END $function$;
CREATE OR REPLACE FUNCTION marketplace.advance_pipeline_stage(p_pipeline_id uuid, p_stage_inst_id uuid, p_actor_id uuid, p_notes text DEFAULT NULL::text, p_is_approval boolean DEFAULT false)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'marketplace', 'institution', 'public'
AS $function$
DECLARE
  v_pipeline  record;
  v_stage     record;
  v_def       record;
  v_next_id   uuid;
  v_result    jsonb;
BEGIN
  SELECT * INTO v_pipeline FROM marketplace.loan_pipeline WHERE id = p_pipeline_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'Pipeline % not found', p_pipeline_id; END IF;
  IF v_pipeline.status <> 'active' THEN
    RAISE EXCEPTION 'Pipeline % is not active (status: %)', p_pipeline_id, v_pipeline.status;
  END IF;

  SELECT si.*, sd.requires_maker_checker, sd.stage_key, sd.sla_hours, sd.label
  INTO v_stage
  FROM marketplace.pipeline_stage_instance si
  JOIN institution.pipeline_stage_def       sd ON sd.id = si.stage_def_id
  WHERE si.id = p_stage_inst_id AND si.pipeline_id = p_pipeline_id;

  IF NOT FOUND THEN RAISE EXCEPTION 'Stage instance % not found', p_stage_inst_id; END IF;

  -- ── Maker-checker path ────────────────────────────────────────────────────
  IF v_stage.requires_maker_checker THEN
    IF NOT p_is_approval THEN
      -- Maker submits for approval
      IF v_stage.status NOT IN ('active', 'awaiting_approval') THEN
        RAISE EXCEPTION 'Stage is % — cannot submit', v_stage.status;
      END IF;
      UPDATE marketplace.pipeline_stage_instance
      SET    status       = 'awaiting_approval',
             submitted_by = p_actor_id,
             submitted_at = now(),
             notes        = COALESCE(p_notes, notes),
             updated_at   = now()
      WHERE  id = p_stage_inst_id;

      RETURN jsonb_build_object('status', 'awaiting_approval', 'stage_id', p_stage_inst_id);
    ELSE
      -- Checker approves
      IF v_stage.status <> 'awaiting_approval' THEN
        RAISE EXCEPTION 'Stage must be awaiting_approval to approve (is: %)', v_stage.status;
      END IF;
      IF v_stage.submitted_by = p_actor_id THEN
        RAISE EXCEPTION 'Maker and checker cannot be the same person';
      END IF;
      UPDATE marketplace.pipeline_stage_instance
      SET    status      = 'completed',
             approved_by = p_actor_id,
             approved_at = now(),
             completed_at= now(),
             updated_at  = now()
      WHERE  id = p_stage_inst_id;
    END IF;

  ELSE
    -- ── Standard (no maker-checker) ────────────────────────────────────────
    IF v_stage.status <> 'active' THEN
      RAISE EXCEPTION 'Stage is % — cannot advance', v_stage.status;
    END IF;
    UPDATE marketplace.pipeline_stage_instance
    SET    status        = 'completed',
           submitted_by  = p_actor_id,
           submitted_at  = now(),
           completed_at  = now(),
           notes         = COALESCE(p_notes, notes),
           updated_at    = now()
    WHERE  id = p_stage_inst_id;
  END IF;

  -- ── Activate the next stage (or complete the pipeline) ────────────────────
  SELECT id INTO v_next_id
  FROM marketplace.pipeline_stage_instance
  WHERE pipeline_id = p_pipeline_id
    AND position    = v_stage.position + 1
    AND status      = 'pending';

  IF v_next_id IS NOT NULL THEN
    UPDATE marketplace.pipeline_stage_instance
    SET    status     = 'active',
           started_at = now(),
           updated_at = now()
    WHERE  id = v_next_id;

    UPDATE marketplace.loan_pipeline
    SET    current_stage_id = v_next_id, updated_at = now()
    WHERE  id = p_pipeline_id;

    v_result := jsonb_build_object('status', 'advanced', 'next_stage_id', v_next_id);
  ELSE
    -- All stages done — pipeline complete
    UPDATE marketplace.loan_pipeline
    SET    status       = 'completed',
           completed_at = now(),
           updated_at   = now()
    WHERE  id = p_pipeline_id;

    -- Fire commission event if disbursement stage
    IF v_stage.stage_key = 'disbursement' THEN
      INSERT INTO billing.commission_event (
        pipeline_id, request_id, institution_id, deal_amount
      )
      SELECT p_pipeline_id, v_pipeline.request_id,
             v_pipeline.institution_id, v_pipeline.deal_amount
      FROM marketplace.loan_pipeline WHERE id = p_pipeline_id
      ON CONFLICT (pipeline_id) DO NOTHING;
    END IF;

    v_result := jsonb_build_object('status', 'completed', 'pipeline_id', p_pipeline_id);
  END IF;

  RETURN v_result;
END;
$function$;
REVOKE ALL ON FUNCTION marketplace.advance_pipeline_stage(uuid, uuid, uuid, text, boolean) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.advance_pipeline_stage(uuid, uuid, uuid, text, boolean) TO portal_service, service_role;

DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('institution.live_departments', 'institution.department_of', 'institution.department_people', 'institution.in_department', 'institution.can_work_on', 'institution.is_away', 'institution.step_fields', 'marketplace.deal_facts', 'marketplace.not_needed', 'marketplace.holds_condition', 'marketplace.left_out', 'governance.condition_words', 'marketplace.step_note', 'marketplace.tell_step', 'marketplace.next_for_step', 'marketplace.settle_step', 'marketplace.move_on', 'marketplace.step_doer', 'marketplace.step_history', 'marketplace.step_work', 'marketplace.step_act', 'marketplace.send_back', 'marketplace.run_steps', 'institution.deals_are_theirs', 'institution.works_on_deal', 'institution.department_too_small', 'institution.departments_problem', 'governance.department_words', 'governance.describe_departments', 'institution.apply_departments', 'institution.steps_problem', 'governance.stage_facts', 'public.queue_step_email') LOOP
    EXECUTE format('DROP FUNCTION %s CASCADE', f);
  END LOOP;
END $$;
DELETE FROM governance.four_eyes_policy WHERE category = 'departments.policy_set';
DELETE FROM governance.four_eyes_bank_lock WHERE category = 'departments.policy_set';
DELETE FROM governance.four_eyes_catalog WHERE category = 'departments.policy_set';
DELETE FROM public.portal_notifications WHERE kind IN ('step_given', 'step_to_check', 'step_back', 'step_late');
DELETE FROM public.portal_email WHERE alert IN ('step_given', 'step_to_check', 'step_back', 'step_late');
ALTER TABLE public.portal_email DROP CONSTRAINT portal_email_alert_check;
ALTER TABLE public.portal_email ADD CONSTRAINT portal_email_alert_check CHECK (alert IN ('accepted', 'answer_due', 'answer_late', 'client_update', 'new_request', 'new_requests'));
ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind IN (
  'bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced', 'pipeline_approved', 'approval_needed',
  'compliance_expiring', 'system', 'deal_booked', 'deal_closed', 'booking_closed', 'client_message', 'task_assigned', 'task_done',
  'task_late', 'answer_due', 'client_update', 'request_given', 'request_late'));
DROP TABLE marketplace.step_event;
DROP TABLE institution.department_policy;
ALTER TABLE marketplace.credit_decision DROP COLUMN superseded_at;
ALTER TABLE marketplace.pipeline_stage_instance DROP COLUMN department_key, DROP COLUMN owner_id, DROP COLUMN owned_at, DROP COLUMN late_told_at, DROP COLUMN skipped_because;
DROP INDEX marketplace.pipeline_stage_instance_open_idx;
ALTER TABLE institution.pipeline_stage_def DROP COLUMN department_key, DROP COLUMN alongside, DROP COLUMN only_when;
UPDATE institution.system_group SET module_permissions = array_remove(module_permissions, 'inst:departments');
DELETE FROM entitlements.usage_event WHERE module_code = 'DEPARTMENTS';
DELETE FROM entitlements.institution_entitlement WHERE module_code = 'DEPARTMENTS';
DELETE FROM entitlements.module WHERE module_code = 'DEPARTMENTS';
DELETE FROM ops.schema_migration WHERE filename = '143_departments.sql';
