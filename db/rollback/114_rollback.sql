-- Undo 114: bank users can write their own bank's product_config rows again.
GRANT INSERT, UPDATE, DELETE ON institution.product_config TO authenticated;
COMMENT ON TABLE institution.product_config IS NULL;
