-- 126 — Changing a deal workflow takes two people, and leaves a record.
--
-- A workflow decides which documents a deal needs, who signs each stage off and whether credit is
-- decided at all. One administrator could change any of it alone, one click at a time, with no
-- trace: remove the credit decision, or stop asking for a second person before a payout.
--
-- 1. The whole workflow (its stages and documents) is now saved as one request, workflow.change,
--    like every other sensitive change (governance.action). A second administrator approves it,
--    unless the bank switched that control off in Setup > Controls. The request keeps the workflow
--    as it was and as it became.
-- 2. Rules that lived in the API, or nowhere, are checked here, when it is asked and again when it
--    is approved: one workflow in use per product, no stage removed that deals went through.
-- 3. Bank sessions no longer write the two workflow tables directly (doc_requirement already).
--
-- Apply before the API that uses it. The API in use today writes these tables as portal_service,
-- so nothing changes for anybody until then.

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '126: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

INSERT INTO governance.four_eyes_catalog
  (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES ('workflow.change', 'Change a deal workflow', 'Setup › Workflows', true, false, NULL, 'inst:settings', 66);

-- ── The workflow as one value ────────────────────────────────────────────────

-- The shape a request carries, so the two compare field by field. A credit approval's own
-- conditions (db/122) belong to one deal and are left out.
CREATE FUNCTION institution.workflow_snapshot(p_template uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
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
$$;

-- What an administrator edited must still be what is there.
CREATE FUNCTION institution.workflow_version(p_template uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT md5(institution.workflow_snapshot(p_template)::text)
$$;

-- Every document of a workflow with the stage it belongs to.
CREATE FUNCTION institution.workflow_documents(w jsonb)
  RETURNS TABLE (id text, stage_id text, stage_label text, doc jsonb, n bigint)
LANGUAGE sql IMMUTABLE SET search_path TO '' AS $$
  SELECT d.value ->> 'id', s.value ->> 'id', s.value ->> 'label', d.value, s.ordinality * 100 + d.ordinality
    FROM jsonb_array_elements(w -> 'stages') WITH ORDINALITY s, jsonb_array_elements(s.value -> 'documents') WITH ORDINALITY d
  UNION ALL
  SELECT d.value ->> 'id', NULL, NULL, d.value, 100000 + d.ordinality
    FROM jsonb_array_elements(w -> 'documents') WITH ORDINALITY d
$$;

-- ── May it be made? ──────────────────────────────────────────────────────────

-- Why a change cannot be made, or NULL. Asked when it is requested and again when it is approved.
CREATE FUNCTION institution.workflow_change_problem(p_institution uuid, p jsonb) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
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
END $$;

-- ── What the second administrator reads ──────────────────────────────────────

-- What there is to know of a stage, one fact per item: a changed one shows only what differs.
CREATE FUNCTION governance._stage_facts(s jsonb) RETURNS text[]
LANGUAGE sql IMMUTABLE SET search_path TO '' AS $$
  SELECT array_remove(ARRAY[s ->> 'label',
    CASE WHEN h % 24 = 0 THEN (h / 24) || CASE h WHEN 24 THEN ' day' ELSE ' days' END
         ELSE h || CASE h WHEN 1 THEN ' hour' ELSE ' hours' END END,
    CASE WHEN (s ->> 'approval_route')::boolean THEN
           CASE s ->> 'decision_source' WHEN 'external' THEN 'credit decided in your credit system'
                                        ELSE 'credit decided by your approvers here' END
         WHEN (s ->> 'requires_maker_checker')::boolean THEN 'second person signs off'
         ELSE 'one person finishes it' END,
    CASE WHEN NOT (s ->> 'borrower_visible')::boolean THEN 'hidden from the client'
         ELSE 'client sees "' || coalesce(nullif(s ->> 'borrower_label', ''), s ->> 'label') || '"' END,
    nullif(s ->> 'description', '')], NULL)
  FROM (SELECT (s ->> 'sla_hours')::int AS h) x
$$;

CREATE FUNCTION governance._document_facts(d jsonb, p_stage text) RETURNS text[]
LANGUAGE sql IMMUTABLE SET search_path TO '' AS $$
  SELECT array_remove(ARRAY[d ->> 'name', coalesce('at ' || p_stage, 'for the whole deal'),
    CASE d ->> 'provided_by' WHEN 'borrower' THEN 'from the client' WHEN 'bank' THEN 'from the bank' ELSE 'from a third party' END,
    CASE WHEN (d ->> 'mandatory')::boolean THEN 'required' ELSE 'optional' END,
    'type ' || replace(d ->> 'document_type', '_', ' '),
    'no older than ' || (d ->> 'max_age_days') || ' days',
    nullif(d ->> 'description', '')], NULL)
$$;

-- The facts of one that the other does not have.
CREATE FUNCTION governance._only_in(p_these text[], p_others text[]) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO '' AS $$
  SELECT coalesce(string_agg(x, ' · ' ORDER BY n), 'Not set') FROM unnest(p_these) WITH ORDINALITY u(x, n) WHERE x <> ALL (p_others)
$$;

CREATE FUNCTION governance.describe_workflow_change(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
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
END $$;

-- ── Making it ────────────────────────────────────────────────────────────────

CREATE FUNCTION institution.apply_workflow_change(a governance.action) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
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
END $$;

-- ── Into the four-eyes flow ──────────────────────────────────────────────────

SELECT pg_temp.patch('governance.submit(text,text,uuid,jsonb,text,text)',
$a$  if p_category like 'four_eyes.%' then
$a$,
$b$  if p_category = 'workflow.change' then
    if not v_ctx.is_admin then
      raise exception 'WORKFLOW_REFUSED: Only an administrator can change a workflow.';
    end if;
    v_t := institution.workflow_change_problem(v_ctx.institution_id, p_payload);
    if v_t is null and exists (select 1 from governance.action a
                                where a.institution_id = v_ctx.institution_id and a.category = p_category
                                  and a.status = 'pending' and a.expires_at > now()
                                  and case when p_payload ->> 'template_id' is not null
                                           then a.payload ->> 'template_id' = p_payload ->> 'template_id'
                                           else a.payload ->> 'template_id' is null
                                                and a.payload ->> 'product_code' is not distinct from p_payload ->> 'product_code' end) then
      v_t := 'A change to this workflow is already waiting for another administrator.';
    end if;
    if v_t is not null then raise exception 'WORKFLOW_REFUSED: %', v_t; end if;
  end if;

  if p_category like 'four_eyes.%' then
$b$);

SELECT pg_temp.patch('governance.execute(uuid)',
$a$  elsif split_part(a.category, '.', 1) = 'approval' then
$a$,
$b$  elsif a.category = 'workflow.change' then
    perform institution.apply_workflow_change(a);

  elsif split_part(a.category, '.', 1) = 'approval' then
$b$);

SELECT pg_temp.patch('governance.describe_change(text,uuid,jsonb)',
$a$  when 'four_eyes.disable' then
$a$,
$b$  when 'workflow.change' then
    v_before := governance.describe_workflow_change(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'four_eyes.disable' then
$b$);

SELECT pg_temp.patch('institution.approve_action(uuid,text)',
  $a$in ('four_eyes', 'api_key', 'webhook', 'approval')$a$, $b$in ('four_eyes', 'api_key', 'webhook', 'approval', 'workflow')$b$);

REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON institution.pipeline_template, institution.pipeline_stage_def FROM authenticated;

REVOKE EXECUTE ON FUNCTION
  institution.workflow_snapshot(uuid), institution.workflow_version(uuid), institution.workflow_documents(jsonb),
  institution.workflow_change_problem(uuid, jsonb), governance._stage_facts(jsonb), governance._document_facts(jsonb, text),
  governance._only_in(text[], text[]),
  governance.describe_workflow_change(uuid, jsonb), institution.apply_workflow_change(governance.action)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION institution.workflow_snapshot(uuid), institution.workflow_version(uuid) TO portal_service;

-- ── Self-test ────────────────────────────────────────────────────────────────

DO $$
DECLARE t record;
BEGIN
  IF has_table_privilege('authenticated', 'institution.pipeline_template', 'INSERT, UPDATE, DELETE')
     OR has_table_privilege('authenticated', 'institution.pipeline_stage_def', 'INSERT, UPDATE, DELETE')
     OR has_table_privilege('authenticated', 'institution.doc_requirement', 'INSERT, UPDATE, DELETE')
     OR has_function_privilege('authenticated', 'institution.apply_workflow_change(governance.action)', 'EXECUTE') THEN
    RAISE EXCEPTION '126 self-test: a bank session can still change a workflow directly';
  END IF;
  -- Every workflow there is reads back whole, and unchanged is seen as unchanged.
  FOR t IN SELECT id, institution_id FROM institution.pipeline_template LOOP
    IF institution.workflow_change_problem(t.institution_id, institution.workflow_snapshot(t.id)
         || jsonb_build_object('template_id', t.id, 'version', institution.workflow_version(t.id))) IS DISTINCT FROM 'Nothing has changed.' THEN
      RAISE EXCEPTION '126 self-test: workflow % does not compare with itself', t.id;
    END IF;
  END LOOP;
END $$;
