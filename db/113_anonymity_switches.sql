-- =============================================================================
-- 113 — Anonymity is switched by Ficium, on both sides (KJ, 22 Dec 2026).
--
--   Bank side    marketplace.setting.anonymous_bids_allowed, one switch for every bank, set in the
--                portal admin site (four-eyes, internal_admin `institution.set_anonymous_bids`).
--                Off: every new bid carries the bank's name, whatever that bank's own mode is. The
--                bank's mode is kept, so switching back on restores it. Bids already placed never flip.
--   Client side  the switch is in the app admin site. When it is off and the client agreed,
--                request.published carries client_name (contract 1.13.0): stored here, shown to banks.
--                A name only. The name is dropped when the request ends without a deal.
--
--   Reference    consumer_ref was the same on all of a client's requests, so one named request (or one
--                deal) told a bank who had posted the anonymous ones. It is now the request's own.
--
-- Default: on, and no request has a name, so until a switch is moved only the reference changes.
--
-- The bank rule is its own trigger, after bid_set_disclosure (triggers run in name order), so
-- this file and db/111 (which edits that function) can be applied in either order.
-- =============================================================================

-- 1. The switch ----------------------------------------------------------------
CREATE TABLE marketplace.setting (
  only_row               boolean     PRIMARY KEY DEFAULT true CHECK (only_row),
  anonymous_bids_allowed boolean     NOT NULL DEFAULT true,
  updated_at             timestamptz NOT NULL DEFAULT now(),
  updated_by             uuid
);
COMMENT ON TABLE marketplace.setting IS 'Marketplace-wide switches, one row. Changed only by Ficium staff through the admin channel.';
INSERT INTO marketplace.setting DEFAULT VALUES;

ALTER TABLE marketplace.setting ENABLE ROW LEVEL SECURITY;
ALTER TABLE marketplace.setting FORCE  ROW LEVEL SECURITY;
CREATE POLICY setting_read    ON marketplace.setting FOR SELECT TO authenticated USING (true);
CREATE POLICY setting_service ON marketplace.setting FOR ALL TO portal_service USING (true) WITH CHECK (true);
CREATE POLICY setting_ci      ON marketplace.setting FOR SELECT TO ci_readonly USING (true);
REVOKE ALL ON marketplace.setting FROM PUBLIC, anon, authenticated;
GRANT SELECT ON marketplace.setting TO authenticated, ci_readonly;
GRANT SELECT, UPDATE ON marketplace.setting TO portal_service;

-- 2. New bids follow it --------------------------------------------------------
CREATE FUNCTION marketplace.bid_set_disclosure_platform() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  IF NOT coalesce((SELECT s.anonymous_bids_allowed FROM marketplace.setting s), true) THEN
    NEW.disclosure := 'named';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION marketplace.bid_set_disclosure_platform() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER bid_set_disclosure_platform BEFORE INSERT ON marketplace.bid
  FOR EACH ROW EXECUTE FUNCTION marketplace.bid_set_disclosure_platform();

-- 3. The client's name ---------------------------------------------------------
ALTER TABLE marketplace.request ADD COLUMN client_name text CHECK (length(btrim(client_name)) BETWEEN 1 AND 200);
COMMENT ON COLUMN marketplace.request.client_name IS
  'The client''s name, when client anonymity was off and they agreed before posting. NULL: anonymous.';

-- Nobody needs the name of a client whose request ended without a deal.
CREATE FUNCTION marketplace.request_drop_client_name() RETURNS trigger
LANGUAGE plpgsql SET search_path TO '' AS $$
BEGIN
  NEW.client_name := NULL;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION marketplace.request_drop_client_name() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER request_drop_client_name BEFORE UPDATE ON marketplace.request
  FOR EACH ROW WHEN (NEW.client_name IS NOT NULL AND NEW.status IN ('cancelled', 'expired', 'withdrawn'))
  EXECUTE FUNCTION marketplace.request_drop_client_name();

-- 4. A reference per request -----------------------------------------------------
-- A trigger, not an edit of each writer (ingest_request, ingest_app_request, relist_request), so
-- no path can bring the lasting reference back. consumer_id stays as it is: it is never shown before
-- a deal, and acceptance checks it.
CREATE FUNCTION marketplace.request_own_reference() RETURNS trigger
LANGUAGE plpgsql SET search_path TO '' AS $$
BEGIN
  NEW.consumer_ref := left(NEW.id::text, 8);
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION marketplace.request_own_reference() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER request_own_reference BEFORE INSERT OR UPDATE OF consumer_ref ON marketplace.request
  FOR EACH ROW EXECUTE FUNCTION marketplace.request_own_reference();
UPDATE marketplace.request SET consumer_ref = left(id::text, 8);
COMMENT ON COLUMN marketplace.request.consumer_ref IS
  'The reference banks see for this request. Its own: never shared between two requests of one client.';

-- 5. The bank's conversations name the client too --------------------------------
DO $mig$
DECLARE
  fn regprocedure := 'marketplace.my_chat_threads(boolean)'::regprocedure;
  d  text := pg_get_functiondef('marketplace.my_chat_threads(boolean)'::regprocedure);
  a  text := 'coalesce(a.full_name, d.full_name)';
BEGIN
  IF (length(d) - length(replace(d, a, ''))) / length(a) <> 1 THEN
    RAISE EXCEPTION '113: % is not as expected', fn;
  END IF;
  EXECUTE replace(d, a, 'coalesce(a.full_name, d.full_name, r.client_name)');
END $mig$;
