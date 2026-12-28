-- 148 — Two people ask together (contract 1.20.0).
--
-- A joint request came as one person's, on one income. The second person was nowhere: not on the request, not on the
-- deal, not among the signers.
--
--  * A request keeps the others who ask (role, liability, their figures, no name) and the figures of everyone together.
--  * The bank chooses which figures its own rules read: everyone's together, or the first person's alone
--    (product.joint_set, two people unless it switched that off). Tiers, sections, automatic offers, counter-offers and
--    deal steps all read the same facts, so one choice covers them all.
--  * "Two people ask together" is a condition like any other, in every rule.
--  * An acceptance brings the others' details. They go when the first person's go, and everyone signs, in any order,
--    before the bank does.
--
-- The old API works with this database.

CREATE FUNCTION pg_temp.patch_148(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then raise exception '148: anchor not found once in %: %', p_fn, left(p_from, 80); end if;
  execute replace(d, p_from, p_to);
end $$;

-- What came -------------------------------------------------------------------------------------
ALTER TABLE integration.request_shadow ADD COLUMN co_applicants jsonb, ADD COLUMN joint jsonb;
ALTER TABLE marketplace.request_net_worth ALTER COLUMN amount DROP NOT NULL, ADD COLUMN joint_amount numeric;
COMMENT ON COLUMN marketplace.request_net_worth.joint_amount IS 'Of everyone who asks together (db/148). Like amount: read in the bank''s ranges only.';

SELECT pg_temp.patch_148('integration.apply_request_published(jsonb)', 'home_currency, home_rate, country)', 'home_currency, home_rate, country, co_applicants, joint)'),
       pg_temp.patch_148('integration.apply_request_published(jsonb)', 'd ->> ''country'')', 'd ->> ''country'', d -> ''co_applicants'', d -> ''joint'')'),
       pg_temp.patch_148('integration.apply_request_published(jsonb)', 'phase1 = EXCLUDED.phase1,', 'phase1 = EXCLUDED.phase1, co_applicants = EXCLUDED.co_applicants, joint = EXCLUDED.joint,'),
       pg_temp.patch_148('integration.apply_request_live(uuid)', 'coalesce(s.phase1, ''{}''::jsonb),',
         'coalesce(s.phase1, ''{}''::jsonb) || jsonb_strip_nulls(jsonb_build_object(''co_applicants'', s.co_applicants, ''joint'', s.joint - ''net_worth'', ''joint_net_worth'', s.joint -> ''net_worth'')),'),
       pg_temp.patch_148('marketplace.ingest_request(uuid,uuid,text,numeric,integer,numeric,timestamptz,text,timestamptz,jsonb,text,jsonb)', '''investment_product_answers'', p_phase1 -> ''investment_product_answers'')),',
         '''investment_product_answers'', p_phase1 -> ''investment_product_answers'',
      ''co_applicants'', p_phase1 -> ''co_applicants'', ''joint'', p_phase1 -> ''joint'', ''joint_net_worth'', p_phase1 -> ''joint_net_worth'')),');

CREATE OR REPLACE FUNCTION marketplace.request_net_worth_apart() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE own numeric; joint numeric;
BEGIN
  IF jsonb_typeof(NEW.metadata -> 'net_worth') = 'number' THEN own := (NEW.metadata ->> 'net_worth')::numeric; END IF;
  IF jsonb_typeof(NEW.metadata -> 'joint_net_worth') = 'number' THEN joint := (NEW.metadata ->> 'joint_net_worth')::numeric; END IF;
  IF own IS NOT NULL OR joint IS NOT NULL THEN
    INSERT INTO marketplace.request_net_worth AS n (request_id, amount, joint_amount) VALUES (NEW.id, own, joint)
    ON CONFLICT (request_id) DO UPDATE SET amount = coalesce(EXCLUDED.amount, n.amount), joint_amount = coalesce(EXCLUDED.joint_amount, n.joint_amount)
     WHERE (n.amount, n.joint_amount) IS DISTINCT FROM (coalesce(EXCLUDED.amount, n.amount), coalesce(EXCLUDED.joint_amount, n.joint_amount));
  END IF;
  NEW.metadata := NEW.metadata - 'net_worth' - 'joint_net_worth';
  RETURN NEW;
END $$;
DROP TRIGGER trg_request_net_worth ON marketplace.request;
CREATE TRIGGER trg_request_net_worth BEFORE INSERT OR UPDATE OF metadata ON marketplace.request FOR EACH ROW
  WHEN (NEW.metadata ?| ARRAY['net_worth', 'joint_net_worth']) EXECUTE FUNCTION marketplace.request_net_worth_apart();
SELECT pg_temp.patch_148('marketplace.relist_request(uuid,uuid,integer)', 'jsonb_build_object(''net_worth'', w.amount)', 'jsonb_strip_nulls(jsonb_build_object(''net_worth'', w.amount, ''joint_net_worth'', w.joint_amount))');

-- Which figures the bank's rules read ------------------------------------------------------------
ALTER TABLE institution.institution ADD COLUMN joint_figures text NOT NULL DEFAULT 'together' CHECK (joint_figures IN ('together', 'first'));
COMMENT ON COLUMN institution.institution.joint_figures IS 'Whose income and debts the bank''s rules read on a joint request (db/148). Changed only through governance (product.joint_set).';

-- What is different about a joint request for this bank, over the first person's own facts.
CREATE FUNCTION institution.joint_facts(p_institution uuid, p_request uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT CASE WHEN r.metadata ? 'co_applicants' THEN '{"joint": true}'::jsonb || CASE WHEN i.joint_figures = 'together' AND r.metadata ? 'joint' THEN
           (r.metadata -> 'joint') || CASE WHEN EXISTS (SELECT 1 FROM jsonb_array_elements(r.metadata -> 'co_applicants') c
                WHERE c ->> 'role' = 'co_applicant' AND c -> 'profile' -> 'has_existing_loans' = 'true') THEN '{"has_existing_loans": true}'::jsonb ELSE '{}' END
           ELSE '{}' END
         ELSE '{"joint": false}' END
    FROM marketplace.request r, institution.institution i WHERE r.id = p_request AND i.id = p_institution
$$;
SELECT pg_temp.patch_148('institution.request_facts(uuid,uuid)', 'institution.client_tier_facts(r.metadata || w.w, r.params)',
         'institution.client_tier_facts(r.metadata || w.w || coalesce(institution.joint_facts(p_institution, r.id), ''{}''), r.params)'),
       pg_temp.patch_148('institution.net_worth_facts(uuid,uuid)', 'FROM marketplace.request_net_worth n
',
         'FROM (SELECT w.request_id, CASE WHEN (SELECT i.joint_figures FROM institution.institution i WHERE i.id = p_institution) = ''together'' THEN coalesce(w.joint_amount, w.amount) ELSE w.amount END AS amount
            FROM marketplace.request_net_worth w) n
'),
       pg_temp.patch_148('institution.net_worth_facts(uuid,uuid)', 'WHERE n.request_id = p_request', 'WHERE n.request_id = p_request AND n.amount IS NOT NULL'),
       pg_temp.patch_148('institution.client_tier_fields()', '"label": "Has other loans"}', '"label": "Has other loans"},
  {"field": "joint", "kind": "bool", "label": "Two people ask together"}');

CREATE FUNCTION governance.describe_joint_figures(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('label', 'Joint requests', 'before', jsonb_build_object('figures', i.joint_figures), 'rows', jsonb_build_array(governance._row('Your rules read', w.was, w.now)))
    FROM institution.institution i CROSS JOIN LATERAL (SELECT max(t) FILTER (WHERE k = i.joint_figures) AS was, max(t) FILTER (WHERE k = p ->> 'figures') AS now
      FROM (VALUES ('together', 'The income and debts of everyone who asks'), ('first', 'The first person''s only')) v(k, t)) w
   WHERE i.id = p_institution
$$;
INSERT INTO governance.four_eyes_catalog (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES ('product.joint_set', 'Change whose figures count on a joint request', 'Setup › Client tiers', true, false, NULL, 'inst:products', 37);
SELECT pg_temp.patch_148('governance.execute(uuid)', E'  elsif a.category = ''benefit.delete'' then\n',
         E'  elsif a.category = ''product.joint_set'' then\n    if a.payload - ''figures'' <> ''{}'' or not coalesce(a.payload ->> ''figures'' in (''together'', ''first''), false) then raise exception ''JOINT_REFUSED: Choose whose figures count.''; end if;\n    update institution.institution set joint_figures = a.payload ->> ''figures'', updated_at = now() where id = a.institution_id;\n\n  elsif a.category = ''benefit.delete'' then\n'),
       pg_temp.patch_148('governance.describe_change(text,uuid,jsonb)', E'  when ''sla.client_contact'' then\n',
         E'  when ''product.joint_set'' then\n    v_before := governance.describe_joint_figures(p_institution, p);\n    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := v_before -> ''before'';\n\n  when ''sla.client_contact'' then\n');

-- Who they are, once an offer is accepted --------------------------------------------------------
ALTER TABLE marketplace.bid_acceptance ADD COLUMN co_applicants jsonb;
COMMENT ON COLUMN marketplace.bid_acceptance.co_applicants IS 'The others on a joint request: [{role, full_name, email, phone, address, date_of_birth, document_number}] (db/148). Goes when full_name goes.';
SELECT pg_temp.patch_148('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', 'date_of_birth, document_number, answer_due_at)', 'date_of_birth, document_number, co_applicants, answer_due_at)'),
       pg_temp.patch_148('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', '      p_phase2 ->> ''document_number'',
', '      p_phase2 ->> ''document_number'',
      nullif(nullif(p_phase2 -> ''co_applicants'', ''null''), ''[]''),
'),
       pg_temp.patch_148('marketplace.settle_acceptance(uuid,text,text,uuid)', 'document_number = NULL', 'document_number = NULL, co_applicants = NULL');

-- "Asha Ramdin and Dev Ramdin". Nobody known: null.
CREATE FUNCTION marketplace.client_names(p_first text, p_others jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN p_first IS NULL OR coalesce(jsonb_array_length(p_others), 0) = 0 THEN p_first ELSE
    p_first || (SELECT string_agg(CASE WHEN n = jsonb_array_length(p_others) THEN ' and ' ELSE ', ' END || (x ->> 'full_name'), '' ORDER BY n) FROM jsonb_array_elements(p_others) WITH ORDINALITY o(x, n)) END
$$;

-- The clients sign in any order. The bank still signs last.
SELECT pg_temp.patch_148('institution.esign_sign(uuid,inet,text)', 'WHERE envelope_id = v.env_id AND sign_order < v.sign_order AND status <> ''signed'';',
         'WHERE envelope_id = v.env_id AND sign_order < v.sign_order AND status <> ''signed'' AND NOT (party = ''borrower'' AND v.party = ''borrower'');');

DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('institution.joint_facts', 'governance.describe_joint_figures', 'marketplace.client_names') LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION %s TO portal_service', f, f);
  END LOOP;
END $$;
-- The lists of offers and deals are read as the person who asks.
GRANT EXECUTE ON FUNCTION marketplace.client_names(text, jsonb) TO authenticated;
