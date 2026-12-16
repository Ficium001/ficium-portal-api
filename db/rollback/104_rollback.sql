-- Rollback for 104_product_limits_four_eyes.sql: remove the branch and the catalogue entry.
DO $$
DECLARE
  def text := pg_get_functiondef('governance.execute(uuid)'::regprocedure);
  s int := position(E'  elsif a.category = ''product.limits_update'' then\n' IN def);
  e int := position(E'  elsif a.category = ''benefit.delete'' then\n' IN def);
BEGIN
  IF s = 0 THEN RETURN; END IF;
  EXECUTE substr(def, 1, s - 1) || substr(def, e);
END $$;
DELETE FROM governance.four_eyes_policy WHERE category = 'product.limits_update';
DELETE FROM governance.four_eyes_catalog WHERE category = 'product.limits_update';
