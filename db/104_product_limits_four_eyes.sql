-- =============================================================================
-- 104 — Product limits change through four-eyes.
--
-- A bank's product limits (min/max rate, amount, term) now bind every bid (db/103), so
-- changing them is a policy change: it goes through governance.submit like benefits do.
-- New catalogue entry product.limits_update: on by default, not locked (a bank may switch
-- it off in Setup > Controls, which itself always needs a second person).
--
-- Payload, as the Products page API sends it (app/api/product_limits.py):
--   {"limits": {"product_id", "min_rate", "max_rate", "min_amount", "max_amount",
--               "min_term_months", "max_term_months"},
--    "product": "Personal Loan", "rate": "8.00 % - 12.00 % (was any)", ...}
-- The values to apply sit under "limits"; the readable top-level lines are what the
-- approval screen lists (governance.describe_change's generic branch shows top-level
-- text fields and skips objects), so the checker reads "Rate: 8.00 % - 12.00 %".
--
-- governance.execute gets one new branch. It is patched in place (the live definition
-- with the branch inserted before benefit.delete) rather than retyped, so nothing else
-- in that function can drift; the migration fails if the anchor is not found.
-- =============================================================================

INSERT INTO governance.four_eyes_catalog
  (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES
  ('product.limits_update', 'Change product limits', 'Setup › Products', true, false, NULL,
   'inst:products', 33)
ON CONFLICT (category) DO NOTHING;

DO $migration$
DECLARE
  def    text := pg_get_functiondef('governance.execute(uuid)'::regprocedure);
  anchor text := E'  elsif a.category = ''benefit.delete'' then\n';
  branch text := $branch$  elsif a.category = 'product.limits_update' then
    if (a.payload -> 'limits' ->> 'min_rate')::numeric > (a.payload -> 'limits' ->> 'max_rate')::numeric
       or (a.payload -> 'limits' ->> 'min_amount')::numeric > (a.payload -> 'limits' ->> 'max_amount')::numeric
       or (a.payload -> 'limits' ->> 'min_term_months')::int > (a.payload -> 'limits' ->> 'max_term_months')::int then
      raise exception 'A minimum is above its maximum';
    end if;
    update institution.product_config
       set min_rate        = (a.payload -> 'limits' ->> 'min_rate')::numeric,
           max_rate        = (a.payload -> 'limits' ->> 'max_rate')::numeric,
           min_amount      = (a.payload -> 'limits' ->> 'min_amount')::numeric,
           max_amount      = (a.payload -> 'limits' ->> 'max_amount')::numeric,
           min_term_months = (a.payload -> 'limits' ->> 'min_term_months')::int,
           max_term_months = (a.payload -> 'limits' ->> 'max_term_months')::int,
           updated_at      = now()
     where institution_id = a.institution_id
       and product_id = (a.payload -> 'limits' ->> 'product_id')::uuid
       and enabled;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Product not licensed for this institution'; end if;

$branch$;
BEGIN
  IF position('product.limits_update' IN def) > 0 THEN
    RETURN;   -- already applied
  END IF;
  IF position(anchor IN def) = 0 THEN
    RAISE EXCEPTION '104: anchor (benefit.delete branch) not found in governance.execute';
  END IF;
  EXECUTE replace(def, anchor, branch || anchor);
END
$migration$;

-- Self-test: the branch is there, and the catalogue entry is on by default.
DO $$
BEGIN
  IF position('product.limits_update' IN pg_get_functiondef('governance.execute(uuid)'::regprocedure)) = 0 THEN
    RAISE EXCEPTION '104 self-test: governance.execute has no product.limits_update branch';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM governance.four_eyes_catalog
                  WHERE category = 'product.limits_update' AND default_on AND NOT locked) THEN
    RAISE EXCEPTION '104 self-test: catalogue entry missing';
  END IF;
END $$;
