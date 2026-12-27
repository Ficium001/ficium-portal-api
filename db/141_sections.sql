-- 141 — Sections: the right request to the right people inside a bank (an add-on Ficium switches on per bank).
--
-- WHY
--   A bank is several businesses: retail, SME, corporate, high net worth, private. All of them read one list, so nobody owns
--   a request, and a private client's figures are open to the whole bank.
--
-- WHAT
--   1. entitlements.module SECTIONS, given to a bank in the admin site. It opens "inst:sections" in the portal.
--   2. institution.section_policy: the bank's own set-up, one row per approved version (sections.policy_set, four-eyes).
--        {"sections": [{"key": "private", "name": "Private banking",
--                       "people": [member ids], "heads": [member ids],
--                       "give":  "turn" | "least" | "open" | "head",       in turn, to who has fewest, whoever takes it, the head gives
--                       "see":   "section" | "own",                        everyone sees all of it, or their own and what is free
--                       "offer": "anyone" | "owner",                       who can price it
--                       "auto":  true | false,                             whether automatic offers may answer it
--                       "tell":  "owner" | "everyone" | "heads",           who hears of a new one
--                       "late":  null | {"hours": 4, "then": null | {"hours": 4, "to": "retail"}}}],
--         "rules":    [{"section": "private", "when": [{"field", "op", "value"}]}],   all true; the first rule that fits
--         "default":  "retail",                                            when none fits: no request is lost
--         "others":   "all" | "default" | "none",                          what people in no section see
--         "admins":   true | false,                                        administrators see every section
--         "pass_on":  "heads" | "anyone",                                  who can move a request to another section
--         "deals":    "all" | "section",                                   who sees a request once it is a deal
--         "hours":    null | {"days": [1,2,3,4,5], "from": "08:30", "to": "16:30", "closed": ["2027-01-01"]}}
--      policy null: one shared list again.
--   3. marketplace.request_section: where a request is, who has it, and when an answer is due. request_section_event keeps
--      every step, with who and why.
--   4. The walls are row-level security (restrictive policies), so no screen can forget them. institution.member_sees_request
--      is the one answer, also used for alerts and emails.
--   5. The same facts as client tiers, plus product, amount, term, currency and the client's tier.
--
-- When the add-on ends, new requests go to the shared list; what was already given to a section stays behind its wall.
-- A bank without a policy is untouched. The old API runs on this database as before.

INSERT INTO entitlements.module (module_code, name, description, billing_model, portal_module) VALUES
  ('SECTIONS', 'Sections and routing', 'Sends each request to the right section and relationship manager, by the bank''s own rules.', 'flat', 'inst:sections');
UPDATE institution.system_group SET module_permissions = array_append(module_permissions, 'inst:sections')
 WHERE slug = 'institution_admin' AND NOT 'inst:sections' = ANY (module_permissions);

-- 1. Tables ------------------------------------------------------------------------
CREATE TABLE institution.section_policy (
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
CREATE UNIQUE INDEX section_policy_one_live ON institution.section_policy (institution_id) WHERE is_live;
CREATE INDEX section_policy_via_action_idx ON institution.section_policy (via_action_id);
COMMENT ON TABLE institution.section_policy IS 'How a bank shares requests between its sections, one row per approved version (db/141).';

CREATE TABLE institution.member_away (
  member_id      uuid PRIMARY KEY REFERENCES institution.member(id) ON DELETE CASCADE,
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  until          date,
  set_by         uuid REFERENCES institution.member(id) ON DELETE SET NULL,
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX member_away_institution_idx ON institution.member_away (institution_id);
CREATE INDEX member_away_set_by_idx ON institution.member_away (set_by);
COMMENT ON TABLE institution.member_away IS 'Gets no new request until the day after "until" (null: until they are back).';

CREATE TABLE marketplace.request_section (
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  request_id     uuid NOT NULL REFERENCES marketplace.request(id) ON DELETE CASCADE,
  section_key    text NOT NULL,
  section_name   text NOT NULL,
  why            jsonb NOT NULL DEFAULT '{}',
  owner_id       uuid REFERENCES institution.member(id) ON DELETE SET NULL,
  owned_at       timestamptz,
  placed_at      timestamptz NOT NULL DEFAULT now(),
  due_at         timestamptz,
  move_at        timestamptz,
  move_to        text,
  late_told_at   timestamptz,
  offered_at     timestamptz,
  offered_by     uuid REFERENCES institution.member(id) ON DELETE SET NULL,
  declined_at    timestamptz,
  PRIMARY KEY (institution_id, request_id)
);
CREATE INDEX request_section_request_idx ON marketplace.request_section (request_id);
CREATE INDEX request_section_owner_idx ON marketplace.request_section (owner_id);
CREATE INDEX request_section_offered_by_idx ON marketplace.request_section (offered_by);
CREATE INDEX request_section_waiting_idx ON marketplace.request_section (institution_id, section_key) WHERE offered_at IS NULL AND declined_at IS NULL;
COMMENT ON TABLE marketplace.request_section IS 'Which section of the bank has a request, who looks after it and when an answer is due (db/141).';

CREATE TABLE marketplace.request_section_event (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  request_id     uuid NOT NULL REFERENCES marketplace.request(id) ON DELETE CASCADE,
  what           text NOT NULL CHECK (what IN ('placed', 'given', 'taken', 'put_back', 'moved', 'late', 'offered')),
  section_name   text NOT NULL,
  owner_id       uuid REFERENCES institution.member(id) ON DELETE SET NULL,
  by_member      uuid REFERENCES institution.member(id) ON DELETE SET NULL,
  reason         text,
  at             timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX request_section_event_idx ON marketplace.request_section_event (request_id, institution_id, id);
CREATE INDEX request_section_event_institution_idx ON marketplace.request_section_event (institution_id);
CREATE INDEX request_section_event_owner_idx ON marketplace.request_section_event (owner_id);
CREATE INDEX request_section_event_by_idx ON marketplace.request_section_event (by_member);
COMMENT ON TABLE marketplace.request_section_event IS 'Every step of a request inside the bank: who had it, who moved it and why. by_member null: the system.';

ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind IN (
  'bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced', 'pipeline_approved', 'approval_needed',
  'compliance_expiring', 'system', 'deal_booked', 'deal_closed', 'booking_closed', 'client_message', 'task_assigned', 'task_done',
  'task_late', 'answer_due', 'client_update', 'request_given', 'request_late'));

-- 2. What a request can be sorted by --------------------------------------------------
-- Net worth above 5M is split, so private clients can be told apart. "> 5M" stays for requests already sent.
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
  {"field": "net_worth_band", "kind": "str", "label": "Net worth", "options": ["> 50M", "25M-50M", "10M-25M", "5M-10M", "> 5M", "1M-5M", "500k-1M", "< 500k", "negative"]},
  {"field": "collateral_type", "kind": "str", "label": "Security", "options": ["residential_property", "land", "vehicle", "business_asset", "none"]},
  {"field": "kyc_verified", "kind": "bool", "label": "Identity confirmed"},
  {"field": "has_existing_loans", "kind": "bool", "label": "Has other loans"}
]'::jsonb $$;

/** What this bank can write a routing rule on: its products and its own tiers are among the choices. */
CREATE FUNCTION institution.routing_fields(p_institution uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_array(
    jsonb_build_object('field', 'product', 'kind', 'str', 'label', 'Product', 'options',
      (SELECT coalesce(jsonb_agg(t ORDER BY t), '[]') FROM (SELECT DISTINCT integration.app_type_for_product(p.code) AS t FROM catalog.product p) x WHERE t IS NOT NULL)),
    '{"field": "amount", "kind": "num", "unit": "money", "label": "Amount asked for"}'::jsonb,
    '{"field": "term_months", "kind": "num", "unit": "months", "label": "Length"}'::jsonb,
    '{"field": "currency", "kind": "str", "label": "Currency asked for", "options": ["MUR", "USD", "EUR", "GBP", "ZAR"]}'::jsonb,
    jsonb_build_object('field', 'tier', 'kind', 'str', 'label', 'Client tier', 'options', coalesce(
      (SELECT jsonb_agg(t ->> 'code' ORDER BY t ->> 'code') FROM institution.client_tiers v, jsonb_array_elements(v.policy -> 'tiers') t
        WHERE v.institution_id = p_institution AND v.is_live), '["A", "B", "C", "D"]'))) || institution.client_tier_fields()
$$;

CREATE FUNCTION institution.routing_facts(p_institution uuid, p_request uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_strip_nulls(institution.client_tier_facts(r.metadata, r.params) || jsonb_build_object(
           'product', integration.app_type_for_product(p.code), 'amount', r.amount * r.home_rate, 'term_months', r.term_months,
           'currency', r.currency::text, 'tier', institution.client_tier(p_institution, r.id) ->> 'code'))
    FROM marketplace.request r JOIN catalog.product p ON p.id = r.product_id WHERE r.id = p_request
$$;

/** The first rule that fits, or the default section. {section, rule (its number, null: the default), met}. */
CREATE FUNCTION institution.route_request(p_policy jsonb, p_facts jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT coalesce(
    (SELECT jsonb_build_object('section', r ->> 'section', 'rule', i, 'met',
              (SELECT jsonb_agg(c || jsonb_build_object('actual', p_facts -> (c ->> 'field')) ORDER BY n) FROM jsonb_array_elements(r -> 'when') WITH ORDINALITY o(c, n)))
       FROM jsonb_array_elements(p_policy -> 'rules') WITH ORDINALITY o(r, i)
      WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(r -> 'when') c WHERE institution.client_tier_condition(p_facts, c) IS NOT TRUE)
      ORDER BY i LIMIT 1),
    jsonb_build_object('section', p_policy ->> 'default', 'rule', NULL, 'met', '[]'::jsonb))
$$;

/** What is wrong with one condition, or null. */
CREATE FUNCTION institution.condition_problem(p_fields jsonb, c jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
DECLARE f jsonb; v jsonb := c -> 'value'; at_ text;
BEGIN
  IF jsonb_typeof(c) <> 'object' OR c - 'field' - 'op' - 'value' <> '{}' THEN RETURN 'a condition is a field, a comparison and a value.'; END IF;
  SELECT x INTO f FROM jsonb_array_elements(p_fields) x WHERE x ->> 'field' = c ->> 'field';
  IF f IS NULL THEN RETURN 'unknown condition.'; END IF;
  at_ := lower(f ->> 'label') || ': ';
  IF f ->> 'kind' = 'num' THEN
    IF c ->> 'op' IN ('gte', 'lte') THEN
      IF jsonb_typeof(v) IS DISTINCT FROM 'number' THEN RETURN at_ || 'enter a number.'; END IF;
      IF (v #>> '{}')::numeric NOT BETWEEN 0 AND 1e12 THEN RETURN at_ || 'enter a number of 0 or more.'; END IF;
    ELSIF c ->> 'op' = 'between' THEN
      IF jsonb_typeof(v) IS DISTINCT FROM 'array' OR jsonb_array_length(v) <> 2 OR jsonb_typeof(v -> 0) <> 'number' OR jsonb_typeof(v -> 1) <> 'number' THEN
        RETURN at_ || 'enter two numbers.'; END IF;
      IF (v ->> 0)::numeric < 0 OR (v ->> 0)::numeric > (v ->> 1)::numeric OR (v ->> 1)::numeric > 1e12 THEN RETURN at_ || 'the first number must be the lower one.'; END IF;
    ELSE RETURN at_ || 'use at least, at most or between.'; END IF;
  ELSIF f ->> 'kind' = 'bool' THEN
    IF c ->> 'op' IS DISTINCT FROM 'eq' OR jsonb_typeof(v) IS DISTINCT FROM 'boolean' THEN RETURN at_ || 'choose yes or no.'; END IF;
  ELSE
    IF c ->> 'op' IS DISTINCT FROM 'in' OR jsonb_typeof(v) IS DISTINCT FROM 'array' OR v = '[]' THEN RETURN at_ || 'choose at least one.'; END IF;
    IF NOT (f -> 'options') @> v THEN RETURN at_ || 'choose from the list.'; END IF;
  END IF;
  RETURN NULL;
END $$;

/** Why this set-up can't be used, in a sentence, or null. The API and the approval both ask it. */
CREATE FUNCTION institution.section_policy_problem(p_institution uuid, p jsonb) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE s jsonb; r jsonb; c jsonb; t text; l jsonb; keys text[]; names text[] := '{}'; at_ text; fields jsonb; i int := 0; d text;
BEGIN
  IF p IS NULL OR p = 'null' THEN RETURN NULL; END IF;
  IF jsonb_typeof(p) <> 'object' OR p - ARRAY['sections', 'rules', 'default', 'others', 'admins', 'pass_on', 'deals', 'hours'] <> '{}'
     OR jsonb_typeof(p -> 'sections') IS DISTINCT FROM 'array' OR jsonb_typeof(p -> 'rules') IS DISTINCT FROM 'array' THEN RETURN 'Send the sections and the rules.'; END IF;
  IF jsonb_array_length(p -> 'sections') NOT BETWEEN 1 AND 20 THEN RETURN 'Use 1 to 20 sections.'; END IF;
  SELECT array_agg(x ->> 'key') INTO keys FROM jsonb_array_elements(p -> 'sections') x;
  IF cardinality(keys) <> (SELECT count(DISTINCT k) FROM unnest(keys) k WHERE k ~ '^[a-z0-9_]{1,30}$') THEN RETURN 'Every section needs a key of its own.'; END IF;
  FOR s IN SELECT x FROM jsonb_array_elements(p -> 'sections') x LOOP
    IF jsonb_typeof(s) <> 'object' OR s - ARRAY['key', 'name', 'people', 'heads', 'give', 'see', 'offer', 'auto', 'tell', 'late'] <> '{}' THEN RETURN 'A section has something we don''t know.'; END IF;
    t := btrim(coalesce(s ->> 'name', ''));
    IF length(t) NOT BETWEEN 1 AND 40 THEN RETURN 'Give every section a name of up to 40 characters.'; END IF;
    IF lower(t) = ANY (names) THEN RETURN 'Two sections are called ' || t || '.'; END IF;
    names := names || lower(t);
    IF NOT coalesce(s ->> 'give' IN ('turn', 'least', 'open', 'head') AND s ->> 'see' IN ('section', 'own') AND s ->> 'offer' IN ('anyone', 'owner')
                    AND s ->> 'tell' IN ('owner', 'everyone', 'heads') AND jsonb_typeof(s -> 'auto') = 'boolean', false) THEN RETURN t || ': choose every option.'; END IF;
    IF jsonb_typeof(s -> 'people') IS DISTINCT FROM 'array' OR jsonb_typeof(s -> 'heads') IS DISTINCT FROM 'array' OR jsonb_array_length(s -> 'people') > 500
       OR jsonb_array_length(s -> 'heads') > 20 THEN RETURN t || ': choose the people and the heads.'; END IF;
    IF jsonb_array_length((s -> 'people') || (s -> 'heads')) = 0 THEN RETURN t || ': add at least one person.'; END IF;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements_text((s -> 'people') || (s -> 'heads')) x
                WHERE NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id::text = x AND m.institution_id = p_institution)) THEN RETURN t || ': someone in it is not in your bank.'; END IF;
    IF s ->> 'give' IN ('turn', 'least') AND s -> 'people' = '[]' THEN RETURN t || ': add the people who share the requests.'; END IF;
    IF (s ->> 'give' = 'head' OR s ->> 'tell' = 'heads') AND s -> 'heads' = '[]' THEN RETURN t || ': add a head of section.'; END IF;
    l := nullif(s -> 'late', 'null');
    IF l IS NOT NULL THEN
      IF jsonb_typeof(l) <> 'object' OR l - 'hours' - 'then' <> '{}' OR jsonb_typeof(l -> 'hours') IS DISTINCT FROM 'number' THEN RETURN t || ': say after how many hours a request is late.'; END IF;
      IF (l ->> 'hours')::numeric NOT BETWEEN 1 AND 240 THEN RETURN t || ': a request is late after 1 to 240 hours.'; END IF;
      IF s -> 'heads' = '[]' THEN RETURN t || ': add a head of section to tell when a request is late.'; END IF;
      IF nullif(l -> 'then', 'null') IS NOT NULL THEN
        IF jsonb_typeof(l -> 'then') <> 'object' OR (l -> 'then') - 'hours' - 'to' <> '{}' OR jsonb_typeof(l -> 'then' -> 'hours') IS DISTINCT FROM 'number' THEN RETURN t || ': say when a late request moves, and where.'; END IF;
        IF (l -> 'then' ->> 'hours')::numeric NOT BETWEEN 1 AND 240 THEN RETURN t || ': a late request moves after 1 to 240 more hours.'; END IF;
        IF NOT coalesce(l -> 'then' ->> 'to' = ANY (keys), false) OR l -> 'then' ->> 'to' = s ->> 'key' THEN RETURN t || ': choose another section for late requests.'; END IF;
      END IF;
    END IF;
  END LOOP;

  IF NOT coalesce(p ->> 'default' = ANY (keys), false) THEN RETURN 'Choose the section that takes everything no rule fits.'; END IF;
  IF NOT coalesce(p ->> 'others' IN ('all', 'default', 'none') AND jsonb_typeof(p -> 'admins') = 'boolean' AND p ->> 'pass_on' IN ('heads', 'anyone')
                  AND p ->> 'deals' IN ('all', 'section'), false) THEN RETURN 'Choose who sees what.'; END IF;
  IF jsonb_array_length(p -> 'rules') > 60 THEN RETURN 'Use up to 60 rules.'; END IF;
  fields := institution.routing_fields(p_institution);
  FOR r IN SELECT x FROM jsonb_array_elements(p -> 'rules') x LOOP
    i := i + 1; at_ := 'Rule ' || i || ': ';
    IF jsonb_typeof(r) <> 'object' OR r - 'section' - 'when' <> '{}' OR jsonb_typeof(r -> 'when') IS DISTINCT FROM 'array' THEN RETURN at_ || 'a rule is a section and its conditions.'; END IF;
    IF NOT coalesce(r ->> 'section' = ANY (keys), false) THEN RETURN at_ || 'choose a section.'; END IF;
    IF jsonb_array_length(r -> 'when') NOT BETWEEN 1 AND 12 THEN RETURN at_ || 'add 1 to 12 conditions.'; END IF;
    FOR c IN SELECT x FROM jsonb_array_elements(r -> 'when') x LOOP
      t := institution.condition_problem(fields, c);
      IF t IS NOT NULL THEN RETURN at_ || t; END IF;
    END LOOP;
  END LOOP;

  l := nullif(p -> 'hours', 'null');
  IF l IS NOT NULL THEN
    IF jsonb_typeof(l) <> 'object' OR l - ARRAY['days', 'from', 'to', 'closed'] <> '{}' OR jsonb_typeof(l -> 'days') IS DISTINCT FROM 'array' OR l -> 'days' = '[]'
       OR NOT '[1,2,3,4,5,6,7]'::jsonb @> (l -> 'days') THEN RETURN 'Choose the days you work.'; END IF;
    IF NOT coalesce(l ->> 'from' ~ '^([01]\d|2[0-3]):[0-5]\d$' AND l ->> 'to' ~ '^([01]\d|2[0-3]):[0-5]\d$', false) THEN RETURN 'Working hours look like 08:30.'; END IF;
    IF (l ->> 'to')::time - (l ->> 'from')::time < interval '1 hour' THEN RETURN 'The working day must last an hour or more.'; END IF;
    IF l ? 'closed' THEN
      IF jsonb_typeof(l -> 'closed') <> 'array' OR jsonb_array_length(l -> 'closed') > 60 THEN RETURN 'List up to 60 days off.'; END IF;
      FOR d IN SELECT x FROM jsonb_array_elements_text(l -> 'closed') x LOOP
        IF d IS NULL OR d !~ '^\d{4}-\d\d-\d\d$' THEN RETURN 'Days off look like 2027-01-01.'; END IF;
        BEGIN PERFORM d::date; EXCEPTION WHEN OTHERS THEN RETURN d || ' is not a date.'; END;
      END LOOP;
    END IF;
  END IF;
  RETURN NULL;
END $$;

-- 3. Who is on, who can take one, who sees one ----------------------------------------
CREATE FUNCTION institution.live_section_policy(p_institution uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT policy FROM institution.section_policy WHERE institution_id = p_institution AND is_live
$$;
/** New requests are shared out: the bank has the add-on and a set-up. */
CREATE FUNCTION institution.sections_on(p_institution uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT institution.live_section_policy(p_institution) IS NOT NULL AND 'inst:sections' = ANY (institution.licensed_modules(p_institution))
$$;
CREATE FUNCTION institution.section_of(p_policy jsonb, p_key text) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT x FROM jsonb_array_elements(p_policy -> 'sections') x WHERE x ->> 'key' = p_key LIMIT 1
$$;
CREATE FUNCTION institution.in_section(s jsonb, p_member uuid) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$ SELECT coalesce((s -> 'people') ? p_member::text OR (s -> 'heads') ? p_member::text, false) $$;

/** Can this person be given this request: here, not away, prices offers, and the product is theirs. */
CREATE FUNCTION institution.can_look_after(p_member uuid, p_request uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT m.active AND m.deactivated_at IS NULL AND coalesce(m.member_role, '') <> 'viewer'
           AND (m.is_primary_admin OR coalesce(sg.slug, '') = 'institution_admin'
                OR coalesce(cg.module_permissions, sg.module_permissions, '{}') && ARRAY['inst:marketplace', '*'])
           AND (cg.product_scope IS NULL OR cardinality(cg.product_scope) = 0 OR r.product_id = ANY (cg.product_scope))
           AND NOT EXISTS (SELECT 1 FROM institution.member_away a JOIN institution.institution i ON i.id = a.institution_id
                            WHERE a.member_id = m.id AND (a.until IS NULL OR a.until >= (now() AT TIME ZONE i.timezone)::date))
      FROM institution.member m CROSS JOIN marketplace.request r
      LEFT JOIN institution."group" cg ON cg.id = m.custom_group_id LEFT JOIN institution.system_group sg ON sg.id = m.group_id
     WHERE m.id = p_member AND r.id = p_request), false)
$$;

/** Someone who can decide, now or at an earlier step, on this credit approval. */
CREATE FUNCTION institution.decides_on(p_instance uuid, p_member uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT EXISTS (SELECT 1 FROM institution.approval_stage_instance si JOIN institution.member m ON m.id = p_member
                  WHERE si.instance_id = p_instance AND private.approvals_is_eligible(si.id, m.auth_user_id))
$$;

CREATE FUNCTION institution.member_sees_request(p_member uuid, p_request uuid) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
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
END $$;

/** For the signed-in person: is there no wall at all? Asked once per query. */
CREATE FUNCTION institution.no_section_walls() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT p.policy IS NULL OR (c.is_admin AND (p.policy ->> 'admins')::boolean)
                     FROM institution.current_member_ctx_v2() c LEFT JOIN institution.section_policy p ON p.institution_id = c.institution_id AND p.is_live), true)
$$;
CREATE FUNCTION institution.sees_request(p_request uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT institution.member_sees_request(c.member_id, p_request) FROM institution.current_member_ctx_v2() c), false)
$$;
CREATE FUNCTION institution.sees_deal(p_pipeline uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT institution.sees_request(l.request_id) FROM marketplace.loan_pipeline l WHERE l.id = p_pipeline), true)
$$;
/** A notice for the whole bank about one request, offer or deal is for those who see it. */
CREATE FUNCTION institution.member_sees_notice(p_member uuid, p jsonb) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(institution.member_sees_request(p_member, coalesce((p ->> 'request_id')::uuid,
           (SELECT b.request_id FROM marketplace.bid b WHERE b.id = (p ->> 'bid_id')::uuid),
           (SELECT l.request_id FROM marketplace.loan_pipeline l WHERE l.id = (p ->> 'pipeline_id')::uuid))), true)
$$;
/** The request an action about an offer is for. */
CREATE FUNCTION governance.action_request(p jsonb) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((p ->> 'request_id')::uuid, (SELECT b.request_id FROM marketplace.bid b WHERE b.id = (p ->> 'bid_id')::uuid))
$$;

-- The same answer as member_sees_request, worked out once per query instead of once per row: the sections where I see
-- everything, those where I see what is free, and the few requests I see for another reason.
CREATE FUNCTION institution.my_sections(p_whole boolean) RETURNS text[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  WITH me AS (SELECT c.member_id, p.policy AS pol FROM institution.current_member_ctx_v2() c JOIN institution.section_policy p ON p.institution_id = c.institution_id AND p.is_live AND p.policy IS NOT NULL),
  s AS (SELECT me.member_id, me.pol, x AS s FROM me, jsonb_array_elements(me.pol -> 'sections') x),
  inside AS (SELECT coalesce(bool_or(institution.in_section(s.s, s.member_id)), false) AS yes FROM s)
  SELECT coalesce(array_agg(s.s ->> 'key'), '{}') FROM s, inside
   WHERE (institution.in_section(s.s, s.member_id) AND (NOT p_whole OR s.s ->> 'see' = 'section' OR (s.s -> 'heads') ? s.member_id::text))
      OR (NOT inside.yes AND (s.pol ->> 'others' = 'all' OR (s.pol ->> 'others' = 'default' AND s.s ->> 'key' = s.pol ->> 'default')))
$$;
CREATE FUNCTION institution.my_other_requests() RETURNS SETOF uuid
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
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
END $$;

-- The rule that shows a bank the requests it has an offer on read all its offers again for every row: 8 seconds with 5,000 of
-- them. Same rule, asked once.
ALTER POLICY marketplace_request_select_own_bids ON marketplace.request
  USING (id IN (SELECT institution.get_institution_bid_request_ids((SELECT c.institution_id FROM institution.current_member_ctx_v2() c))));

-- Restrictive: on top of what each table already allows. A bank without sections pays one lookup per query.
DO $$
DECLARE
  mine constant text := '(q.section_key = ANY ((SELECT institution.my_sections(true))::text[]) OR q.owner_id = (SELECT c.member_id FROM institution.current_member_ctx_v2() c)
    OR (q.owner_id IS NULL AND q.section_key = ANY ((SELECT institution.my_sections(false))::text[])))';
  seen constant text := '(SELECT institution.no_section_walls()) OR EXISTS (SELECT 1 FROM marketplace.request_section q
    WHERE q.request_id = %s AND q.institution_id = (SELECT institution.current_institution_id()) AND ' || mine || ') OR %1$s IN (SELECT institution.my_other_requests())';
  e record; tab_ text;
BEGIN
  -- First its own wall, so the others can lean on it.
  EXECUTE 'CREATE POLICY section_wall ON marketplace.request_section AS RESTRICTIVE FOR SELECT TO authenticated USING ((SELECT institution.no_section_walls()) OR '
    || replace(mine, 'q.', '') || ' OR request_id IN (SELECT institution.my_other_requests()))';
  FOR e IN SELECT * FROM (VALUES
    ('marketplace.request', 'request.id'), ('marketplace.bid', 'bid.request_id'), ('marketplace.loan_pipeline', 'loan_pipeline.request_id'),
    ('marketplace.bid_acceptance', 'bid_acceptance.request_id'), ('marketplace.identity_disclosure', 'identity_disclosure.request_id'),
    ('marketplace.request_section_event', 'request_section_event.request_id')) x(tab, col) LOOP
    EXECUTE format('CREATE POLICY section_wall ON %s AS RESTRICTIVE FOR SELECT TO authenticated USING (%s)', e.tab, format(seen, e.col));
  END LOOP;
  EXECUTE format('CREATE POLICY section_wall ON governance.action AS RESTRICTIVE FOR SELECT TO authenticated USING (category NOT LIKE ''bid.%%'' OR governance.action_request(payload) IS NULL OR %s)',
    format(seen, 'governance.action_request(action.payload)'));
  -- What hangs on an offer or a deal is seen with it.
  EXECUTE 'CREATE POLICY section_wall ON marketplace.bid_tier AS RESTRICTIVE FOR SELECT TO authenticated USING ((SELECT institution.no_section_walls()) OR EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.id = bid_id))';
  FOREACH tab_ IN ARRAY ARRAY['deal_document', 'loan_booking', 'credit_decision', 'deal_task'] LOOP
    EXECUTE format('CREATE POLICY section_wall ON marketplace.%I AS RESTRICTIVE FOR SELECT TO authenticated USING ((SELECT institution.no_section_walls()) OR EXISTS (SELECT 1 FROM marketplace.loan_pipeline l WHERE l.id = pipeline_id))', tab_);
  END LOOP;
END $$;
CREATE POLICY section_wall ON institution.esign_envelope AS RESTRICTIVE FOR SELECT TO authenticated
  USING ((SELECT institution.no_section_walls()) OR institution.sees_deal(entity_id));

-- The new tables: one's own bank, and only for requests one sees.
DO $$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['institution.section_policy', 'institution.member_away', 'marketplace.request_section', 'marketplace.request_section_event'] LOOP
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY; ALTER TABLE %s FORCE ROW LEVEL SECURITY; GRANT SELECT ON %s TO authenticated, portal_service', t, t, t);
    EXECUTE format('CREATE POLICY own_bank ON %s FOR SELECT TO authenticated USING (institution_id = institution.current_institution_id())', t);
  END LOOP;
END $$;

-- 4. Sharing out -----------------------------------------------------------------------
/** The moment when p_hours of work have passed. Round the clock without working hours. */
CREATE FUNCTION institution.after_work_hours(p_from timestamptz, p_hours numeric, h jsonb, p_zone text) RETURNS timestamptz
LANGUAGE plpgsql STABLE SET search_path TO 'pg_catalog' AS $$
DECLARE t timestamp := p_from AT TIME ZONE p_zone; left_ interval := p_hours * interval '1 hour'; a timestamp; b timestamp; n int := 0;
BEGIN
  IF nullif(h, 'null') IS NULL THEN RETURN p_from + left_; END IF;
  LOOP
    n := n + 1; IF n > 800 THEN RETURN p_from + left_; END IF;
    a := t::date + (h ->> 'from')::time; b := t::date + (h ->> 'to')::time;
    IF NOT (h -> 'days') @> to_jsonb(extract(isodow FROM t)::int) OR coalesce((h -> 'closed') ? t::date::text, false) OR t >= b THEN
      t := t::date + 1; CONTINUE; END IF;
    t := greatest(t, a);
    IF t + left_ <= b THEN RETURN (t + left_) AT TIME ZONE p_zone; END IF;
    left_ := left_ - (b - t); t := t::date + 1;
  END LOOP;
END $$;

CREATE FUNCTION institution.tell_section(p_institution uuid, p_members jsonb, p_kind text, p_title text, p_request uuid) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $$
  INSERT INTO public.portal_notifications (institution_id, member_id, kind, title, body, link, metadata)
  SELECT p_institution, m.id, p_kind, p_title,
         concat_ws(', ', p.label, r.currency || ' ' || to_char(r.amount, 'FM999,999,999,990'), r.consumer_ref),
         '/marketplace?request=' || r.id, jsonb_build_object('request_id', r.id)
    FROM (SELECT DISTINCT x::uuid AS id FROM jsonb_array_elements_text(p_members) x) w
    JOIN institution.member m ON m.id = w.id AND m.active AND m.deactivated_at IS NULL
    JOIN marketplace.request r ON r.id = p_request JOIN catalog.product p ON p.id = r.product_id
$$;

/** Who gets it next in this section, by the way the section shares. Null: nobody can, or people take it themselves. */
CREATE FUNCTION institution.next_in_section(p_institution uuid, s jsonb, p_request uuid, p_not uuid DEFAULT NULL) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT w.id FROM (SELECT x::uuid AS id, i FROM jsonb_array_elements_text(s -> 'people') WITH ORDINALITY o(x, i)) w
    CROSS JOIN LATERAL (SELECT max(q.owned_at) AS last_at,
             count(*) FILTER (WHERE q.offered_at IS NULL AND q.declined_at IS NULL AND r.status = 'bidding' AND r.bid_window_closes_at > now()) AS waiting
        FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id
       WHERE q.owner_id = w.id AND q.institution_id = p_institution) h
   WHERE s ->> 'give' IN ('turn', 'least') AND w.id IS DISTINCT FROM p_not AND institution.can_look_after(w.id, p_request)
   ORDER BY CASE WHEN s ->> 'give' = 'least' THEN h.waiting END, h.last_at NULLS FIRST, w.i LIMIT 1
$$;

/** It just arrived in its section: an owner, a time to answer by, and who hears of it. */
CREATE FUNCTION institution.settle_request(p_institution uuid, p_request uuid, p_quiet boolean, p_not uuid DEFAULT NULL) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE pol jsonb := institution.live_section_policy(p_institution); s jsonb; q marketplace.request_section%rowtype; who uuid; zone text; due timestamptz; l jsonb;
BEGIN
  -- One at a time per bank, so that turns are fair.
  PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || p_institution, 0));
  SELECT * INTO q FROM marketplace.request_section WHERE institution_id = p_institution AND request_id = p_request FOR UPDATE;
  s := institution.section_of(pol, q.section_key);
  IF s IS NULL THEN RETURN; END IF;
  who := institution.next_in_section(p_institution, s, p_request, p_not);
  SELECT timezone INTO zone FROM institution.institution WHERE id = p_institution;
  l := nullif(s -> 'late', 'null');
  IF l IS NOT NULL THEN due := institution.after_work_hours(now(), (l ->> 'hours')::numeric, pol -> 'hours', zone); END IF;
  UPDATE marketplace.request_section SET section_name = s ->> 'name', owner_id = who, owned_at = CASE WHEN who IS NOT NULL THEN clock_timestamp() END,
         due_at = due, late_told_at = NULL, move_to = l -> 'then' ->> 'to',
         move_at = CASE WHEN nullif(l -> 'then', 'null') IS NOT NULL THEN institution.after_work_hours(due, (l -> 'then' ->> 'hours')::numeric, pol -> 'hours', zone) END
   WHERE institution_id = p_institution AND request_id = p_request;
  IF who IS NOT NULL THEN
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id) VALUES (p_institution, p_request, 'given', s ->> 'name', who);
  END IF;
  IF p_quiet THEN RETURN; END IF;
  IF who IS NOT NULL THEN PERFORM institution.tell_section(p_institution, jsonb_build_array(who), 'request_given', 'A new request for you', p_request); END IF;
  PERFORM institution.tell_section(p_institution, x.people - coalesce(who::text, ''), 'request_given', 'New request for ' || (s ->> 'name'), p_request)
     FROM (SELECT CASE WHEN s ->> 'tell' = 'everyone' THEN (s -> 'people') || (s -> 'heads') WHEN s ->> 'tell' = 'heads' OR (who IS NULL AND s ->> 'give' <> 'open') THEN s -> 'heads'
                       WHEN who IS NULL THEN (s -> 'people') || (s -> 'heads') ELSE '[]' END AS people) x;
END $$;

/** Put one request in its section. Safe to ask twice. */
CREATE FUNCTION institution.place_request(p_institution uuid, p_request uuid, p_quiet boolean DEFAULT false) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE pol jsonb := institution.live_section_policy(p_institution); w jsonb; v_name text;
BEGIN
  IF pol IS NULL THEN RETURN false; END IF;
  w := institution.route_request(pol, institution.routing_facts(p_institution, p_request));
  v_name := institution.section_of(pol, w ->> 'section') ->> 'name';
  INSERT INTO marketplace.request_section (institution_id, request_id, section_key, section_name, why, offered_at, offered_by, owner_id)
  SELECT p_institution, p_request, w ->> 'section', v_name, w, b.at, b.who, b.who FROM (SELECT 1) one LEFT JOIN LATERAL (
    -- From before sections: whoever made the offer has it.
    SELECT b.created_at AS at, m.id AS who FROM marketplace.bid b LEFT JOIN institution.member m ON m.institution_id = b.institution_id AND b.submitted_by IN (m.id, m.auth_user_id)
     WHERE b.request_id = p_request AND b.institution_id = p_institution ORDER BY b.created_at LIMIT 1) b ON true
  ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name) VALUES (p_institution, p_request, 'placed', v_name);
  IF EXISTS (SELECT 1 FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id
              WHERE q.institution_id = p_institution AND q.request_id = p_request AND q.offered_at IS NULL AND r.status IN ('open', 'bidding')) THEN
    PERFORM institution.settle_request(p_institution, p_request, p_quiet);
  END IF;
  RETURN true;
END $$;

/** The banks with sections that this request is for. */
CREATE FUNCTION institution.section_banks_for(p_request uuid) RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT p.institution_id FROM institution.section_policy p JOIN marketplace.request r ON r.id = p_request
   WHERE p.is_live AND p.policy IS NOT NULL AND (r.test_for IS NULL OR r.test_for = p.institution_id)
     AND r.country = institution.home_market(p.institution_id) AND institution.sections_on(p.institution_id)
$$;
CREATE FUNCTION marketplace.request_to_sections() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE b uuid;
BEGIN
  FOR b IN SELECT institution.section_banks_for(NEW.id) LOOP
    BEGIN PERFORM institution.place_request(b, NEW.id);
    EXCEPTION WHEN OTHERS THEN RAISE WARNING 'request % not sorted: %', NEW.id, SQLERRM; -- never stops a request; the next run of run_sections sorts it
    END;
  END LOOP;
  RETURN NULL;
END $$;
CREATE TRIGGER request_to_sections AFTER INSERT ON marketplace.request FOR EACH ROW WHEN (NEW.status IN ('open', 'bidding')) EXECUTE FUNCTION marketplace.request_to_sections();

/** What to do about one request, for one person: shown on the screens, and checked by the database. */
CREATE FUNCTION institution.request_section(p_institution uuid, p_member uuid, p_request uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('key', q.section_key, 'name', q.section_name, 'owner_id', q.owner_id, 'owner', coalesce(o.full_name, o.email), 'mine', q.owner_id IS NOT DISTINCT FROM p_member AND p_member IS NOT NULL,
           'due_at', CASE WHEN q.offered_at IS NULL AND q.declined_at IS NULL THEN q.due_at END, 'late', q.offered_at IS NULL AND q.declined_at IS NULL AND coalesce(q.due_at < now(), false),
           'auto', coalesce((x.s ->> 'auto')::boolean, true), 'rule', q.why -> 'rule', 'met', q.why -> 'met',
           'can_take', x.acts AND q.owner_id IS NULL AND institution.in_section(x.s, p_member),
           'can_give', x.acts AND x.lead, 'can_move', x.acts AND (x.lead OR (x.pol ->> 'pass_on' = 'anyone' AND institution.in_section(x.s, p_member))) AND jsonb_array_length(x.pol -> 'sections') > 1,
           'can_put_back', x.acts AND q.owner_id IS NOT NULL AND (x.lead OR q.owner_id = p_member),
           'can_offer', x.s ->> 'offer' IS DISTINCT FROM 'owner' OR x.lead OR coalesce(q.owner_id = p_member, false))
    FROM marketplace.request_section q
    LEFT JOIN institution.member o ON o.id = q.owner_id
    CROSS JOIN LATERAL (SELECT institution.live_section_policy(p_institution) AS pol) p0
    CROSS JOIN LATERAL (SELECT p0.pol, institution.section_of(p0.pol, q.section_key) AS s) p1
    CROSS JOIN LATERAL (SELECT p1.pol, p1.s, coalesce((p1.s -> 'heads') ? p_member::text, false) OR EXISTS (
        SELECT 1 FROM institution.member m LEFT JOIN institution.system_group g ON g.id = m.group_id
         WHERE m.id = p_member AND (m.is_primary_admin OR g.slug = 'institution_admin') AND (p1.pol ->> 'admins')::boolean) AS lead,
        NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id = p_member AND m.member_role = 'viewer') AND p_member IS NOT NULL AS acts) x
   WHERE q.institution_id = p_institution AND q.request_id = p_request AND x.pol IS NOT NULL
$$;

/** Take, give, put back or move one request. Takes effect at once and is kept in its history. */
CREATE FUNCTION institution.section_act(p_request uuid, p_what text, p_to_member uuid DEFAULT NULL, p_to_section text DEFAULT NULL, p_reason text DEFAULT NULL) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE me record; now_ jsonb; pol jsonb; s jsonb; v_reason text := nullif(btrim(p_reason), '');
BEGIN
  SELECT * INTO me FROM institution.current_member_ctx_v2();
  IF NOT FOUND THEN RAISE EXCEPTION 'SECTION_REFUSED: Not an active member of the bank.'; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || me.institution_id, 0));
  IF NOT institution.sees_request(p_request) THEN RAISE EXCEPTION 'SECTION_NOT_FOUND'; END IF;
  now_ := institution.request_section(me.institution_id, me.member_id, p_request);
  IF now_ IS NULL THEN RAISE EXCEPTION 'SECTION_NOT_FOUND'; END IF;
  IF length(v_reason) > 300 THEN RAISE EXCEPTION 'SECTION_REFUSED: Keep the reason under 300 characters.'; END IF;
  pol := institution.live_section_policy(me.institution_id);
  s := institution.section_of(pol, now_ ->> 'key');

  IF p_what = 'take' THEN
    IF now_ ->> 'owner_id' IS NOT NULL THEN RAISE EXCEPTION 'SECTION_REFUSED: % already has it.', CASE WHEN (now_ ->> 'mine')::boolean THEN 'You' ELSE now_ ->> 'owner' END; END IF;
    IF NOT (now_ ->> 'can_take')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: Only people in % can take it.', now_ ->> 'name'; END IF;
    UPDATE marketplace.request_section SET owner_id = me.member_id, owned_at = clock_timestamp() WHERE institution_id = me.institution_id AND request_id = p_request;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id, by_member) VALUES (me.institution_id, p_request, 'taken', now_ ->> 'name', me.member_id, me.member_id);
  ELSIF p_what = 'give' THEN
    IF NOT (now_ ->> 'can_give')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: Only a head of % can give it to someone.', now_ ->> 'name'; END IF;
    IF p_to_member IS NULL OR NOT institution.in_section(s, p_to_member) THEN RAISE EXCEPTION 'SECTION_REFUSED: Choose someone in %.', now_ ->> 'name'; END IF;
    IF NOT institution.can_look_after(p_to_member, p_request) THEN RAISE EXCEPTION 'SECTION_REFUSED: They are away, or can''t price this product.'; END IF;
    IF now_ ->> 'owner_id' = p_to_member::text THEN RAISE EXCEPTION 'SECTION_REFUSED: They already have it.'; END IF;
    UPDATE marketplace.request_section SET owner_id = p_to_member, owned_at = clock_timestamp() WHERE institution_id = me.institution_id AND request_id = p_request;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id, by_member, reason) VALUES (me.institution_id, p_request, 'given', now_ ->> 'name', p_to_member, me.member_id, v_reason);
    IF p_to_member <> me.member_id THEN PERFORM institution.tell_section(me.institution_id, jsonb_build_array(p_to_member), 'request_given', 'A request for you', p_request); END IF;
  ELSIF p_what = 'put_back' THEN
    IF NOT (now_ ->> 'can_put_back')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: Only the person who has it, or a head of section, can put it back.'; END IF;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member, reason) VALUES (me.institution_id, p_request, 'put_back', now_ ->> 'name', me.member_id, v_reason);
    PERFORM institution.reshare(me.institution_id, p_request, (now_ ->> 'owner_id')::uuid);
  ELSIF p_what = 'move' THEN
    IF NOT (now_ ->> 'can_move')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: Only a head of % can move it.', now_ ->> 'name'; END IF;
    s := institution.section_of(pol, p_to_section);
    IF s IS NULL OR p_to_section = now_ ->> 'key' THEN RAISE EXCEPTION 'SECTION_REFUSED: Choose another section.'; END IF;
    IF v_reason IS NULL THEN RAISE EXCEPTION 'SECTION_REFUSED: Say why it moves. The other section reads it.'; END IF;
    UPDATE marketplace.request_section SET section_key = p_to_section, why = jsonb_build_object('moved', true) WHERE institution_id = me.institution_id AND request_id = p_request;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member, reason) VALUES (me.institution_id, p_request, 'moved', s ->> 'name', me.member_id, v_reason);
    PERFORM institution.settle_request(me.institution_id, p_request, false);
  ELSE RAISE EXCEPTION 'SECTION_REFUSED: Unknown step.';
  END IF;
END $$;

/** Someone else in the same section, or nobody. The time to answer by does not start again. */
CREATE FUNCTION institution.reshare(p_institution uuid, p_request uuid, p_not uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE s jsonb; who uuid; v_name text;
BEGIN
  SELECT institution.section_of(institution.live_section_policy(p_institution), section_key), section_name INTO s, v_name FROM marketplace.request_section WHERE institution_id = p_institution AND request_id = p_request;
  who := institution.next_in_section(p_institution, s, p_request, p_not);
  UPDATE marketplace.request_section SET owner_id = who, owned_at = CASE WHEN who IS NOT NULL THEN clock_timestamp() END WHERE institution_id = p_institution AND request_id = p_request;
  IF who IS NOT NULL THEN
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id) VALUES (p_institution, p_request, 'given', v_name, who);
    PERFORM institution.tell_section(p_institution, jsonb_build_array(who), 'request_given', 'A request for you', p_request);
  ELSIF s IS NOT NULL THEN
    PERFORM institution.tell_section(p_institution, (s -> 'heads') - p_not::text, 'request_given', 'Nobody has this request in ' || v_name, p_request);
  END IF;
END $$;

/** Away until a day (null: until back), or back. Themselves, a head of a section they are in, or an administrator. */
CREATE FUNCTION institution.set_member_away(p_member uuid, p_away boolean, p_until date DEFAULT NULL, p_pass_on boolean DEFAULT false) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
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
END $$;

/** Every few minutes: sort what was missed, hand over what nobody can answer any more, tell the heads what is late, move what stays late. */
CREATE FUNCTION institution.run_sections() RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE b record; r record; placed int := 0; shared int := 0; told int := 0; moved int := 0;
BEGIN
  IF NOT pg_try_advisory_xact_lock(hashtextextended('run_sections', 0)) THEN RETURN NULL; END IF;
  FOR b IN SELECT p.institution_id AS id, p.policy FROM institution.section_policy p WHERE p.is_live AND p.policy IS NOT NULL AND institution.sections_on(p.institution_id) LOOP
    FOR r IN SELECT x.id FROM marketplace.request x WHERE x.status IN ('open', 'bidding') AND x.bid_window_closes_at > now() AND x.country = institution.home_market(b.id)
              AND (x.test_for IS NULL OR x.test_for = b.id) AND NOT EXISTS (SELECT 1 FROM marketplace.request_section q WHERE q.institution_id = b.id AND q.request_id = x.id)
              ORDER BY x.created_at LIMIT 500 LOOP
      IF institution.place_request(b.id, r.id) THEN placed := placed + 1; END IF;
    END LOOP;
    PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || b.id, 0));
    FOR r IN SELECT q.*, institution.section_of(b.policy, q.section_key) AS s, x.bid_window_closes_at FROM marketplace.request_section q JOIN marketplace.request x ON x.id = q.request_id
              WHERE q.institution_id = b.id AND q.offered_at IS NULL AND q.declined_at IS NULL AND x.status = 'bidding' AND x.bid_window_closes_at > now() ORDER BY q.placed_at LOOP
      IF r.move_at < now() AND institution.section_of(b.policy, r.move_to) IS NOT NULL THEN
        UPDATE marketplace.request_section SET section_key = r.move_to, why = '{"moved": true}' WHERE institution_id = b.id AND request_id = r.request_id;
        INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, reason) VALUES (b.id, r.request_id, 'moved', institution.section_of(b.policy, r.move_to) ->> 'name', 'No answer in time');
        PERFORM institution.settle_request(b.id, r.request_id, false);
        moved := moved + 1; CONTINUE;
      END IF;
      IF r.due_at < now() AND r.late_told_at IS NULL THEN
        UPDATE marketplace.request_section SET late_told_at = now() WHERE institution_id = b.id AND request_id = r.request_id;
        INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id) VALUES (b.id, r.request_id, 'late', r.section_name, r.owner_id);
        PERFORM institution.tell_section(b.id, (r.s -> 'heads') || coalesce(to_jsonb(r.owner_id), '[]'), 'request_late', 'No answer yet in ' || r.section_name, r.request_id);
        told := told + 1;
      END IF;
      -- Left the bank or the section; or nobody could take it when it came. Being away alone does not take a request from anyone.
      IF (r.owner_id IS NOT NULL AND (NOT institution.in_section(r.s, r.owner_id) OR NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id = r.owner_id AND m.active AND m.deactivated_at IS NULL)))
         OR (r.owner_id IS NULL AND institution.next_in_section(b.id, r.s, r.request_id) IS NOT NULL) THEN
        PERFORM institution.reshare(b.id, r.request_id, r.owner_id);
        shared := shared + 1;
      END IF;
    END LOOP;
  END LOOP;
  RETURN jsonb_build_object('placed', placed, 'shared', shared, 'late', told, 'moved', moved);
END $$;

-- 5. Offers, by hand or automatic -------------------------------------------------------
CREATE FUNCTION governance.guard_section_offer() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_request uuid; q jsonb; who uuid := CASE WHEN TG_OP = 'INSERT' THEN NEW.maker_id ELSE NEW.checker_id END;
BEGIN
  -- Automatic offers and the bank's own systems are not a person: auth.uid() is empty.
  IF auth.uid() IS NULL OR who IS NULL THEN RETURN NEW; END IF;
  v_request := coalesce((NEW.payload ->> 'request_id')::uuid, (SELECT b.request_id FROM marketplace.bid b WHERE b.id = (NEW.payload ->> 'bid_id')::uuid));
  IF v_request IS NULL THEN RETURN NEW; END IF;
  IF NOT institution.member_sees_request(who, v_request) THEN RAISE EXCEPTION 'BID_REFUSED: This request is with another section of your bank.'; END IF;
  IF TG_OP = 'INSERT' THEN
    q := institution.request_section(NEW.institution_id, who, v_request);
    IF NOT (q ->> 'can_offer')::boolean THEN
      RAISE EXCEPTION 'BID_REFUSED: %', CASE WHEN q ->> 'owner_id' IS NULL THEN 'Take this request first.' ELSE (q ->> 'owner') || ' looks after this request, so the offer is theirs to make.' END;
    END IF;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER guard_section_offer_ask BEFORE INSERT ON governance.action FOR EACH ROW WHEN (NEW.category IN ('bid.submit', 'bid.improve', 'bid.withdraw')) EXECUTE FUNCTION governance.guard_section_offer();
CREATE TRIGGER guard_section_offer_approve BEFORE UPDATE OF checker_id ON governance.action FOR EACH ROW
  WHEN (NEW.category IN ('bid.submit', 'bid.improve', 'bid.withdraw') AND NEW.checker_id IS NOT NULL) EXECUTE FUNCTION governance.guard_section_offer();

/** The section answered: the clock stops, and whoever made the offer has the request if nobody had. */
CREATE FUNCTION marketplace.section_answered(p_institution uuid, p_request uuid, p_member uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE pol jsonb := institution.live_section_policy(p_institution); q marketplace.request_section%rowtype;
BEGIN
  UPDATE marketplace.request_section SET offered_at = now(), offered_by = p_member WHERE institution_id = p_institution AND request_id = p_request AND offered_at IS NULL RETURNING * INTO q;
  IF NOT FOUND THEN RETURN; END IF;
  IF q.owner_id IS NULL AND p_member IS NOT NULL AND institution.in_section(institution.section_of(pol, q.section_key), p_member) THEN
    UPDATE marketplace.request_section SET owner_id = p_member, owned_at = clock_timestamp() WHERE institution_id = p_institution AND request_id = p_request;
  END IF;
  INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member) VALUES (p_institution, p_request, 'offered', q.section_name, p_member);
END $$;
CREATE FUNCTION marketplace.keep_section_answer() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  IF TG_TABLE_NAME = 'action' THEN
    PERFORM marketplace.section_answered(NEW.institution_id, (NEW.payload ->> 'request_id')::uuid, CASE WHEN auth.uid() IS NOT NULL THEN NEW.maker_id END);
  ELSIF TG_TABLE_NAME = 'bid' THEN
    PERFORM marketplace.section_answered(NEW.institution_id, NEW.request_id, NULL);
  ELSE
    UPDATE marketplace.request_section SET declined_at = now() WHERE institution_id = NEW.institution_id AND request_id = NEW.request_id;
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER keep_section_answer AFTER INSERT ON governance.action FOR EACH ROW WHEN (NEW.category = 'bid.submit') EXECUTE FUNCTION marketplace.keep_section_answer();
CREATE TRIGGER keep_section_answer AFTER INSERT ON marketplace.bid FOR EACH ROW EXECUTE FUNCTION marketplace.keep_section_answer();
CREATE TRIGGER keep_section_answer AFTER INSERT ON marketplace.request_decline FOR EACH ROW EXECUTE FUNCTION marketplace.keep_section_answer();

-- 6. Changing the set-up: one request, approved by a second person ------------------------
CREATE FUNCTION governance.section_words(p_institution uuid, pol jsonb, p_key text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  WITH s AS (SELECT institution.section_of(pol, p_key) AS s), f AS (SELECT x FROM jsonb_array_elements(institution.routing_fields(p_institution)) x),
  names AS (SELECT k, string_agg(coalesce(m.full_name, m.email), ', ' ORDER BY coalesce(m.full_name, m.email)) AS who
              FROM s, unnest(ARRAY['heads', 'people']) k, jsonb_array_elements_text(s.s -> k) x JOIN institution.member m ON m.id::text = x GROUP BY k)
  SELECT concat_ws('. ', s.s ->> 'name',
    'Gets: ' || concat_ws(' | ', (SELECT string_agg((SELECT string_agg((f.x ->> 'label') || CASE c ->> 'op'
                 WHEN 'gte' THEN ' at least ' || institution.client_tier_number(c ->> 'value', f.x ->> 'unit') WHEN 'lte' THEN ' at most ' || institution.client_tier_number(c ->> 'value', f.x ->> 'unit')
                 WHEN 'between' THEN ' from ' || institution.client_tier_number(c -> 'value' ->> 0, f.x ->> 'unit') || ' to ' || institution.client_tier_number(c -> 'value' ->> 1, f.x ->> 'unit')
                 WHEN 'eq' THEN CASE WHEN c ->> 'value' = 'true' THEN ': yes' ELSE ': no' END
                 ELSE ': ' || (SELECT string_agg(CASE o WHEN 'mortgage' THEN 'home loan' WHEN 'leasing' THEN 'vehicle loan' ELSE replace(o, '_', ' ') END, ' or ') FROM jsonb_array_elements_text(c -> 'value') o) END, '; ' ORDER BY n)
               FROM jsonb_array_elements(r -> 'when') WITH ORDINALITY o(c, n) JOIN f ON f.x ->> 'field' = c ->> 'field'), ' | ' ORDER BY i)
             FROM jsonb_array_elements(pol -> 'rules') WITH ORDINALITY o(r, i) WHERE r ->> 'section' = p_key),
             CASE WHEN pol ->> 'default' = p_key THEN 'everything no rule fits' END),
    'Heads: ' || (SELECT who FROM names WHERE k = 'heads'), 'People: ' || (SELECT who FROM names WHERE k = 'people'),
    CASE s.s ->> 'give' WHEN 'turn' THEN 'Given in turn' WHEN 'least' THEN 'Given to who has fewest' WHEN 'open' THEN 'Whoever takes it' ELSE 'The head gives it' END,
    CASE s.s ->> 'see' WHEN 'own' THEN 'People see their own and what is free' ELSE 'Everyone in it sees all of it' END,
    CASE s.s ->> 'offer' WHEN 'owner' THEN 'Only the person who has it makes the offer' ELSE 'Anyone in it makes the offer' END,
    CASE WHEN (s.s ->> 'auto')::boolean THEN 'Automatic offers on' ELSE 'No automatic offers' END,
    CASE s.s ->> 'tell' WHEN 'everyone' THEN 'Everyone hears of a new one' WHEN 'heads' THEN 'The heads hear of a new one' ELSE 'The person who gets it hears of it' END,
    CASE WHEN nullif(s.s -> 'late', 'null') IS NOT NULL THEN 'Late after ' || (s.s -> 'late' ->> 'hours') || ' hours: the head is told'
      || coalesce(', and ' || (s.s -> 'late' -> 'then' ->> 'hours') || ' hours later it moves to ' || (institution.section_of(pol, s.s -> 'late' -> 'then' ->> 'to') ->> 'name'), '') END)
    FROM s WHERE s.s IS NOT NULL
$$;

CREATE FUNCTION governance.describe_sections(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO 'pg_catalog' AS $$
DECLARE old jsonb := institution.live_section_policy(p_institution); new jsonb := nullif(p -> 'policy', 'null'); rows jsonb := '[]'; k text; a text; b text; x record;
BEGIN
  IF new IS NULL THEN rows := jsonb_build_array(governance._row('Sections', 'Your sections', 'One shared list: everyone sees every request'));
  ELSE
    IF old IS NULL THEN rows := jsonb_build_array(governance._row('Sections', 'One shared list', 'Each request goes to a section')); END IF;
    FOR k IN SELECT s ->> 'key' FROM jsonb_array_elements((new -> 'sections') || coalesce(old -> 'sections', '[]')) WITH ORDINALITY o(s, i) GROUP BY 1 ORDER BY min(i) LOOP
      a := governance.section_words(p_institution, old, k); b := governance.section_words(p_institution, new, k);
      IF a IS DISTINCT FROM b THEN rows := rows || governance._row(coalesce(institution.section_of(new, k), institution.section_of(old, k)) ->> 'name', a, coalesce(b, 'Removed')); END IF;
    END LOOP;
    FOR x IN SELECT * FROM (VALUES
      ('Order of the rules', (SELECT string_agg(institution.section_of(old, r ->> 'section') ->> 'name', ', ' ORDER BY i) FROM jsonb_array_elements(old -> 'rules') WITH ORDINALITY o(r, i)),
                             (SELECT string_agg(institution.section_of(new, r ->> 'section') ->> 'name', ', ' ORDER BY i) FROM jsonb_array_elements(new -> 'rules') WITH ORDINALITY o(r, i))),
      ('People in no section', CASE old ->> 'others' WHEN 'all' THEN 'See every request' WHEN 'default' THEN 'See the default section' WHEN 'none' THEN 'See no request' END,
                               CASE new ->> 'others' WHEN 'all' THEN 'See every request' WHEN 'default' THEN 'See the default section' ELSE 'See no request' END),
      ('Administrators', CASE old ->> 'admins' WHEN 'true' THEN 'See every section' WHEN 'false' THEN 'Like everyone else' END, CASE new ->> 'admins' WHEN 'true' THEN 'See every section' ELSE 'Like everyone else' END),
      ('Moving a request', CASE old ->> 'pass_on' WHEN 'heads' THEN 'Heads of section' WHEN 'anyone' THEN 'Anyone in the section' END, CASE new ->> 'pass_on' WHEN 'heads' THEN 'Heads of section' ELSE 'Anyone in the section' END),
      ('Once it is a deal', CASE old ->> 'deals' WHEN 'all' THEN 'Everyone who works on deals sees it' WHEN 'section' THEN 'Only the section, and whoever must act on it' END,
                            CASE new ->> 'deals' WHEN 'all' THEN 'Everyone who works on deals sees it' ELSE 'Only the section, and whoever must act on it' END),
      ('Working hours', governance.work_hours_words(old), governance.work_hours_words(new))) v(f, a, b) LOOP
      IF x.a IS DISTINCT FROM x.b THEN rows := rows || governance._row(x.f, x.a, x.b); END IF;
    END LOOP;
  END IF;
  IF p ->> 'effect' IS NOT NULL THEN rows := rows || governance._row('What it does', NULL, p ->> 'effect'); END IF;
  IF p ->> 'reason' IS NOT NULL THEN rows := rows || governance._row('Reason', NULL, p ->> 'reason'); END IF;
  RETURN jsonb_build_object('label', 'Sections', 'before', jsonb_build_object('policy', old), 'rows', rows);
END $$;
CREATE FUNCTION governance.work_hours_words(pol jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN pol IS NULL THEN NULL WHEN nullif(pol -> 'hours', 'null') IS NULL THEN 'Day and night' ELSE
    (SELECT string_agg((ARRAY['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'])[d::int], ', ' ORDER BY d::int) FROM jsonb_array_elements_text(pol -> 'hours' -> 'days') d)
    || ', ' || (pol -> 'hours' ->> 'from') || ' to ' || (pol -> 'hours' ->> 'to')
    || coalesce(', closed on ' || (SELECT string_agg(d, ', ' ORDER BY d) FROM jsonb_array_elements_text(pol -> 'hours' -> 'closed') d), '') END
$$;

CREATE FUNCTION institution.apply_section_policy(a governance.action) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE pol jsonb := nullif(a.payload -> 'policy', 'null'); v_problem text := institution.section_policy_problem(a.institution_id, pol); v_last integer; r record;
BEGIN
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'SECTIONS_REFUSED: %', v_problem; END IF;
  IF pol IS NOT NULL AND NOT 'inst:sections' = ANY (institution.licensed_modules(a.institution_id)) THEN
    RAISE EXCEPTION 'SECTIONS_REFUSED: Sections are not part of your package. Ask Ficium to add them.'; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || a.institution_id, 0));
  SELECT max(x.version_no) INTO v_last FROM institution.section_policy x WHERE x.institution_id = a.institution_id;
  IF coalesce(v_last, 0) <> coalesce((a.payload ->> 'based_on')::int, 0) THEN RAISE EXCEPTION 'SECTIONS_REFUSED: Your sections changed since this was sent. Refuse it and send it again.'; END IF;
  UPDATE institution.section_policy SET is_live = false, live_until = now() WHERE institution_id = a.institution_id AND is_live;
  INSERT INTO institution.section_policy (institution_id, version_no, policy, via_action_id) VALUES (a.institution_id, coalesce(v_last, 0) + 1, pol, a.id);
  IF pol IS NULL THEN RETURN; END IF;
  -- Sorted again by the new rules: what nobody has started on, and what was in a section that is gone. The rest stays with its people.
  DELETE FROM marketplace.request_section q USING marketplace.request x
   WHERE q.institution_id = a.institution_id AND x.id = q.request_id
     AND (institution.section_of(pol, q.section_key) IS NULL
          OR (q.owner_id IS NULL AND q.offered_at IS NULL AND q.declined_at IS NULL AND NOT coalesce((q.why ->> 'moved')::boolean, false) AND x.status IN ('open', 'bidding')));
  UPDATE marketplace.request_section q SET section_name = institution.section_of(pol, q.section_key) ->> 'name' WHERE q.institution_id = a.institution_id;
  FOR r IN SELECT x.id FROM marketplace.request x WHERE NOT EXISTS (SELECT 1 FROM marketplace.request_section q WHERE q.institution_id = a.institution_id AND q.request_id = x.id)
              AND (EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = x.id AND b.institution_id = a.institution_id)
                   OR (x.status IN ('open', 'bidding') AND x.bid_window_closes_at > now() AND x.country = institution.home_market(a.institution_id) AND (x.test_for IS NULL OR x.test_for = a.institution_id)))
            ORDER BY x.created_at LOOP
    PERFORM institution.place_request(a.institution_id, r.id, true);
  END LOOP;
END $$;

INSERT INTO governance.four_eyes_catalog (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES ('sections.policy_set', 'Change sections and routing', 'Setup › Sections', true, true, 'It decides who sees which client, so it always needs a second person.', 'inst:sections', 46)
ON CONFLICT (category) DO NOTHING;

-- 7. Existing functions that must respect the walls ----------------------------------------
DO $mig$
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
    IF (length(d) - length(replace(d, e.was, ''))) / length(e.was) <> 1 THEN RAISE EXCEPTION '141: anchor not found exactly once in %', e.fn; END IF;
    EXECUTE replace(d, e.was, e.becomes);
  END LOOP;
END $mig$;

-- 8. Who may call what -----------------------------------------------------------------------
DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('institution.routing_fields', 'institution.routing_facts', 'institution.route_request', 'institution.condition_problem',
              'institution.section_policy_problem', 'institution.live_section_policy', 'institution.sections_on', 'institution.section_of', 'institution.in_section', 'institution.can_look_after',
              'institution.member_sees_request', 'institution.no_section_walls', 'institution.sees_request', 'institution.sees_deal', 'institution.member_sees_notice', 'governance.action_request', 'institution.my_sections', 'institution.my_other_requests', 'institution.decides_on', 'institution.after_work_hours',
              'institution.tell_section', 'institution.next_in_section', 'institution.settle_request', 'institution.place_request', 'institution.section_banks_for', 'marketplace.request_to_sections',
              'institution.request_section', 'institution.section_act', 'institution.reshare', 'institution.set_member_away', 'institution.run_sections', 'governance.guard_section_offer',
              'marketplace.section_answered', 'marketplace.keep_section_answer', 'governance.section_words', 'governance.describe_sections', 'governance.work_hours_words', 'institution.apply_section_policy') LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION %s TO portal_service', f, f);
  END LOOP;
END $$;
-- The signed-in person: what the row-level security asks, and the two things they do themselves.
GRANT EXECUTE ON FUNCTION institution.no_section_walls(), institution.sees_request(uuid), institution.sees_deal(uuid), governance.action_request(jsonb), institution.my_sections(boolean), institution.my_other_requests(),
  institution.section_act(uuid, text, uuid, text, text), institution.set_member_away(uuid, boolean, date, boolean) TO authenticated;
