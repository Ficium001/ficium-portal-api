-- 142: a bank sets its own net worth ranges (Setup › Client tiers).
--
-- The borrower app cut net worth into ranges that were the same for every bank, and sent the range. Where "wealthy"
-- starts is the bank's decision, so the app sends the figure to Ficium, and each bank reads it as one of its own ranges.
--
-- What keeps the figure from a bank:
--   1. It is taken out of marketplace.request as it arrives (trg_request_net_worth) into marketplace.request_net_worth,
--      which nobody may read: not a signed-in person, not the API's own role. Only net_worth_facts() below does.
--   2. net_worth_facts() gives the range and a stand-in number just inside it, never the figure. Rules are tested on the
--      stand-in, so they are only exact on the bank's own limits: unknown_net_worth() refuses any other number.
--   3. Limits are at least a fifth apart, 10 at most, and take two people to change. There is no "try it" for limits.
--
-- A bank that sets nothing has Ficium's starting limits. A limit a rule uses can't go before the rule does, so no rule
-- ever changes meaning. Requests sent before this keep the range they came with, and rules on net worth don't match them.
-- Additive: the API before this one runs on it as before.

-- A rule written on the old ranges would stop matching without a word: change it first.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM institution.client_tiers WHERE is_live AND policy::text LIKE '%net_worth_band%')
     OR EXISTS (SELECT 1 FROM institution.section_policy WHERE is_live AND policy::text LIKE '%net_worth_band%')
     OR EXISTS (SELECT 1 FROM governance.action WHERE status = 'pending' AND category IN ('product.client_tiers_set', 'sections.policy_set') AND payload::text LIKE '%net_worth_band%')
     OR EXISTS (SELECT 1 FROM autobid.rule r JOIN autobid.rule_version v ON v.id IN (r.live_version_id, r.current_version_id)
                 WHERE r.status <> 'retired' AND v.predicate::text LIKE '%net_worth_band%') THEN
    RAISE EXCEPTION '142: a bank has a rule on the old net worth ranges'; END IF;
END $$;

-- 1. The figure, kept apart ---------------------------------------------------------------
CREATE TABLE marketplace.request_net_worth (
  request_id uuid PRIMARY KEY REFERENCES marketplace.request(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,
  amount     numeric NOT NULL
);
COMMENT ON TABLE marketplace.request_net_worth IS 'What the client owns less what they owe, in the home currency. No bank and no API role may read it: only institution.net_worth_facts (db/142).';
ALTER TABLE marketplace.request_net_worth ENABLE ROW LEVEL SECURITY;
-- ci_readonly keeps the right to lock it for the schema check; with no policy it sees no row.
REVOKE ALL ON marketplace.request_net_worth FROM PUBLIC, anon, authenticated, portal_service;

CREATE FUNCTION marketplace.request_net_worth_apart() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  IF jsonb_typeof(NEW.metadata -> 'net_worth') = 'number' THEN
    INSERT INTO marketplace.request_net_worth AS n (request_id, amount) VALUES (NEW.id, (NEW.metadata ->> 'net_worth')::numeric)
    ON CONFLICT (request_id) DO UPDATE SET amount = EXCLUDED.amount WHERE n.amount <> EXCLUDED.amount;
  END IF;
  NEW.metadata := NEW.metadata - 'net_worth';
  RETURN NEW;
END $$;
CREATE TRIGGER trg_request_net_worth BEFORE INSERT OR UPDATE OF metadata ON marketplace.request
  FOR EACH ROW WHEN (NEW.metadata ? 'net_worth') EXECUTE FUNCTION marketplace.request_net_worth_apart();

-- 2. The bank's limits ----------------------------------------------------------------------
CREATE TABLE institution.net_worth_ranges (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  version_no     integer NOT NULL CHECK (version_no > 0),
  limits         jsonb,
  is_live        boolean NOT NULL DEFAULT true,
  via_action_id  uuid REFERENCES governance.action(id),
  live_from      timestamptz NOT NULL DEFAULT now(),
  live_until     timestamptz,
  UNIQUE (institution_id, version_no),
  CHECK (is_live = (live_until IS NULL))
);
CREATE UNIQUE INDEX net_worth_ranges_one_live ON institution.net_worth_ranges (institution_id) WHERE is_live;
CREATE INDEX net_worth_ranges_via_action_idx ON institution.net_worth_ranges (via_action_id);
COMMENT ON TABLE institution.net_worth_ranges IS 'Where a bank''s net worth ranges start, one row per approved version (db/142). limits null: back to Ficium''s starting limits.';
ALTER TABLE institution.net_worth_ranges ENABLE ROW LEVEL SECURITY;
ALTER TABLE institution.net_worth_ranges FORCE ROW LEVEL SECURITY;
CREATE POLICY net_worth_ranges_select_own ON institution.net_worth_ranges
  FOR SELECT TO authenticated USING (institution_id = institution.current_institution_id());
GRANT SELECT ON institution.net_worth_ranges TO authenticated, portal_service;

/** Where a bank starts from, until it sets its own. */
CREATE FUNCTION institution.starting_net_worth_limits() RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$ SELECT '[500000, 1000000, 5000000, 10000000, 25000000, 50000000]'::jsonb $$;

CREATE FUNCTION institution.net_worth_limits(p_institution uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT limits FROM institution.net_worth_ranges WHERE institution_id = p_institution AND is_live), institution.starting_net_worth_limits())
$$;

-- 3. What a bank reads instead of the figure ---------------------------------------------------
CREATE FUNCTION institution.short_money(n numeric) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN n >= 1000000 AND n % 10000 = 0 THEN trim_scale(n / 1000000)::text || 'M'
              WHEN n >= 1000 AND n % 10 = 0 AND n < 1000000 THEN trim_scale(n / 1000)::text || 'k'
              ELSE btrim(to_char(n, 'FM999,999,999,999,990')) END
$$;

/** {net_worth_band: the range in this bank's limits, net_worth: a stand-in just inside it}. {}: not known. */
CREATE FUNCTION institution.net_worth_facts(p_institution uuid, p_request uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT CASE WHEN n.amount < 0 THEN '{"net_worth": -1, "net_worth_band": "negative"}'::jsonb ELSE
      jsonb_build_object('net_worth', coalesce(l.low, 0) + 0.5, 'net_worth_band',
        CASE WHEN l.low IS NULL THEN '< ' || institution.short_money(l.high) WHEN l.high IS NULL THEN '> ' || institution.short_money(l.low)
             ELSE institution.short_money(l.low) || '-' || institution.short_money(l.high) END) END
    FROM marketplace.request_net_worth n
    CROSS JOIN LATERAL (SELECT max(x::numeric) FILTER (WHERE x::numeric <= n.amount) AS low, min(x::numeric) FILTER (WHERE x::numeric > n.amount) AS high
                          FROM jsonb_array_elements_text(institution.net_worth_limits(p_institution)) x) l
    WHERE n.request_id = p_request), '{}')
$$;

-- 4. Rules on net worth ------------------------------------------------------------------------
CREATE FUNCTION institution.net_worth_named(p jsonb) RETURNS SETOF numeric
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT DISTINCT (v #>> '{}')::numeric FROM jsonb_path_query(p, 'strict $.** ? (@.field == "net_worth").value') q,
         LATERAL (SELECT e FROM jsonb_array_elements(CASE jsonb_typeof(q) WHEN 'array' THEN q ELSE jsonb_build_array(q) END) e) x(v)
   WHERE jsonb_typeof(v) = 'number'
$$;
/** Why these rules (tiers, sections or an automatic offer) can't be used, or null: they name a net worth that isn't one of the bank's limits. */
CREATE FUNCTION institution.unknown_net_worth(p_institution uuid, p jsonb) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT 'Net worth: use one of your bank''s own limits (Setup › Client tiers).'
   WHERE EXISTS (SELECT 1 FROM institution.net_worth_named(p) v WHERE v <> 0 AND NOT institution.net_worth_limits(p_institution) @> to_jsonb(v))
$$;

/** The bank's rules that use a limit, by name. */
CREATE FUNCTION institution.net_worth_used(p_institution uuid) RETURNS TABLE (name text, amount numeric)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT 'Client tiers', v FROM institution.client_tiers t, institution.net_worth_named(t.policy) v WHERE t.institution_id = p_institution AND t.is_live AND v <> 0
  UNION SELECT 'Sections', v FROM institution.section_policy s, institution.net_worth_named(s.policy) v WHERE s.institution_id = p_institution AND s.is_live AND v <> 0
  UNION SELECT 'Automatic offers, ' || r.name, v FROM autobid.rule r JOIN autobid.rule_version x ON x.id IN (r.live_version_id, r.current_version_id), institution.net_worth_named(x.predicate) v
   WHERE r.institution_id = p_institution AND r.status <> 'retired' AND v <> 0
$$;

/** Why these limits can't be used, or null. The API and the approval both ask it. */
CREATE FUNCTION institution.net_worth_ranges_problem(p_institution uuid, p jsonb) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE x jsonb; before_ numeric; n numeric; t text; new jsonb := coalesce(nullif(p, 'null'), institution.starting_net_worth_limits());
BEGIN
  IF jsonb_typeof(new) <> 'array' OR jsonb_array_length(new) NOT BETWEEN 1 AND 10 THEN RETURN 'Use 1 to 10 limits.'; END IF;
  FOR x IN SELECT e FROM jsonb_array_elements(new) e LOOP
    IF jsonb_typeof(x) <> 'number' THEN RETURN 'Every limit is an amount.'; END IF;
    n := (x #>> '{}')::numeric;
    IF n NOT BETWEEN 1000 AND 1e12 OR n % 1 <> 0 THEN RETURN 'Every limit is a whole amount of 1,000 or more.'; END IF;
    IF n <= before_ THEN RETURN 'Put the limits in order, lowest first, each one once.'; END IF;
    IF n < before_ * 1.2 THEN
      RETURN format('%s is too close to %s. Leave at least a fifth between two limits: a narrow range would give the client''s figure away.', institution.short_money(n), institution.short_money(before_)); END IF;
    before_ := n;
  END LOOP;
  SELECT string_agg(institution.short_money(u.amount) || ' (' || u.names || ')', ', ' ORDER BY u.amount) INTO t
    FROM (SELECT amount, string_agg(name, '; ' ORDER BY name) AS names FROM institution.net_worth_used(p_institution) GROUP BY amount) u WHERE NOT new @> to_jsonb(u.amount);
  IF t IS NOT NULL THEN RETURN 'Still used by your rules: ' || t || '. Change those rules first.'; END IF;
  RETURN NULL;
END $$;

/** One request's facts for one bank: what tiers and sections are worked out from. */
CREATE FUNCTION institution.request_facts(p_institution uuid, p_request uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT institution.client_tier_facts(r.metadata || w.w, r.params) || w.w
    FROM marketplace.request r CROSS JOIN LATERAL (SELECT institution.net_worth_facts(p_institution, r.id) AS w) w WHERE r.id = p_request
$$;

-- 5. Changing the limits: one request, approved by a second person --------------------------------
CREATE FUNCTION institution.net_worth_words(p jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT string_agg(institution.short_money(x::numeric), ', ' ORDER BY x::numeric) FROM jsonb_array_elements_text(p) x
$$;
CREATE FUNCTION governance.describe_net_worth(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO 'pg_catalog' AS $$
  SELECT jsonb_build_object('label', 'Net worth ranges', 'before', jsonb_build_object('limits', institution.net_worth_limits(p_institution)), 'rows',
    jsonb_build_array(governance._row('A new range starts at', institution.net_worth_words(institution.net_worth_limits(p_institution)),
      coalesce(institution.net_worth_words(nullif(p -> 'limits', 'null')), institution.net_worth_words(institution.starting_net_worth_limits()) || ' (Ficium''s starting limits)')))
    || CASE WHEN p ->> 'reason' IS NOT NULL THEN jsonb_build_array(governance._row('Reason', NULL, p ->> 'reason')) ELSE '[]' END)
$$;
CREATE FUNCTION institution.apply_net_worth_ranges(a governance.action) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_problem text; v_last integer;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtextextended('net_worth:' || a.institution_id, 0));
  v_problem := institution.net_worth_ranges_problem(a.institution_id, a.payload -> 'limits');
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'NET_WORTH_REFUSED: %', v_problem; END IF;
  SELECT max(version_no) INTO v_last FROM institution.net_worth_ranges WHERE institution_id = a.institution_id;
  IF coalesce(v_last, 0) <> coalesce((a.payload ->> 'based_on')::int, 0) THEN RAISE EXCEPTION 'NET_WORTH_REFUSED: Your limits changed since this was sent. Refuse it and send it again.'; END IF;
  UPDATE institution.net_worth_ranges SET is_live = false, live_until = now() WHERE institution_id = a.institution_id AND is_live;
  INSERT INTO institution.net_worth_ranges (institution_id, version_no, limits, via_action_id)
  VALUES (a.institution_id, coalesce(v_last, 0) + 1, nullif(a.payload -> 'limits', 'null'), a.id);
END $$;
-- Always two people: one alone could move the limits until they give a client's figure away.
INSERT INTO governance.four_eyes_catalog (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES ('product.net_worth_set', 'Change net worth ranges', 'Setup › Client tiers', true, true, 'It decides how closely your bank sees what a client owns, so it always needs a second person.', 'inst:products', 36);

-- 6. The functions that read net worth -------------------------------------------------------------
-- The number is the bank's own limit; what was met is told as the range.
DO $mig$
DECLARE e record; d text;
BEGIN
  FOR e IN SELECT * FROM (VALUES
    ('institution.client_tier_fields()', '{"field": "net_worth_band", "kind": "str", "label": "Net worth", "options": ["> 5M", "1M-5M", "500k-1M", "< 500k", "negative"]}',
     '{"field": "net_worth", "kind": "num", "unit": "money", "label": "Net worth"}', 1),
    ('institution.classify_client(jsonb,text,jsonb)', 'p_facts -> (c ->> ''field'')', 'coalesce(p_facts -> ((c ->> ''field'') || ''_band''), p_facts -> (c ->> ''field''))', 2),
    ('institution.route_request(jsonb,jsonb)', 'p_facts -> (c ->> ''field'')', 'coalesce(p_facts -> ((c ->> ''field'') || ''_band''), p_facts -> (c ->> ''field''))', 1),
    ('institution.client_tier(uuid,uuid)', 'institution.client_tier_facts(r.metadata, r.params)', 'institution.request_facts(p_institution, p_request)', 1),
    ('institution.routing_facts(uuid,uuid)', 'institution.client_tier_facts(r.metadata, r.params)', 'institution.request_facts(p_institution, p_request)', 1),
    ('institution.section_policy_problem(uuid,jsonb)', E'  RETURN NULL;\nEND', E'  RETURN institution.unknown_net_worth(p_institution, p);\nEND', 1),
    ('institution.apply_client_tiers(governance.action)', 'institution.client_tiers_problem(a.payload -> ''policy'')',
     'coalesce(institution.client_tiers_problem(a.payload -> ''policy''), institution.unknown_net_worth(a.institution_id, a.payload -> ''policy''))', 1),
    ('marketplace.ingest_request(uuid,uuid,text,numeric,integer,numeric,timestamptz,text,timestamptz,jsonb,text,jsonb)', '''net_worth_band'', p_phase1 -> ''net_worth_band'',',
     '''net_worth_band'', p_phase1 -> ''net_worth_band'', ''net_worth'', p_phase1 -> ''net_worth'',', 1),
    ('marketplace.relist_request(uuid,uuid,integer)', '''bidding'', v_old.metadata,',
     '''bidding'', v_old.metadata || coalesce((SELECT jsonb_build_object(''net_worth'', w.amount) FROM marketplace.request_net_worth w WHERE w.request_id = v_old.id), ''{}''),', 1),
    ('governance.execute(uuid)', E'  elsif a.category = ''benefit.delete'' then\n',
     E'  elsif a.category = ''product.net_worth_set'' then\n    perform institution.apply_net_worth_ranges(a);\n\n  elsif a.category = ''benefit.delete'' then\n', 1),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''sla.client_contact'' then\n',
     E'  when ''product.net_worth_set'' then\n    v_before := governance.describe_net_worth(p_institution, p);\n    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := nullif(v_before -> ''before'', ''null'');\n\n  when ''sla.client_contact'' then\n', 1)
  ) x(fn, was, becomes, times) LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF (length(d) - length(replace(d, e.was, ''))) / length(e.was) <> e.times THEN RAISE EXCEPTION '142: anchor not found % time(s) in %', e.times, e.fn; END IF;
    EXECUTE replace(d, e.was, e.becomes);
  END LOOP;
END $mig$;

-- 7. Who may call what -----------------------------------------------------------------------
DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('marketplace.request_net_worth_apart', 'institution.starting_net_worth_limits', 'institution.net_worth_limits', 'institution.short_money',
              'institution.net_worth_facts', 'institution.unknown_net_worth', 'institution.net_worth_named', 'institution.net_worth_used', 'institution.net_worth_ranges_problem',
              'institution.request_facts', 'institution.net_worth_words', 'governance.describe_net_worth', 'institution.apply_net_worth_ranges') LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION %s TO portal_service', f, f);
  END LOOP;
END $$;
