-- Undo db/113. The portal API must be back on the version before it first.
BEGIN;
DROP TRIGGER request_own_reference ON marketplace.request;
DROP FUNCTION marketplace.request_own_reference();
UPDATE marketplace.request SET consumer_ref = left(consumer_id::text, 8);
COMMENT ON COLUMN marketplace.request.consumer_ref IS NULL;
DROP TRIGGER request_drop_client ON marketplace.request;
DROP FUNCTION marketplace.request_drop_client();
DROP FUNCTION marketplace.set_request_client(uuid, jsonb);
DO $rb$
BEGIN
  EXECUTE replace(pg_get_functiondef('marketplace.my_chat_threads(boolean)'::regprocedure),
                  'coalesce(a.full_name, d.full_name, (SELECT rc.full_name FROM marketplace.request_client rc WHERE rc.request_id = r.id))', 'coalesce(a.full_name, d.full_name)');
END $rb$;
DROP TABLE marketplace.request_client;
-- Refuses if a disclosure without a name was stored since: decide what to do with it first.
ALTER TABLE marketplace.identity_disclosure ALTER COLUMN full_name SET NOT NULL;
DROP TRIGGER bid_set_disclosure_platform ON marketplace.bid;
DROP FUNCTION marketplace.bid_set_disclosure_platform();
DROP TABLE marketplace.setting;
COMMIT;
