-- =============================================================================
-- 118 — The schema-baseline check can run, and match, again.
--
-- 1. marketplace.request_client (db/113) holds client details, so ci_readonly has no right on
--    it at all. pg_dump --schema-only still locks every table it dumps, so the check stopped at
--    "permission denied for table request_client". Same answer as db/106: MAINTAIN lets it take
--    the lock and gives no right to read or change a row.
-- 2. Before that it had failed every day since db/107: the function was applied to live without
--    the comment line that is in the file. Live gets the file's text; the logic is the same.
-- =============================================================================

GRANT MAINTAIN ON marketplace.request_client TO ci_readonly;

CREATE OR REPLACE FUNCTION marketplace.bid_set_disclosure()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    -- Whatever the caller sent, the bank's current setting decides.
    SELECT i.bid_disclosure INTO NEW.disclosure FROM institution.institution i WHERE i.id = NEW.institution_id;
    NEW.disclosure := coalesce(NEW.disclosure, 'named');
    IF EXISTS (SELECT 1 FROM marketplace.request r JOIN catalog.market_rule m ON m.country = r.country
                WHERE r.id = NEW.request_id AND m.disclosure = 'named_only') THEN
      NEW.disclosure := 'named';
    END IF;
  ELSE
    NEW.disclosure := OLD.disclosure;
  END IF;
  RETURN NEW;
END $$;

DO $$
BEGIN
  IF has_any_column_privilege('ci_readonly', 'marketplace.request_client', 'SELECT') THEN
    RAISE EXCEPTION '118 self-test: ci_readonly can read marketplace.request_client';
  END IF;
END $$;
