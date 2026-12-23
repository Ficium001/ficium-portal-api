-- Undo 116. Keys and endpoints added since then stay; their approval state on webhooks is lost,
-- and events still waiting in the queue are no longer sent.

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '116 rollback: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

SELECT pg_temp.patch('institution.approve_action(uuid,text)'::regprocedure,
  'Only an administrator can approve this', 'Only an institution admin can approve a change to controls');
SELECT pg_temp.patch('institution.approve_action(uuid,text)'::regprocedure,
$a$  if split_part(v_action.category, '.', 1) in ('four_eyes', 'api_key', 'webhook')
     and not$a$,
$b$  if v_action.category like 'four_eyes.%'
     and not$b$);
SELECT pg_temp.patch('governance.execute(uuid)'::regprocedure,
$a$  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then
    perform institution.apply_integration_action(a);

  else$a$,
$b$  else$b$);
SELECT pg_temp.patch('governance.describe_change(text,uuid,jsonb)'::regprocedure,
$a$  when 'api_key.create', 'webhook.create', 'webhook.update' then
    v_before := governance.describe_integration(p_category, p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'bid.withdraw' then$a$,
$b$  when 'bid.withdraw' then$b$);
SELECT pg_temp.patch('governance.submit(text,text,uuid,jsonb,text,text)'::regprocedure,
$a$  if split_part(p_category, '.', 1) in ('api_key', 'webhook') and not v_ctx.is_admin then
    raise exception 'INTEGRATION_REFUSED: Only an administrator can manage API keys and webhooks.';
  end if;

  if p_category like$a$,
$b$  if p_category like$b$);

DROP TRIGGER bid_closed_event ON marketplace.bid;
DROP FUNCTION marketplace.queue_bid_closed_event();
DROP FUNCTION institution.queue_webhook_event(uuid, text, jsonb);
DROP TRIGGER integration_request_closed ON governance.action;
DROP FUNCTION institution.close_integration_request();
DROP FUNCTION institution.apply_integration_action(governance.action);
DROP FUNCTION governance.describe_integration(text, uuid, jsonb);
DROP FUNCTION institution.delete_webhook(uuid);
DROP FUNCTION institution.set_webhook_active(uuid, boolean);
DROP FUNCTION institution.request_webhook_change(uuid, jsonb);
DROP FUNCTION institution.request_webhook(text, text, jsonb, text);
DROP FUNCTION institution.revoke_api_key(uuid);
DROP FUNCTION institution.request_api_key(text, text, text, text[], integer);
DROP FUNCTION institution.record_integration_event(uuid, text, uuid, text, text, uuid, text, jsonb);
DROP FUNCTION institution.integration_admin();

UPDATE governance.action SET status = 'cancelled', updated_at = now()
 WHERE status = 'pending' AND category IN ('api_key.create', 'webhook.create', 'webhook.update');
DELETE FROM governance.four_eyes_policy WHERE category IN ('webhook.create', 'webhook.update');
DELETE FROM governance.four_eyes_bank_lock WHERE category IN ('webhook.create', 'webhook.update');
DELETE FROM governance.four_eyes_catalog WHERE category IN ('webhook.create', 'webhook.update');

DROP INDEX institution.webhook_delivery_due_idx;
DROP INDEX institution.webhook_delivery_log_idx;
DROP INDEX institution.webhook_delivery_institution_id_fk_idx;
ALTER TABLE institution.webhook_delivery DROP COLUMN claimed_until;
COMMENT ON TABLE institution.webhook_delivery IS NULL;
CREATE INDEX idx_webhook_delivery_inst ON institution.webhook_delivery USING btree (institution_id, status, next_retry_at)
  WHERE (status = ANY (ARRAY['pending'::text, 'retrying'::text]));

DELETE FROM institution.webhook WHERE mc_status <> 'approved';   -- never went live
DROP POLICY webhook_select ON institution.webhook;
ALTER TABLE institution.webhook
  DROP CONSTRAINT webhook_active_requires_approval,
  DROP CONSTRAINT webhook_endpoint_url_check,
  DROP CONSTRAINT webhook_event_types_check,
  DROP COLUMN mc_status, DROP COLUMN rejection_note, DROP COLUMN paused_at, DROP COLUMN paused_reason,
  DROP COLUMN failing_since, DROP COLUMN warned_at,
  ALTER COLUMN active SET DEFAULT true,
  ALTER COLUMN signing_secret SET DEFAULT '',
  ADD COLUMN secret_hash text,
  ADD COLUMN retry_max integer NOT NULL DEFAULT 3,
  ADD COLUMN timeout_ms integer NOT NULL DEFAULT 30000;
UPDATE institution.webhook SET secret_hash = encode(sha256(convert_to(signing_secret, 'UTF8')), 'hex');
ALTER TABLE institution.webhook ALTER COLUMN secret_hash SET NOT NULL;
COMMENT ON COLUMN institution.webhook.failure_count IS NULL;
CREATE POLICY tenant_isolation ON institution.webhook TO authenticated
  USING (institution_id = institution.current_institution_id())
  WITH CHECK (institution_id = institution.current_institution_id());
GRANT SELECT (retry_max, timeout_ms) ON institution.webhook TO authenticated, ci_readonly;

ALTER TABLE institution.api_key
  DROP CONSTRAINT api_key_key_hash_key,
  DROP CONSTRAINT api_key_key_hash_check,
  DROP CONSTRAINT api_key_expires_at_check,
  ALTER COLUMN key_hash SET DEFAULT '',
  ALTER COLUMN key_prefix SET DEFAULT '',
  ALTER COLUMN expires_at DROP NOT NULL,
  ADD COLUMN key_hmac text;
UPDATE institution.api_key SET key_hmac = key_hash;
ALTER TABLE institution.api_key
  ALTER COLUMN key_hmac SET NOT NULL,
  ADD CONSTRAINT chk_key_hmac_format CHECK (key_hmac ~ '^[0-9a-f]{64}$'),
  ADD CONSTRAINT institution_api_keys_key_hmac_key UNIQUE (key_hmac);
CREATE INDEX idx_apikeys_active ON institution.api_key USING btree (institution_id, key_hmac)
  WHERE (active AND (mc_status = 'approved'::text));
CREATE POLICY api_key_insert ON institution.api_key FOR INSERT TO authenticated
  WITH CHECK (institution_id = (SELECT ctx.institution_id FROM institution.current_member_ctx() ctx(member_id, institution_id, is_admin, member_role, modules)));
CREATE POLICY api_key_update ON institution.api_key FOR UPDATE TO authenticated
  USING (institution_id = (SELECT ctx.institution_id FROM institution.current_member_ctx() ctx(member_id, institution_id, is_admin, member_role, modules)));
CREATE POLICY api_key_delete ON institution.api_key FOR DELETE TO authenticated
  USING (institution_id = (SELECT ctx.institution_id FROM institution.current_member_ctx() ctx(member_id, institution_id, is_admin, member_role, modules)));
GRANT INSERT, UPDATE, DELETE ON institution.api_key, institution.webhook, institution.webhook_delivery TO authenticated;
