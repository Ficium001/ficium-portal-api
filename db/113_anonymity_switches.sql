-- =============================================================================
-- 113 — Anonymity is switched by Ficium, on both sides (KJ, 22 Dec 2026).
--
--   Bank side    marketplace.setting.anonymous_bids_allowed, one switch for every bank, set in the
--                portal admin site (four-eyes, internal_admin `institution.set_anonymous_bids`).
--                Off: every new bid carries the bank's name, whatever that bank's own mode is. The
--                bank's mode is kept, so switching back on restores it. Bids already placed never flip.
--   Client side  the app admin site decides, per item (name, phone, email, address, date of birth, ID
--                number), when banks see it. Items visible from posting arrive on request.published as
--                client_details (contract 1.13.0) and are stored in marketplace.request_client, apart
--                from the request: same visibility for bank users, nothing for the CI role. The row
--                goes when the request ends or is accepted (the chosen bank has bid_acceptance).
--                Items for named bidders still arrive as request.identity_disclosed, now any subset,
--                so identity_disclosure.full_name may be empty.
--   Reference    consumer_ref was the same on all of a client's requests, so one named request (or one
--                deal) told a bank who had posted the anonymous ones. It is now the request's own.
--
-- Default: on, and no request has client details, so until a switch is moved only the reference changes.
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

-- 3. Client details visible from posting ---------------------------------------
CREATE TABLE marketplace.request_client (
  request_id      uuid PRIMARY KEY REFERENCES marketplace.request(id) ON DELETE CASCADE,
  full_name       text CHECK (length(btrim(full_name)) BETWEEN 1 AND 200),
  email           text,
  phone           text,
  address         text,
  date_of_birth   date,
  document_number text,
  received_at     timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE marketplace.request_client IS
  'Identifying items banks may see from posting, each agreed to by the client. No row: anonymous. Deleted when the request ends or is accepted.';
ALTER TABLE marketplace.request_client ENABLE ROW LEVEL SECURITY;
ALTER TABLE marketplace.request_client FORCE  ROW LEVEL SECURITY;
-- Whoever may see the request (its own policy decides), while bidding is open; after that, only a
-- bank whose offer the client can still accept.
CREATE POLICY request_client_read ON marketplace.request_client FOR SELECT TO authenticated
  USING (EXISTS (SELECT 1 FROM marketplace.request r
                  WHERE r.id = request_client.request_id
                    AND (r.status IN ('open', 'bidding')
                         OR EXISTS (SELECT 1 FROM marketplace.bid b
                                     WHERE b.request_id = r.id AND b.status IN ('submitted', 'under_review')))));
CREATE POLICY request_client_service ON marketplace.request_client FOR ALL TO portal_service USING (true) WITH CHECK (true);
REVOKE ALL ON marketplace.request_client FROM PUBLIC, anon, authenticated, ci_readonly;
GRANT SELECT ON marketplace.request_client TO authenticated;
GRANT SELECT, INSERT, DELETE ON marketplace.request_client TO portal_service;

ALTER TABLE marketplace.identity_disclosure ALTER COLUMN full_name DROP NOT NULL;

-- Called on every request.published: what it carries replaces what was here.
CREATE FUNCTION marketplace.set_request_client(p_request uuid, p_details jsonb) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $$
  DELETE FROM marketplace.request_client WHERE request_id = p_request;
  INSERT INTO marketplace.request_client (request_id, full_name, email, phone, address, date_of_birth, document_number)
  SELECT r.id, d ->> 'full_name', d ->> 'email', d ->> 'phone', d ->> 'address', (d ->> 'date_of_birth')::date, d ->> 'document_number'
    FROM marketplace.request r, (SELECT p_details AS d) x
   WHERE r.id = p_request AND r.status IN ('open', 'bidding', 'closed') AND jsonb_typeof(d) = 'object' AND d <> '{}';
$$;
REVOKE ALL ON FUNCTION marketplace.set_request_client(uuid, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.set_request_client(uuid, jsonb) TO portal_service;

CREATE FUNCTION marketplace.request_drop_client() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  DELETE FROM marketplace.request_client WHERE request_id = NEW.id;
  RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION marketplace.request_drop_client() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER request_drop_client AFTER UPDATE OF status ON marketplace.request
  FOR EACH ROW WHEN (NEW.status IN ('accepted', 'cancelled', 'expired', 'withdrawn'))
  EXECUTE FUNCTION marketplace.request_drop_client();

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
  EXECUTE replace(d, a, 'coalesce(a.full_name, d.full_name, (SELECT rc.full_name FROM marketplace.request_client rc WHERE rc.request_id = r.id))');
END $mig$;
