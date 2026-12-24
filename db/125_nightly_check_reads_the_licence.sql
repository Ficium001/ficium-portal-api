-- 125 — The nightly check asks for a bank's licence the way everything else does.
--
-- scripts/reconcile.py reports an accepted offer that has no deal (R8), for banks licensed for
-- Deals. ops.check_bid (db/119) answered "licensed?" from institution.modules, which was filled
-- in by hand. Since db/115 the admin site licenses Deals through entitlements, so the check
-- skipped every bank licensed that way. It now asks institution.licensed_modules, like the API
-- and the function that opens a deal.
--
-- An offer accepted before the bank had Deals has no deal either. It is reported from the day the
-- bank gets Deals: open it with marketplace.create_pipeline_from_acceptance, or note the decision in
-- scripts/reconcile_acknowledged.json.
--
-- institution.has_module, which nothing calls today, had the same old answer.

-- MATERIALIZED: one licence lookup for each bank, not one for each offer.
CREATE OR REPLACE VIEW ops.check_bid AS
  WITH bank AS MATERIALIZED (
    SELECT i.id, 'pipeline' = ANY (institution.licensed_modules(i.id)) AS deal_licensed FROM institution.institution i)
  SELECT b.id, b.request_id, b.status::text AS status, bank.deal_licensed
    FROM marketplace.bid b JOIN bank ON bank.id = b.institution_id;

-- A view reads tables with its owner's rights but runs functions as whoever reads it (as in db/088).
-- This one returns a bank's module names, nothing about its people or clients.
GRANT EXECUTE ON FUNCTION institution.licensed_modules(uuid) TO ci_readonly;

CREATE OR REPLACE FUNCTION institution.has_module(p_module text) RETURNS boolean
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
  SELECT p_module = ANY (institution.licensed_modules(institution.get_my_institution_id()));
$$;
