-- Undo 148. The second person on every joint request and deal, and each bank's choice of whose figures count, are lost.
-- First bring the API back to the version before it. A rule that asks "Two people ask together" must go before this.
DO $do$
DECLARE e record; d text;
BEGIN
  IF EXISTS (SELECT 1 FROM institution.client_tiers WHERE is_live AND policy::text ~ '"field": "joint"')
     OR EXISTS (SELECT 1 FROM institution.section_policy WHERE is_live AND policy::text ~ '"field": "joint"')
     OR EXISTS (SELECT 1 FROM institution.pipeline_stage_def WHERE only_when::text ~ '"field": "joint"') THEN
    RAISE EXCEPTION '148 rollback: a rule still asks for "Two people ask together". Remove it first.'; END IF;
  FOR e IN SELECT * FROM (VALUES
    ('institution.esign_sign(uuid,inet,text)', 'WHERE envelope_id = v.env_id AND sign_order < v.sign_order AND status <> ''signed'';', 'WHERE envelope_id = v.env_id AND sign_order < v.sign_order AND status <> ''signed'' AND NOT (party = ''borrower'' AND v.party = ''borrower'');'),
    ('marketplace.settle_acceptance(uuid,text,text,uuid)', 'document_number = NULL', 'document_number = NULL, co_applicants = NULL'),
    ('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', '      p_phase2 ->> ''document_number'',
', '      p_phase2 ->> ''document_number'',
      nullif(nullif(p_phase2 -> ''co_applicants'', ''null''), ''[]''),
'),
    ('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', 'date_of_birth, document_number, answer_due_at)', 'date_of_birth, document_number, co_applicants, answer_due_at)'),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''sla.client_contact'' then\n', E'  when ''product.joint_set'' then\n    v_before := governance.describe_joint_figures(p_institution, p);\n    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := v_before -> ''before'';\n\n  when ''sla.client_contact'' then\n'),
    ('governance.execute(uuid)', E'  elsif a.category = ''benefit.delete'' then\n', E'  elsif a.category = ''product.joint_set'' then\n    if a.payload - ''figures'' <> ''{}'' or not coalesce(a.payload ->> ''figures'' in (''together'', ''first''), false) then raise exception ''JOINT_REFUSED: Choose whose figures count.''; end if;\n    update institution.institution set joint_figures = a.payload ->> ''figures'', updated_at = now() where id = a.institution_id;\n\n  elsif a.category = ''benefit.delete'' then\n'),
    ('institution.client_tier_fields()', '"label": "Has other loans"}', '"label": "Has other loans"},
  {"field": "joint", "kind": "bool", "label": "Two people ask together"}'),
    ('institution.net_worth_facts(uuid,uuid)', 'WHERE n.request_id = p_request', 'WHERE n.request_id = p_request AND n.amount IS NOT NULL'),
    ('institution.net_worth_facts(uuid,uuid)', 'FROM marketplace.request_net_worth n
', 'FROM (SELECT w.request_id, CASE WHEN (SELECT i.joint_figures FROM institution.institution i WHERE i.id = p_institution) = ''together'' THEN coalesce(w.joint_amount, w.amount) ELSE w.amount END AS amount
            FROM marketplace.request_net_worth w) n
'),
    ('institution.request_facts(uuid,uuid)', 'institution.client_tier_facts(r.metadata || w.w, r.params)', 'institution.client_tier_facts(r.metadata || w.w || coalesce(institution.joint_facts(p_institution, r.id), ''{}''), r.params)'),
    ('marketplace.relist_request(uuid,uuid,integer)', 'jsonb_build_object(''net_worth'', w.amount)', 'jsonb_strip_nulls(jsonb_build_object(''net_worth'', w.amount, ''joint_net_worth'', w.joint_amount))'),
    ('marketplace.ingest_request(uuid,uuid,text,numeric,integer,numeric,timestamptz,text,timestamptz,jsonb,text,jsonb)', '''investment_product_answers'', p_phase1 -> ''investment_product_answers'')),', '''investment_product_answers'', p_phase1 -> ''investment_product_answers'',
      ''co_applicants'', p_phase1 -> ''co_applicants'', ''joint'', p_phase1 -> ''joint'', ''joint_net_worth'', p_phase1 -> ''joint_net_worth'')),'),
    ('integration.apply_request_live(uuid)', 'coalesce(s.phase1, ''{}''::jsonb),', 'coalesce(s.phase1, ''{}''::jsonb) || jsonb_strip_nulls(jsonb_build_object(''co_applicants'', s.co_applicants, ''joint'', s.joint - ''net_worth'', ''joint_net_worth'', s.joint -> ''net_worth'')),'),
    ('integration.apply_request_published(jsonb)', 'phase1 = EXCLUDED.phase1,', 'phase1 = EXCLUDED.phase1, co_applicants = EXCLUDED.co_applicants, joint = EXCLUDED.joint,'),
    ('integration.apply_request_published(jsonb)', 'd ->> ''country'')', 'd ->> ''country'', d -> ''co_applicants'', d -> ''joint'')'),
    ('integration.apply_request_published(jsonb)', 'home_currency, home_rate, country)', 'home_currency, home_rate, country, co_applicants, joint)')
  ) x(fn, was, becomes) LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF (length(d) - length(replace(d, e.becomes, ''))) / length(e.becomes) <> 1 THEN RAISE EXCEPTION '148 rollback: change not found once in %', e.fn; END IF;
    EXECUTE replace(d, e.becomes, e.was);
  END LOOP;
END $do$;
DROP FUNCTION institution.joint_facts(uuid, uuid);
DROP FUNCTION governance.describe_joint_figures(uuid, jsonb);
DROP FUNCTION marketplace.client_names(text, jsonb);
DELETE FROM governance.four_eyes_policy WHERE category = 'product.joint_set';
DELETE FROM governance.four_eyes_bank_lock WHERE category = 'product.joint_set';
DELETE FROM governance.four_eyes_catalog WHERE category = 'product.joint_set';
DROP TRIGGER trg_request_net_worth ON marketplace.request;
CREATE OR REPLACE FUNCTION marketplace.request_net_worth_apart() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  IF jsonb_typeof(NEW.metadata -> 'net_worth') = 'number' THEN
    INSERT INTO marketplace.request_net_worth AS n (request_id, amount) VALUES (NEW.id, (NEW.metadata ->> 'net_worth')::numeric)
    ON CONFLICT (request_id) DO UPDATE SET amount = EXCLUDED.amount WHERE n.amount <> EXCLUDED.amount;
  END IF;
  NEW.metadata := NEW.metadata - 'net_worth';
  RETURN NEW;
END $$;
CREATE TRIGGER trg_request_net_worth BEFORE INSERT OR UPDATE OF metadata ON marketplace.request FOR EACH ROW
  WHEN (NEW.metadata ? 'net_worth') EXECUTE FUNCTION marketplace.request_net_worth_apart();
UPDATE marketplace.request SET metadata = metadata - 'co_applicants' - 'joint' WHERE metadata ?| ARRAY['co_applicants', 'joint'];
DELETE FROM marketplace.request_net_worth WHERE amount IS NULL;
ALTER TABLE marketplace.request_net_worth DROP COLUMN joint_amount, ALTER COLUMN amount SET NOT NULL;
ALTER TABLE marketplace.bid_acceptance DROP COLUMN co_applicants;
ALTER TABLE institution.institution DROP COLUMN joint_figures;
ALTER TABLE integration.request_shadow DROP COLUMN co_applicants, DROP COLUMN joint;
