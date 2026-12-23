-- 114 — Only Ficium decides which products a bank may bid on.
--
-- institution.product_config holds both the licence (enabled) and the bank's own limits.
-- Bank users (role authenticated) could write their own bank's rows, so a session with
-- direct database access could license itself for a product, or change its limits without
-- the four-eyes step of db/104. Nothing in the portal writes this table as a bank user:
-- licences are set by the admin channel (institution.set_products, portal_service) and
-- limits by governance.execute (SECURITY DEFINER). Bank users keep read access.

REVOKE INSERT, UPDATE, DELETE ON institution.product_config FROM authenticated;

COMMENT ON TABLE institution.product_config IS
  'Products a bank may bid on (enabled, set by Ficium only: institution.set_products, four-eyes) and the bank''s own limits (product.limits_update). Bank users read it; they never write it directly (db/114).';

DO $$
BEGIN
  IF has_table_privilege('authenticated', 'institution.product_config', 'INSERT, UPDATE, DELETE') THEN
    RAISE EXCEPTION '114 self-test: a bank user can still write product_config';
  END IF;
  IF NOT has_table_privilege('authenticated', 'institution.product_config', 'SELECT')
     OR NOT has_table_privilege('portal_service', 'institution.product_config', 'INSERT')
     OR NOT has_table_privilege('portal_service', 'institution.product_config', 'UPDATE') THEN
    RAISE EXCEPTION '114 self-test: a role lost access it needs';
  END IF;
END $$;
