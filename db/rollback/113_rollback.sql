-- Undo db/113. The portal API must be back on the version before it first.
BEGIN;
DROP TRIGGER request_own_reference ON marketplace.request;
DROP FUNCTION marketplace.request_own_reference();
UPDATE marketplace.request SET consumer_ref = left(consumer_id::text, 8);
COMMENT ON COLUMN marketplace.request.consumer_ref IS NULL;
DROP TRIGGER request_drop_client_name ON marketplace.request;
DROP FUNCTION marketplace.request_drop_client_name();
DO $rb$
BEGIN
  EXECUTE replace(pg_get_functiondef('marketplace.my_chat_threads(boolean)'::regprocedure),
                  'coalesce(a.full_name, d.full_name, r.client_name)', 'coalesce(a.full_name, d.full_name)');
END $rb$;
ALTER TABLE marketplace.request DROP COLUMN client_name;
DROP TRIGGER bid_set_disclosure_platform ON marketplace.bid;
DROP FUNCTION marketplace.bid_set_disclosure_platform();
DROP TABLE marketplace.setting;
COMMIT;
