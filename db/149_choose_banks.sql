-- 149 — A client chooses which banks see a request (contract 1.21.0).
--
-- Every bank with the product saw every request. Somebody who works at a bank, or banks there already, could not keep
-- their income and debts from it.
--
--  * integration.request_shadow.excluded_institutions: who may not see it, as the client's side sent it. Whole list
--    each time, so a bank let in later simply is not in it any more.
--  * integration.kept_from() is the one answer. Row-level security asks it for every person of a bank; the functions
--    that work for a bank without a person (automatic offers, sections, emails, webhooks, the API) ask it themselves;
--    and the guard on every offer asks it last, whichever way the offer came.
--  * To a bank left out, the request does not exist. No screen, message or error says otherwise.
--  * A bank that already has an offer on a request keeps it.
--  * market.institutions tells the client's side which banks there are, by country and product.
--
-- The old API works with this database: it ignores the list, so no client may leave a bank out before the new one runs.

CREATE FUNCTION pg_temp.patch_149(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then raise exception '149: anchor not found once in %: %', p_fn, left(p_from, 80); end if;
  execute replace(d, p_from, p_to);
end $$;

-- What came -------------------------------------------------------------------------------------
ALTER TABLE integration.request_shadow ADD COLUMN excluded_institutions uuid[] NOT NULL DEFAULT '{}';
COMMENT ON COLUMN integration.request_shadow.excluded_institutions IS 'Banks the client does not want to see this request (db/149). Never shown or told to any bank.';
CREATE INDEX request_shadow_excluded_idx ON integration.request_shadow USING gin (excluded_institutions) WHERE excluded_institutions <> '{}';

-- Before the request reaches the marketplace, so no bank has it for an instant.
CREATE FUNCTION integration.excluded_in(p_request uuid, d jsonb) RETURNS uuid[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(array_agg(DISTINCT x::uuid), '{}') FROM jsonb_array_elements_text(coalesce(d -> 'excluded_institutions', '[]')) x
   WHERE NOT EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = p_request AND b.institution_id = x::uuid AND b.status <> 'draft')
$$;
SELECT pg_temp.patch_149('integration.apply_request_published(jsonb)', 'country, co_applicants, joint)', 'country, co_applicants, joint, excluded_institutions)'),
       pg_temp.patch_149('integration.apply_request_published(jsonb)', 'd -> ''co_applicants'', d -> ''joint'')', 'd -> ''co_applicants'', d -> ''joint'', integration.excluded_in((d ->> ''request_id'')::uuid, d))'),
       pg_temp.patch_149('integration.apply_request_published(jsonb)', 'joint = EXCLUDED.joint,', 'joint = EXCLUDED.joint, excluded_institutions = EXCLUDED.excluded_institutions,');

-- The one answer --------------------------------------------------------------------------------
CREATE FUNCTION integration.kept_from(p_institution uuid, p_request uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT EXISTS (SELECT 1 FROM integration.request_shadow s WHERE s.request_id = p_request AND p_institution = ANY (s.excluded_institutions))
$$;
COMMENT ON FUNCTION integration.kept_from(uuid, uuid) IS 'The client does not want this bank to see the request (db/149). To the bank it does not exist.';

-- People of a bank: one lookup per query, not one per row.
CREATE FUNCTION institution.requests_not_for_us() RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER ROWS 10 SET search_path TO '' AS $$
  SELECT s.request_id FROM integration.request_shadow s
   WHERE s.excluded_institutions <> '{}' AND s.excluded_institutions @> ARRAY[institution.current_institution_id()]
$$;
CREATE POLICY client_choice ON marketplace.request AS RESTRICTIVE FOR SELECT TO authenticated
  USING (NOT (id IN (SELECT institution.requests_not_for_us())));

-- What works for a bank without a person ---------------------------------------------------------
SELECT pg_temp.patch_149('marketplace.bid_market_problem(uuid,uuid)', '(rq.test_for is null or rq.test_for = p_institution)',
         '(rq.test_for is null or rq.test_for = p_institution) and not integration.kept_from(p_institution, rq.id)'),
       pg_temp.patch_149('institution.member_sees_request(uuid,uuid)', '  IF NOT FOUND THEN RETURN false; END IF;
  pol :=', '  IF NOT FOUND OR integration.kept_from(m.institution_id, p_request) THEN RETURN false; END IF;
  pol :='),
       pg_temp.patch_149('institution.section_banks_for(uuid)', '(r.test_for IS NULL OR r.test_for = p.institution_id)',
         '(r.test_for IS NULL OR r.test_for = p.institution_id) AND NOT integration.kept_from(p.institution_id, r.id)'),
       pg_temp.patch_149('institution.run_sections()', '(x.test_for IS NULL OR x.test_for = b.id)',
         '(x.test_for IS NULL OR x.test_for = b.id) AND NOT integration.kept_from(b.id, x.id)'),
       pg_temp.patch_149('institution.apply_section_policy(governance.action)', '(x.test_for IS NULL OR x.test_for = a.institution_id)',
         '(x.test_for IS NULL OR x.test_for = a.institution_id) AND NOT integration.kept_from(a.institution_id, x.id)'),
       pg_temp.patch_149('marketplace.decline_request(uuid,uuid,uuid,text)', '  IF NOT FOUND THEN RAISE EXCEPTION ''DECLINE_NOT_FOUND''; END IF;',
         '  IF NOT FOUND OR integration.kept_from(p_institution_id, p_request_id) THEN RAISE EXCEPTION ''DECLINE_NOT_FOUND''; END IF;');

-- Which banks there are --------------------------------------------------------------------------
CREATE FUNCTION integration.build_institutions() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('institutions', coalesce(jsonb_agg(jsonb_build_object('institution_id', i.id, 'name', left(btrim(i.name), 200),
           'country', institution.home_market(i.id), 'product_types', p.types) ORDER BY i.id), '[]'))
    FROM institution.institution i
    CROSS JOIN LATERAL (
      SELECT jsonb_agg(t ORDER BY t) AS types FROM unnest(ARRAY['sme_loan','personal_loan','mortgage','fixed_deposit','savings_account','credit_card',
        'business_account','investment_account','leasing','overdraft','business_loan','equities','unit_trust','savings_plan','government_bonds',
        'offshore_investment','mixed_portfolio']) t
       WHERE EXISTS (SELECT 1 FROM institution.product_config pc WHERE pc.institution_id = i.id AND pc.enabled AND pc.product_id = catalog.product_id_for_app_type(t))) p
   WHERE institution.is_live(i.id) AND institution.home_market(i.id) IS NOT NULL AND btrim(i.name) <> '' AND p.types IS NOT NULL
$$;
/** True when it changed and was sent. Without a bank there is nothing to say, until there was one. */
CREATE FUNCTION integration.publish_institutions() RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE d jsonb := integration.build_institutions(); was jsonb;
BEGIN
  SELECT o.envelope -> 'data' INTO was FROM integration.outbox o
   WHERE o.aggregate_id = 'institutions' AND o.type = 'market.institutions' ORDER BY o.sequence DESC LIMIT 1;
  IF d IS NOT DISTINCT FROM coalesce(was, '{"institutions": []}') THEN RETURN false; END IF;
  PERFORM integration.enqueue('market.institutions', 'institutions', d, 'institution');
  RETURN true;
END $$;

DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('integration.excluded_in', 'integration.kept_from', 'institution.requests_not_for_us',
              'integration.build_institutions', 'integration.publish_institutions') LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION %s TO portal_service', f, f);
  END LOOP;
END $$;
GRANT EXECUTE ON FUNCTION institution.requests_not_for_us() TO authenticated;   -- the policy runs as whoever reads
