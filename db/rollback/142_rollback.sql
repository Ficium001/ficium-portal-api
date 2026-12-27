-- Undo 142. The banks' own net worth ranges and the clients' figures are lost. Change any rule on net worth first: the old
-- ranges can't express it. Run it before 141_rollback.sql.
DO $do$
DECLARE e record; d text;
BEGIN
  IF EXISTS (SELECT 1 FROM institution.institution i, institution.net_worth_used(i.id)) THEN RAISE EXCEPTION '142 rollback: a bank has a rule on net worth'; END IF;
  FOR e IN SELECT * FROM (VALUES
    ('institution.client_tier_fields()', '{"field": "net_worth_band", "kind": "str", "label": "Net worth", "options": ["> 5M", "1M-5M", "500k-1M", "< 500k", "negative"]}',
     '{"field": "net_worth", "kind": "num", "unit": "money", "label": "Net worth"}'),
    ('institution.classify_client(jsonb,text,jsonb)', 'p_facts -> (c ->> ''field'')', 'coalesce(p_facts -> ((c ->> ''field'') || ''_band''), p_facts -> (c ->> ''field''))'),
    ('institution.route_request(jsonb,jsonb)', 'p_facts -> (c ->> ''field'')', 'coalesce(p_facts -> ((c ->> ''field'') || ''_band''), p_facts -> (c ->> ''field''))'),
    ('institution.client_tier(uuid,uuid)', 'institution.client_tier_facts(r.metadata, r.params)', 'institution.request_facts(p_institution, p_request)'),
    ('institution.routing_facts(uuid,uuid)', 'institution.client_tier_facts(r.metadata, r.params)', 'institution.request_facts(p_institution, p_request)'),
    ('institution.section_policy_problem(uuid,jsonb)', E'  RETURN NULL;\nEND', E'  RETURN institution.unknown_net_worth(p_institution, p);\nEND'),
    ('institution.apply_client_tiers(governance.action)', 'institution.client_tiers_problem(a.payload -> ''policy'')',
     'coalesce(institution.client_tiers_problem(a.payload -> ''policy''), institution.unknown_net_worth(a.institution_id, a.payload -> ''policy''))'),
    ('marketplace.ingest_request(uuid,uuid,text,numeric,integer,numeric,timestamptz,text,timestamptz,jsonb,text,jsonb)', '''net_worth_band'', p_phase1 -> ''net_worth_band'',',
     '''net_worth_band'', p_phase1 -> ''net_worth_band'', ''net_worth'', p_phase1 -> ''net_worth'','),
    ('marketplace.relist_request(uuid,uuid,integer)', '''bidding'', v_old.metadata,',
     '''bidding'', v_old.metadata || coalesce((SELECT jsonb_build_object(''net_worth'', w.amount) FROM marketplace.request_net_worth w WHERE w.request_id = v_old.id), ''{}''),'),
    ('governance.execute(uuid)', '', E'  elsif a.category = ''product.net_worth_set'' then\n    perform institution.apply_net_worth_ranges(a);\n\n'),
    ('governance.describe_change(text,uuid,jsonb)', '', E'  when ''product.net_worth_set'' then\n    v_before := governance.describe_net_worth(p_institution, p);\n    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := nullif(v_before -> ''before'', ''null'');\n\n')
  ) x(fn, was, becomes) LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF position(e.becomes IN d) = 0 THEN RAISE EXCEPTION '142 rollback: change not found in %', e.fn; END IF;
    EXECUTE replace(d, e.becomes, e.was);
  END LOOP;
END $do$;
DELETE FROM governance.four_eyes_policy WHERE category = 'product.net_worth_set';
DELETE FROM governance.four_eyes_bank_lock WHERE category = 'product.net_worth_set';
DELETE FROM governance.four_eyes_catalog WHERE category = 'product.net_worth_set';
DROP TRIGGER trg_request_net_worth ON marketplace.request;
DROP FUNCTION marketplace.request_net_worth_apart();
DROP FUNCTION institution.apply_net_worth_ranges(governance.action);
DROP FUNCTION governance.describe_net_worth(uuid, jsonb);
DROP FUNCTION institution.net_worth_words(jsonb);
DROP FUNCTION institution.request_facts(uuid, uuid);
DROP FUNCTION institution.net_worth_ranges_problem(uuid, jsonb);
DROP FUNCTION institution.net_worth_used(uuid);
DROP FUNCTION institution.unknown_net_worth(uuid, jsonb);
DROP FUNCTION institution.net_worth_named(jsonb);
DROP FUNCTION institution.net_worth_facts(uuid, uuid);
DROP FUNCTION institution.short_money(numeric);
DROP FUNCTION institution.net_worth_limits(uuid);
DROP FUNCTION institution.starting_net_worth_limits();
DROP TABLE institution.net_worth_ranges;
DROP TABLE marketplace.request_net_worth;
