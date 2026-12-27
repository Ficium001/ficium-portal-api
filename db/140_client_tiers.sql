-- 140 — Client tiers: each bank sorts clients by its own rules.
--
-- WHY
--   Every bank read one tier (A to D) worked out by Ficium. Banks have a credit policy of their own, and price, approve and
--   report by it. Now a bank names its tiers and says who belongs in each, for each product. Until it does, nothing changes:
--   it reads Ficium's tier as before.
--
-- WHAT
--   1. institution.client_tiers: one row per approved version; the live one is the bank's policy. A live row without a
--      policy means "Ficium's tier again". Written by governance.execute only (product.client_tiers_set, four-eyes).
--        {"tiers":    [{"code": "A", "name": "Prime"}, ...],                       best first, codes A, B, C ... in order
--         "criteria": [{"products": ["mortgage"],                                  each product in one group at most
--                       "rules": {"A": [{"field", "op", "value"}, ...], ...}}]}    all must be true
--      A client gets the first tier, best to worst, whose conditions are all known to be true. An unknown fact never counts
--      as true. A tier may have no condition only if it is the last of its group: everyone else. No tier fits: unclassified,
--      and a person decides.
--   2. institution.client_tier(bank, request): the one place that answers "which tier, and why". The list of requests,
--      automatic offers, approvals, the report and the bank API all ask it, so they can't disagree.
--   3. marketplace.bid_tier: the tier, its reasons and the facts, frozen when an offer is made. A later change of policy or
--      of the client's figures never rewrites why an offer was made.
--
-- Facts a bank can use are listed in institution.client_tier_fields(). Age is left out on purpose, and so are Ficium's own
-- scores: a bank must be able to explain its tiers.
--
-- Additive. The old API runs on this database as before.

-- 1. The policy ------------------------------------------------------------------
CREATE TABLE institution.client_tiers (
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
CREATE UNIQUE INDEX client_tiers_one_live ON institution.client_tiers (institution_id) WHERE is_live;
CREATE INDEX client_tiers_via_action_idx ON institution.client_tiers (via_action_id);
COMMENT ON TABLE institution.client_tiers IS
  'A bank''s own client tiers, one row per approved version (db/140). policy null: the bank went back to Ficium''s tier.';

-- 2. The tier an offer was made under ----------------------------------------------
CREATE TABLE marketplace.bid_tier (
  bid_id         uuid PRIMARY KEY REFERENCES marketplace.bid(id) ON DELETE CASCADE,
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  source         text NOT NULL CHECK (source IN ('bank', 'ficium')),
  code           text,
  name           text,
  version_no     integer,
  weakest        text NOT NULL,
  detail         jsonb NOT NULL,
  facts          jsonb NOT NULL,
  decided_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX bid_tier_institution_idx ON marketplace.bid_tier (institution_id);
COMMENT ON TABLE marketplace.bid_tier IS
  'The client''s tier when the offer was made, why, and the facts it was worked out from. Never updated (db/140).';

ALTER TABLE institution.client_tiers ENABLE ROW LEVEL SECURITY;
ALTER TABLE institution.client_tiers FORCE ROW LEVEL SECURITY;
ALTER TABLE marketplace.bid_tier ENABLE ROW LEVEL SECURITY;
ALTER TABLE marketplace.bid_tier FORCE ROW LEVEL SECURITY;
CREATE POLICY client_tiers_select_own ON institution.client_tiers
  FOR SELECT TO authenticated USING (institution_id = institution.current_institution_id());
CREATE POLICY bid_tier_select_own ON marketplace.bid_tier
  FOR SELECT TO authenticated USING (institution_id = institution.current_institution_id());
GRANT SELECT ON institution.client_tiers, marketplace.bid_tier TO authenticated;
-- Kept by functions here; nobody writes them another way.
GRANT SELECT ON institution.client_tiers, marketplace.bid_tier TO portal_service;

-- 3. What a bank can sort by ---------------------------------------------------------
CREATE FUNCTION institution.client_tier_fields() RETURNS jsonb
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

/** The facts of one request, typed. What can't be read is left out, so a condition on it is unknown. */
CREATE FUNCTION institution.client_tier_facts(p_metadata jsonb, p_params jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT coalesce(jsonb_object_agg(x.field, x.v) FILTER (WHERE x.v IS NOT NULL), '{}'::jsonb) FROM (
    SELECT f ->> 'field' AS field,
           CASE f ->> 'kind'
             WHEN 'num' THEN CASE WHEN n.t ~ '^-?[0-9]{1,15}(\.[0-9]+)?$' THEN to_jsonb(n.t::numeric) END
             WHEN 'bool' THEN CASE WHEN lower(r.t) IN ('true', 'yes', '1') THEN 'true'::jsonb
                                   WHEN lower(r.t) IN ('false', 'no', '0') THEN 'false'::jsonb END
             ELSE to_jsonb(nullif(left(r.t, 80), '')) END AS v
      FROM jsonb_array_elements(institution.client_tier_fields()) f
      -- The loan's own figures travel with what was asked for, the client's with what we know about them.
      CROSS JOIN LATERAL (SELECT btrim(CASE WHEN f ->> 'field' IN ('ltv_pct', 'collateral_type') THEN p_params ->> (f ->> 'field')
                                            ELSE p_metadata ->> (f ->> 'field') END) AS t) r
      CROSS JOIN LATERAL (SELECT regexp_replace(r.t, '[, %]', '', 'g') AS t) n) x
$$;

/** true, false, or null when the fact isn't known. */
CREATE FUNCTION institution.client_tier_condition(p_facts jsonb, c jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN NOT p_facts ? (c ->> 'field') THEN NULL
    WHEN c ->> 'op' = 'gte' THEN (p_facts ->> (c ->> 'field'))::numeric >= (c ->> 'value')::numeric
    WHEN c ->> 'op' = 'lte' THEN (p_facts ->> (c ->> 'field'))::numeric <= (c ->> 'value')::numeric
    WHEN c ->> 'op' = 'between' THEN (p_facts ->> (c ->> 'field'))::numeric BETWEEN (c -> 'value' ->> 0)::numeric AND (c -> 'value' ->> 1)::numeric
    WHEN c ->> 'op' = 'eq' THEN p_facts -> (c ->> 'field') = c -> 'value'
    WHEN c ->> 'op' = 'in' THEN (c -> 'value') ? (p_facts ->> (c ->> 'field'))
  END
$$;

/** Which tier of this policy a client with these facts is in, and why. Null: the policy says nothing about the product. */
CREATE FUNCTION institution.classify_client(p_policy jsonb, p_product text, p_facts jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
DECLARE g jsonb; t jsonb; conds jsonb; failed jsonb; missed jsonb := '[]';
BEGIN
  SELECT x INTO g FROM jsonb_array_elements(p_policy -> 'criteria') x WHERE x -> 'products' ? p_product LIMIT 1;
  IF g IS NULL THEN RETURN NULL; END IF;
  FOR t IN SELECT x FROM jsonb_array_elements(p_policy -> 'tiers') WITH ORDINALITY o(x, i) ORDER BY i LOOP
    conds := g -> 'rules' -> (t ->> 'code');
    CONTINUE WHEN conds IS NULL;
    SELECT coalesce(jsonb_agg(c || jsonb_build_object('actual', p_facts -> (c ->> 'field')) ORDER BY i)
                      FILTER (WHERE institution.client_tier_condition(p_facts, c) IS NOT TRUE), '[]') INTO failed
      FROM jsonb_array_elements(conds) WITH ORDINALITY o(c, i);
    IF failed = '[]' THEN
      RETURN t || jsonb_build_object('missed', missed, 'met',
        (SELECT coalesce(jsonb_agg(c || jsonb_build_object('actual', p_facts -> (c ->> 'field')) ORDER BY i), '[]')
           FROM jsonb_array_elements(conds) WITH ORDINALITY o(c, i)));
    END IF;
    missed := missed || jsonb_build_array(t || jsonb_build_object('failed', failed));
  END LOOP;
  RETURN jsonb_build_object('code', NULL, 'name', NULL, 'missed', missed, 'met', '[]'::jsonb);
END $$;

/** Why this policy can't be used, in a sentence, or null. The one check: the API and governance.execute both ask it. */
CREATE FUNCTION institution.client_tiers_problem(p jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
DECLARE
  credit constant text[] := ARRAY['personal_loan', 'mortgage', 'leasing', 'sme_loan', 'business_loan', 'credit_card', 'overdraft'];
  codes text[]; g jsonb; c jsonb; k text; f jsonb; last_code text; seen text[] := '{}'; v jsonb; where_ text;
BEGIN
  IF p IS NULL OR p = 'null' THEN RETURN NULL; END IF;
  IF jsonb_typeof(p) <> 'object' OR p - 'tiers' - 'criteria' <> '{}' OR jsonb_typeof(p -> 'tiers') IS DISTINCT FROM 'array'
     OR jsonb_typeof(p -> 'criteria') IS DISTINCT FROM 'array' THEN RETURN 'Send the tiers and their criteria.'; END IF;
  IF jsonb_array_length(p -> 'tiers') NOT BETWEEN 1 AND 6 THEN RETURN 'Use 1 to 6 tiers.'; END IF;
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'tiers') WITH ORDINALITY o(t, i)
              WHERE jsonb_typeof(t) <> 'object' OR t - 'code' - 'name' <> '{}' OR t ->> 'code' IS DISTINCT FROM chr(64 + i::int)) THEN
    RETURN 'Tiers are lettered A, B, C and so on, best first.'; END IF;
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'tiers') t WHERE length(btrim(coalesce(t ->> 'name', ''))) NOT BETWEEN 1 AND 40) THEN
    RETURN 'Give every tier a name of up to 40 characters.'; END IF;
  IF (SELECT count(DISTINCT lower(btrim(t ->> 'name'))) FROM jsonb_array_elements(p -> 'tiers') t) <> jsonb_array_length(p -> 'tiers') THEN
    RETURN 'Two tiers have the same name.'; END IF;
  SELECT array_agg(t ->> 'code') INTO codes FROM jsonb_array_elements(p -> 'tiers') t;
  IF jsonb_array_length(p -> 'criteria') NOT BETWEEN 1 AND 7 THEN RETURN 'Say who belongs in each tier for at least one product.'; END IF;

  FOR g IN SELECT x FROM jsonb_array_elements(p -> 'criteria') x LOOP
    IF jsonb_typeof(g) <> 'object' OR g - 'products' - 'rules' <> '{}' OR jsonb_typeof(g -> 'products') IS DISTINCT FROM 'array'
       OR jsonb_typeof(g -> 'rules') IS DISTINCT FROM 'object' OR g -> 'products' = '[]' THEN RETURN 'Choose the products each set of rules is for.'; END IF;
    FOR k IN SELECT x FROM jsonb_array_elements_text(g -> 'products') x LOOP
      IF NOT k = ANY (credit) THEN RETURN 'Tiers are for loans, cards and overdrafts.'; END IF;
      IF k = ANY (seen) THEN RETURN initcap(replace(k, '_', ' ')) || ' is in two sets of rules.'; END IF;
      seen := seen || k;
    END LOOP;
    SELECT max(x) INTO last_code FROM jsonb_object_keys(g -> 'rules') x;
    IF last_code IS NULL THEN RETURN 'Say who belongs in at least one tier.'; END IF;
    FOR k IN SELECT x FROM jsonb_object_keys(g -> 'rules') x ORDER BY x LOOP
      IF NOT k = ANY (codes) THEN RETURN 'There is no tier ' || left(k, 10) || '.'; END IF;
      where_ := 'Tier ' || k || ': ';
      IF jsonb_typeof(g -> 'rules' -> k) <> 'array' OR jsonb_array_length(g -> 'rules' -> k) > 12 THEN RETURN where_ || 'use up to 12 conditions.'; END IF;
      IF g -> 'rules' -> k = '[]' AND k <> last_code THEN
        RETURN where_ || 'add a condition. Only the last tier can take everyone else.'; END IF;
      FOR c IN SELECT x FROM jsonb_array_elements(g -> 'rules' -> k) x LOOP
        IF jsonb_typeof(c) <> 'object' OR c - 'field' - 'op' - 'value' <> '{}' THEN RETURN where_ || 'a condition is a field, a comparison and a value.'; END IF;
        SELECT x INTO f FROM jsonb_array_elements(institution.client_tier_fields()) x WHERE x ->> 'field' = c ->> 'field';
        IF f IS NULL THEN RETURN where_ || 'unknown condition.'; END IF;
        v := c -> 'value'; where_ := 'Tier ' || k || ', ' || lower(f ->> 'label') || ': ';
        IF f ->> 'kind' = 'num' THEN
          IF c ->> 'op' IN ('gte', 'lte') THEN
            IF jsonb_typeof(v) IS DISTINCT FROM 'number' THEN RETURN where_ || 'enter a number.'; END IF;
            IF (v #>> '{}')::numeric NOT BETWEEN 0 AND 1e12 THEN RETURN where_ || 'enter a number of 0 or more.'; END IF;
          ELSIF c ->> 'op' = 'between' THEN
            IF jsonb_typeof(v) IS DISTINCT FROM 'array' OR jsonb_array_length(v) <> 2 OR jsonb_typeof(v -> 0) <> 'number'
               OR jsonb_typeof(v -> 1) <> 'number' THEN RETURN where_ || 'enter two numbers.'; END IF;
            IF (v ->> 0)::numeric < 0 OR (v ->> 0)::numeric > (v ->> 1)::numeric OR (v ->> 1)::numeric > 1e12 THEN
              RETURN where_ || 'the first number must be the lower one.'; END IF;
          ELSE RETURN where_ || 'use at least, at most or between.'; END IF;
        ELSIF f ->> 'kind' = 'bool' THEN
          IF c ->> 'op' IS DISTINCT FROM 'eq' OR jsonb_typeof(v) IS DISTINCT FROM 'boolean' THEN RETURN where_ || 'choose yes or no.'; END IF;
        ELSE
          IF c ->> 'op' IS DISTINCT FROM 'in' OR jsonb_typeof(v) IS DISTINCT FROM 'array' OR v = '[]' THEN RETURN where_ || 'choose at least one.'; END IF;
          IF NOT (f -> 'options') @> v THEN RETURN where_ || 'choose from the list.'; END IF;
        END IF;
      END LOOP;
    END LOOP;
  END LOOP;
  RETURN NULL;
END $$;

-- 4. The answer for one bank and one request --------------------------------------------
/** {source: 'bank'|'ficium', code, name, version_no, weakest, covered, met, missed, facts}. code null: unclassified, or the
    bank's policy says nothing about this product (covered false). */
CREATE FUNCTION institution.client_tier(p_institution uuid, p_request uuid) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v institution.client_tiers%rowtype; r record; got jsonb; facts jsonb;
BEGIN
  SELECT q.metadata, q.params, coalesce(q.metadata ->> 'risk_tier', q.ficium_risk_tier) AS ficium,
         coalesce(q.params ->> 'app_product_type', integration.app_type_for_product(p.code)) AS product
    INTO r FROM marketplace.request q LEFT JOIN catalog.product p ON p.id = q.product_id WHERE q.id = p_request;
  IF NOT FOUND THEN RETURN NULL; END IF;
  facts := institution.client_tier_facts(r.metadata, r.params);
  SELECT * INTO v FROM institution.client_tiers t WHERE t.institution_id = p_institution AND t.is_live;
  IF v.policy IS NULL THEN
    RETURN jsonb_build_object('source', 'ficium', 'code', CASE WHEN upper(r.ficium) IN ('A', 'B', 'C', 'D') THEN upper(r.ficium) END,
      'name', NULL, 'version_no', NULL, 'weakest', 'D', 'covered', true, 'met', '[]'::jsonb, 'missed', '[]'::jsonb, 'facts', facts);
  END IF;
  got := institution.classify_client(v.policy, r.product, facts);
  RETURN coalesce(got, '{"code": null, "name": null, "met": [], "missed": []}'::jsonb)
      || jsonb_build_object('source', 'bank', 'version_no', v.version_no, 'covered', got IS NOT NULL,
                            'weakest', v.policy -> 'tiers' -> -1 -> 'code', 'facts', facts);
END $$;

CREATE FUNCTION marketplace.bid_keep_tier() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE t jsonb := institution.client_tier(NEW.institution_id, NEW.request_id);
BEGIN
  IF t IS NOT NULL THEN
    INSERT INTO marketplace.bid_tier (bid_id, institution_id, source, code, name, version_no, weakest, detail, facts)
    VALUES (NEW.id, NEW.institution_id, t ->> 'source', t ->> 'code', t ->> 'name', (t ->> 'version_no')::int, t ->> 'weakest',
            jsonb_build_object('covered', t -> 'covered', 'met', t -> 'met', 'missed', t -> 'missed'), t -> 'facts');
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER bid_keep_tier AFTER INSERT ON marketplace.bid FOR EACH ROW EXECUTE FUNCTION marketplace.bid_keep_tier();

-- 5. Changing the policy: one request, approved by a second person -------------------------
CREATE FUNCTION institution.client_tier_number(p text, p_unit text) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT rtrim(rtrim(to_char(p::numeric, 'FM999,999,999,999,990.99'), '0'), '.')
      || CASE p_unit WHEN 'pct' THEN '%' WHEN 'years' THEN ' years' ELSE '' END
$$;

/** The rules of one tier in words, for the person who approves. */
CREATE FUNCTION institution.client_tier_words(p_policy jsonb, p_code text) RETURNS text
LANGUAGE sql STABLE SET search_path TO 'pg_catalog' AS $$
  SELECT string_agg(x.products || ': ' || x.rules, ' | ' ORDER BY x.i) FROM (
    SELECT g.i, (SELECT string_agg(CASE p WHEN 'mortgage' THEN 'Home loan' WHEN 'leasing' THEN 'Vehicle loan' WHEN 'sme_loan' THEN 'SME loan'
                                          ELSE upper(left(p, 1)) || replace(substr(p, 2), '_', ' ') END, ', ' ORDER BY n)
                   FROM jsonb_array_elements_text(g.x -> 'products') WITH ORDINALITY o(p, n)) AS products,
           CASE WHEN g.x -> 'rules' -> p_code = '[]' THEN 'everyone else' ELSE
           (SELECT string_agg((f ->> 'label') || CASE c ->> 'op'
                WHEN 'gte' THEN ' at least ' || w.a WHEN 'lte' THEN ' at most ' || w.a WHEN 'between' THEN ' from ' || w.a || ' to ' || w.b
                WHEN 'eq' THEN CASE WHEN (c ->> 'value')::boolean THEN ': yes' ELSE ': no' END
                ELSE ': ' || (SELECT string_agg(replace(o, '_', ' '), ' or ') FROM jsonb_array_elements_text(c -> 'value') o) END, '; ' ORDER BY n)
              FROM jsonb_array_elements(g.x -> 'rules' -> p_code) WITH ORDINALITY o(c, n)
              JOIN jsonb_array_elements(institution.client_tier_fields()) f ON f ->> 'field' = c ->> 'field'
              CROSS JOIN LATERAL (SELECT
                institution.client_tier_number(CASE WHEN c ->> 'op' = 'between' THEN c -> 'value' ->> 0 WHEN c ->> 'op' IN ('gte', 'lte') THEN c ->> 'value' END, f ->> 'unit') AS a,
                institution.client_tier_number(CASE WHEN c ->> 'op' = 'between' THEN c -> 'value' ->> 1 END, f ->> 'unit') AS b) w) END AS rules
      FROM jsonb_array_elements(p_policy -> 'criteria') WITH ORDINALITY g(x, i)
     WHERE g.x -> 'rules' ? p_code) x
$$;
CREATE FUNCTION governance.describe_client_tiers(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO 'pg_catalog' AS $$
DECLARE old jsonb; new jsonb := nullif(p -> 'policy', 'null'); rows jsonb := '[]'; k text; a text; b text;
BEGIN
  SELECT t.policy INTO old FROM institution.client_tiers t WHERE t.institution_id = p_institution AND t.is_live;
  IF new IS NULL THEN
    rows := jsonb_build_array(governance._row('Client tiers', 'Your own', 'Ficium''s tier, A to D'));
  ELSE
    IF old IS NULL THEN rows := jsonb_build_array(governance._row('Client tiers', 'Ficium''s tier, A to D', 'Your own')); END IF;
    FOR k IN SELECT DISTINCT t ->> 'code' FROM (SELECT jsonb_array_elements(coalesce(old -> 'tiers', '[]') || (new -> 'tiers')) t) x ORDER BY 1 LOOP
      SELECT (t ->> 'name') || coalesce('. ' || institution.client_tier_words(old, k), '') INTO a FROM jsonb_array_elements(old -> 'tiers') t WHERE t ->> 'code' = k;
      SELECT (t ->> 'name') || coalesce('. ' || institution.client_tier_words(new, k), '') INTO b FROM jsonb_array_elements(new -> 'tiers') t WHERE t ->> 'code' = k;
      IF a IS DISTINCT FROM b THEN rows := rows || governance._row('Tier ' || k, a, coalesce(b, 'Removed')); END IF;
      a := NULL; b := NULL;
    END LOOP;
  END IF;
  IF p ->> 'effect' IS NOT NULL THEN rows := rows || governance._row('What it does', NULL, p ->> 'effect'); END IF;
  IF p ->> 'reason' IS NOT NULL THEN rows := rows || governance._row('Reason', NULL, p ->> 'reason'); END IF;
  RETURN jsonb_build_object('label', 'Client tiers', 'before', jsonb_build_object('policy', old), 'rows', rows);
END $$;

CREATE FUNCTION institution.apply_client_tiers(a governance.action) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_problem text := institution.client_tiers_problem(a.payload -> 'policy'); v_live integer;
BEGIN
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'TIERS_REFUSED: %', v_problem; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('client_tiers:' || a.institution_id, 0));
  SELECT max(t.version_no) INTO v_live FROM institution.client_tiers t WHERE t.institution_id = a.institution_id;
  IF coalesce(v_live, 0) <> coalesce((a.payload ->> 'based_on')::int, 0) THEN
    RAISE EXCEPTION 'TIERS_REFUSED: Your tiers changed since this was sent. Refuse it and send it again.'; END IF;
  UPDATE institution.client_tiers SET is_live = false, live_until = now() WHERE institution_id = a.institution_id AND is_live;
  INSERT INTO institution.client_tiers (institution_id, version_no, policy, via_action_id)
  VALUES (a.institution_id, coalesce(v_live, 0) + 1, nullif(a.payload -> 'policy', 'null'), a.id);
END $$;

INSERT INTO governance.four_eyes_catalog (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES ('product.client_tiers_set', 'Change client tiers', 'Setup › Client tiers', true, false, NULL, 'inst:products', 35)
ON CONFLICT (category) DO NOTHING;

DO $mig$
DECLARE e record; d text;
BEGIN
  FOR e IN SELECT * FROM (VALUES
    ('governance.execute(uuid)', E'  elsif a.category = ''benefit.delete'' then\n',
     E'  elsif a.category = ''product.client_tiers_set'' then\n    perform institution.apply_client_tiers(a);\n\n  elsif a.category = ''benefit.delete'' then\n'),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''sla.client_contact'' then\n',
     E'  when ''product.client_tiers_set'' then\n    v_before := governance.describe_client_tiers(p_institution, p);\n    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := nullif(v_before -> ''before'', ''null'');\n\n  when ''sla.client_contact'' then\n')
  ) x(fn, was, becomes) LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF (length(d) - length(replace(d, e.was, ''))) / length(e.was) <> 1 THEN RAISE EXCEPTION '140: anchor not found exactly once in %', e.fn; END IF;
    EXECUTE replace(d, e.was, e.becomes);
  END LOOP;
END $mig$;

REVOKE ALL ON FUNCTION institution.client_tier_fields(), institution.client_tier_facts(jsonb, jsonb), institution.client_tier_condition(jsonb, jsonb),
  institution.classify_client(jsonb, text, jsonb), institution.client_tiers_problem(jsonb), institution.client_tier(uuid, uuid),
  marketplace.bid_keep_tier(), institution.client_tier_words(jsonb, text), institution.client_tier_number(text, text),
  governance.describe_client_tiers(uuid, jsonb), institution.apply_client_tiers(governance.action)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION institution.client_tier_fields(), institution.client_tier_facts(jsonb, jsonb), institution.client_tier_condition(jsonb, jsonb),
  institution.classify_client(jsonb, text, jsonb), institution.client_tiers_problem(jsonb), institution.client_tier(uuid, uuid) TO portal_service;
