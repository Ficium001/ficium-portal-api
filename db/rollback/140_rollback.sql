-- Undo 140. The banks' tiers and the tiers kept with offers are lost: take a copy first if a bank has set any.
DELETE FROM governance.four_eyes_policy WHERE category = 'product.client_tiers_set';
DELETE FROM governance.four_eyes_bank_lock WHERE category = 'product.client_tiers_set';
DELETE FROM governance.four_eyes_catalog WHERE category = 'product.client_tiers_set';
DO $do$
BEGIN
  EXECUTE replace(pg_get_functiondef('governance.execute(uuid)'::regprocedure),
    E'  elsif a.category = ''product.client_tiers_set'' then\n    perform institution.apply_client_tiers(a);\n\n', '');
  EXECUTE replace(pg_get_functiondef('governance.describe_change(text,uuid,jsonb)'::regprocedure),
    E'  when ''product.client_tiers_set'' then\n    v_before := governance.describe_client_tiers(p_institution, p);\n    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := nullif(v_before -> ''before'', ''null'');\n\n', '');
END $do$;
DROP TRIGGER bid_keep_tier ON marketplace.bid;
DROP FUNCTION marketplace.bid_keep_tier();
DROP FUNCTION institution.client_tier(uuid, uuid);
DROP FUNCTION governance.describe_client_tiers(uuid, jsonb);
DROP FUNCTION institution.apply_client_tiers(governance.action);
DROP FUNCTION institution.client_tier_words(jsonb, text);
DROP FUNCTION institution.client_tier_number(text, text);
DROP FUNCTION institution.client_tiers_problem(jsonb);
DROP FUNCTION institution.classify_client(jsonb, text, jsonb);
DROP FUNCTION institution.client_tier_condition(jsonb, jsonb);
DROP FUNCTION institution.client_tier_facts(jsonb, jsonb);
DROP FUNCTION institution.client_tier_fields();
DROP TABLE marketplace.bid_tier;
DROP TABLE institution.client_tiers;
