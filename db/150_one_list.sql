-- 150 — One list: departments.
--
-- WHY
--   What a person could do was set in three places: a group (pages and products), a section (which requests) and a department
--   (which steps of a deal). Three lists of people, up to three approvals to add one person, and a role that counted in the whole
--   bank: whoever checked offers in Sales could approve a credit decision, because "checker" was all the credit chain asked for.
--
-- WHAT
--   1. institution.department and institution.department_member are the one list. A department says what its people open, on which
--      products, and how its work is shared. A person is in one or more departments, in each as: works, checks, head or looks.
--      Groups, section policies and department policies are turned into it here and not read any more; their tables stay until
--      the next release, for the API that still runs while this is applied.
--   2. What a person opens is the sum of their departments (institution.access_of). Approving offers is not ticked any more: it
--      comes with checking, or leading, a department that makes offers, and counts for the requests of that department only.
--      Administrators (the institution_admin system group) open everything the bank has, as before.
--   3. institution.work_policy: where a new request goes, one row per approved version.
--        {"requests": null | {"rules": [{"department": "private", "when": [{"field", "op", "value"}]}],   the first rule that fits
--                             "default": "retail",                     when none fits: no request is lost
--                             "hours": true | false},                  clocks run in working hours, or day and night
--         "holders": true | false,                                     who has a case may pass it on to a colleague
--         "admins":  true | false}                                     administrators see every case
--      requests null: one shared list. Each department says who sees its cases: the whole bank, the department, or each their own.
--   4. A step of a deal goes to a department, to another one when a condition says so (department_rules), or to whoever made the
--      offer ('@offer'). A step of a credit chain is signed by the checkers or the head of one named department.
--   5. A case changes hands three ways: given to a colleague, by the head, a checker or whoever has it; moved to another
--      department, which for a step must be one that the workflow names for it; and everything one person has, in one go.
--   6. Changing departments (departments.change), one person's departments (user.departments) and where requests go
--      (work.policy_set) each need a second person. A change is tried and taken back before it is sent, so the approver reads who
--      will open what, and one that would leave work with nobody is refused in words.
--   7. One add-on instead of two. DEPARTMENTS is now "Work sharing": sending requests and steps to departments and sharing them
--      out. The departments themselves, with their people and access, are in every package. SECTIONS is retired.
--
-- "section" in the older names below (marketplace.request_section, section_act) is the department that has a request.
-- The API before this one runs on this database as before, except Setup > Sections, Departments and Groups.
--
-- Nobody gains or loses a page or a product: part 11 compares every active person before and after, and stops if one differs.

-- 1. Tables ------------------------------------------------------------------------
ALTER TABLE institution.member ADD CONSTRAINT member_of_bank UNIQUE (id, institution_id);

CREATE TABLE institution.department (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  key            text NOT NULL CHECK (key ~ '^[a-z0-9_]{1,40}$'),
  name           text NOT NULL CHECK (name = btrim(name) AND length(name) BETWEEN 1 AND 40),
  about          text NOT NULL DEFAULT '' CHECK (length(about) <= 200),
  opens          text[] NOT NULL DEFAULT '{}'
                 CHECK (array_to_string(opens, ',', '?') ~ '^(inst:[a-z_]+(,inst:[a-z_]+)*)?$' AND NOT opens && ARRAY['inst:bid_approval', 'inst:departments']),
  products       uuid[] CHECK (cardinality(products) > 0),
  give           text NOT NULL DEFAULT 'open' CHECK (give IN ('open', 'turn', 'least', 'head')),
  see            text NOT NULL DEFAULT 'bank' CHECK (see IN ('bank', 'department', 'own')),
  offer          text NOT NULL DEFAULT 'anyone' CHECK (offer IN ('anyone', 'owner')),
  tell           text NOT NULL DEFAULT 'owner' CHECK (tell IN ('owner', 'everyone', 'heads')),
  auto           boolean NOT NULL DEFAULT true,
  late           jsonb,
  removed_at     timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (institution_id, key),
  UNIQUE (id, institution_id)
);
CREATE UNIQUE INDEX department_one_name ON institution.department (institution_id, lower(name)) WHERE removed_at IS NULL;
COMMENT ON TABLE institution.department IS 'The departments of a bank: what their people open, on which products, and how their work is shared (db/150).';
COMMENT ON COLUMN institution.department.key IS 'Never changes and is never used again, even if the name does or the department goes: rules, workflows and past cases name it.';
COMMENT ON COLUMN institution.department.opens IS 'Pages its people open. Approving offers is not here: it comes with checking in a department that makes them.';
COMMENT ON COLUMN institution.department.products IS 'Null: every product of the bank.';
COMMENT ON COLUMN institution.department.give IS 'open: whoever takes it. turn: in turn. least: who has fewest. head: the head gives it.';
COMMENT ON COLUMN institution.department.see IS 'Who sees its requests and deals. bank: everyone who opens them. department: its people. own: each their own and what is free.';
COMMENT ON COLUMN institution.department.late IS '{"hours": 4, "then": null | {"hours": 4, "to": key}}: when a request without an answer is late, and where it goes then.';

CREATE TABLE institution.department_member (
  department_id  uuid NOT NULL,
  member_id      uuid NOT NULL,
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  role           text NOT NULL CHECK (role IN ('works', 'checks', 'head', 'looks')),
  since          timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (department_id, member_id),
  FOREIGN KEY (department_id, institution_id) REFERENCES institution.department (id, institution_id) ON DELETE CASCADE,
  FOREIGN KEY (member_id, institution_id) REFERENCES institution.member (id, institution_id) ON DELETE CASCADE
);
CREATE INDEX department_member_member_idx ON institution.department_member (member_id);
CREATE INDEX department_member_institution_idx ON institution.department_member (institution_id);
COMMENT ON TABLE institution.department_member IS 'Who is in which department, and as what: works, checks, head, looks (db/150). Kept when somebody is deactivated.';

CREATE TABLE institution.work_policy (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  version_no     integer NOT NULL CHECK (version_no > 0),
  policy         jsonb NOT NULL,
  is_live        boolean NOT NULL DEFAULT true,
  via_action_id  uuid REFERENCES governance.action(id),
  live_from      timestamptz NOT NULL DEFAULT now(),
  live_until     timestamptz,
  UNIQUE (institution_id, version_no),
  CHECK (is_live = (live_until IS NULL))
);
CREATE UNIQUE INDEX work_policy_one_live ON institution.work_policy (institution_id) WHERE is_live;
CREATE INDEX work_policy_via_action_idx ON institution.work_policy (via_action_id);
COMMENT ON TABLE institution.work_policy IS 'Where a bank''s new requests go and who may pass a case on, one row per approved version (db/150).';

DO $$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['institution.department', 'institution.department_member', 'institution.work_policy'] LOOP
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY; ALTER TABLE %s FORCE ROW LEVEL SECURITY; GRANT SELECT ON %s TO authenticated, portal_service', t, t, t);
    EXECUTE format('CREATE POLICY own_bank ON %s FOR SELECT TO authenticated USING (institution_id = institution.current_institution_id())', t);
  END LOOP;
END $$;

ALTER TABLE institution.pipeline_stage_def ADD COLUMN department_rules jsonb;
COMMENT ON COLUMN institution.pipeline_stage_def.department_key IS 'The department that does this step. ''@offer'': whoever made the offer. Null: anyone who works on deals.';
COMMENT ON COLUMN institution.pipeline_stage_def.department_rules IS '[{"department": key, "when": [conditions]}]: the first that fits the deal does the step instead of department_key (db/150).';

ALTER TABLE institution.approval_stage_def ADD COLUMN department_key text, ADD COLUMN department_role text CHECK (department_role IN ('checks', 'head')),
  DROP CONSTRAINT approval_stage_def_check1,
  ADD CONSTRAINT approval_stage_def_who CHECK (stage_type NOT IN ('single', 'dual') OR (department_key IS NOT NULL AND department_role IS NOT NULL)) NOT VALID;
COMMENT ON COLUMN institution.approval_stage_def.department_key IS 'Who signs: the checkers (department_role checks) or the head of this department. ''@offer'': of whoever made the offer.';
COMMENT ON COLUMN institution.approval_stage_def.approver_role IS 'Not used since db/150: it named a role in the whole bank. Only chains from before have it.';

ALTER TABLE marketplace.step_event DROP CONSTRAINT step_event_what_check, ADD CONSTRAINT step_event_what_check CHECK (what IN (
  'started', 'given', 'taken', 'put_back', 'moved', 'handed_over', 'submitted', 'refused', 'done', 'sent_back', 'reopened', 'skipped', 'late', 'with_client', 'from_client', 'reminded'));
ALTER TABLE marketplace.request_section_event DROP CONSTRAINT request_section_event_what_check, ADD CONSTRAINT request_section_event_what_check CHECK (what IN (
  'placed', 'given', 'taken', 'put_back', 'moved', 'handed_over', 'late', 'offered'));
ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check, ADD CONSTRAINT portal_notifications_kind_check CHECK (kind IN (
  'bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced', 'pipeline_approved', 'approval_needed', 'compliance_expiring', 'system',
  'deal_booked', 'deal_closed', 'booking_closed', 'client_message', 'task_assigned', 'task_done', 'task_late', 'task_reply', 'answer_due', 'client_update', 'request_given',
  'request_late', 'step_given', 'step_to_check', 'step_back', 'step_late', 'client_paper', 'client_done', 'client_slow', 'handed_over'));

-- 2. What a person opens ---------------------------------------------------------------
CREATE FUNCTION institution.is_bank_admin(p_member uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT m.is_primary_admin OR coalesce(g.slug, '') = 'institution_admin'
                     FROM institution.member m LEFT JOIN institution.system_group g ON g.id = m.group_id WHERE m.id = p_member), false)
$$;

/** The one answer to what somebody opens. products null: every product. Where they price, the products of the departments that
    take requests count, so that seeing all of the bank's deals never lets someone price all of its products. */
CREATE FUNCTION institution.access_of(p_member uuid) RETURNS TABLE (is_admin boolean, modules text[], products uuid[])
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  WITH me AS (SELECT institution.is_bank_admin(p_member) AS admin),
  mine AS (SELECT d.opens, d.products, dm.role, d.opens && ARRAY['inst:marketplace', 'inst:bids'] AS offers
             FROM institution.department_member dm JOIN institution.department d ON d.id = dm.department_id WHERE dm.member_id = p_member)
  SELECT me.admin,
         CASE WHEN me.admin THEN coalesce((SELECT g.module_permissions FROM institution.system_group g WHERE g.slug = 'institution_admin'), '{}')
              ELSE ARRAY(SELECT unnest(opens) FROM mine UNION SELECT 'inst:bid_approval' FROM mine WHERE offers AND role IN ('checks', 'head') ORDER BY 1) END,
         CASE WHEN me.admin OR EXISTS (SELECT 1 FROM mine WHERE products IS NULL AND offers = (SELECT bool_or(offers) FROM mine)) THEN NULL
              ELSE (SELECT array_agg(DISTINCT p) FROM mine, unnest(products) p WHERE offers = (SELECT bool_or(offers) FROM mine)) END
    FROM me
$$;

CREATE OR REPLACE FUNCTION institution.current_member_ctx() RETURNS TABLE(member_id uuid, institution_id uuid, is_admin boolean, member_role text, modules text[])
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT m.id, m.institution_id, a.is_admin, coalesce(m.member_role, 'maker'), a.modules
    FROM institution.member m CROSS JOIN LATERAL institution.access_of(m.id) a WHERE m.auth_user_id = auth.uid() AND m.active LIMIT 1
$$;
CREATE OR REPLACE FUNCTION institution.current_member_ctx_v2() RETURNS TABLE(member_id uuid, institution_id uuid, is_admin boolean, member_role text, modules text[], products uuid[])
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT m.id, m.institution_id, a.is_admin, coalesce(m.member_role, 'maker'), a.modules, a.products
    FROM institution.member m CROSS JOIN LATERAL institution.access_of(m.id) a WHERE m.auth_user_id = auth.uid() AND m.active LIMIT 1
$$;
CREATE OR REPLACE FUNCTION institution.get_my_modules() RETURNS text[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$ SELECT coalesce((SELECT c.modules FROM institution.current_member_ctx() c), '{}') $$;
CREATE OR REPLACE FUNCTION institution.get_my_products() RETURNS uuid[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$ SELECT c.products FROM institution.current_member_ctx_v2() c $$;

/** member.member_role says in one word what somebody does across their departments. Kept here, never set by hand: view-only
    people ('viewer') are refused every change by the API, whatever their departments open. */
CREATE FUNCTION institution.keep_member_role() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_member uuid := CASE WHEN TG_OP = 'DELETE' THEN OLD.member_id ELSE NEW.member_id END;
BEGIN
  UPDATE institution.member m SET member_role = x.role
    FROM (SELECT CASE WHEN bool_or(dm.role IN ('checks', 'head')) THEN 'checker' WHEN bool_or(dm.role = 'works') THEN 'maker' ELSE 'viewer' END AS role
            FROM institution.department_member dm WHERE dm.member_id = v_member HAVING count(*) > 0) x
   WHERE m.id = v_member AND m.member_role IS DISTINCT FROM x.role AND m.member_role IS DISTINCT FROM 'api_operator';
  RETURN NULL;
END $$;
CREATE TRIGGER keep_member_role AFTER INSERT OR UPDATE OR DELETE ON institution.department_member FOR EACH ROW EXECUTE FUNCTION institution.keep_member_role();

-- 3. Departments, and who is in them ------------------------------------------------------
/** One department by its key; all null when there is none, or not any more. */
CREATE FUNCTION institution.department_row(p_institution uuid, p_key text) RETURNS institution.department
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT d FROM institution.department d WHERE d.institution_id = p_institution AND d.key = p_key AND d.removed_at IS NULL
$$;
/** What somebody is in a department: works, checks, head, looks. Null: not in it. */
CREATE FUNCTION institution.role_in(p_member uuid, p_institution uuid, p_key text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT dm.role FROM institution.department d JOIN institution.department_member dm ON dm.department_id = d.id AND dm.member_id = p_member
   WHERE d.institution_id = p_institution AND d.key = p_key AND d.removed_at IS NULL
$$;
/** The active people of a department with one of these roles, as a list. */
CREATE FUNCTION institution.people_in(p_institution uuid, p_key text, VARIADIC p_roles text[]) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(jsonb_agg(dm.member_id ORDER BY dm.since), '[]') FROM institution.department d JOIN institution.department_member dm ON dm.department_id = d.id AND dm.role = ANY (p_roles)
    JOIN institution.member m ON m.id = dm.member_id AND m.active AND m.deactivated_at IS NULL
   WHERE d.institution_id = p_institution AND d.key = p_key AND d.removed_at IS NULL
$$;
/** Who gives out its work and hears when it is late: its heads, or its checkers while it has no head. */
CREATE FUNCTION institution.leads_of(p_institution uuid, p_key text) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(nullif(institution.people_in(p_institution, p_key, 'head'), '[]'), institution.people_in(p_institution, p_key, 'checks'))
$$;
/** The bank has the add-on that shares out work. */
CREATE FUNCTION institution.shares_work(p_institution uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$ SELECT 'inst:departments' = ANY (institution.licensed_modules(p_institution)) $$;
CREATE FUNCTION institution.work_rules(p_institution uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT policy FROM institution.work_policy WHERE institution_id = p_institution AND is_live), '{"requests": null, "holders": true, "admins": true}')
$$;
/** New requests go to departments: the bank has the add-on and rules. */
CREATE OR REPLACE FUNCTION institution.sections_on(p_institution uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT institution.work_rules(p_institution) -> 'requests' <> 'null' AND institution.shares_work(p_institution)
$$;

/** May this person price this product: in a department that takes requests and has the product. */
CREATE FUNCTION institution.may_price(p_member uuid, p_product uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT institution.is_bank_admin(p_member) OR EXISTS (
    SELECT 1 FROM institution.department_member dm JOIN institution.department d ON d.id = dm.department_id
     WHERE dm.member_id = p_member AND dm.role <> 'looks' AND 'inst:marketplace' = ANY (d.opens) AND (d.products IS NULL OR p_product = ANY (d.products)))
$$;
/** Can they be given this request: in the bank, not away, and it is theirs to price. */
CREATE OR REPLACE FUNCTION institution.can_look_after(p_member uuid, p_request uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT EXISTS (SELECT 1 FROM institution.member m JOIN marketplace.request r ON r.id = p_request
                  WHERE m.id = p_member AND m.active AND m.deactivated_at IS NULL AND NOT institution.is_away(m.id) AND institution.may_price(m.id, r.product_id))
$$;
/** Can they work on this deal: in the bank, and in a department that opens deals and has the product. */
CREATE OR REPLACE FUNCTION institution.can_work_on(p_member uuid, p_pipeline uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT EXISTS (SELECT 1 FROM institution.member m JOIN marketplace.loan_pipeline l ON l.id = p_pipeline AND l.institution_id = m.institution_id JOIN marketplace.request r ON r.id = l.request_id
                  WHERE m.id = p_member AND m.active AND m.deactivated_at IS NULL AND (institution.is_bank_admin(m.id) OR EXISTS (
                    SELECT 1 FROM institution.department_member dm JOIN institution.department d ON d.id = dm.department_id
                     WHERE dm.member_id = m.id AND dm.role <> 'looks' AND 'inst:pipeline' = ANY (d.opens) AND (d.products IS NULL OR r.product_id = ANY (d.products)))))
$$;

-- 4. Who sees a case ------------------------------------------------------------------------
/** Does this person see a case of this department that is with this owner (null: with nobody)? What a department kept to itself
    stays so after it is removed: then only its owner does, and whoever works on the deal. */
CREATE FUNCTION institution.sees_in(p_member uuid, p_institution uuid, p_key text, p_owner uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(p_owner = p_member, false) OR coalesce((
    SELECT d.see = 'bank' OR dm.role <> 'works' OR (dm.role = 'works' AND (d.see = 'department' OR p_owner IS NULL))
      FROM institution.department d LEFT JOIN institution.department_member dm ON dm.department_id = d.id AND dm.member_id = p_member
     WHERE d.institution_id = p_institution AND d.key = p_key), false)
$$;
/** Whoever works on a deal sees it: a step of theirs or of their department, something they were asked, its credit, or their offer. */
CREATE OR REPLACE FUNCTION institution.works_on_deal(p_member uuid, p_pipeline uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT EXISTS (SELECT 1 FROM marketplace.deal_task k WHERE k.pipeline_id = p_pipeline AND p_member IN (k.assignee_id, k.asked_by))
      OR EXISTS (SELECT 1 FROM institution.approval_instance i WHERE i.entity_id = p_pipeline AND institution.decides_on(i.id, p_member))
      OR EXISTS (SELECT 1 FROM marketplace.loan_pipeline l JOIN marketplace.bid b ON b.id = l.bid_id JOIN institution.member m ON m.id = p_member AND m.institution_id = l.institution_id
                  WHERE l.id = p_pipeline AND b.submitted_by IN (m.id, m.auth_user_id))
      OR EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id
                   LEFT JOIN institution.department d ON d.institution_id = l.institution_id AND d.key = s.department_key
                   LEFT JOIN institution.department_member dm ON dm.department_id = d.id AND dm.member_id = p_member
                  WHERE s.pipeline_id = p_pipeline AND s.started_at IS NOT NULL
                    AND (s.owner_id = p_member OR dm.role <> 'works' OR (dm.role = 'works' AND (d.see <> 'own' OR s.owner_id IS NULL))))
$$;
CREATE OR REPLACE FUNCTION institution.member_sees_request(p_member uuid, p_request uuid) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_inst uuid; rules jsonb; q marketplace.request_section%rowtype; deal uuid;
BEGIN
  IF p_request IS NULL THEN RETURN NULL; END IF;
  SELECT m.institution_id INTO v_inst FROM institution.member m WHERE m.id = p_member;
  IF NOT FOUND OR integration.kept_from(v_inst, p_request) THEN RETURN false; END IF;
  rules := institution.work_rules(v_inst);
  IF rules -> 'requests' = 'null' OR ((rules ->> 'admins')::boolean AND institution.is_bank_admin(p_member)) THEN RETURN true; END IF;
  SELECT * INTO q FROM marketplace.request_section x WHERE x.institution_id = v_inst AND x.request_id = p_request;
  IF NOT FOUND THEN
    -- With no department: from before, or in the second before it is sent to one. Without the add-on none is, so everybody shares it.
    IF NOT institution.sections_on(v_inst) THEN RETURN true; END IF;
    q.section_key := rules -> 'requests' ->> 'default';
  END IF;
  IF institution.sees_in(p_member, v_inst, q.section_key, q.owner_id) THEN RETURN true; END IF;
  SELECT l.id INTO deal FROM marketplace.loan_pipeline l WHERE l.request_id = p_request AND l.institution_id = v_inst LIMIT 1;
  RETURN deal IS NOT NULL AND institution.works_on_deal(p_member, deal);
END $$;

-- The same answer for the signed-in person, worked out once per query instead of once per row: no walls at all, the departments
-- whose cases they see all of (p_whole) or as long as nobody has them, and the few they see for another reason.
CREATE OR REPLACE FUNCTION institution.no_section_walls() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT r.rules -> 'requests' = 'null' OR (c.is_admin AND (r.rules ->> 'admins')::boolean)
                     FROM institution.current_member_ctx_v2() c CROSS JOIN LATERAL (SELECT institution.work_rules(c.institution_id) AS rules) r), true)
$$;
CREATE OR REPLACE FUNCTION institution.my_sections(p_whole boolean) RETURNS text[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(array_agg(d.key), '{}') FROM institution.current_member_ctx_v2() c JOIN institution.department d ON d.institution_id = c.institution_id
    LEFT JOIN institution.department_member dm ON dm.department_id = d.id AND dm.member_id = c.member_id
   WHERE d.see = 'bank' OR dm.role <> 'works' OR (dm.role = 'works' AND (NOT p_whole OR d.see = 'department'))
$$;
CREATE OR REPLACE FUNCTION institution.my_other_requests() RETURNS SETOF uuid
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE me record;
BEGIN
  SELECT * INTO me FROM institution.current_member_ctx_v2();
  IF NOT institution.sections_on(me.institution_id) OR institution.work_rules(me.institution_id) -> 'requests' ->> 'default' = ANY (institution.my_sections(false)) THEN
    RETURN QUERY SELECT r.id FROM marketplace.request r
      WHERE (r.status IN ('open', 'bidding') OR EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = r.id AND b.institution_id = me.institution_id))
        AND NOT EXISTS (SELECT 1 FROM marketplace.request_section q WHERE q.request_id = r.id AND q.institution_id = me.institution_id);
  END IF;
  RETURN QUERY SELECT l.request_id FROM marketplace.loan_pipeline l JOIN marketplace.pipeline_stage_instance s ON s.pipeline_id = l.id AND s.started_at IS NOT NULL
      LEFT JOIN institution.department d ON d.institution_id = l.institution_id AND d.key = s.department_key LEFT JOIN institution.department_member dm ON dm.department_id = d.id AND dm.member_id = me.member_id
     WHERE l.institution_id = me.institution_id AND (s.owner_id = me.member_id OR dm.role <> 'works' OR (dm.role = 'works' AND (d.see <> 'own' OR s.owner_id IS NULL)));
  RETURN QUERY SELECT l.request_id FROM marketplace.loan_pipeline l JOIN marketplace.bid b ON b.id = l.bid_id WHERE l.institution_id = me.institution_id AND b.submitted_by IN (me.member_id, auth.uid());
  RETURN QUERY SELECT l.request_id FROM marketplace.deal_task k JOIN marketplace.loan_pipeline l ON l.id = k.pipeline_id WHERE l.institution_id = me.institution_id AND me.member_id IN (k.assignee_id, k.asked_by);
  RETURN QUERY SELECT l.request_id FROM institution.approval_instance i JOIN marketplace.loan_pipeline l ON l.id = i.entity_id AND l.institution_id = i.institution_id
                WHERE i.institution_id = me.institution_id AND institution.decides_on(i.id, me.member_id);
END $$;

-- 5. New requests ------------------------------------------------------------------------------
/** The first rule that fits, or the default department. {department, rule (its number, null: the default), met}. */
CREATE OR REPLACE FUNCTION institution.route_request(p_policy jsonb, p_facts jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT coalesce(
    (SELECT jsonb_build_object('department', r ->> 'department', 'rule', i, 'met',
              (SELECT jsonb_agg(c || jsonb_build_object('actual', coalesce(p_facts -> ((c ->> 'field') || '_band'), p_facts -> (c ->> 'field'))) ORDER BY n) FROM jsonb_array_elements(r -> 'when') WITH ORDINALITY o(c, n)))
       FROM jsonb_array_elements(p_policy -> 'rules') WITH ORDINALITY o(r, i)
      WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(r -> 'when') c WHERE institution.client_tier_condition(p_facts, c) IS NOT TRUE)
      ORDER BY i LIMIT 1),
    jsonb_build_object('department', p_policy ->> 'default', 'rule', NULL, 'met', '[]'::jsonb))
$$;

/** Who gets it next, by the way the department shares. Null: nobody can, or people take it themselves. */
CREATE FUNCTION institution.next_for_request(p_institution uuid, p_key text, p_request uuid, p_not uuid DEFAULT NULL) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT dm.member_id FROM institution.department d JOIN institution.department_member dm ON dm.department_id = d.id AND dm.role = 'works'
    CROSS JOIN LATERAL (SELECT max(q.owned_at) AS last_at,
             count(*) FILTER (WHERE q.offered_at IS NULL AND q.declined_at IS NULL AND r.status = 'bidding' AND r.bid_window_closes_at > now()) AS waiting
        FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id WHERE q.owner_id = dm.member_id AND q.institution_id = p_institution) h
   WHERE d.institution_id = p_institution AND d.key = p_key AND d.removed_at IS NULL AND d.give IN ('turn', 'least')
     AND dm.member_id IS DISTINCT FROM p_not AND institution.can_look_after(dm.member_id, p_request)
   ORDER BY CASE WHEN d.give = 'least' THEN h.waiting END, h.last_at NULLS FIRST, dm.since LIMIT 1
$$;

/** It just arrived in its department: an owner, a time to answer by, and who hears of it. Changing department never gives it more time. */
CREATE OR REPLACE FUNCTION institution.settle_request(p_institution uuid, p_request uuid, p_quiet boolean, p_not uuid DEFAULT NULL) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE q marketplace.request_section%rowtype; d institution.department; who uuid; zone text; cal jsonb; due timestamptz; t jsonb;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || p_institution, 0));   -- one at a time per bank, so that turns are fair
  SELECT * INTO q FROM marketplace.request_section WHERE institution_id = p_institution AND request_id = p_request FOR UPDATE;
  d := institution.department_row(p_institution, q.section_key);
  IF d.id IS NULL THEN RETURN; END IF;
  who := institution.next_for_request(p_institution, d.key, p_request, p_not);
  SELECT i.timezone, CASE WHEN (institution.work_rules(i.id) -> 'requests' ->> 'hours')::boolean THEN i.work_calendar END INTO zone, cal FROM institution.institution i WHERE i.id = p_institution;
  IF d.late IS NOT NULL THEN
    due := institution.after_work_hours(now(), (d.late ->> 'hours')::numeric, cal, zone);
    IF q.due_at > now() THEN due := least(due, q.due_at); END IF;
  END IF;
  t := nullif(d.late -> 'then', 'null');
  UPDATE marketplace.request_section SET section_name = d.name, owner_id = who, owned_at = CASE WHEN who IS NOT NULL THEN clock_timestamp() END, due_at = due, late_told_at = NULL, move_to = t ->> 'to',
         move_at = CASE WHEN t IS NOT NULL THEN institution.after_work_hours(due, (t ->> 'hours')::numeric, cal, zone) END
   WHERE institution_id = p_institution AND request_id = p_request;
  IF who IS NOT NULL THEN
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id) VALUES (p_institution, p_request, 'given', d.name, who);
  END IF;
  IF p_quiet THEN RETURN; END IF;
  IF who IS NOT NULL THEN PERFORM institution.tell_section(p_institution, jsonb_build_array(who), 'request_given', 'A new request for you', p_request); END IF;
  PERFORM institution.tell_section(p_institution, CASE
      WHEN d.tell = 'everyone' OR (who IS NULL AND d.give = 'open' AND d.tell <> 'heads') THEN institution.people_in(p_institution, d.key, 'works', 'checks', 'head')
      WHEN d.tell = 'heads' OR who IS NULL THEN institution.leads_of(p_institution, d.key) ELSE '[]' END - coalesce(who::text, ''), 'request_given', 'New request for ' || d.name, p_request);
END $$;

/** Send one request to its department. Safe to ask twice. */
CREATE OR REPLACE FUNCTION institution.place_request(p_institution uuid, p_request uuid, p_quiet boolean DEFAULT false) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE pol jsonb := nullif(institution.work_rules(p_institution) -> 'requests', 'null'); w jsonb; d institution.department;
BEGIN
  IF pol IS NULL THEN RETURN false; END IF;
  w := institution.route_request(pol, institution.routing_facts(p_institution, p_request));
  d := institution.department_row(p_institution, w ->> 'department');
  IF d.id IS NULL THEN RETURN false; END IF;
  INSERT INTO marketplace.request_section (institution_id, request_id, section_key, section_name, why, offered_at, offered_by, owner_id)
  SELECT p_institution, p_request, d.key, d.name, w, b.at, b.who, b.who FROM (SELECT 1) one LEFT JOIN LATERAL (
    -- From before the rules: whoever made the offer has it.
    SELECT b.created_at AS at, m.id AS who FROM marketplace.bid b LEFT JOIN institution.member m ON m.institution_id = b.institution_id AND b.submitted_by IN (m.id, m.auth_user_id)
     WHERE b.request_id = p_request AND b.institution_id = p_institution ORDER BY b.created_at LIMIT 1) b ON true
  ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name) VALUES (p_institution, p_request, 'placed', d.name);
  IF EXISTS (SELECT 1 FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id
              WHERE q.institution_id = p_institution AND q.request_id = p_request AND q.offered_at IS NULL AND r.status IN ('open', 'bidding')) THEN
    PERFORM institution.settle_request(p_institution, p_request, p_quiet);
  END IF;
  RETURN true;
END $$;
/** The banks that send their requests to departments and that this one is for. */
CREATE OR REPLACE FUNCTION institution.section_banks_for(p_request uuid) RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT p.institution_id FROM institution.work_policy p JOIN marketplace.request r ON r.id = p_request
   WHERE p.is_live AND p.policy -> 'requests' <> 'null' AND (r.test_for IS NULL OR r.test_for = p.institution_id) AND NOT integration.kept_from(p.institution_id, r.id)
     AND r.country = institution.home_market(p.institution_id) AND institution.sections_on(p.institution_id)
$$;

/** What to do about one request, for one person: shown on the screens, and checked by the database. */
CREATE OR REPLACE FUNCTION institution.request_section(p_institution uuid, p_member uuid, p_request uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('key', q.section_key, 'name', coalesce(d.name, q.section_name), 'owner_id', q.owner_id, 'owner', coalesce(nullif(btrim(o.full_name), ''), o.email), 'mine', x.mine,
           'due_at', CASE WHEN x.waits THEN q.due_at END, 'late', x.waits AND coalesce(q.due_at < now(), false),
           'auto', coalesce(d.auto, true), 'rule', q.why -> 'rule', 'met', q.why -> 'met',
           'can_take', x.acts AND q.owner_id IS NULL AND x.inside,
           'can_give', x.acts AND (x.lead OR x.holds),
           'can_move', x.acts AND (x.lead OR x.holds) AND EXISTS (SELECT 1 FROM institution.department y
              WHERE y.institution_id = p_institution AND y.removed_at IS NULL AND y.key <> q.section_key AND 'inst:marketplace' = ANY (y.opens)),
           'can_put_back', x.acts AND q.owner_id IS NOT NULL AND (x.lead OR x.mine),
           'can_offer', x.lead OR (x.inside AND (d.offer = 'anyone' OR x.mine)),
           'can_check', x.lead)
    FROM marketplace.request_section q
    LEFT JOIN institution.member o ON o.id = q.owner_id
    LEFT JOIN institution.department d ON d.institution_id = q.institution_id AND d.key = q.section_key AND d.removed_at IS NULL
    LEFT JOIN institution.member me ON me.id = p_member
    CROSS JOIN LATERAL (SELECT institution.work_rules(p_institution) AS rules, institution.role_in(p_member, p_institution, q.section_key) AS role) r
    CROSS JOIN LATERAL (SELECT q.offered_at IS NULL AND q.declined_at IS NULL AS waits, coalesce(q.owner_id = p_member, false) AS mine, coalesce(r.role <> 'looks', false) AS inside,
        coalesce(r.role IN ('checks', 'head'), false) OR ((r.rules ->> 'admins')::boolean AND institution.is_bank_admin(p_member)) AS lead,
        coalesce(q.owner_id = p_member, false) AND (r.rules ->> 'holders')::boolean AS holds,
        coalesce(me.active AND me.member_role IS DISTINCT FROM 'viewer', false) AS acts) x
   WHERE q.institution_id = p_institution AND q.request_id = p_request AND r.rules -> 'requests' <> 'null'
$$;

/** Who may pass a case of this department on, in words. */
CREATE FUNCTION institution.who_passes_on(p_institution uuid, p_name text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT 'Only a checker or head of ' || p_name || CASE WHEN (institution.work_rules(p_institution) ->> 'holders')::boolean THEN ', or whoever has it, can pass it on.' ELSE ' can pass it on.' END
$$;

/** Take, give, put back or move one request. Takes effect at once and is kept in its history. */
CREATE OR REPLACE FUNCTION institution.section_act(p_request uuid, p_what text, p_to_member uuid DEFAULT NULL, p_to_section text DEFAULT NULL, p_reason text DEFAULT NULL) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE me record; w jsonb; t institution.department; v_reason text := nullif(btrim(p_reason), ''); v_me text; v_to text; v_leads jsonb;
BEGIN
  SELECT c.*, coalesce(nullif(btrim(m.full_name), ''), m.email) AS name INTO me FROM institution.current_member_ctx_v2() c JOIN institution.member m ON m.id = c.member_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'SECTION_REFUSED: Not an active member of the bank.'; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || me.institution_id, 0));
  IF NOT institution.sees_request(p_request) THEN RAISE EXCEPTION 'SECTION_NOT_FOUND'; END IF;
  w := institution.request_section(me.institution_id, me.member_id, p_request);
  IF w IS NULL THEN RAISE EXCEPTION 'SECTION_NOT_FOUND'; END IF;
  IF length(v_reason) > 300 THEN RAISE EXCEPTION 'SECTION_REFUSED: Keep the reason under 300 characters.'; END IF;
  -- Passed on by whoever has it: those who lead the department hear of it.
  v_leads := institution.leads_of(me.institution_id, w ->> 'key') - me.member_id::text - coalesce(p_to_member::text, '');

  IF p_what = 'take' THEN
    IF w ->> 'owner_id' IS NOT NULL THEN RAISE EXCEPTION 'SECTION_REFUSED: % already has it.', CASE WHEN (w ->> 'mine')::boolean THEN 'You' ELSE w ->> 'owner' END; END IF;
    IF NOT (w ->> 'can_take')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: Only people in % can take it.', w ->> 'name'; END IF;
    UPDATE marketplace.request_section SET owner_id = me.member_id, owned_at = clock_timestamp() WHERE institution_id = me.institution_id AND request_id = p_request;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id, by_member) VALUES (me.institution_id, p_request, 'taken', w ->> 'name', me.member_id, me.member_id);
  ELSIF p_what = 'give' THEN
    IF NOT (w ->> 'can_give')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: %', institution.who_passes_on(me.institution_id, w ->> 'name'); END IF;
    IF p_to_member IS NULL OR coalesce(institution.role_in(p_to_member, me.institution_id, w ->> 'key'), 'looks') = 'looks' THEN RAISE EXCEPTION 'SECTION_REFUSED: Choose someone who works in %.', w ->> 'name'; END IF;
    IF NOT institution.can_look_after(p_to_member, p_request) THEN RAISE EXCEPTION 'SECTION_REFUSED: They are away, or can''t price this product.'; END IF;
    IF w ->> 'owner_id' = p_to_member::text THEN RAISE EXCEPTION 'SECTION_REFUSED: They already have it.'; END IF;
    UPDATE marketplace.request_section SET owner_id = p_to_member, owned_at = clock_timestamp() WHERE institution_id = me.institution_id AND request_id = p_request;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id, by_member, reason) VALUES (me.institution_id, p_request, 'given', w ->> 'name', p_to_member, me.member_id, v_reason);
    IF p_to_member <> me.member_id THEN PERFORM institution.tell_section(me.institution_id, jsonb_build_array(p_to_member), 'request_given', 'A request for you', p_request); END IF;
    IF (w ->> 'mine')::boolean THEN
      SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) INTO v_to FROM institution.member m WHERE m.id = p_to_member;
      PERFORM institution.tell_section(me.institution_id, v_leads, 'request_given', me.name || ' gave a request to ' || v_to, p_request);
    END IF;
  ELSIF p_what = 'put_back' THEN
    IF NOT (w ->> 'can_put_back')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: Only whoever has it, or a checker or head of %, can put it back.', w ->> 'name'; END IF;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member, reason) VALUES (me.institution_id, p_request, 'put_back', w ->> 'name', me.member_id, v_reason);
    PERFORM institution.reshare(me.institution_id, p_request, (w ->> 'owner_id')::uuid);
  ELSIF p_what = 'move' THEN
    IF NOT (w ->> 'can_move')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: %', institution.who_passes_on(me.institution_id, w ->> 'name'); END IF;
    t := institution.department_row(me.institution_id, p_to_section);
    IF t.id IS NULL OR t.key = w ->> 'key' OR NOT 'inst:marketplace' = ANY (t.opens) THEN RAISE EXCEPTION 'SECTION_REFUSED: Choose another department that takes requests.'; END IF;
    IF v_reason IS NULL THEN RAISE EXCEPTION 'SECTION_REFUSED: Say why it moves. The other department reads it.'; END IF;
    PERFORM institution.move_request(me.institution_id, p_request, t.key, me.member_id, v_reason);
    IF (w ->> 'mine')::boolean THEN PERFORM institution.tell_section(me.institution_id, v_leads, 'request_given', me.name || ' moved a request to ' || t.name, p_request); END IF;
  ELSE RAISE EXCEPTION 'SECTION_REFUSED: Unknown step.';
  END IF;
END $$;

/** To another department, with a reason, and whoever leads it hears of it. After an offer there is no answer left to wait for: it only changes hands. */
CREATE FUNCTION institution.move_request(p_institution uuid, p_request uuid, p_to text, p_by uuid, p_reason text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE q marketplace.request_section%rowtype; d institution.department := institution.department_row(p_institution, p_to); v_answered boolean;
BEGIN
  UPDATE marketplace.request_section SET section_key = d.key, section_name = d.name, why = '{"moved": true}', move_at = NULL, move_to = NULL
   WHERE institution_id = p_institution AND request_id = p_request RETURNING offered_at IS NOT NULL OR declined_at IS NOT NULL INTO v_answered;
  INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member, reason) VALUES (p_institution, p_request, 'moved', d.name, p_by, p_reason);
  IF v_answered THEN PERFORM institution.reshare(p_institution, p_request, NULL); ELSE PERFORM institution.settle_request(p_institution, p_request, false); END IF;
  SELECT * INTO q FROM marketplace.request_section WHERE institution_id = p_institution AND request_id = p_request;
  IF q.owner_id IS NOT NULL AND (v_answered OR d.tell = 'owner') THEN
    PERFORM institution.tell_section(p_institution, institution.leads_of(p_institution, d.key) - q.owner_id::text - coalesce(p_by::text, ''), 'request_given', 'A request moved to ' || d.name, p_request);
  END IF;
END $$;

/** Someone else in the same department, or nobody. The time to answer by does not start again. */
CREATE OR REPLACE FUNCTION institution.reshare(p_institution uuid, p_request uuid, p_not uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE q marketplace.request_section%rowtype; who uuid;
BEGIN
  SELECT * INTO q FROM marketplace.request_section WHERE institution_id = p_institution AND request_id = p_request;
  who := institution.next_for_request(p_institution, q.section_key, p_request, p_not);
  UPDATE marketplace.request_section SET owner_id = who, owned_at = CASE WHEN who IS NOT NULL THEN clock_timestamp() END WHERE institution_id = p_institution AND request_id = p_request;
  IF who IS NOT NULL THEN
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id) VALUES (p_institution, p_request, 'given', q.section_name, who);
    PERFORM institution.tell_section(p_institution, jsonb_build_array(who), 'request_given', 'A request for you', p_request);
  ELSE
    PERFORM institution.tell_section(p_institution, institution.leads_of(p_institution, q.section_key) - coalesce(p_not::text, ''), 'request_given', 'Nobody has this request in ' || q.section_name, p_request);
  END IF;
END $$;

/** Every few minutes: send what was missed, hand over what nobody can answer any more, tell about what is late, move what stays late. */
CREATE OR REPLACE FUNCTION institution.run_sections() RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE b record; r record; placed int := 0; shared int := 0; told int := 0; moved int := 0;
BEGIN
  IF NOT pg_try_advisory_xact_lock(hashtextextended('run_sections', 0)) THEN RETURN NULL; END IF;
  FOR b IN SELECT p.institution_id AS id FROM institution.work_policy p WHERE p.is_live AND p.policy -> 'requests' <> 'null' AND institution.sections_on(p.institution_id) LOOP
    FOR r IN SELECT x.id FROM marketplace.request x WHERE x.status IN ('open', 'bidding') AND x.bid_window_closes_at > now() AND x.country = institution.home_market(b.id)
              AND (x.test_for IS NULL OR x.test_for = b.id) AND NOT integration.kept_from(b.id, x.id) AND NOT EXISTS (SELECT 1 FROM marketplace.request_section q WHERE q.institution_id = b.id AND q.request_id = x.id)
              ORDER BY x.created_at LIMIT 500 LOOP
      IF institution.place_request(b.id, r.id) THEN placed := placed + 1; END IF;
    END LOOP;
    PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || b.id, 0));
    FOR r IN SELECT q.* FROM marketplace.request_section q JOIN marketplace.request x ON x.id = q.request_id
              WHERE q.institution_id = b.id AND q.offered_at IS NULL AND q.declined_at IS NULL AND x.status = 'bidding' AND x.bid_window_closes_at > now() ORDER BY q.placed_at LOOP
      IF r.move_at < now() AND (institution.department_row(b.id, r.move_to)).id IS NOT NULL THEN
        PERFORM institution.move_request(b.id, r.request_id, r.move_to, NULL, 'No answer in time');
        moved := moved + 1; CONTINUE;
      END IF;
      IF r.due_at < now() AND r.late_told_at IS NULL THEN
        UPDATE marketplace.request_section SET late_told_at = now() WHERE institution_id = b.id AND request_id = r.request_id;
        INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id) VALUES (b.id, r.request_id, 'late', r.section_name, r.owner_id);
        PERFORM institution.tell_section(b.id, institution.leads_of(b.id, r.section_key) || coalesce(to_jsonb(r.owner_id), '[]'), 'request_late', 'No answer yet in ' || r.section_name, r.request_id);
        told := told + 1;
      END IF;
      -- Left the bank or the department; or nobody could take it when it came. Being away alone does not take a request from anyone.
      IF (r.owner_id IS NOT NULL AND (coalesce(institution.role_in(r.owner_id, b.id, r.section_key), 'looks') = 'looks' OR NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id = r.owner_id AND m.active AND m.deactivated_at IS NULL)))
         OR (r.owner_id IS NULL AND institution.next_for_request(b.id, r.section_key, r.request_id) IS NOT NULL) THEN
        PERFORM institution.reshare(b.id, r.request_id, r.owner_id);
        shared := shared + 1;
      END IF;
    END LOOP;
  END LOOP;
  RETURN jsonb_build_object('placed', placed, 'shared', shared, 'late', told, 'moved', moved);
END $$;

/** The department answered: the clock stops, and whoever made the offer has the request if nobody had. */
CREATE OR REPLACE FUNCTION marketplace.section_answered(p_institution uuid, p_request uuid, p_member uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE q marketplace.request_section%rowtype;
BEGIN
  UPDATE marketplace.request_section SET offered_at = now(), offered_by = p_member WHERE institution_id = p_institution AND request_id = p_request AND offered_at IS NULL RETURNING * INTO q;
  IF NOT FOUND THEN RETURN; END IF;
  IF q.owner_id IS NULL AND coalesce(institution.role_in(p_member, p_institution, q.section_key), 'looks') <> 'looks' THEN
    UPDATE marketplace.request_section SET owner_id = p_member, owned_at = clock_timestamp() WHERE institution_id = p_institution AND request_id = p_request;
  END IF;
  INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member) VALUES (p_institution, p_request, 'offered', q.section_name, p_member);
END $$;

/** An offer is made, and checked, by the department that has the request. Administrators may, if they see every case. */
CREATE OR REPLACE FUNCTION governance.guard_section_offer() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_request uuid; q jsonb; who uuid := CASE WHEN TG_OP = 'INSERT' THEN NEW.maker_id ELSE NEW.checker_id END;
BEGIN
  -- Automatic offers and the bank's own systems are not a person: auth.uid() is empty.
  IF auth.uid() IS NULL OR who IS NULL THEN RETURN NEW; END IF;
  v_request := coalesce((NEW.payload ->> 'request_id')::uuid, (SELECT b.request_id FROM marketplace.bid b WHERE b.id = (NEW.payload ->> 'bid_id')::uuid));
  IF v_request IS NULL THEN RETURN NEW; END IF;
  IF NOT institution.member_sees_request(who, v_request) THEN RAISE EXCEPTION 'BID_REFUSED: This request is with another department of your bank.'; END IF;
  q := institution.request_section(NEW.institution_id, who, v_request);
  IF TG_OP = 'INSERT' THEN
    IF NOT (q ->> 'can_offer')::boolean THEN
      RAISE EXCEPTION 'BID_REFUSED: %', CASE WHEN coalesce(institution.role_in(who, NEW.institution_id, q ->> 'key'), 'looks') = 'looks' THEN 'This request is with ' || (q ->> 'name') || ', so the offer is theirs to make.'
        WHEN q ->> 'owner_id' IS NULL THEN 'Take this request first.' ELSE (q ->> 'owner') || ' looks after this request, so the offer is theirs to make.' END;
    END IF;
  ELSIF NOT (q ->> 'can_check')::boolean THEN
    RAISE EXCEPTION 'BID_REFUSED: This request is with %, so one of its checkers or its head decides on the offer.', q ->> 'name';
  END IF;
  RETURN NEW;
END $$;

-- 6. Steps of a deal ------------------------------------------------------------------------------
/** The department a deal came from: the one that has the request, or that of the person who made the offer. Null: an automatic offer
    of a bank that does not send requests to departments. */
CREATE FUNCTION marketplace.offer_department(p_pipeline uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(
      (SELECT d.key FROM marketplace.request_section q JOIN institution.department d ON d.institution_id = q.institution_id AND d.key = q.section_key AND d.removed_at IS NULL
        WHERE q.request_id = l.request_id AND q.institution_id = l.institution_id),
      (SELECT d.key FROM marketplace.bid b JOIN institution.member m ON m.institution_id = l.institution_id AND b.submitted_by IN (m.id, m.auth_user_id)
         JOIN institution.department_member dm ON dm.member_id = m.id AND dm.role <> 'looks' JOIN institution.department d ON d.id = dm.department_id AND 'inst:marketplace' = ANY (d.opens)
        WHERE b.id = l.bid_id ORDER BY dm.since, d.name LIMIT 1))
    FROM marketplace.loan_pipeline l WHERE l.id = p_pipeline
$$;
/** Every department the workflow names for a step, its exceptions included. '@offer' stands for any that makes offers. */
CREATE FUNCTION institution.departments_named(s institution.pipeline_stage_def) RETURNS text[]
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT coalesce(array_agg(DISTINCT k), '{}') FROM (SELECT s.department_key AS k UNION ALL SELECT r ->> 'department' FROM jsonb_array_elements(nullif(s.department_rules, 'null')) r) x WHERE k IS NOT NULL
$$;
/** The department a step goes to: where somebody moved it, else the first exception that fits the deal, else the step's own. */
CREATE FUNCTION marketplace.step_department(p_stage uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT CASE WHEN EXISTS (SELECT 1 FROM marketplace.step_event e WHERE e.stage_id = s.id AND e.what = 'moved') THEN s.department_key
              WHEN k.key = '@offer' THEN marketplace.offer_department(s.pipeline_id) ELSE k.key END
    FROM marketplace.pipeline_stage_instance s JOIN institution.pipeline_stage_def d ON d.id = s.stage_def_id
    CROSS JOIN LATERAL (SELECT CASE WHEN jsonb_typeof(d.department_rules) = 'array' THEN marketplace.deal_facts(s.pipeline_id) END AS facts) f
    CROSS JOIN LATERAL (SELECT coalesce((SELECT r ->> 'department' FROM jsonb_array_elements(nullif(d.department_rules, 'null')) WITH ORDINALITY o(r, i)
         WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(r -> 'when') c WHERE institution.client_tier_condition(f.facts, c) IS NOT TRUE) ORDER BY i LIMIT 1), d.department_key) AS key) k
   WHERE s.id = p_stage
$$;
/** Where somebody may move a step: a department that the workflow names for it. So a credit decision never goes to Sales. */
CREATE FUNCTION marketplace.step_targets(p_stage uuid) RETURNS TABLE (key text, name text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT d.key, d.name FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id JOIN marketplace.request r ON r.id = l.request_id
    JOIN institution.pipeline_stage_def sd ON sd.id = s.stage_def_id CROSS JOIN LATERAL (SELECT institution.departments_named(sd) AS keys) n
    JOIN institution.department d ON d.institution_id = l.institution_id AND d.removed_at IS NULL AND 'inst:pipeline' = ANY (d.opens) AND (d.products IS NULL OR r.product_id = ANY (d.products))
     AND (d.key = ANY (n.keys) OR ('@offer' = ANY (n.keys) AND 'inst:marketplace' = ANY (d.opens)))
   WHERE s.id = p_stage AND d.key IS DISTINCT FROM s.department_key ORDER BY d.name
$$;

/** Who last had this step, or looked after this deal in this department, by what was written down: a hand-over counts, so later work
    goes to whoever took over. Null: nobody, or it was given back to the department. */
CREATE FUNCTION marketplace.step_keeper(p_stage uuid) RETURNS uuid
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE who uuid;
BEGIN
  SELECT e.owner_id INTO who FROM marketplace.step_event e WHERE e.stage_id = p_stage AND e.what IN ('given', 'taken', 'put_back', 'moved', 'handed_over', 'submitted', 'done') ORDER BY e.id DESC LIMIT 1;
  IF NOT FOUND THEN SELECT s.owner_id INTO who FROM marketplace.pipeline_stage_instance s WHERE s.id = p_stage; END IF;   -- from before a step kept a history
  RETURN who;
END $$;
CREATE FUNCTION marketplace.deal_keeper(p_pipeline uuid, p_key text) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT e.owner_id FROM marketplace.step_event e WHERE e.pipeline_id = p_pipeline AND e.department_key = p_key
     AND e.what IN ('given', 'taken', 'put_back', 'handed_over', 'submitted', 'done') ORDER BY e.id DESC LIMIT 1
$$;

/** Who gets a step that starts: who had it, who dealt with this deal in the department, who has the request or made the offer, or the
    next by the way the department shares. Null: the head gives it, or somebody takes it. */
CREATE OR REPLACE FUNCTION marketplace.next_for_step(p_stage uuid, p_not uuid DEFAULT NULL) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  WITH s AS (SELECT x.id, x.pipeline_id, x.department_key, l.institution_id, l.request_id, l.bid_id, d.id AS dept, d.give,
                    NOT EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance o WHERE o.pipeline_id = x.pipeline_id AND o.id <> x.id AND o.started_at IS NOT NULL)
                      OR x.department_key = marketplace.offer_department(l.id) AS from_offer
               FROM marketplace.pipeline_stage_instance x JOIN marketplace.loan_pipeline l ON l.id = x.pipeline_id
               JOIN institution.department d ON d.institution_id = l.institution_id AND d.key = x.department_key AND d.removed_at IS NULL WHERE x.id = p_stage),
  who AS (
    SELECT 1 AS rank, marketplace.step_keeper(s.id) AS id, NULL::bigint AS waiting, NULL::timestamptz AS last_at, 0::bigint AS n FROM s
    UNION ALL SELECT 2, marketplace.deal_keeper(s.pipeline_id, s.department_key), NULL, NULL, 0 FROM s
    UNION ALL SELECT 3, q.owner_id, NULL, NULL, 0 FROM s JOIN marketplace.request_section q ON q.request_id = s.request_id AND q.institution_id = s.institution_id WHERE s.from_offer
    UNION ALL SELECT 3, m.id, NULL, NULL, 1 FROM s JOIN marketplace.bid b ON b.id = s.bid_id JOIN institution.member m ON m.institution_id = s.institution_id AND b.submitted_by IN (m.id, m.auth_user_id) WHERE s.from_offer
    UNION ALL SELECT 4, dm.member_id, CASE WHEN s.give = 'least' THEN h.waiting END, h.last_at, row_number() OVER (ORDER BY dm.since)
        FROM s JOIN institution.department_member dm ON dm.department_id = s.dept AND dm.role = 'works'
        CROSS JOIN LATERAL (SELECT max(o.owned_at) AS last_at, count(*) FILTER (WHERE o.status IN ('active', 'awaiting_approval')) AS waiting
                              FROM marketplace.pipeline_stage_instance o WHERE o.owner_id = dm.member_id) h
       WHERE s.give IN ('turn', 'least') AND institution.shares_work(s.institution_id))
  SELECT who.id FROM who, s
   WHERE who.id IS DISTINCT FROM p_not AND institution.role_in(who.id, s.institution_id, s.department_key) <> 'looks'
     AND institution.can_work_on(who.id, s.pipeline_id) AND NOT institution.is_away(who.id)
   ORDER BY who.rank, who.waiting, who.last_at NULLS FIRST, who.n LIMIT 1
$$;

/** Give a step to whoever is next, and tell them, or tell the department that nobody has it. */
CREATE OR REPLACE FUNCTION marketplace.settle_step(p_stage uuid, p_not uuid DEFAULT NULL, p_title text DEFAULT 'A deal step for you', p_kind text DEFAULT 'step_given', p_more text DEFAULT NULL) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE d institution.department; who uuid; v_inst uuid;
BEGIN
  SELECT l.institution_id INTO v_inst FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id WHERE s.id = p_stage;
  d := institution.department_row(v_inst, (SELECT s.department_key FROM marketplace.pipeline_stage_instance s WHERE s.id = p_stage));
  IF d.id IS NULL THEN RETURN; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('departments:' || v_inst, 0));   -- one at a time per bank, so that turns are fair
  who := marketplace.next_for_step(p_stage, p_not);
  UPDATE marketplace.pipeline_stage_instance SET owner_id = who, owned_at = CASE WHEN who IS NOT NULL THEN clock_timestamp() END WHERE id = p_stage;
  IF who IS NOT NULL THEN
    PERFORM marketplace.step_note(p_stage, 'given', who, NULL, NULL);
    PERFORM marketplace.tell_step(p_stage, jsonb_build_array(who), p_kind, p_title, p_more);
  ELSE
    PERFORM marketplace.tell_step(p_stage, CASE WHEN d.give = 'open' THEN institution.people_in(v_inst, d.key, 'works', 'checks', 'head') ELSE institution.leads_of(v_inst, d.key) END - coalesce(p_not::text, ''),
      p_kind, 'Nobody has this yet in ' || d.name, p_more);
  END IF;
END $$;

CREATE OR REPLACE FUNCTION marketplace.step_history() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_inst uuid; d institution.department; v_by uuid; v_credit boolean;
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
    SELECT x.approval_route INTO v_credit FROM institution.pipeline_stage_def x WHERE x.id = NEW.stage_def_id;
    d := institution.department_row(v_inst, NEW.department_key);
    IF d.id IS NOT NULL AND NOT v_credit THEN
      PERFORM marketplace.tell_step(NEW.id, institution.people_in(v_inst, d.key, 'checks', 'head') - coalesce(NEW.owner_id::text, '') - coalesce(v_by::text, ''), 'step_to_check', 'A step to check in ' || d.name);
    END IF;
  END IF;
  RETURN NULL;
END $$;

/** What one person can do with one step: shown on the screens and asked again before anything is done. worked: they did it, so they can't check it. */
CREATE OR REPLACE FUNCTION marketplace.step_work(p_member uuid, p_stage uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('department_key', x.dept, 'department', x.dept_name, 'owner_id', x.owner_id, 'owner', coalesce(nullif(btrim(o.full_name), ''), o.email),
           'mine', x.mine, 'reason', x.rejection_reason,
           'can_take', x.able AND x.status = 'active' AND x.owner_id IS NULL AND (x.dept IS NULL OR x.inside),
           'can_give', x.able AND x.status = 'active' AND x.passes,
           'can_move', x.able AND x.status = 'active' AND x.dept IS NOT NULL AND x.passes AND EXISTS (SELECT 1 FROM marketplace.step_targets(x.id)),
           'can_put_back', x.able AND x.status = 'active' AND x.owner_id IS NOT NULL AND (x.lead OR x.mine),
           'can_do', x.able AND x.status = 'active' AND (x.dept IS NULL OR x.mine OR (x.owner_id IS NULL AND x.inside)),
           'checker', x.able AND x.status = 'awaiting_approval' AND NOT x.approval_route AND (x.dept IS NULL OR x.checks),
           'worked', x.worked,
           'can_send_back', x.able AND (x.status = 'active' OR (x.status = 'awaiting_approval' AND NOT x.approval_route))
              AND (x.dept IS NULL OR x.checks OR x.mine OR (x.owner_id IS NULL AND x.inside)))
    FROM (SELECT s.id, s.status, s.owner_id, s.rejection_reason, sd.approval_route, d.key AS dept, d.name AS dept_name, institution.can_work_on(p_member, l.id) AND l.status = 'active' AS able,
                 coalesce(s.owner_id = p_member, false) AS mine, coalesce(r.role <> 'looks', false) AS inside, coalesce(r.role IN ('checks', 'head'), false) AS checks,
                 d.key IS NULL OR coalesce(r.role IN ('checks', 'head'), false) OR r.admin AS lead,
                 d.key IS NULL OR coalesce(r.role IN ('checks', 'head'), false) OR r.admin OR (coalesce(s.owner_id = p_member, false) AND (institution.work_rules(l.institution_id) ->> 'holders')::boolean) AS passes,
                 coalesce(s.submitted_by IN (me.auth_user_id, me.id) OR (d.key IS NOT NULL AND s.owner_id = p_member)
                   OR EXISTS (SELECT 1 FROM marketplace.step_event e WHERE e.stage_id = s.id AND e.what = 'submitted' AND e.by_member = p_member), false) AS worked
            FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id JOIN institution.pipeline_stage_def sd ON sd.id = s.stage_def_id
            LEFT JOIN institution.department d ON d.institution_id = l.institution_id AND d.key = s.department_key AND d.removed_at IS NULL
            LEFT JOIN institution.member me ON me.id = p_member
            CROSS JOIN LATERAL (SELECT institution.role_in(p_member, l.institution_id, s.department_key) AS role, institution.is_bank_admin(p_member) AS admin) r
           WHERE s.id = p_stage) x
    LEFT JOIN institution.member o ON o.id = x.owner_id
$$;

/** Take, give or put back a step that is being worked on, or move it to another department. Its deadline stays as it is. */
DROP FUNCTION marketplace.step_act(uuid, uuid, text, uuid, text);
CREATE FUNCTION marketplace.step_act(p_member uuid, p_stage uuid, p_what text, p_to uuid DEFAULT NULL, p_reason text DEFAULT NULL, p_department text DEFAULT NULL) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE w jsonb; s record; d institution.department; v_reason text := nullif(btrim(p_reason), ''); v_me text; v_to text; v_leads jsonb; t record;
BEGIN
  SELECT i.*, l.institution_id, l.request_id INTO s FROM marketplace.pipeline_stage_instance i JOIN marketplace.loan_pipeline l ON l.id = i.pipeline_id
   WHERE i.id = p_stage FOR UPDATE OF l, i;
  IF NOT FOUND THEN RAISE EXCEPTION 'STEP_NOT_FOUND'; END IF;
  w := marketplace.step_work(p_member, p_stage);
  d := institution.department_row(s.institution_id, s.department_key);
  IF s.status <> 'active' THEN RAISE EXCEPTION 'STEP_REFUSED: %', CASE s.status WHEN 'awaiting_approval' THEN 'It waits to be checked. Send it back first.' ELSE 'This step is not open.' END; END IF;
  IF length(v_reason) > 300 THEN RAISE EXCEPTION 'STEP_REFUSED: Keep the reason under 300 characters.'; END IF;
  SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) INTO v_me FROM institution.member m WHERE m.id = p_member;
  -- Passed on by whoever has it: those who lead the department hear of it.
  v_leads := CASE WHEN (w ->> 'mine')::boolean THEN institution.leads_of(s.institution_id, d.key) - p_member::text - coalesce(p_to::text, '') ELSE '[]' END;

  IF p_what = 'take' THEN
    IF NOT (w ->> 'can_take')::boolean THEN RAISE EXCEPTION 'STEP_REFUSED: %', CASE WHEN s.owner_id = p_member THEN 'You already have it.' WHEN s.owner_id IS NOT NULL THEN (w ->> 'owner') || ' already has it.'
        ELSE coalesce('Only people in ' || d.name || ' can take it.', 'You can''t work on this deal.') END; END IF;
    UPDATE marketplace.pipeline_stage_instance SET owner_id = p_member, owned_at = clock_timestamp(), updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.step_note(p_stage, 'taken', p_member, p_member, NULL);
  ELSIF p_what = 'give' THEN
    IF NOT (w ->> 'can_give')::boolean THEN RAISE EXCEPTION 'STEP_REFUSED: %', coalesce(institution.who_passes_on(s.institution_id, d.name), 'You can''t work on this deal.'); END IF;
    IF p_to IS NULL OR (d.id IS NOT NULL AND coalesce(institution.role_in(p_to, s.institution_id, d.key), 'looks') = 'looks') THEN RAISE EXCEPTION 'STEP_REFUSED: Choose someone who works in %.', coalesce(d.name, 'your bank'); END IF;
    IF NOT institution.can_work_on(p_to, s.pipeline_id) OR institution.is_away(p_to) THEN RAISE EXCEPTION 'STEP_REFUSED: They are away, or can''t work on this deal.'; END IF;
    IF s.owner_id = p_to THEN RAISE EXCEPTION 'STEP_REFUSED: They already have it.'; END IF;
    UPDATE marketplace.pipeline_stage_instance SET owner_id = p_to, owned_at = clock_timestamp(), updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.step_note(p_stage, 'given', p_to, p_member, v_reason);
    IF p_to <> p_member THEN PERFORM marketplace.tell_step(p_stage, jsonb_build_array(p_to), 'step_given', 'A deal step for you', v_reason); END IF;
    SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) INTO v_to FROM institution.member m WHERE m.id = p_to;
    PERFORM marketplace.tell_step(p_stage, v_leads, 'step_given', v_me || ' gave a deal step to ' || v_to, v_reason);
  ELSIF p_what = 'put_back' THEN
    IF NOT (w ->> 'can_put_back')::boolean THEN RAISE EXCEPTION 'STEP_REFUSED: Only whoever has it, or a checker or head, can put it back.'; END IF;
    PERFORM marketplace.step_note(p_stage, 'put_back', NULL, p_member, v_reason);
    UPDATE marketplace.pipeline_stage_instance SET owner_id = NULL, owned_at = NULL, updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.settle_step(p_stage, s.owner_id);
  ELSIF p_what = 'move' THEN
    IF NOT (w ->> 'can_give')::boolean OR d.id IS NULL THEN RAISE EXCEPTION 'STEP_REFUSED: %', coalesce(institution.who_passes_on(s.institution_id, d.name), 'This step has no department.'); END IF;
    SELECT * INTO t FROM marketplace.step_targets(p_stage) x WHERE x.key = p_department;
    IF NOT FOUND THEN RAISE EXCEPTION 'STEP_REFUSED: %', coalesce('The workflow lets these do this step: ' || d.name || ', ' || (SELECT string_agg(x.name, ', ') FROM marketplace.step_targets(p_stage) x) || '.',
        'The workflow lets only ' || d.name || ' do this step.'); END IF;
    IF v_reason IS NULL THEN RAISE EXCEPTION 'STEP_REFUSED: Say why it moves. The other department reads it.'; END IF;
    PERFORM marketplace.move_step(p_stage, t.key, p_member, v_reason);
    PERFORM marketplace.tell_step(p_stage, v_leads, 'step_given', v_me || ' moved a deal step to ' || t.name, v_reason);
  ELSE RAISE EXCEPTION 'STEP_REFUSED: Unknown action.';
  END IF;
END $$;

/** To another department, which shares it its own way and whose head hears why. A step that belongs to whoever made the offer takes the
    request with it, so that the later steps of that kind go there too. */
CREATE FUNCTION marketplace.move_step(p_stage uuid, p_to text, p_by uuid, p_reason text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE s record; d institution.department; v_offer boolean; who uuid;
BEGIN
  SELECT i.*, l.institution_id, l.request_id, l.bid_id INTO s FROM marketplace.pipeline_stage_instance i JOIN marketplace.loan_pipeline l ON l.id = i.pipeline_id WHERE i.id = p_stage;
  d := institution.department_row(s.institution_id, p_to);
  SELECT '@offer' = ANY (institution.departments_named(sd)) AND s.department_key = marketplace.offer_department(s.pipeline_id) AND 'inst:marketplace' = ANY (d.opens)
    INTO v_offer FROM institution.pipeline_stage_def sd WHERE sd.id = s.stage_def_id;
  IF s.status = 'awaiting_approval' THEN   -- the work is done: whoever did it stays, and the checkers are others
    UPDATE marketplace.pipeline_stage_instance SET department_key = d.key, updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.step_note(p_stage, 'moved', s.owner_id, p_by, p_reason);
    PERFORM marketplace.tell_step(p_stage, institution.people_in(s.institution_id, d.key, 'checks', 'head') - coalesce(s.owner_id::text, ''), 'step_to_check', 'A step to check in ' || d.name, p_reason);
    RETURN;
  END IF;
  UPDATE marketplace.pipeline_stage_instance SET department_key = d.key, owner_id = NULL, owned_at = NULL, updated_at = now() WHERE id = p_stage;
  PERFORM marketplace.step_note(p_stage, 'moved', NULL, p_by, p_reason);
  PERFORM marketplace.settle_step(p_stage, NULL, 'A deal step for you', 'step_given', p_reason);
  SELECT i.owner_id INTO who FROM marketplace.pipeline_stage_instance i WHERE i.id = p_stage;
  IF who IS NOT NULL THEN
    PERFORM marketplace.tell_step(p_stage, institution.leads_of(s.institution_id, d.key) - who::text - coalesce(p_by::text, ''), 'step_given', 'A deal step moved to ' || d.name, p_reason);
  END IF;
  IF v_offer THEN
    INSERT INTO marketplace.request_section (institution_id, request_id, section_key, section_name, why, offered_at, owner_id, owned_at)
    SELECT s.institution_id, s.request_id, d.key, d.name, '{"moved": true}', b.created_at, who, CASE WHEN who IS NOT NULL THEN clock_timestamp() END FROM marketplace.bid b WHERE b.id = s.bid_id
    ON CONFLICT (institution_id, request_id) DO UPDATE SET section_key = excluded.section_key, section_name = excluded.section_name, why = excluded.why, owner_id = excluded.owner_id, owned_at = excluded.owned_at;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id, by_member, reason) VALUES (s.institution_id, s.request_id, 'moved', d.name, who, p_by, p_reason);
  END IF;
END $$;

/** Every few minutes: tell about late steps, and find somebody for the steps of who has left. */
CREATE OR REPLACE FUNCTION marketplace.run_steps() RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE r record; told int := 0; shared int := 0;
BEGIN
  IF NOT pg_try_advisory_xact_lock(hashtextextended('run_steps', 0)) THEN RETURN NULL; END IF;
  FOR r IN SELECT s.id, s.owner_id, s.department_key, marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused, l.institution_id) < now() AND s.late_told_at IS NULL AS late, l.id AS deal, l.institution_id,
                  (institution.department_row(l.institution_id, s.department_key)).id IS NOT NULL AS has_department
             FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active'
            WHERE s.status IN ('active', 'awaiting_approval') ORDER BY s.sla_due_at LIMIT 5000 FOR UPDATE OF s SKIP LOCKED LOOP
    IF r.has_department AND ((r.owner_id IS NOT NULL AND (coalesce(institution.role_in(r.owner_id, r.institution_id, r.department_key), 'looks') = 'looks' OR NOT institution.can_work_on(r.owner_id, r.deal)))
         OR (r.owner_id IS NULL AND marketplace.next_for_step(r.id) IS NOT NULL)) THEN
      PERFORM marketplace.settle_step(r.id, r.owner_id);
      shared := shared + 1;
      SELECT s.owner_id INTO r.owner_id FROM marketplace.pipeline_stage_instance s WHERE s.id = r.id;
    END IF;
    IF r.late THEN
      UPDATE marketplace.pipeline_stage_instance SET late_told_at = now() WHERE id = r.id;
      PERFORM marketplace.step_note(r.id, 'late', r.owner_id, NULL, NULL);
      IF r.has_department OR r.owner_id IS NOT NULL THEN
        PERFORM marketplace.tell_step(r.id, institution.leads_of(r.institution_id, r.department_key) || coalesce(to_jsonb(r.owner_id), '[]'), 'step_late', 'A deal step is late');
      ELSE
        INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
        VALUES (r.institution_id, 'step_late', 'A deal step is late', 'Nobody has it.', '/deals/' || r.deal, jsonb_build_object('pipeline_id', r.deal, 'stage_id', r.id));
      END IF;
      told := told + 1;
    END IF;
  END LOOP;
  RETURN jsonb_build_object('late', told, 'shared', shared);
END $$;

/** Away until a day (null: until back), or back. Themselves, a head of theirs, or an administrator. p_pass_on: what waits for them goes to others now. */
CREATE OR REPLACE FUNCTION institution.set_member_away(p_member uuid, p_away boolean, p_until date DEFAULT NULL, p_pass_on boolean DEFAULT false) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE me record; r record; n integer := 0;
BEGIN
  SELECT * INTO me FROM institution.current_member_ctx_v2();
  IF me.member_id IS NULL OR NOT EXISTS (SELECT 1 FROM institution.department_member dm WHERE dm.member_id = p_member AND dm.institution_id = me.institution_id) THEN RAISE EXCEPTION 'SECTION_NOT_FOUND'; END IF;
  IF p_member <> me.member_id AND NOT me.is_admin AND NOT institution.heads(me.member_id, p_member) THEN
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
/** Does one person lead a department the other is in? */
CREATE FUNCTION institution.heads(p_head uuid, p_member uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT EXISTS (SELECT 1 FROM institution.department_member h JOIN institution.department_member dm ON dm.department_id = h.department_id AND dm.member_id = p_member WHERE h.member_id = p_head AND h.role = 'head')
$$;

-- 7. Everything one person has, in one go ------------------------------------------------------------
/** What somebody has open. request: one they look after, or whose deal they do. step: under way. done: a step of an open deal that they
    finished or sent for checking, which may come back. task: something they were asked. */
CREATE FUNCTION institution.cases_of(p_member uuid) RETURNS TABLE (kind text, department_key text, request_id uuid, pipeline_id uuid, stage_id uuid, task_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT 'request', q.section_key, q.request_id, l.id, NULL::uuid, NULL::uuid
    FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id LEFT JOIN marketplace.loan_pipeline l ON l.request_id = q.request_id AND l.institution_id = q.institution_id
   WHERE q.owner_id = p_member AND q.declined_at IS NULL
     AND CASE WHEN l.id IS NOT NULL THEN l.status = 'active'
              ELSE (r.status IN ('open', 'bidding') AND r.bid_window_closes_at > now())
                OR EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = q.request_id AND b.institution_id = q.institution_id AND b.status IN ('submitted', 'under_review', 'accepted')) END
  UNION ALL
  SELECT CASE WHEN s.status = 'active' AND s.owner_id = p_member THEN 'step' ELSE 'done' END, s.department_key, l.request_id, l.id, s.id, NULL
    FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active'
   WHERE (s.owner_id = p_member OR s.id IN (SELECT e.stage_id FROM marketplace.step_event e WHERE e.owner_id = p_member))
     AND s.department_key IS NOT NULL AND s.started_at IS NOT NULL AND s.status <> 'skipped' AND marketplace.step_keeper(s.id) = p_member
  UNION ALL
  SELECT 'task', NULL, l.request_id, l.id, NULL, t.id FROM marketplace.deal_task t JOIN marketplace.loan_pipeline l ON l.id = t.pipeline_id WHERE t.assignee_id = p_member AND t.status = 'open'
$$;

/** Everything one person has open goes to a colleague, or (p_to null) back to each department to share out. Their head, for what is in
    their own departments; an administrator; or they themselves where the bank lets people pass their cases on. What the colleague can't
    take stays where it is and is counted, with the reason. Seats on a credit committee do not move: that is what cover is for. */
CREATE FUNCTION institution.hand_over(p_from uuid, p_to uuid DEFAULT NULL, p_reason text DEFAULT NULL) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE me record; f record; c record; v_to text; v_reason text := nullif(btrim(p_reason), ''); v_why text; v_id text; v_passed jsonb := '[]'; v_tasks int := 0; v_left jsonb := '{}'; v_said text; v_heads jsonb := '[]';
BEGIN
  SELECT x.*, coalesce(nullif(btrim(m.full_name), ''), m.email) AS name INTO me FROM institution.current_member_ctx_v2() x JOIN institution.member m ON m.id = x.member_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'HANDOVER_NOT_FOUND'; END IF;
  SELECT m.id, coalesce(nullif(btrim(m.full_name), ''), m.email) AS name INTO f FROM institution.member m WHERE m.id = p_from AND m.institution_id = me.institution_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'HANDOVER_NOT_FOUND'; END IF;
  IF NOT (me.is_admin OR institution.heads(me.member_id, p_from) OR (p_from = me.member_id AND (institution.work_rules(me.institution_id) ->> 'holders')::boolean)) THEN
    RAISE EXCEPTION 'HANDOVER_REFUSED: Only their head or an administrator can hand over everything they have.'; END IF;
  IF length(v_reason) > 300 THEN RAISE EXCEPTION 'HANDOVER_REFUSED: Keep the reason under 300 characters.'; END IF;
  IF p_to IS NOT NULL THEN
    SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) INTO v_to FROM institution.member m
     WHERE m.id = p_to AND m.institution_id = me.institution_id AND m.active AND m.deactivated_at IS NULL AND m.id <> p_from;
    IF NOT FOUND THEN RAISE EXCEPTION 'HANDOVER_REFUSED: Choose a colleague who can take it.'; END IF;
    IF institution.is_away(p_to) THEN RAISE EXCEPTION 'HANDOVER_REFUSED: % is away.', v_to; END IF;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || me.institution_id, 0)), pg_advisory_xact_lock(hashtextextended('departments:' || me.institution_id, 0));

  FOR c IN SELECT x.*, d.name AS department, r.product_id FROM institution.cases_of(p_from) x JOIN marketplace.request r ON r.id = x.request_id
             LEFT JOIN institution.department d ON d.institution_id = me.institution_id AND d.key = x.department_key LOOP
    v_id := coalesce(c.task_id, c.pipeline_id, c.request_id)::text;
    v_why := CASE
      WHEN NOT (me.is_admin OR p_from = me.member_id OR c.department_key IS NULL OR coalesce(institution.role_in(me.member_id, me.institution_id, c.department_key) = 'head', false)) THEN 'You don''t lead ' || coalesce(c.department, 'that department') || '.'
      WHEN c.kind = 'task' AND p_to IS NULL THEN 'A task needs a person. Choose a colleague for it.'
      WHEN p_to IS NULL THEN NULL
      WHEN c.department_key IS NOT NULL AND coalesce(institution.role_in(p_to, me.institution_id, c.department_key), 'looks') = 'looks' THEN v_to || ' doesn''t work in ' || coalesce(c.department, 'that department') || '.'
      WHEN NOT CASE WHEN c.pipeline_id IS NULL THEN institution.may_price(p_to, c.product_id) ELSE institution.can_work_on(p_to, c.pipeline_id) END THEN v_to || ' doesn''t work on this product.'
      WHEN c.kind = 'task' AND EXISTS (SELECT 1 FROM marketplace.deal_task k WHERE k.id = c.task_id AND k.question AND k.asked_by = p_to) THEN v_to || ' asked the question.' END;
    IF v_why IS NOT NULL THEN
      v_left := v_left || jsonb_build_object(v_why, coalesce(v_left -> v_why, '[]') || to_jsonb(v_id)); CONTINUE; END IF;
    IF c.kind = 'request' AND p_to IS NULL THEN
      INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member, reason)
      SELECT q.institution_id, q.request_id, 'handed_over', q.section_name, me.member_id, v_reason FROM marketplace.request_section q WHERE q.institution_id = me.institution_id AND q.request_id = c.request_id;
      PERFORM institution.reshare(me.institution_id, c.request_id, p_from);
    ELSIF c.kind = 'request' THEN
      UPDATE marketplace.request_section SET owner_id = p_to, owned_at = clock_timestamp() WHERE institution_id = me.institution_id AND request_id = c.request_id;
      INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id, by_member, reason)
      SELECT q.institution_id, q.request_id, 'handed_over', q.section_name, p_to, me.member_id, v_reason FROM marketplace.request_section q WHERE q.institution_id = me.institution_id AND q.request_id = c.request_id;
    ELSIF c.kind = 'task' THEN
      UPDATE marketplace.deal_task SET assignee_id = p_to WHERE id = c.task_id;
      v_tasks := v_tasks + 1; CONTINUE;
    ELSE
      PERFORM marketplace.step_note(c.stage_id, 'handed_over', p_to, me.member_id, v_reason);
      IF c.kind = 'step' THEN
        UPDATE marketplace.pipeline_stage_instance SET owner_id = p_to, owned_at = CASE WHEN p_to IS NOT NULL THEN clock_timestamp() END, updated_at = now() WHERE id = c.stage_id;
        IF p_to IS NULL THEN PERFORM marketplace.settle_step(c.stage_id, p_from); END IF;
      END IF;
    END IF;
    IF NOT v_passed ? v_id THEN v_passed := v_passed || to_jsonb(v_id); END IF;
    IF p_from = me.member_id THEN v_heads := v_heads || institution.leads_of(me.institution_id, c.department_key); END IF;
  END LOOP;

  v_said := concat_ws(' and ', jsonb_array_length(v_passed) || CASE jsonb_array_length(v_passed) WHEN 1 THEN ' case' ELSE ' cases' END, CASE WHEN v_tasks > 0 THEN v_tasks || CASE v_tasks WHEN 1 THEN ' task' ELSE ' tasks' END END);
  IF jsonb_array_length(v_passed) + v_tasks > 0 THEN
    INSERT INTO public.portal_notifications (institution_id, member_id, kind, title, body, link, metadata)
    SELECT me.institution_id, m.id, 'handed_over', CASE m.id WHEN p_to THEN f.name || '''s work is now yours' WHEN p_from THEN 'Your work went to ' || coalesce(v_to, 'your department') ELSE f.name || '''s work went to ' || coalesce(v_to, 'the department') END,
           concat_ws('. ', v_said, v_reason), '/tasks', '{}'
      FROM (SELECT p_to AS id UNION SELECT p_from UNION SELECT h::uuid FROM jsonb_array_elements_text(v_heads) h) w JOIN institution.member m ON m.id = w.id AND m.active AND m.deactivated_at IS NULL AND m.id <> me.member_id;
  END IF;
  RETURN jsonb_build_object('cases', jsonb_array_length(v_passed), 'tasks', v_tasks, 'left', (
    SELECT coalesce(jsonb_agg(jsonb_build_object('why', k, 'count', (SELECT count(DISTINCT i) FROM jsonb_array_elements_text(v) i)) ORDER BY k), '[]') FROM jsonb_each(v_left) e(k, v)));
END $$;

-- 8. Who signs a credit decision ------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION private.approvals_is_eligible(p_stage_instance uuid, p_actor uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'institution', 'public' AS $$
DECLARE v record;
BEGIN
  SELECT si.id, sd.stage_type, sd.committee_id, sd.approver_role, sd.department_key, sd.department_role, i.institution_id, i.entity_id INTO v
    FROM approval_stage_instance si JOIN approval_stage_def sd ON sd.id = si.stage_def_id JOIN approval_instance i ON i.id = si.instance_id WHERE si.id = p_stage_instance;
  IF NOT FOUND THEN RETURN false; END IF;

  IF v.stage_type = 'committee' THEN
    RETURN EXISTS (SELECT 1 FROM committee_member cm WHERE cm.committee_id = v.committee_id AND cm.member_id = p_actor
        AND cm.is_voting AND cm.valid_from <= current_date AND (cm.valid_to IS NULL OR cm.valid_to >= current_date));
  ELSIF v.department_key IS NOT NULL THEN
    -- The checkers or the head of one department. '@offer': of the one that made this offer.
    RETURN EXISTS (SELECT 1 FROM institution.member m WHERE m.auth_user_id = p_actor AND m.institution_id = v.institution_id AND m.active
        AND institution.role_in(m.id, v.institution_id, CASE v.department_key WHEN '@offer' THEN marketplace.offer_department(v.entity_id) ELSE v.department_key END)
            = ANY (CASE v.department_role WHEN 'head' THEN ARRAY['head'] ELSE ARRAY['checks', 'head'] END));
  ELSIF v.stage_type IN ('single', 'dual', 'checklist', 'external_hold') THEN
    -- Chains from before db/150: a role in the whole bank, or anyone.
    RETURN EXISTS (SELECT 1 FROM institution.member m WHERE m.auth_user_id = p_actor AND m.institution_id = v.institution_id AND m.active
        AND (v.approver_role IS NULL OR m.member_role = v.approver_role));
  END IF;
  RETURN false;
END $$;
/** Who signs a stage of a credit chain, in words: "a checker of Credit risk". p_deal names the department that made this offer. */
CREATE FUNCTION institution.signer_words(sd institution.approval_stage_def, p_institution uuid, p_deal uuid DEFAULT NULL) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT CASE WHEN sd.committee_id IS NOT NULL THEN (SELECT 'the ' || c.name || CASE WHEN c.name ILIKE '%committee%' THEN '' ELSE ' committee' END FROM institution.approval_committee c WHERE c.id = sd.committee_id)
    WHEN sd.department_key IS NOT NULL THEN CASE sd.department_role WHEN 'head' THEN 'the head of ' ELSE 'a checker of ' END
      || coalesce((SELECT d.name FROM institution.department d WHERE d.institution_id = p_institution
                      AND d.key = CASE WHEN sd.department_key = '@offer' AND p_deal IS NOT NULL THEN marketplace.offer_department(p_deal) ELSE sd.department_key END), 'whoever made the offer')
    WHEN sd.approver_role IS NOT NULL THEN 'anyone with the ' || replace(sd.approver_role, '_', ' ') || ' role' ELSE 'anyone in the bank' END
$$;

-- 9. Changing departments -----------------------------------------------------------------------------------
/** Why a department can't do this step, or nothing. '@offer' asks it of every department that makes offers. */
CREATE FUNCTION institution.cannot_do_step(p_institution uuid, p_key text, p_label text, p_two boolean) RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT x.said FROM institution.department d
    CROSS JOIN LATERAL (SELECT count(*) FILTER (WHERE dm.role <> 'looks') AS able, count(*) FILTER (WHERE dm.role IN ('checks', 'head')) AS checks
                          FROM institution.department_member dm JOIN institution.member m ON m.id = dm.member_id AND m.active AND m.deactivated_at IS NULL WHERE dm.department_id = d.id) n
    CROSS JOIN LATERAL (SELECT CASE
        WHEN NOT 'inst:pipeline' = ANY (d.opens) THEN format('%s does "%s", so its people must open Deals.', d.name, p_label)
        WHEN n.checks = 0 THEN format('%s does "%s", so it needs a checker or head: they give out the work and hear when it is late.', d.name, p_label)
        WHEN p_two AND n.able < 2 THEN format('%s needs two people for "%s": one does it, another checks it.', d.name, p_label) END AS said) x
   WHERE d.institution_id = p_institution AND d.removed_at IS NULL AND x.said IS NOT NULL AND (d.key = p_key OR (p_key = '@offer' AND 'inst:marketplace' = ANY (d.opens)))
  UNION ALL
  SELECT format('"%s": choose one of your departments.', p_label)
   WHERE p_key <> '@offer' AND (institution.department_row(p_institution, p_key)).id IS NULL
$$;

/** The stages of a credit chain that nobody could sign. p_template null: of every chain in force. */
CREATE FUNCTION institution.cannot_sign(p_institution uuid, p_template uuid DEFAULT NULL) RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT format('Credit approval "%s" is signed by %s of %s, and there %s.', sd.name, CASE sd.department_role WHEN 'head' THEN 'the head' ELSE 'a checker' END, coalesce(d.name, sd.department_key),
                CASE WHEN d.removed THEN 'is no such department' WHEN sd.stage_type = 'dual' THEN 'must be two' ELSE 'is none' END)
    FROM institution.approval_stage_def sd JOIN institution.approval_template t ON t.id = sd.template_id
    LEFT JOIN LATERAL (SELECT x.name, x.removed_at IS NOT NULL AS removed, count(m.id) FILTER (WHERE dm.role = 'head') AS heads, count(m.id) FILTER (WHERE dm.role IN ('checks', 'head')) AS checks
                         FROM institution.department x LEFT JOIN institution.department_member dm ON dm.department_id = x.id LEFT JOIN institution.member m ON m.id = dm.member_id AND m.active AND m.deactivated_at IS NULL
                        WHERE x.institution_id = p_institution AND (x.key = sd.department_key OR (sd.department_key = '@offer' AND x.removed_at IS NULL AND 'inst:marketplace' = ANY (x.opens))) GROUP BY x.id) d ON true
   WHERE t.institution_id = p_institution AND sd.department_key IS NOT NULL AND CASE WHEN p_template IS NULL THEN t.status IN ('active', 'pending_activation') ELSE t.id = p_template END
     AND (d.name IS NULL OR d.removed OR CASE sd.department_role WHEN 'head' THEN d.heads ELSE d.checks END < CASE sd.stage_type WHEN 'dual' THEN 2 ELSE 1 END)
$$;

/** What would stop work, one sentence each: requests, steps or approvals that nobody can do, and people who open nothing. A change may
    not add one; what is already there (somebody left the bank) is shown to administrators and never blocks them. */
CREATE FUNCTION institution.department_problems(p_institution uuid) RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  WITH d AS (SELECT x.*, n.works, n.checks, n.able FROM institution.department x CROSS JOIN LATERAL (
               SELECT count(*) FILTER (WHERE dm.role = 'works') AS works, count(*) FILTER (WHERE dm.role IN ('checks', 'head')) AS checks, count(*) FILTER (WHERE dm.role <> 'looks') AS able
                 FROM institution.department_member dm JOIN institution.member m ON m.id = dm.member_id AND m.active AND m.deactivated_at IS NULL WHERE dm.department_id = x.id) n
              WHERE x.institution_id = p_institution AND x.removed_at IS NULL),
  pol AS (SELECT nullif(institution.work_rules(p_institution) -> 'requests', 'null') AS r),
  goes AS (SELECT r ->> 'default' AS key FROM pol WHERE r IS NOT NULL UNION SELECT y ->> 'department' FROM pol, jsonb_array_elements(r -> 'rules') y
           UNION SELECT d.late -> 'then' ->> 'to' FROM d WHERE d.late -> 'then' ->> 'to' IS NOT NULL),
  steps AS (SELECT DISTINCT k AS key, s.label, s.requires_maker_checker AND NOT s.approval_route AS two
              FROM institution.pipeline_stage_def s, unnest(institution.departments_named(s)) k WHERE s.institution_id = p_institution AND s.is_active)
  SELECT d.name || ': somebody must do the work to have it shared ' || CASE d.give WHEN 'turn' THEN 'in turn.' ELSE 'by who has fewest.' END FROM d WHERE d.give IN ('turn', 'least') AND d.works = 0
  UNION ALL SELECT d.name || ': add a head, or a checker. They give out the work, or hear of it, the way you chose.' FROM d WHERE d.checks = 0 AND (d.give = 'head' OR d.tell = 'heads' OR d.late IS NOT NULL)
  UNION ALL SELECT d.name || ' gets new requests, so its people must open Requests, and one must do the work, check or lead.' FROM goes JOIN d ON d.key = goes.key WHERE NOT 'inst:marketplace' = ANY (d.opens) OR d.able = 0
  UNION ALL SELECT d.name || ' gets new requests, and nobody in it can approve an offer. Add a checker or a head.' FROM goes JOIN d ON d.key = goes.key
             WHERE d.checks = 0 AND d.able > 0 AND NOT (institution.work_rules(p_institution) ->> 'admins')::boolean AND governance.four_eyes_required(p_institution, 'bid.submit')
  UNION ALL SELECT 'New requests are still sent to ' || coalesce((SELECT x.name FROM institution.department x WHERE x.institution_id = p_institution AND x.key = goes.key), goes.key) || '. Change that first, in Workflows.'
              FROM goes WHERE NOT EXISTS (SELECT 1 FROM d WHERE d.key = goes.key)
  UNION ALL SELECT institution.cannot_do_step(p_institution, steps.key, steps.label, steps.two) FROM steps
  UNION ALL SELECT institution.cannot_sign(p_institution)
  UNION ALL SELECT format('Automatic offer rule "%s" names %s, which is gone.', r.name, coalesce((SELECT x.name FROM institution.department x WHERE x.institution_id = p_institution AND x.key = k), k))
              FROM autobid.rule r JOIN autobid.rule_version v ON v.id IN (r.live_version_id, r.current_version_id), LATERAL (SELECT DISTINCT y #>> '{}' AS k FROM jsonb_path_query(v.predicate, 'strict $.** ? (@.field == "department").value') z,
                     LATERAL (SELECT jsonb_array_elements(CASE jsonb_typeof(z) WHEN 'array' THEN z ELSE jsonb_build_array(z) END) AS y) u) n
             WHERE r.institution_id = p_institution AND r.status <> 'retired' AND NOT EXISTS (SELECT 1 FROM d WHERE d.key = n.k)
  UNION ALL SELECT format('Approval rule %s names %s, which is gone.', r.priority, coalesce((SELECT x.name FROM institution.department x WHERE x.institution_id = p_institution AND x.key = k), k))
              FROM institution.doa_rule r, jsonb_array_elements_text(CASE WHEN jsonb_typeof(r.conditions -> 'departments') = 'array' THEN r.conditions -> 'departments' ELSE '[]' END) k
             WHERE r.institution_id = p_institution AND r.status = 'active' AND NOT EXISTS (SELECT 1 FROM d WHERE d.key = k)
  UNION ALL SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) || ' is in no department, so they open nothing. Give them one.' FROM institution.member m
             WHERE m.institution_id = p_institution AND m.active AND m.deactivated_at IS NULL AND NOT institution.is_bank_admin(m.id) AND NOT EXISTS (SELECT 1 FROM institution.department_member dm WHERE dm.member_id = m.id)
$$;
/** Refuses a change that would stop work, or that mixes roles that can't go together. */
CREATE FUNCTION institution.check_departments(p_institution uuid, p_was text[]) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v text;
BEGIN
  SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) || CASE WHEN institution.is_bank_admin(m.id) THEN ' is an administrator, so they can''t "only look".' ELSE ' only looks in one department and works in another. Looking is for everything they open.' END INTO v
    FROM institution.department_member dm JOIN institution.member m ON m.id = dm.member_id
   WHERE dm.institution_id = p_institution GROUP BY m.id HAVING bool_or(dm.role = 'looks') AND (bool_or(dm.role <> 'looks') OR institution.is_bank_admin(m.id)) LIMIT 1;
  IF v IS NULL THEN SELECT p INTO v FROM institution.department_problems(p_institution) p WHERE NOT p = ANY (p_was) LIMIT 1; END IF;
  IF v IS NOT NULL THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %', v; END IF;
END $$;

/** One department as it is sent, shown and compared. */
CREATE FUNCTION institution.department_doc(p_institution uuid, p_key text) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('key', d.key, 'name', d.name, 'about', d.about, 'opens', (SELECT coalesce(jsonb_agg(o ORDER BY o), '[]') FROM unnest(d.opens) o),
           'products', CASE WHEN d.products IS NOT NULL THEN (SELECT jsonb_agg(p ORDER BY p) FROM unnest(d.products) p) END,
           'people', (SELECT coalesce(jsonb_agg(jsonb_build_object('id', dm.member_id, 'role', dm.role) ORDER BY dm.since, dm.member_id), '[]')
                        FROM institution.department_member dm JOIN institution.member m ON m.id = dm.member_id AND m.active AND m.deactivated_at IS NULL WHERE dm.department_id = d.id),
           'give', d.give, 'see', d.see, 'offer', d.offer, 'tell', d.tell, 'auto', d.auto, 'late', d.late)
    FROM institution.department d WHERE d.institution_id = p_institution AND d.key = p_key AND d.removed_at IS NULL
$$;

/** All of them, to compare before and after a change. */
CREATE FUNCTION institution.departments_now(p_institution uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(jsonb_object_agg(d.key, institution.department_doc(p_institution, d.key)), '{}') FROM institution.department d WHERE d.institution_id = p_institution AND d.removed_at IS NULL
$$;

/** {"save": [department], "remove": [{"key", "to": where its open work goes, or null}]}: all of it, or none of it. */
CREATE FUNCTION institution.change_departments(p_institution uuid, p jsonb) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE x jsonb; o institution.department; t institution.department; r record; l jsonb; v text; v_id uuid; v_was text[]; v_shares boolean := institution.shares_work(p_institution);
BEGIN
  IF jsonb_typeof(p -> 'save') IS DISTINCT FROM 'array' OR jsonb_typeof(p -> 'remove') IS DISTINCT FROM 'array' OR (p -> 'save') || (p -> 'remove') = '[]' THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Nothing to change.'; END IF;
  IF jsonb_array_length((p -> 'save') || (p -> 'remove')) > 40 THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Change up to 40 departments at a time.'; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || p_institution, 0)), pg_advisory_xact_lock(hashtextextended('departments:' || p_institution, 0));
  v_was := ARRAY(SELECT institution.department_problems(p_institution));

  -- First out of the way, so that names can be swapped or used again inside one change.
  FOR x IN SELECT e FROM jsonb_array_elements(p -> 'remove') e LOOP
    UPDATE institution.department SET removed_at = now(), updated_at = now() WHERE institution_id = p_institution AND key = x ->> 'key' AND removed_at IS NULL;
    IF NOT FOUND THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: One of these departments is already gone. Refresh the page.'; END IF;
  END LOOP;
  UPDATE institution.department SET name = '~' || left(key, 39) WHERE institution_id = p_institution AND removed_at IS NULL AND key IN (SELECT e ->> 'key' FROM jsonb_array_elements(p -> 'save') e);

  FOR x IN SELECT e FROM jsonb_array_elements(p -> 'save') e LOOP
    v := btrim(regexp_replace(coalesce(x ->> 'name', ''), '\s+', ' ', 'g'));
    o := institution.department_row(p_institution, x ->> 'key');
    IF x - ARRAY['key', 'name', 'about', 'opens', 'products', 'people', 'give', 'see', 'offer', 'tell', 'auto', 'late'] <> '{}' THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: A department has something we don''t know.'; END IF;
    IF length(v) NOT BETWEEN 1 AND 40 THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Give every department a name of up to 40 characters.'; END IF;
    IF NOT coalesce(x ->> 'key' ~ '^[a-z0-9_]{1,40}$', false) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: it needs a key of its own.', v; END IF;
    IF EXISTS (SELECT 1 FROM institution.department d WHERE d.institution_id = p_institution AND d.removed_at IS NULL AND lower(d.name) = lower(v)) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Two departments are called %.', v; END IF;
    IF length(x ->> 'about') > 200 THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: describe it in up to 200 characters.', v; END IF;
    IF jsonb_typeof(x -> 'opens') IS DISTINCT FROM 'array' OR EXISTS (SELECT 1 FROM jsonb_array_elements(x -> 'opens') e WHERE NOT coalesce(e #>> '{}' ~ '^inst:[a-z_]+$', false) OR e #>> '{}' IN ('inst:bid_approval', 'inst:departments')) THEN
      RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: choose what its people open from the list.', v; END IF;
    IF coalesce(jsonb_typeof(x -> 'products'), 'null') NOT IN ('null', 'array') OR x -> 'products' = '[]' THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: choose its products, or all of them.', v; END IF;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements_text(nullif(x -> 'products', 'null')) e WHERE NOT EXISTS (
                 SELECT 1 FROM institution.product_config c WHERE c.institution_id = p_institution AND c.enabled AND c.product_id::text = e) AND NOT coalesce(e = ANY (o.products::text[]), false)) THEN
      RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: one of its products is not one your bank offers.', v; END IF;
    IF jsonb_typeof(x -> 'people') IS DISTINCT FROM 'array' OR jsonb_array_length(x -> 'people') > 500 OR EXISTS (SELECT 1 FROM jsonb_array_elements(x -> 'people') e WHERE NOT coalesce(e ->> 'role' IN ('works', 'checks', 'head', 'looks'), false)) THEN
      RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: choose its people, and what each of them does.', v; END IF;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements(x -> 'people') e WHERE NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id::text = e ->> 'id' AND m.institution_id = p_institution AND m.active AND m.deactivated_at IS NULL)) THEN
      RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: somebody in it is not an active member of your bank.', v; END IF;
    IF (SELECT count(*) <> count(DISTINCT e ->> 'id') FROM jsonb_array_elements(x -> 'people') e) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: somebody is in it twice.', v; END IF;
    IF NOT coalesce(x ->> 'give' IN ('open', 'turn', 'least', 'head') AND x ->> 'see' IN ('bank', 'department', 'own') AND x ->> 'offer' IN ('anyone', 'owner') AND x ->> 'tell' IN ('owner', 'everyone', 'heads')
                    AND jsonb_typeof(x -> 'auto') = 'boolean', false) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: choose how its work is shared.', v; END IF;
    l := nullif(x -> 'late', 'null');
    IF l IS NOT NULL THEN
      IF jsonb_typeof(l) <> 'object' OR l - 'hours' - 'then' <> '{}' OR jsonb_typeof(l -> 'hours') IS DISTINCT FROM 'number' OR (l ->> 'hours')::numeric NOT BETWEEN 1 AND 240 THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: a request is late after 1 to 240 hours.', v; END IF;
      IF nullif(l -> 'then', 'null') IS NOT NULL AND (jsonb_typeof(l -> 'then') <> 'object' OR (l -> 'then') - 'hours' - 'to' <> '{}' OR jsonb_typeof(l -> 'then' -> 'hours') IS DISTINCT FROM 'number' OR (l -> 'then' ->> 'hours')::numeric NOT BETWEEN 1 AND 240
           OR NOT coalesce(l -> 'then' ->> 'to' <> x ->> 'key', false)) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: a late request moves to another department after 1 to 240 more hours.', v; END IF;
    END IF;
    IF NOT v_shares AND (x ->> 'give', x ->> 'see', x ->> 'offer', x ->> 'tell', (x ->> 'auto')::boolean, l) IS DISTINCT FROM (coalesce(o.give, 'open'), coalesce(o.see, 'bank'), coalesce(o.offer, 'anyone'), coalesce(o.tell, 'owner'), coalesce(o.auto, true), o.late) THEN
      RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Sharing out work is not part of your package. Ask Ficium to add it.'; END IF;

    v_id := NULL;
    INSERT INTO institution.department AS d (institution_id, key, name, about, opens, products, give, see, offer, tell, auto, late)
    VALUES (p_institution, x ->> 'key', v, btrim(coalesce(x ->> 'about', '')), ARRAY(SELECT DISTINCT e FROM jsonb_array_elements_text(x -> 'opens') e ORDER BY 1),
            CASE WHEN jsonb_typeof(x -> 'products') = 'array' THEN ARRAY(SELECT DISTINCT e::uuid FROM jsonb_array_elements_text(x -> 'products') e ORDER BY 1) END, x ->> 'give', x ->> 'see', x ->> 'offer', x ->> 'tell', (x ->> 'auto')::boolean, l)
    ON CONFLICT (institution_id, key) DO UPDATE SET name = excluded.name, about = excluded.about, opens = excluded.opens, products = excluded.products, give = excluded.give, see = excluded.see, offer = excluded.offer,
           tell = excluded.tell, auto = excluded.auto, late = excluded.late, updated_at = now() WHERE d.removed_at IS NULL
    RETURNING d.id INTO v_id;
    IF v_id IS NULL THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %: its key belonged to a department you removed. Send it again with another one.', v; END IF;
    -- Somebody deactivated keeps their place, for the day they come back.
    DELETE FROM institution.department_member dm USING institution.member m WHERE dm.department_id = v_id AND m.id = dm.member_id AND m.active AND m.deactivated_at IS NULL
       AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(x -> 'people') e WHERE e ->> 'id' = m.id::text);
    INSERT INTO institution.department_member AS dm (department_id, member_id, institution_id, role)
    SELECT v_id, (e ->> 'id')::uuid, p_institution, e ->> 'role' FROM jsonb_array_elements(x -> 'people') WITH ORDINALITY y(e, i) ORDER BY i
    ON CONFLICT (department_id, member_id) DO UPDATE SET role = excluded.role WHERE dm.role <> excluded.role;
    UPDATE marketplace.request_section SET section_name = v WHERE institution_id = p_institution AND section_key = x ->> 'key' AND section_name <> v;
  END LOOP;

  FOR x IN SELECT e FROM jsonb_array_elements(p -> 'remove') e LOOP
    SELECT * INTO o FROM institution.department d WHERE d.institution_id = p_institution AND d.key = x ->> 'key';
    t := institution.department_row(p_institution, x ->> 'to');
    IF x ->> 'to' IS NOT NULL AND t.id IS NULL THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Choose the department that takes over the open work of %.', o.name; END IF;
    DELETE FROM institution.department_member WHERE department_id = o.id;
    FOR r IN SELECT q.request_id FROM marketplace.request_section q JOIN marketplace.request y ON y.id = q.request_id LEFT JOIN marketplace.loan_pipeline z ON z.request_id = q.request_id AND z.institution_id = q.institution_id
              WHERE q.institution_id = p_institution AND q.section_key = o.key AND q.declined_at IS NULL AND CASE WHEN z.id IS NOT NULL THEN z.status = 'active' ELSE y.status IN ('open', 'bidding', 'accepted') END LOOP
      IF t.id IS NULL THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: % still has open work. Choose the department that takes it over.', o.name; END IF;
      IF NOT 'inst:marketplace' = ANY (t.opens) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: % has requests, and the people of % don''t open Requests.', o.name, t.name; END IF;
      PERFORM institution.move_request(p_institution, r.request_id, t.key, NULL, o.name || ' was removed');
    END LOOP;
    FOR r IN SELECT s.id, sd.label FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline z ON z.id = s.pipeline_id AND z.status = 'active' JOIN institution.pipeline_stage_def sd ON sd.id = s.stage_def_id
              WHERE z.institution_id = p_institution AND s.department_key = o.key AND s.status IN ('active', 'awaiting_approval') LOOP
      IF t.id IS NULL THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: % still has open work. Choose the department that takes it over.', o.name; END IF;
      IF NOT EXISTS (SELECT 1 FROM marketplace.step_targets(r.id) y WHERE y.key = t.key) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: "%" is under way in %, and the workflow doesn''t let % do it.', r.label, o.name, t.name; END IF;
      PERFORM marketplace.move_step(r.id, t.key, NULL, o.name || ' was removed');
    END LOOP;
  END LOOP;
  PERFORM institution.check_departments(p_institution, v_was);
END $$;

/** One person's departments, all of them: [{"key", "role"}]. */
CREATE FUNCTION institution.set_departments(p_institution uuid, p_member uuid, p jsonb) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_was text[]; v text := institution.departments_wrong(p_institution, p);
BEGIN
  IF NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id = p_member AND m.institution_id = p_institution) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: This person is not in your bank.'; END IF;
  IF v IS NOT NULL AND NOT (p = '[]' AND institution.is_bank_admin(p_member)) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %', v; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('departments:' || p_institution, 0));
  v_was := ARRAY(SELECT institution.department_problems(p_institution));
  DELETE FROM institution.department_member dm USING institution.department d WHERE dm.member_id = p_member AND d.id = dm.department_id AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(p) e WHERE e ->> 'key' = d.key);
  INSERT INTO institution.department_member AS dm (department_id, member_id, institution_id, role)
  SELECT (institution.department_row(p_institution, e ->> 'key')).id, p_member, p_institution, e ->> 'role' FROM jsonb_array_elements(p) e
  ON CONFLICT (department_id, member_id) DO UPDATE SET role = excluded.role WHERE dm.role <> excluded.role;
  PERFORM institution.check_departments(p_institution, v_was);
END $$;
/** What is wrong with a list of departments for one person, or null. */
CREATE FUNCTION institution.departments_wrong(p_institution uuid, p jsonb) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT CASE WHEN jsonb_typeof(p) IS DISTINCT FROM 'array' OR p = '[]' THEN 'Choose at least one department.'
    WHEN EXISTS (SELECT 1 FROM jsonb_array_elements(p) e WHERE NOT coalesce(e ->> 'role' IN ('works', 'checks', 'head', 'looks'), false)) THEN 'Choose what they do in each department.'
    WHEN EXISTS (SELECT 1 FROM jsonb_array_elements(p) e WHERE (institution.department_row(p_institution, e ->> 'key')).id IS NULL) THEN 'One of these departments is gone. Refresh the page.'
    WHEN (SELECT count(*) <> count(DISTINCT e ->> 'key') FROM jsonb_array_elements(p) e) THEN 'A department is there twice.'
    WHEN (SELECT bool_or(e ->> 'role' = 'looks') AND bool_or(e ->> 'role' <> 'looks') FROM jsonb_array_elements(p) e) THEN 'Somebody who only looks does so in every department they are in.' END
$$;

/** Why these rules can't be used, in a sentence, or null. */
CREATE FUNCTION institution.work_policy_problem(p_institution uuid, p jsonb) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE q jsonb := nullif(p -> 'requests', 'null'); r jsonb; c jsonb; t text; i int := 0; fields jsonb; takes text[];
BEGIN
  IF jsonb_typeof(p) IS DISTINCT FROM 'object' OR p - ARRAY['requests', 'holders', 'admins'] <> '{}' OR NOT p ? 'requests' OR jsonb_typeof(p -> 'holders') IS DISTINCT FROM 'boolean' OR jsonb_typeof(p -> 'admins') IS DISTINCT FROM 'boolean' THEN
    RETURN 'Choose who passes cases on, and who sees them.'; END IF;
  IF q IS NULL THEN RETURN NULL; END IF;
  IF jsonb_typeof(q) <> 'object' OR q - ARRAY['rules', 'default', 'hours'] <> '{}' OR jsonb_typeof(q -> 'rules') IS DISTINCT FROM 'array' OR jsonb_typeof(q -> 'hours') IS DISTINCT FROM 'boolean' THEN RETURN 'Send the rules for new requests.'; END IF;
  SELECT coalesce(array_agg(d.key), '{}') INTO takes FROM institution.department d WHERE d.institution_id = p_institution AND d.removed_at IS NULL AND 'inst:marketplace' = ANY (d.opens);
  IF NOT coalesce(q ->> 'default' = ANY (takes), false) THEN RETURN 'Choose the department that takes everything no rule fits. Its people must open Requests.'; END IF;
  IF jsonb_array_length(q -> 'rules') > 60 THEN RETURN 'Use up to 60 rules.'; END IF;
  fields := institution.routing_fields(p_institution);
  FOR r IN SELECT x FROM jsonb_array_elements(q -> 'rules') x LOOP
    i := i + 1;
    IF jsonb_typeof(r) <> 'object' OR r - 'department' - 'when' <> '{}' OR jsonb_typeof(r -> 'when') IS DISTINCT FROM 'array' THEN RETURN format('Rule %s: a rule is a department and its conditions.', i); END IF;
    IF NOT coalesce(r ->> 'department' = ANY (takes), false) THEN RETURN format('Rule %s: choose a department whose people open Requests.', i); END IF;
    IF jsonb_array_length(r -> 'when') NOT BETWEEN 1 AND 12 THEN RETURN format('Rule %s: add 1 to 12 conditions.', i); END IF;
    FOR c IN SELECT x FROM jsonb_array_elements(r -> 'when') x LOOP
      t := institution.condition_problem(fields, c);
      IF t IS NOT NULL THEN RETURN format('Rule %s: %s', i, t); END IF;
    END LOOP;
  END LOOP;
  RETURN institution.unknown_net_worth(p_institution, q);
END $$;
CREATE FUNCTION institution.set_work_policy(p_institution uuid, p jsonb, p_action uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v text := institution.work_policy_problem(p_institution, p); v_was text[]; r record;
BEGIN
  IF v IS NOT NULL THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %', v; END IF;
  IF NOT institution.shares_work(p_institution) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Sharing out work is not part of your package. Ask Ficium to add it.'; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || p_institution, 0)), pg_advisory_xact_lock(hashtextextended('departments:' || p_institution, 0));
  v_was := ARRAY(SELECT institution.department_problems(p_institution));
  UPDATE institution.work_policy SET is_live = false, live_until = now() WHERE institution_id = p_institution AND is_live;
  INSERT INTO institution.work_policy (institution_id, version_no, policy, via_action_id)
  VALUES (p_institution, 1 + coalesce((SELECT max(x.version_no) FROM institution.work_policy x WHERE x.institution_id = p_institution), 0), p, p_action);
  PERFORM institution.check_departments(p_institution, v_was);
  IF p -> 'requests' = 'null' THEN RETURN; END IF;
  -- Sent again by the new rules: what nobody has started on. The rest stays with its people.
  DELETE FROM marketplace.request_section q USING marketplace.request x
   WHERE q.institution_id = p_institution AND x.id = q.request_id AND q.owner_id IS NULL AND q.offered_at IS NULL AND q.declined_at IS NULL AND NOT coalesce((q.why ->> 'moved')::boolean, false) AND x.status IN ('open', 'bidding');
  FOR r IN SELECT x.id FROM marketplace.request x WHERE NOT EXISTS (SELECT 1 FROM marketplace.request_section q WHERE q.institution_id = p_institution AND q.request_id = x.id)
              AND (EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = x.id AND b.institution_id = p_institution)
                   OR (x.status IN ('open', 'bidding') AND x.bid_window_closes_at > now() AND x.country = institution.home_market(p_institution) AND (x.test_for IS NULL OR x.test_for = p_institution) AND NOT integration.kept_from(p_institution, x.id)))
            ORDER BY x.created_at LOOP
    PERFORM institution.place_request(p_institution, r.id, true);
  END LOOP;
END $$;

/** What each active person opens, to compare before and after a change. */
CREATE FUNCTION institution.who_opens(p_institution uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(jsonb_object_agg(m.id, jsonb_build_object('name', coalesce(nullif(btrim(m.full_name), ''), m.email), 'opens', to_jsonb(a.modules), 'products', to_jsonb(a.products))), '{}')
    FROM institution.member m CROSS JOIN LATERAL institution.access_of(m.id) a WHERE m.institution_id = p_institution AND m.active AND m.deactivated_at IS NULL
$$;

-- What the second person reads.
CREATE OR REPLACE FUNCTION governance.condition_words(p_fields jsonb, p_when jsonb) RETURNS text
LANGUAGE sql STABLE SET search_path TO '' AS $$
  SELECT string_agg((f ->> 'label') || CASE c ->> 'op'
           WHEN 'gte' THEN ' at least ' || institution.client_tier_number(c ->> 'value', f ->> 'unit')
           WHEN 'lte' THEN ' at most ' || institution.client_tier_number(c ->> 'value', f ->> 'unit')
           WHEN 'between' THEN ' from ' || institution.client_tier_number(c -> 'value' ->> 0, f ->> 'unit') || ' to ' || institution.client_tier_number(c -> 'value' ->> 1, f ->> 'unit')
           WHEN 'eq' THEN CASE WHEN c ->> 'value' = 'true' THEN ': yes' ELSE ': no' END
           ELSE ': ' || (SELECT string_agg(coalesce(f -> 'names' ->> o, CASE o WHEN 'mortgage' THEN 'home loan' WHEN 'leasing' THEN 'vehicle loan' ELSE replace(o, '_', ' ') END), ' or ') FROM jsonb_array_elements_text(c -> 'value') o) END, '; ' ORDER BY n)
    FROM jsonb_array_elements(nullif(p_when, 'null')) WITH ORDINALITY o(c, n) JOIN jsonb_array_elements(p_fields) f ON f ->> 'field' = c ->> 'field'
$$;
/** A department, one line for each thing a person should check. */
CREATE FUNCTION governance.department_facts(p_institution uuid, d jsonb) RETURNS TABLE (n int, what text, said text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  WITH who AS (SELECT e ->> 'role' AS role, string_agg(coalesce(nullif(btrim(m.full_name), ''), m.email), ', ' ORDER BY coalesce(nullif(btrim(m.full_name), ''), m.email)) AS names
                 FROM jsonb_array_elements(d -> 'people') e JOIN institution.member m ON m.id::text = e ->> 'id' AND m.institution_id = p_institution GROUP BY 1)
  SELECT * FROM (VALUES
      (1, 'name', d ->> 'name'), (2, 'what it does', nullif(d ->> 'about', '')), (3, 'opens', governance._modules(d -> 'opens')), (4, 'products', governance._products(nullif(d -> 'products', 'null'))),
      (5, 'heads', (SELECT names FROM who WHERE role = 'head')), (6, 'checkers', (SELECT names FROM who WHERE role = 'checks')),
      (7, 'do the work', (SELECT names FROM who WHERE role = 'works')), (8, 'only look', (SELECT names FROM who WHERE role = 'looks')),
      (9, 'work is shared', CASE d ->> 'give' WHEN 'turn' THEN 'In turn' WHEN 'least' THEN 'To who has fewest' WHEN 'open' THEN 'Whoever takes it' WHEN 'head' THEN 'The head gives it' END),
      (10, 'its cases are seen by', CASE d ->> 'see' WHEN 'bank' THEN 'Everyone who opens requests or deals' WHEN 'department' THEN 'Its people only' WHEN 'own' THEN 'Each their own; checkers and heads all of them' END),
      (11, 'offers are made by', CASE d ->> 'offer' WHEN 'owner' THEN 'Only the person who has the request' WHEN 'anyone' THEN 'Anyone in it' END),
      (12, 'automatic offers', CASE d ->> 'auto' WHEN 'true' THEN 'On' WHEN 'false' THEN 'Off' END),
      (13, 'who hears of a new request', CASE d ->> 'tell' WHEN 'everyone' THEN 'Everyone in it' WHEN 'heads' THEN 'Its heads' WHEN 'owner' THEN 'The person who gets it' END),
      (14, 'late', 'After ' || (d -> 'late' ->> 'hours') || ' hours' || coalesce(', and ' || (d -> 'late' -> 'then' ->> 'hours') || ' hours later it moves to '
           || coalesce((SELECT x.name FROM institution.department x WHERE x.institution_id = p_institution AND x.key = d -> 'late' -> 'then' ->> 'to'), d -> 'late' -> 'then' ->> 'to'), ''))) v(n, what, said)
   WHERE d IS NOT NULL AND v.said IS NOT NULL
$$;
CREATE FUNCTION governance.departments_words(p_institution uuid, p jsonb) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(string_agg(coalesce(d.name, e ->> 'key') || CASE e ->> 'role' WHEN 'works' THEN ' (does the work)' WHEN 'checks' THEN ' (checker)' WHEN 'head' THEN ' (head)' ELSE ' (only looks)' END, ', ' ORDER BY d.name), 'None')
    FROM jsonb_array_elements(p) e LEFT JOIN institution.department d ON d.institution_id = p_institution AND d.key = e ->> 'key'
$$;
CREATE FUNCTION governance.describe_departments_change(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO 'pg_catalog' AS $$
DECLARE rows jsonb := '[]'; v_before jsonb := '{}'; x jsonb; o jsonb; f record; v_most int := CASE WHEN institution.shares_work(p_institution) THEN 99 ELSE 8 END;
BEGIN
  FOR x IN SELECT e FROM jsonb_array_elements(p -> 'save') e LOOP
    o := institution.department_doc(p_institution, x ->> 'key');
    v_before := v_before || jsonb_build_object(x ->> 'key', o);
    IF o IS NULL THEN rows := rows || governance._row('New department', NULL, x ->> 'name'); END IF;
    FOR f IN SELECT coalesce(a.n, b.n) AS n, coalesce(a.what, b.what) AS what, a.said AS was, b.said AS now FROM governance.department_facts(p_institution, o) a FULL JOIN governance.department_facts(p_institution, x) b ON b.n = a.n
              WHERE a.said IS DISTINCT FROM b.said AND NOT (o IS NULL AND (b.n = 1 OR b.n > v_most)) ORDER BY 1 LOOP
      rows := rows || governance._row(coalesce(o ->> 'name', x ->> 'name') || ': ' || f.what, f.was, coalesce(f.now, 'None'));
    END LOOP;
  END LOOP;
  FOR x IN SELECT e FROM jsonb_array_elements(p -> 'remove') e LOOP
    o := institution.department_doc(p_institution, x ->> 'key');
    v_before := v_before || jsonb_build_object(x ->> 'key', o);
    rows := rows || governance._row(coalesce(o ->> 'name', x ->> 'key'), 'In use', 'Removed' || coalesce('. Its open work goes to '
      || coalesce(institution.department_doc(p_institution, x ->> 'to') ->> 'name', (SELECT e ->> 'name' FROM jsonb_array_elements(p -> 'save') e WHERE e ->> 'key' = x ->> 'to')), ''));
  END LOOP;
  RETURN jsonb_build_object('label', CASE WHEN jsonb_array_length((p -> 'save') || (p -> 'remove')) = 1 THEN coalesce(p -> 'save' -> 0 ->> 'name', o ->> 'name') ELSE 'Departments' END,
    'before', v_before, 'rows', rows || governance.access_rows(p));
END $$;
/** Who will open what (worked out by the database, never taken from who asks), and the reason given. */
CREATE FUNCTION governance.access_rows(p jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT coalesce(jsonb_agg(governance._row(e ->> 'name', NULL, e ->> 'said') ORDER BY i), '[]') || CASE WHEN p ->> 'reason' IS NOT NULL THEN jsonb_build_array(governance._row('Reason', NULL, p ->> 'reason')) ELSE '[]' END
    FROM jsonb_array_elements(CASE WHEN jsonb_typeof(p -> 'effect') = 'array' THEN p -> 'effect' ELSE '[]' END) WITH ORDINALITY o(e, i)
$$;
/** Everything one department gets, in words. */
CREATE FUNCTION governance.gets_words(p_institution uuid, q jsonb, p_key text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT nullif(concat_ws(' | ', (SELECT string_agg(governance.condition_words(institution.routing_fields(p_institution), r -> 'when'), ' | ' ORDER BY i) FROM jsonb_array_elements(q -> 'rules') WITH ORDINALITY o(r, i) WHERE r ->> 'department' = p_key),
                               CASE WHEN q ->> 'default' = p_key THEN 'Everything no rule fits' END), '')
$$;
CREATE FUNCTION governance.describe_work_policy(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO 'pg_catalog' AS $$
DECLARE o jsonb := institution.work_rules(p_institution); w jsonb := p -> 'policy'; was jsonb := nullif(o -> 'requests', 'null'); now_ jsonb := nullif(w -> 'requests', 'null'); rows jsonb := '[]'; x record;
BEGIN
  IF (was IS NULL) <> (now_ IS NULL) THEN rows := jsonb_build_array(governance._row('New requests', CASE WHEN was IS NULL THEN 'One shared list' ELSE 'Each goes to a department' END,
      CASE WHEN now_ IS NULL THEN 'One shared list: everyone who opens requests sees all of them' ELSE 'Each goes to a department' END)); END IF;
  IF now_ IS NOT NULL THEN
    FOR x IN SELECT d.name, governance.gets_words(p_institution, was, d.key) AS a, governance.gets_words(p_institution, now_, d.key) AS b FROM institution.department d WHERE d.institution_id = p_institution ORDER BY d.name LOOP
      IF x.a IS DISTINCT FROM x.b THEN rows := rows || governance._row(x.name || ' gets', x.a, coalesce(x.b, 'No new requests')); END IF;
    END LOOP;
    FOR x IN SELECT (SELECT string_agg(d.name, ', ' ORDER BY i) FROM jsonb_array_elements(was -> 'rules') WITH ORDINALITY r(r, i) JOIN institution.department d ON d.institution_id = p_institution AND d.key = r.r ->> 'department') AS a,
                    (SELECT string_agg(d.name, ', ' ORDER BY i) FROM jsonb_array_elements(now_ -> 'rules') WITH ORDINALITY r(r, i) JOIN institution.department d ON d.institution_id = p_institution AND d.key = r.r ->> 'department') AS b LOOP
      IF x.a IS DISTINCT FROM x.b THEN rows := rows || governance._row('Order of the rules', x.a, coalesce(x.b, 'No rules')); END IF;
    END LOOP;
    IF was ->> 'hours' IS DISTINCT FROM now_ ->> 'hours' THEN rows := rows || governance._row('Time to answer counts', CASE was ->> 'hours' WHEN 'true' THEN 'In working hours' WHEN 'false' THEN 'Day and night' END,
      CASE now_ ->> 'hours' WHEN 'true' THEN 'In working hours' ELSE 'Day and night' END); END IF;
  END IF;
  IF o ->> 'holders' <> w ->> 'holders' THEN rows := rows || governance._row('Who passes a case on', CASE o ->> 'holders' WHEN 'true' THEN 'Checkers, heads and whoever has it' ELSE 'Checkers and heads' END,
    CASE w ->> 'holders' WHEN 'true' THEN 'Checkers, heads and whoever has it' ELSE 'Checkers and heads' END); END IF;
  IF o ->> 'admins' <> w ->> 'admins' THEN rows := rows || governance._row('Administrators', CASE o ->> 'admins' WHEN 'true' THEN 'See every case' ELSE 'See a case only through a department' END,
    CASE w ->> 'admins' WHEN 'true' THEN 'See every case' ELSE 'See a case only through a department' END); END IF;
  IF jsonb_typeof(p -> 'effect') = 'string' THEN rows := rows || governance._row('What it does', NULL, p ->> 'effect'); END IF;
  RETURN jsonb_build_object('label', 'Where new requests go', 'before', o, 'rows', rows || governance.access_rows(p - 'effect'));
END $$;

/** Before a change to people or departments is sent: refused in words if it can't be done, and if it can, with who will open what. It is
    done and taken back to find out, so what is refused here and what is refused on approval are the same. */
CREATE FUNCTION governance.checked_access_change(p_institution uuid, p_admin boolean, p_category text, p jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v text; was jsonb; now_ jsonb; v_email text := lower(btrim(p ->> 'email')); v_was text[]; v_now text[]; n int; t int; docs jsonb; v_same boolean;
BEGIN
  IF p_category IN ('departments.change', 'work.policy_set') AND NOT p_admin THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Only an administrator can change departments and where work goes.'; END IF;
  IF p_category <> 'user.deactivate' AND EXISTS (SELECT 1 FROM governance.action a WHERE a.institution_id = p_institution AND a.category = p_category AND a.status = 'pending' AND a.expires_at > now()
               AND CASE p_category WHEN 'user.create' THEN lower(btrim(a.payload ->> 'email')) = v_email WHEN 'user.departments' THEN a.payload ->> 'member_id' = p ->> 'member_id' ELSE true END) THEN
    RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %', CASE p_category WHEN 'user.create' THEN 'Adding this person already waits for approval.' WHEN 'user.departments' THEN 'A change to this person''s departments already waits for approval.'
      WHEN 'work.policy_set' THEN 'A change to where new requests go already waits for approval.' ELSE 'A change to your departments already waits for approval.' END; END IF;
  IF length(p ->> 'reason') > 500 THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Keep the reason under 500 characters.'; END IF;

  IF p_category = 'user.create' THEN
    v := CASE WHEN nullif(btrim(p ->> 'first_name'), '') IS NULL OR NOT coalesce(v_email ~ '^[^@\s]+@[^@\s]+\.[^@\s]+$', false) THEN 'Give their first name and work email.'
              WHEN EXISTS (SELECT 1 FROM institution.member m WHERE lower(m.email) = v_email AND m.institution_id = p_institution) THEN 'Somebody with this email is already in your bank.'
              ELSE institution.departments_wrong(p_institution, p -> 'departments') END;
    IF v IS NOT NULL THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %', v; END IF;
    RETURN p;
  END IF;

  IF p_category = 'user.deactivate' THEN
    -- Never refused: somebody may have to lose access today. The second person reads what it leaves behind.
    SELECT count(DISTINCT coalesce(c.pipeline_id, c.request_id)) FILTER (WHERE c.kind IN ('request', 'step')), count(*) FILTER (WHERE c.kind = 'task') INTO n, t FROM institution.cases_of((p ->> 'member_id')::uuid) c;
    v_was := ARRAY(SELECT institution.department_problems(p_institution));
    BEGIN
      UPDATE institution.member SET active = false WHERE id = (p ->> 'member_id')::uuid AND institution_id = p_institution;
      v_now := ARRAY(SELECT institution.department_problems(p_institution));
      RAISE EXCEPTION 'TRIED';
    EXCEPTION WHEN raise_exception THEN
      IF SQLERRM <> 'TRIED' THEN RAISE EXCEPTION '%', SQLERRM; END IF;
    END;
    RETURN (p - 'effect') || jsonb_build_object('effect', (
      SELECT coalesce(jsonb_agg(jsonb_build_object('name', x.name, 'said', x.said)), '[]') FROM (
        SELECT 'Their open work' AS name, concat_ws(' ', CASE n WHEN 0 THEN NULL WHEN 1 THEN '1 case goes back to its department.' ELSE n || ' cases go back to their departments.' END,
                 CASE t WHEN 0 THEN NULL WHEN 1 THEN '1 task stays open with nobody to answer it.' ELSE t || ' tasks stay open with nobody to answer them.' END, 'To choose who gets it, hand it over first.') AS said WHERE n + t > 0
        UNION ALL SELECT 'Afterwards', w FROM unnest(v_now) w WHERE NOT w = ANY (v_was)) x));
  END IF;

  was := institution.who_opens(p_institution);
  docs := institution.departments_now(p_institution);
  BEGIN
    IF p_category = 'departments.change' THEN PERFORM institution.change_departments(p_institution, p);
    ELSIF p_category = 'user.departments' THEN PERFORM institution.set_departments(p_institution, (p ->> 'member_id')::uuid, p -> 'departments');
    ELSE PERFORM institution.set_work_policy(p_institution, p -> 'policy', NULL); END IF;
    now_ := institution.who_opens(p_institution);
    v_same := p_category <> 'work.policy_set' AND docs = institution.departments_now(p_institution);
    RAISE EXCEPTION 'TRIED';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM <> 'TRIED' THEN RAISE EXCEPTION '%', SQLERRM; END IF;
  END;
  IF v_same THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Nothing changed.'; END IF;
  IF p_category = 'work.policy_set' THEN RETURN p; END IF;
  RETURN (p - 'effect') || jsonb_build_object('effect', (
    SELECT coalesce(jsonb_agg(jsonb_build_object('name', x.name, 'said', x.said) ORDER BY x.name) FILTER (WHERE x.n <= 40), '[]')
        || CASE WHEN count(*) > 40 THEN jsonb_build_array(jsonb_build_object('name', 'And', 'said', (count(*) - 40) || ' more people')) ELSE '[]' END
      FROM (SELECT b.value ->> 'name' AS name, row_number() OVER (ORDER BY b.value ->> 'name') AS n, concat_ws('. ',
                'Will also open ' || nullif(governance._modules((SELECT coalesce(jsonb_agg(k), '[]') FROM jsonb_array_elements(b.value -> 'opens') k WHERE NOT (a.value -> 'opens') @> k)), 'none'),
                'Will no longer open ' || nullif(governance._modules((SELECT coalesce(jsonb_agg(k), '[]') FROM jsonb_array_elements(a.value -> 'opens') k WHERE NOT (b.value -> 'opens') @> k)), 'none'),
                CASE WHEN a.value -> 'products' IS DISTINCT FROM b.value -> 'products' THEN 'Products: ' || governance._products(nullif(b.value -> 'products', 'null')) END) AS said
              FROM jsonb_each(was) a JOIN jsonb_each(now_) b ON b.key = a.key WHERE a.value <> b.value) x));
END $$;

/** Does this waiting request wait for the person who is signed in? For the lists and their counts: approving it asks again. An offer is
    decided on by the department that has the client's request. */
CREATE FUNCTION governance.mine_to_decide(a governance.action) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT a.status = 'pending' AND a.maker_id IS DISTINCT FROM me.member_id AND me.member_role <> 'viewer'
     AND (a.category NOT LIKE 'bid.%' OR coalesce((institution.request_section(a.institution_id, me.member_id,
            coalesce((a.payload ->> 'request_id')::uuid, (SELECT b.request_id FROM marketplace.bid b WHERE b.id = (a.payload ->> 'bid_id')::uuid))) ->> 'can_check')::boolean, true))
    FROM institution.current_member_ctx() me WHERE me.institution_id = a.institution_id
$$;

DO $mig$
DECLARE
  e record; d text;
  /* A piece of a function, from one line to the start of another, replaced. Each must be there exactly once. */
BEGIN
  FOR e IN SELECT * FROM (VALUES
    ('governance.submit(text,text,uuid,jsonb,text,text)', E'  v_d := governance.describe_change(p_category, v_ctx.institution_id, p_payload);\n', E'  insert into governance.action\n',
     E'  if p_category in (''departments.change'', ''work.policy_set'', ''user.departments'', ''user.create'', ''user.deactivate'') then\n    p_payload := governance.checked_access_change(v_ctx.institution_id, v_ctx.is_admin, p_category, p_payload);\n  end if;\n'
     || E'  v_d := governance.describe_change(p_category, v_ctx.institution_id, p_payload);\n\n'),
    ('governance.submit(text,text,uuid,jsonb,text,text)', E'    if exists (select 1 from institution.current_member_ctx_v2() c2, marketplace.request rq\n', E'    perform marketplace.require_bid_ok(',
     E'    if exists (select 1 from marketplace.request rq\n                where rq.id = coalesce((p_payload ->> ''request_id'')::uuid, (select b.request_id from marketplace.bid b where b.id = (p_payload ->> ''bid_id'')::uuid))\n'
     || E'                  and not institution.may_price(v_ctx.member_id, rq.product_id)) then\n      raise exception ''BID_REFUSED: None of your departments prices this product.'';\n    end if;\n'),
    ('governance.execute(uuid)', E'  elsif a.category = ''sections.policy_set'' then\n', E'  elsif a.category = ''product.net_worth_set'' then\n',
     E'  elsif a.category = ''departments.change'' then\n    perform institution.change_departments(a.institution_id, a.payload);\n\n  elsif a.category = ''user.departments'' then\n    perform institution.set_departments(a.institution_id, (a.payload ->> ''member_id'')::uuid, a.payload -> ''departments'');\n\n'
     || E'  elsif a.category = ''work.policy_set'' then\n    perform institution.set_work_policy(a.institution_id, a.payload -> ''policy'', a.id);\n\n'),
    ('governance.execute(uuid)', E'  elsif a.category = ''departments.policy_set'' then\n', E'  elsif a.category = ''deals.client_wait'' then\n', ''),
    ('governance.execute(uuid)', E'    if v_field is null or v_field not in (''full_name'', ''email'', ''member_role'') then\n', E'    execute format(''update institution.member set',
     E'    if v_field is null or v_field not in (''full_name'', ''email'') then\n      raise exception ''Invalid field %'', v_field;\n    end if;\n'),
    ('governance.describe_change(text,uuid,jsonb)', E'  if p_category in (''user.update'',''user.assign_group'',', E'''user.deactivate'',', E'  if p_category in (''user.update'',''user.departments'','),
    ('governance.describe_change(text,uuid,jsonb)', E'      governance._row(''Username'', null, p->>''username''),\n', E'  when ''user.update'' then\n', E'      governance._row(''Departments'', null, governance.departments_words(p_institution, p->''departments'')),\n'
     || E'      governance._row(''Opens'', null, governance._modules((select jsonb_agg(distinct x) from jsonb_array_elements(p->''departments'') e, jsonb_array_elements(institution.department_doc(p_institution, e->>''key'')->''opens'') x))));\n\n'),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''user.assign_group'' then\n', E'  when ''user.deactivate'', ''user.reactivate'' then\n',
     E'  when ''user.departments'' then\n    v_before := jsonb_build_object(''departments'', institution.departments_of(m.id));\n    v_rows := jsonb_build_array(governance._row(''Departments'', governance.departments_words(p_institution, v_before->''departments''), governance.departments_words(p_institution, p->''departments'')))\n'
     || E'      || governance.access_rows(p);\n\n'),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''group.create'' then\n', E'  when ''benefit.create'' then\n', ''),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''sections.policy_set'' then\n', E'  when ''product.net_worth_set'' then\n',
     E'  when ''departments.change'', ''work.policy_set'' then\n    v_before := case p_category when ''departments.change'' then governance.describe_departments_change(p_institution, p) else governance.describe_work_policy(p_institution, p) end;\n'
     || E'    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := v_before -> ''before'';\n\n'),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''departments.policy_set'' then\n', E'  when ''deals.client_wait'' then\n', ''),
    ('governance.describe_change(text,uuid,jsonb)', E'      case when p_category = ''user.reactivate'' then', E'  when ''user.reset_password'' then\n',
     E'      case when p_category = ''user.reactivate'' then ''Active'' else ''Deactivated: can no longer sign in'' end)) || governance.access_rows(p);\n\n'),
    ('governance.describe_change(text,uuid,jsonb)', E'  g institution."group"%rowtype;\n', E'  b institution.benefit%rowtype;\n', ''),
    ('governance.describe_change(text,uuid,jsonb)', E'  added text; removed text;\n', E'  fld_names constant jsonb', ''),
    ('institution.approve_action(uuid,text)', E'  if split_part(v_action.category, ''.'', 1) in (''four_eyes'', ''api_key'', ''webhook'', ''approval'', ''workflow'')\n', E'     and not coalesce((select ctx.is_admin',
     E'  if split_part(v_action.category, ''.'', 1) in (''four_eyes'', ''api_key'', ''webhook'', ''approval'', ''workflow'', ''departments'', ''work'')\n'),
    ('private.approvals_route(uuid,text,uuid,uuid,jsonb,uuid,uuid)', E'    SELECT si.id, si.seq, sd.name, sd.stage_type, sd.committee_id, sd.approver_role\n', E'      FROM approval_stage_instance si\n',
     E'    SELECT si.id, si.seq, sd.name, sd.stage_type, sd.committee_id, institution.signer_words(sd, p_institution_id, p_entity_id) AS signer\n'),
    ('private.approvals_route(uuid,text,uuid,uuid,jsonb,uuid,uuid)', E'          ''Step %s "%s" needs %s approver(s) other than the submitter%s; %s can act.'',\n', E'          v_available);\n',
     E'          ''Step %s "%s" needs %s other than the submitter: %s. %s can act.'',\n          v_step.seq, v_step.name, CASE v_needed WHEN 1 THEN ''1 person'' ELSE v_needed || '' people'' END, v_step.signer,\n')
  ) x(fn, from_, to_, becomes) LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF (length(d) - length(replace(d, e.from_, ''))) / length(e.from_) <> 1 OR strpos(substr(d, strpos(d, e.from_)), e.to_) = 0 THEN RAISE EXCEPTION '150: not as expected: %, at %', e.fn, e.from_; END IF;
    EXECUTE left(d, strpos(d, e.from_) - 1) || e.becomes || substr(d, strpos(d, e.from_) + strpos(substr(d, strpos(d, e.from_)), e.to_) - 1);
  END LOOP;
END $mig$;
/** One person's departments, as they are sent and compared. */
CREATE FUNCTION institution.departments_of(p_member uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(jsonb_agg(jsonb_build_object('key', d.key, 'name', d.name, 'role', dm.role) ORDER BY d.name), '[]')
    FROM institution.department_member dm JOIN institution.department d ON d.id = dm.department_id WHERE dm.member_id = p_member
$$;

/** What governance.execute does not do itself. Groups are gone (db/150); benefits are decided there. */
CREATE OR REPLACE FUNCTION institution._execute_action(p_action_id uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp' AS $$
DECLARE a governance.action%rowtype; v text;
BEGIN
  SELECT * INTO a FROM governance.action WHERE id = p_action_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'Action % not found', p_action_id; END IF;
  CASE a.category
  WHEN 'user.create' THEN
    -- The API adds them right after: they need a sign-in first, and that is not in this database.
    v := institution.departments_wrong(a.institution_id, a.payload -> 'departments');
    IF v IS NOT NULL THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %', v; END IF;
  WHEN 'bid.submit' THEN PERFORM marketplace.place_from_action(a);
  WHEN 'bid.improve' THEN PERFORM marketplace.improve_from_action(a);
  WHEN 'bid.withdraw' THEN
    UPDATE marketplace.bid SET status = 'withdrawn', withdrawn_at = now(), withdraw_reason = a.payload ->> 'reason', closed_reason = 'withdrawn'
     WHERE id = (a.payload ->> 'bid_id')::uuid AND institution_id = a.institution_id;
  ELSE RAISE EXCEPTION 'No executor for category %', a.category;
  END CASE;
END $$;

DELETE FROM governance.four_eyes_policy WHERE category IN ('group.create', 'group.update_modules', 'group.delete', 'user.assign_group', 'sections.policy_set', 'departments.policy_set');
DELETE FROM governance.four_eyes_bank_lock WHERE category IN ('group.create', 'group.update_modules', 'group.delete', 'user.assign_group', 'sections.policy_set', 'departments.policy_set');
DELETE FROM governance.four_eyes_catalog WHERE category IN ('group.create', 'group.update_modules', 'group.delete', 'user.assign_group', 'sections.policy_set', 'departments.policy_set');
INSERT INTO governance.four_eyes_catalog (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order) VALUES
  ('user.departments', 'Change a person''s departments', 'Setup › People and departments', true, true, 'Changing someone''s access always needs a second person.', 'inst:team', 41),
  ('departments.change', 'Change departments', 'Setup › People and departments', true, true, 'It decides what people open and who sees which client, so it always needs a second person.', 'inst:team', 46),
  ('work.policy_set', 'Change where new requests go', 'Setup › Workflows', true, true, 'It decides who sees which client, so it always needs a second person.', 'inst:departments', 47);
UPDATE governance.four_eyes_catalog SET screen = 'Setup › People and departments' WHERE screen = 'Setup › Users';
UPDATE governance.four_eyes_catalog SET screen = 'Setup › Workflows' WHERE screen = 'Setup › Deal workflows';
-- A request made on a screen that is gone can't be approved any more.
UPDATE governance.action SET status = 'cancelled', updated_at = now()
 WHERE status = 'pending' AND (category IN ('group.create', 'group.update_modules', 'group.delete', 'user.assign_group', 'sections.policy_set', 'departments.policy_set') OR (category = 'user.create' AND NOT payload ? 'departments'));
-- An approver reads the names that the pages have.
INSERT INTO catalog.module (key, label, side) SELECT k, l, 'institution' FROM (VALUES
  ('dashboard', 'Dashboard'), ('marketplace', 'Requests and messages'), ('bids', 'Bids'), ('autobid', 'Autobid'), ('bid_approval', 'Approve offers'), ('approvals', 'Credit decisions'), ('esign', 'Signatures'),
  ('booking', 'Booking'), ('doctemplates', 'Document templates'), ('dual_control', 'Approve team and setup'), ('products', 'Products and pricing'), ('benefits', 'Benefits'), ('analytics', 'Analytics'),
  ('notifications', 'Notifications'), ('pipeline', 'Deals'), ('audit', 'Audit log'), ('team', 'People and departments'), ('departments', 'Work sharing'), ('settings', 'Bank settings')) x(k, l)
ON CONFLICT (key) DO UPDATE SET label = excluded.label;

-- 10. The steps of a workflow -----------------------------------------------------------------------------------
/** What a step can depend on: what a request is sent by, plus security and the department that made the offer. */
CREATE OR REPLACE FUNCTION institution.step_fields(p_institution uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT institution.routing_fields(p_institution) || '[{"field": "secured", "kind": "bool", "label": "Has security"}]'::jsonb
      || coalesce((SELECT jsonb_build_array(jsonb_build_object('field', 'department', 'kind', 'str', 'label', 'Who made the offer', 'options', jsonb_agg(d.key ORDER BY d.name), 'names', jsonb_object_agg(d.key, d.name)))
                     FROM institution.department d WHERE d.institution_id = p_institution AND d.removed_at IS NULL AND 'inst:marketplace' = ANY (d.opens) HAVING count(*) > 0), '[]')
$$;
CREATE OR REPLACE FUNCTION marketplace.deal_facts(p_pipeline uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT institution.routing_facts(l.institution_id, r.id) || jsonb_strip_nulls(jsonb_build_object(
           'amount', l.deal_amount * coalesce(r.home_rate, 1), 'term_months', l.deal_term_months, 'department', marketplace.offer_department(l.id),
           -- Not said is not the same as none.
           'secured', CASE WHEN p.code IN ('home_loan', 'vehicle_loan') OR r.params ->> 'collateral_type' IN ('residential_property', 'land', 'vehicle') THEN true
                           WHEN r.params ->> 'collateral_type' = 'none' THEN false END))
    FROM marketplace.loan_pipeline l JOIN marketplace.request r ON r.id = l.request_id JOIN catalog.product p ON p.id = r.product_id
   WHERE l.id = p_pipeline
$$;
/** What is wrong with the departments, the order or the conditions of these steps, or null. */
CREATE OR REPLACE FUNCTION institution.steps_problem(p_institution uuid, p_stages jsonb) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE s record; r jsonb; c jsonb; t text; i int; fields jsonb := institution.step_fields(p_institution);
BEGIN
  -- Giving steps to departments is the add-on. Without it, what a workflow already has can stay, but nothing is added.
  IF NOT institution.shares_work(p_institution) AND EXISTS (
       SELECT 1 FROM jsonb_array_elements(p_stages) x WHERE (x ->> 'department' IS NOT NULL OR nullif(x -> 'department_rules', 'null') IS NOT NULL) AND NOT EXISTS (
         SELECT 1 FROM institution.pipeline_stage_def d WHERE d.id::text = x ->> 'id' AND d.institution_id = p_institution AND d.department_key IS NOT DISTINCT FROM x ->> 'department'
            AND nullif(d.department_rules, 'null') IS NOT DISTINCT FROM nullif(x -> 'department_rules', 'null'))) THEN
    RETURN 'Giving steps to departments is not part of your package. Ask Ficium to add it.'; END IF;
  FOR s IN SELECT x AS j, n, x ->> 'label' AS label, nullif(x -> 'only_when', 'null') AS conditions, nullif(x -> 'department_rules', 'null') AS rules,
                  (x ->> 'requires_maker_checker')::boolean AND NOT (x ->> 'approval_route')::boolean AS two FROM jsonb_array_elements(p_stages) WITH ORDINALITY o(x, n) LOOP
    IF s.j ->> 'department' IS NOT NULL THEN
      SELECT x INTO t FROM institution.cannot_do_step(p_institution, s.j ->> 'department', s.label, s.two) x LIMIT 1;
      IF t IS NOT NULL THEN RETURN t; END IF;
    END IF;
    IF s.rules IS NOT NULL THEN
      IF s.j ->> 'department' IS NULL THEN RETURN format('"%s": choose the department that does it when no exception fits.', s.label); END IF;
      IF jsonb_typeof(s.rules) <> 'array' OR jsonb_array_length(s.rules) NOT BETWEEN 1 AND 10 THEN RETURN format('"%s": use 1 to 10 exceptions.', s.label); END IF;
      i := 0;
      FOR r IN SELECT x FROM jsonb_array_elements(s.rules) x LOOP
        i := i + 1;
        IF jsonb_typeof(r) <> 'object' OR r - 'department' - 'when' <> '{}' OR r ->> 'department' IS NULL OR jsonb_typeof(r -> 'when') IS DISTINCT FROM 'array' THEN RETURN format('"%s", exception %s: choose a department and when it does the step.', s.label, i); END IF;
        SELECT x INTO t FROM institution.cannot_do_step(p_institution, r ->> 'department', s.label, s.two) x LIMIT 1;
        IF t IS NOT NULL THEN RETURN t; END IF;
        IF jsonb_array_length(r -> 'when') NOT BETWEEN 1 AND 12 THEN RETURN format('"%s", exception %s: add 1 to 12 conditions.', s.label, i); END IF;
        FOR c IN SELECT x FROM jsonb_array_elements(r -> 'when') x LOOP
          t := institution.condition_problem(fields, c);
          IF t IS NOT NULL THEN RETURN format('"%s", exception %s: %s', s.label, i, t); END IF;
        END LOOP;
      END LOOP;
    END IF;
    IF s.n = 1 AND (s.j ->> 'alongside')::boolean THEN RETURN format('"%s" is the first step, so there is no step before it to run with.', s.label); END IF;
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
CREATE OR REPLACE FUNCTION governance.stage_facts(p_institution uuid, s jsonb) RETURNS text[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT governance._stage_facts(s) || array_remove(ARRAY[
    'department: ' || n.name || coalesce((SELECT ', or ' || string_agg(CASE r ->> 'department' WHEN '@offer' THEN 'who made the offer' ELSE (institution.department_row(p_institution, r ->> 'department')).name END
        || ' when ' || governance.condition_words(institution.step_fields(p_institution), r -> 'when'), ', or ' ORDER BY i) FROM jsonb_array_elements(nullif(s -> 'department_rules', 'null')) WITH ORDINALITY o(r, i)), ''),
    CASE WHEN (s ->> 'alongside')::boolean THEN 'at the same time as the step before it' END,
    'only when: ' || governance.condition_words(institution.step_fields(p_institution), s -> 'only_when')], NULL)
    FROM (SELECT CASE s ->> 'department' WHEN '@offer' THEN 'who made the offer' ELSE (institution.department_row(p_institution, s ->> 'department')).name END AS name) n
$$;
/** The net worth limits a bank's set-up counts on, and where: a limit in use can't be taken away (db/142). */
CREATE OR REPLACE FUNCTION institution.net_worth_used(p_institution uuid) RETURNS TABLE (name text, amount numeric)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT 'Client tiers', v FROM institution.client_tiers t, institution.net_worth_named(t.policy) v WHERE t.institution_id = p_institution AND t.is_live AND v <> 0
  UNION SELECT 'New requests', v FROM institution.net_worth_named(institution.work_rules(p_institution) -> 'requests') v WHERE v <> 0
  UNION SELECT 'Workflow, ' || s.label, v FROM institution.pipeline_stage_def s, institution.net_worth_named(jsonb_build_array(s.only_when, s.department_rules)) v WHERE s.institution_id = p_institution AND v <> 0
  UNION SELECT 'Automatic offers, ' || r.name, v FROM autobid.rule r JOIN autobid.rule_version x ON x.id IN (r.live_version_id, r.current_version_id), institution.net_worth_named(x.predicate) v
   WHERE r.institution_id = p_institution AND r.status <> 'retired' AND v <> 0
$$;

-- workflow_snapshot and apply_workflow_change carry the exceptions of a step; move_on asks step_department; a step that is refused goes back
-- to whoever took the work over.
DO $mig$
DECLARE e record; d text;
BEGIN
  FOR e IN SELECT * FROM (VALUES
    ('institution.workflow_snapshot(uuid)', '''department'', s.department_key,', '''department'', s.department_key, ''department_rules'', s.department_rules,', 1),
    ('institution.apply_workflow_change(governance.action)', 'borrower_visible, department_key, alongside, only_when)', 'borrower_visible, department_key, department_rules, alongside, only_when)', 1),
    ('institution.apply_workflow_change(governance.action)', 's.j ->> ''department'', coalesce((s.j ->> ''alongside'')::boolean, false), nullif(s.j -> ''only_when'', ''null''))',
     's.j ->> ''department'', nullif(s.j -> ''department_rules'', ''null''), coalesce((s.j ->> ''alongside'')::boolean, false), nullif(s.j -> ''only_when'', ''null''))', 1),
    ('institution.apply_workflow_change(governance.action)', 'department_key = s.j ->> ''department'',', 'department_key = s.j ->> ''department'', department_rules = nullif(s.j -> ''department_rules'', ''null''),', 1),
    ('marketplace.move_on(uuid)', 'i.started_at, d.department_key, d.only_when,', 'i.started_at, d.only_when,', 1),
    ('marketplace.move_on(uuid)', 'department_key = s.department_key,', 'department_key = marketplace.step_department(s.id),', 2),
    ('marketplace.send_back(uuid,uuid,uuid,text,boolean)', '    v_owner := s.owner_id;', '    v_owner := coalesce(marketplace.step_keeper(p_stage), s.owner_id);', 1),
    ('marketplace.send_back(uuid,uuid,uuid,text,boolean)', 'submitted_at = NULL, rejection_reason = v_reason, updated_at = now() WHERE id = p_stage;', 'submitted_at = NULL, rejection_reason = v_reason, owner_id = v_owner, updated_at = now() WHERE id = p_stage;', 1),
    ('marketplace.step_contacts(uuid)', 'institution.department_of(institution.live_departments(l.institution_id), s.department_key) -> ''heads''', 'nullif(institution.leads_of(l.institution_id, s.department_key), ''[]'')', 1)
  ) x(fn, was, becomes, times) LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF (length(d) - length(replace(d, e.was, ''))) / length(e.was) <> e.times THEN RAISE EXCEPTION '150: anchor not found % time(s) in %: %', e.times, e.fn, left(e.was, 60); END IF;
    EXECUTE replace(d, e.was, e.becomes);
  END LOOP;
END $mig$;

-- 11. From groups to departments ------------------------------------------------------------------------------------
CREATE TABLE ops.member_role_before_150 (member_id uuid PRIMARY KEY REFERENCES institution.member(id) ON DELETE CASCADE, member_role text);
ALTER TABLE ops.member_role_before_150 ENABLE ROW LEVEL SECURITY;
COMMENT ON TABLE ops.member_role_before_150 IS 'Whose member_role db/150 changed, and from what: for its rollback. Goes in the next release.';
DO $move$
DECLARE v text;
BEGIN
  IF EXISTS (SELECT 1 FROM institution.section_policy WHERE is_live AND policy IS NOT NULL) OR EXISTS (SELECT 1 FROM institution.department_policy WHERE is_live AND policy IS NOT NULL) THEN
    RAISE EXCEPTION '150: a bank here has sections or departments set up. None had when this was written: turn them into departments by hand first.'; END IF;
  CREATE TEMP TABLE one_list_before ON COMMIT DROP AS
    SELECT m.id, m.institution_id, m.active, m.member_role, (m.is_primary_admin OR coalesce(sg.slug, '') = 'institution_admin') AS admin,
           left(regexp_replace(lower(coalesce(cg.slug, sg.slug)), '[^a-z0-9_]+', '_', 'g'), 40) AS key, coalesce(cg.module_permissions, sg.module_permissions, '{}') AS opens, nullif(cg.product_scope, '{}') AS products
      FROM institution.member m LEFT JOIN institution."group" cg ON cg.id = m.custom_group_id LEFT JOIN institution.system_group sg ON sg.id = m.group_id;

  -- Every group of a bank is a department. Approving offers, sections and departments were pages to tick: the first now comes with
  -- checking, the others belong to administrators.
  INSERT INTO institution.department (institution_id, key, name, about, opens, products)
  SELECT g.institution_id, left(regexp_replace(lower(g.slug), '[^a-z0-9_]+', '_', 'g'), 40), g.name || CASE WHEN g.same > 1 THEN ' ' || g.same ELSE '' END, left(btrim(coalesce(g.description, '')), 200),
         ARRAY(SELECT DISTINCT o FROM unnest(g.module_permissions) o WHERE o ~ '^inst:[a-z_]+$' AND o NOT IN ('inst:bid_approval', 'inst:sections', 'inst:departments') ORDER BY 1), nullif(g.product_scope, '{}')
    FROM (SELECT y.*, row_number() OVER (PARTITION BY y.institution_id, lower(y.name) ORDER BY y.created_at, y.id) AS same
            FROM (SELECT x.*, left(btrim(coalesce(nullif(btrim(x.label), ''), x.slug)), 36) AS name FROM institution."group" x) y) g;
  -- Somebody without one had the pages of a Ficium group: that becomes a department too.
  INSERT INTO institution.department (institution_id, key, name, about, opens)
  SELECT DISTINCT b.institution_id, b.key, left(sg.label, 40), left(coalesce(sg.description, ''), 200), ARRAY(SELECT DISTINCT o FROM unnest(sg.module_permissions) o WHERE o ~ '^inst:[a-z_]+$' AND o NOT IN ('inst:bid_approval', 'inst:sections', 'inst:departments') ORDER BY 1)
    FROM one_list_before b JOIN institution.member m ON m.id = b.id AND m.custom_group_id IS NULL JOIN institution.system_group sg ON sg.id = m.group_id WHERE NOT b.admin;
  INSERT INTO institution.department_member (department_id, member_id, institution_id, role)
  SELECT d.id, b.id, b.institution_id, CASE WHEN b.member_role = 'viewer' THEN 'looks'
           WHEN 'inst:bid_approval' = ANY (b.opens) OR (b.member_role = 'checker' AND NOT d.opens && ARRAY['inst:marketplace', 'inst:bids']) THEN 'checks' ELSE 'works' END
    FROM one_list_before b JOIN institution.department d ON d.institution_id = b.institution_id AND d.key = b.key WHERE NOT b.admin;

  -- An administrator does, and is never one who only looks.
  UPDATE institution.member m SET member_role = 'maker' FROM one_list_before b WHERE b.id = m.id AND b.admin AND m.member_role = 'viewer';

  INSERT INTO ops.member_role_before_150 (member_id, member_role) SELECT m.id, b.member_role FROM one_list_before b JOIN institution.member m ON m.id = b.id AND m.member_role IS DISTINCT FROM b.member_role;

  -- The same pages and the same products as before, for every active person.
  SELECT string_agg(format('%s opened %s, would open %s', b.id, b.opens, a.modules), '; ') INTO v FROM one_list_before b CROSS JOIN LATERAL institution.access_of(b.id) a
   WHERE b.active AND CASE WHEN b.admin THEN NOT a.modules @> array_remove(b.opens, 'inst:sections')
           ELSE ARRAY(SELECT unnest(a.modules) ORDER BY 1) <> ARRAY(SELECT DISTINCT o FROM unnest(b.opens) o WHERE o NOT IN ('inst:sections', 'inst:departments') ORDER BY 1)
             OR ARRAY(SELECT unnest(a.products) ORDER BY 1) <> ARRAY(SELECT unnest(b.products) ORDER BY 1) OR (a.products IS NULL) <> (b.products IS NULL) END;
  IF v IS NOT NULL THEN RAISE EXCEPTION '150: somebody would not open the same as before: %', v; END IF;
END $move$;
UPDATE institution.system_group SET module_permissions = array_remove(module_permissions, 'inst:sections') WHERE 'inst:sections' = ANY (module_permissions);

-- One add-on: a bank that had either has it.
UPDATE entitlements.module SET name = 'Work sharing', description = 'Sends each request and each step of a deal to the right department and person, by the bank''s own rules, and shares the work out.' WHERE module_code = 'DEPARTMENTS';
INSERT INTO entitlements.institution_entitlement (institution_id, module_code, status, plan_tier, valid_from, valid_to)
SELECT e.institution_id, 'DEPARTMENTS', e.status, e.plan_tier, e.valid_from, e.valid_to FROM entitlements.institution_entitlement e WHERE e.module_code = 'SECTIONS' ON CONFLICT (institution_id, module_code) DO NOTHING;
UPDATE entitlements.module SET status = 'retired', portal_module = NULL, description = 'Part of Work sharing since January 2027.' WHERE module_code = 'SECTIONS';

-- 12. What is left of the old lists --------------------------------------------------------------------------------------
-- For the API before this one, until the next release: the old documents, written from the new list.
CREATE OR REPLACE FUNCTION institution.live_section_policy(p_institution uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('others', 'all', 'admins', w.rules -> 'admins', 'pass_on', 'heads', 'deals', 'all', 'default', w.rules -> 'requests' -> 'default', 'hours', nullif(w.rules -> 'requests' -> 'hours', 'false'),
           'rules', (SELECT coalesce(jsonb_agg(jsonb_build_object('section', r -> 'department', 'when', r -> 'when') ORDER BY i), '[]') FROM jsonb_array_elements(w.rules -> 'requests' -> 'rules') WITH ORDINALITY o(r, i)),
           'sections', (SELECT coalesce(jsonb_agg(jsonb_build_object('key', d.key, 'name', d.name, 'people', institution.people_in(p_institution, d.key, 'works', 'checks'), 'heads', institution.people_in(p_institution, d.key, 'head'),
                                 'give', d.give, 'see', CASE d.see WHEN 'own' THEN 'own' ELSE 'section' END, 'offer', d.offer, 'auto', d.auto, 'tell', d.tell, 'late', d.late) ORDER BY d.name), '[]')
                          FROM institution.department d WHERE d.institution_id = p_institution AND d.removed_at IS NULL AND 'inst:marketplace' = ANY (d.opens)))
    FROM (SELECT institution.work_rules(p_institution) AS rules) w WHERE w.rules -> 'requests' <> 'null'
$$;
CREATE OR REPLACE FUNCTION institution.live_departments(p_institution uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('reassign', 'checkers', 'see', 'all', 'departments', jsonb_agg(jsonb_build_object('key', d.key, 'name', d.name, 'people', institution.people_in(p_institution, d.key, 'works'),
           'checkers', institution.people_in(p_institution, d.key, 'checks'), 'heads', institution.people_in(p_institution, d.key, 'head'), 'give', d.give) ORDER BY d.name))
    FROM institution.department d WHERE d.institution_id = p_institution AND d.removed_at IS NULL AND 'inst:pipeline' = ANY (d.opens) HAVING count(*) > 0
$$;
REVOKE INSERT, UPDATE, DELETE ON institution."group" FROM authenticated;
COMMENT ON TABLE institution."group" IS 'Not read since db/150, where every group became a department. Goes in the next release.';
COMMENT ON TABLE institution.section_policy IS 'Not read since db/150 (institution.department, institution.work_policy). Goes in the next release.';
COMMENT ON TABLE institution.department_policy IS 'Not read since db/150 (institution.department). Goes in the next release.';
COMMENT ON TABLE marketplace.request_section IS 'Which department of the bank has a request ("section" in the older names), who looks after it and when an answer is due.';
-- Somebody who still has one of the two old pages open is told, instead of an error.
CREATE OR REPLACE FUNCTION institution.section_policy_problem(p_institution uuid, p jsonb) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$ SELECT 'Sections are now departments. Refresh this page.'::text $$;
CREATE OR REPLACE FUNCTION institution.departments_problem(p_institution uuid, p jsonb) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$ SELECT 'Departments have a new page. Refresh this one.'::text $$;
DROP FUNCTION institution.apply_section_policy(governance.action), institution.next_in_section(uuid, jsonb, uuid, uuid), institution.deals_are_theirs(uuid),
  institution.apply_departments(governance.action), institution.department_too_small(jsonb, text, text), institution.department_people(jsonb),
  governance.section_words(uuid, jsonb, text), governance.describe_sections(uuid, jsonb), governance.work_hours_words(jsonb), governance.department_words(jsonb), governance.describe_departments(uuid, jsonb), governance._group_label(text);

-- 13. Who may call what ------------------------------------------------------------------------------------------------------
DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('institution.is_bank_admin', 'institution.access_of', 'institution.keep_member_role', 'institution.department_row', 'institution.role_in', 'institution.people_in', 'institution.leads_of',
              'institution.shares_work', 'institution.work_rules', 'institution.may_price', 'institution.sees_in', 'institution.next_for_request', 'institution.who_passes_on', 'institution.move_request', 'marketplace.offer_department',
              'institution.departments_named', 'marketplace.step_department', 'marketplace.step_targets', 'marketplace.step_keeper', 'marketplace.deal_keeper', 'marketplace.step_act', 'marketplace.move_step', 'institution.heads', 'institution.cases_of',
              'institution.hand_over', 'institution.signer_words', 'institution.cannot_do_step', 'institution.cannot_sign', 'institution.department_problems', 'institution.check_departments', 'institution.department_doc', 'institution.departments_now', 'institution.change_departments', 'institution.set_departments',
              'institution.departments_wrong', 'institution.work_policy_problem', 'institution.set_work_policy', 'institution.who_opens', 'institution.departments_of', 'governance.department_facts', 'governance.departments_words',
              'governance.describe_departments_change', 'governance.access_rows', 'governance.gets_words', 'governance.describe_work_policy', 'governance.checked_access_change',
              'governance.mine_to_decide') LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION %s TO portal_service', f, f);
  END LOOP;
END $$;
GRANT EXECUTE ON FUNCTION institution.hand_over(uuid, uuid, text), governance.mine_to_decide(governance.action) TO authenticated;   -- they ask who is signed in
