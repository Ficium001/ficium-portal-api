-- 116 — API keys and webhooks: administrators only, a second administrator approves, a delivery queue.
--
-- 1. They are requests like every other sensitive change (governance.action): an administrator
--    asks, another one approves in the Inbox, and both are in the audit trail. Switching something
--    off is the safe direction, so revoke, pause and delete take one administrator, at once, on
--    the record. Bank sessions no longer write these tables directly: only the functions below do.
-- 2. Columns that nothing filled or read are gone, and revoked_by gets a member id as it should.
-- 3. webhook_delivery becomes the queue. An event is stored in the same transaction as the change
--    it reports, then sent and retried for three days (app/core/webhooks.py).
-- 4. bid.rejected is sent when a bid is closed without being accepted.

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '116: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

-- ── 1. Tables ────────────────────────────────────────────────────────────────

-- One column for the key's SHA-256, unique and always set (key_hmac held the same value).
ALTER TABLE institution.api_key DROP COLUMN key_hmac;
-- Every key ends within a year (live has none yet; a cell might).
UPDATE institution.api_key SET expires_at = created_at + interval '1 year'
 WHERE expires_at IS NULL OR expires_at > created_at + interval '1 year';
ALTER TABLE institution.api_key
  ALTER COLUMN key_hash DROP DEFAULT,
  ALTER COLUMN key_prefix DROP DEFAULT,
  ALTER COLUMN expires_at SET NOT NULL,
  ADD CONSTRAINT api_key_key_hash_key UNIQUE (key_hash),
  ADD CONSTRAINT api_key_key_hash_check CHECK (key_hash ~ '^[0-9a-f]{64}$'),
  ADD CONSTRAINT api_key_expires_at_check CHECK (expires_at <= created_at + interval '367 days');

-- Retries and the time-out are the same for every bank now, and the signing secret needs no hash.
ALTER TABLE institution.webhook DROP COLUMN secret_hash, DROP COLUMN retry_max, DROP COLUMN timeout_ms;
ALTER TABLE institution.webhook
  ALTER COLUMN signing_secret DROP DEFAULT,
  ALTER COLUMN active SET DEFAULT false,
  ADD COLUMN mc_status      text NOT NULL DEFAULT 'pending_approval'
             CHECK (mc_status IN ('pending_approval', 'approved', 'rejected')),
  ADD COLUMN rejection_note text,
  ADD COLUMN paused_at      timestamptz,
  ADD COLUMN paused_reason  text CHECK (paused_reason IN ('admin', 'failing')),
  ADD COLUMN failing_since  timestamptz,
  ADD COLUMN warned_at      timestamptz;
UPDATE institution.webhook SET mc_status = 'approved';   -- in use before this file: none on live
ALTER TABLE institution.webhook
  ADD CONSTRAINT webhook_active_requires_approval CHECK (NOT active OR mc_status = 'approved'),
  ADD CONSTRAINT webhook_endpoint_url_check CHECK (endpoint_url LIKE 'https://%'),
  ADD CONSTRAINT webhook_event_types_check CHECK (jsonb_typeof(event_types) = 'array');
COMMENT ON COLUMN institution.webhook.failure_count IS 'Failed attempts since the last one that worked.';
COMMENT ON COLUMN institution.webhook.failing_since IS 'First failed attempt since the last one that worked. NULL: healthy.';
COMMENT ON COLUMN institution.webhook.warned_at IS 'When the bank was told about the current run of failures.';

ALTER TABLE institution.webhook_delivery ADD COLUMN claimed_until timestamptz;
COMMENT ON COLUMN institution.webhook_delivery.claimed_until IS 'A sender has this one until then. If it dies, another takes over.';
COMMENT ON TABLE institution.webhook_delivery IS
  'Queue and log of webhook events. pending/retrying wait for next_retry_at; delivered, failed (every try failed) and abandoned (endpoint paused too long) are final and kept 90 days.';
DROP INDEX institution.idx_webhook_delivery_inst;
CREATE INDEX webhook_delivery_due_idx ON institution.webhook_delivery (webhook_id, next_retry_at)
  WHERE status IN ('pending', 'retrying');
CREATE INDEX webhook_delivery_log_idx ON institution.webhook_delivery (webhook_id, created_at DESC);
CREATE INDEX webhook_delivery_institution_id_fk_idx ON institution.webhook_delivery (institution_id);

-- Bank sessions read their own rows (never the signing secret, db/102) and write nothing.
DROP POLICY api_key_insert ON institution.api_key;
DROP POLICY api_key_update ON institution.api_key;
DROP POLICY api_key_delete ON institution.api_key;
DROP POLICY tenant_isolation ON institution.webhook;
CREATE POLICY webhook_select ON institution.webhook FOR SELECT TO authenticated
  USING (institution_id = institution.current_institution_id());
REVOKE INSERT, UPDATE, DELETE ON institution.api_key, institution.webhook, institution.webhook_delivery FROM authenticated;
GRANT SELECT (mc_status, rejection_note, paused_at, paused_reason, failing_since, warned_at)
  ON institution.webhook TO authenticated, ci_readonly;

INSERT INTO governance.four_eyes_catalog
  (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES
  ('webhook.create', 'Add a webhook endpoint', 'Setup › Institution', true, true,
   'A webhook sends the bank''s data to another system; a second person always approves.', 'inst:settings', 71),
  ('webhook.update', 'Change a webhook endpoint', 'Setup › Institution', true, true,
   'A webhook sends the bank''s data to another system; a second person always approves.', 'inst:settings', 72)
ON CONFLICT (category) DO NOTHING;

-- ── 2. What an administrator can do ──────────────────────────────────────────
-- Refusals start with INTEGRATION_REFUSED: and a sentence the API passes on.

CREATE FUNCTION institution.integration_admin(OUT member_id uuid, OUT institution_id uuid, OUT member_role text)
  LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
begin
  select c.member_id, c.institution_id, c.member_role into member_id, institution_id, member_role
    from institution.current_member_ctx() c where c.is_admin;
  if member_id is null then
    raise exception 'INTEGRATION_REFUSED: Only an administrator can manage API keys and webhooks.';
  end if;
end $$;
COMMENT ON FUNCTION institution.integration_admin() IS 'The signed-in administrator, or a refusal.';

CREATE FUNCTION institution.record_integration_event(p_member uuid, p_role text, p_institution uuid, p_action text,
                                                     p_type text, p_id uuid, p_label text, p_details jsonb DEFAULT '{}')
  RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $$
  insert into audit.event (actor_id, actor_type, actor_role, institution_id, action, resource_type, resource_id,
                           resource_label, outcome, metadata)
  values (auth.uid(), 'member', p_role, p_institution, p_action, p_type, p_id, p_label, 'success',
          jsonb_build_object('member_id', p_member) || p_details)
$$;

CREATE FUNCTION institution.request_api_key(p_label text, p_prefix text, p_hash text, p_scopes text[], p_days integer)
  RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; v_id uuid;
begin
  who := institution.integration_admin();
  if p_days is null or p_days not between 1 and 366 then
    raise exception 'INTEGRATION_REFUSED: A key lasts from 1 day to 1 year.';
  end if;
  if coalesce(cardinality(p_scopes), 0) = 0 then
    raise exception 'INTEGRATION_REFUSED: Choose at least one scope.';
  end if;
  insert into institution.api_key (institution_id, label, key_prefix, key_hash, scopes, active, mc_status, requested_by, expires_at)
  values (who.institution_id, btrim(p_label), p_prefix, p_hash, p_scopes, false, 'pending_approval', auth.uid(),
          now() + make_interval(days => p_days))
  returning id into v_id;
  return jsonb_build_object('id', v_id, 'action_id',
    governance.submit('api_key.create', 'api_key', v_id, jsonb_build_object('key_id', v_id)));
end $$;

CREATE FUNCTION institution.revoke_api_key(p_key uuid) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; k record;
begin
  who := institution.integration_admin();
  update institution.api_key set active = false, revoked_at = now(), revoked_by = who.member_id
   where id = p_key and institution_id = who.institution_id and revoked_at is null
  returning label, key_prefix into k;
  if not found then raise exception 'INTEGRATION_REFUSED: This key does not exist or is already revoked.'; end if;
  update governance.action set status = 'cancelled', updated_at = now()
   where institution_id = who.institution_id and category = 'api_key.create' and status = 'pending'
     and payload ->> 'key_id' = p_key::text;
  perform institution.record_integration_event(who.member_id, who.member_role, who.institution_id, 'api_key.revoked',
    'api_key', p_key, k.label, jsonb_build_object('key_prefix', k.key_prefix));
end $$;

CREATE FUNCTION institution.request_webhook(p_label text, p_url text, p_events jsonb, p_secret text) RETURNS jsonb
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; v_id uuid;
begin
  who := institution.integration_admin();
  if p_secret !~ '^whsec_[A-Za-z0-9+/]{43}=$' then raise exception 'invalid signing secret'; end if;
  insert into institution.webhook (institution_id, label, endpoint_url, event_types, signing_secret)
  values (who.institution_id, btrim(p_label), p_url, p_events, p_secret) returning id into v_id;
  return jsonb_build_object('id', v_id, 'action_id',
    governance.submit('webhook.create', 'webhook', v_id, jsonb_build_object('webhook_id', v_id)));
end $$;

CREATE FUNCTION institution.request_webhook_change(p_webhook uuid, p_changes jsonb) RETURNS jsonb
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; w institution.webhook%rowtype; v_new jsonb;
begin
  who := institution.integration_admin();
  select * into w from institution.webhook where id = p_webhook and institution_id = who.institution_id for update;
  if not found then raise exception 'INTEGRATION_REFUSED: This endpoint does not exist.'; end if;
  if w.mc_status <> 'approved' then
    raise exception 'INTEGRATION_REFUSED: This endpoint is not approved yet. Delete it and add it again to change it.';
  end if;
  if exists (select 1 from governance.action a where a.institution_id = who.institution_id and a.category = 'webhook.update'
                and a.status = 'pending' and a.expires_at > now() and a.payload ->> 'webhook_id' = p_webhook::text) then
    raise exception 'INTEGRATION_REFUSED: A change to this endpoint is already waiting for approval.';
  end if;
  select coalesce(jsonb_object_agg(key, value), '{}') into v_new from jsonb_each(p_changes)
   where key in ('label', 'endpoint_url', 'event_types') and value is distinct from to_jsonb(w) -> key;
  if v_new = '{}' then raise exception 'INTEGRATION_REFUSED: Nothing would change.'; end if;
  return jsonb_build_object('id', p_webhook, 'action_id',
    governance.submit('webhook.update', 'webhook', p_webhook, v_new || jsonb_build_object('webhook_id', p_webhook)));
end $$;

CREATE FUNCTION institution.set_webhook_active(p_webhook uuid, p_active boolean) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; v_label text;
begin
  who := institution.integration_admin();
  update institution.webhook
     set active = p_active, failure_count = 0, failing_since = null, warned_at = null,
         paused_at = case when p_active then null else now() end,
         paused_reason = case when p_active then null else 'admin' end
   where id = p_webhook and institution_id = who.institution_id and mc_status = 'approved' and active <> p_active
  returning label into v_label;
  if not found then
    raise exception 'INTEGRATION_REFUSED: This endpoint is already %, or is not approved.',
      case when p_active then 'on' else 'paused' end;
  end if;
  if p_active then   -- what waited while it was off goes out now, not at its next retry time
    update institution.webhook_delivery set next_retry_at = now()
     where webhook_id = p_webhook and status in ('pending', 'retrying');
  end if;
  perform institution.record_integration_event(who.member_id, who.member_role, who.institution_id,
    case when p_active then 'webhook.resumed' else 'webhook.paused' end, 'webhook', p_webhook, v_label);
end $$;

CREATE FUNCTION institution.delete_webhook(p_webhook uuid) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; w record;
begin
  who := institution.integration_admin();
  delete from institution.webhook where id = p_webhook and institution_id = who.institution_id
  returning label, endpoint_url, event_types into w;
  if not found then raise exception 'INTEGRATION_REFUSED: This endpoint does not exist.'; end if;
  update governance.action set status = 'cancelled', updated_at = now()
   where institution_id = who.institution_id and category in ('webhook.create', 'webhook.update') and status = 'pending'
     and payload ->> 'webhook_id' = p_webhook::text;
  perform institution.record_integration_event(who.member_id, who.member_role, who.institution_id, 'webhook.deleted',
    'webhook', p_webhook, w.label, jsonb_build_object('endpoint_url', w.endpoint_url, 'event_types', w.event_types));
end $$;

-- ── 3. The approval engine learns the three requests ─────────────────────────

-- What the approver sees. Read from the row, never from what the maker sent.
CREATE FUNCTION governance.describe_integration(p_category text, p_institution uuid, p jsonb) RETURNS jsonb
  LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
declare k institution.api_key%rowtype; w institution.webhook%rowtype; v_old text; v_new text; f text; v_rows jsonb := '[]'; v_before jsonb := '{}';
begin
  if p_category = 'api_key.create' then
    select * into k from institution.api_key where id = (p ->> 'key_id')::uuid and institution_id = p_institution;
    if not found then raise exception 'key not found'; end if;
    return jsonb_build_object('label', k.label, 'before', null, 'rows', jsonb_build_array(
      governance._row('Name', null, k.label),
      governance._row('Key', null, k.key_prefix || '...'),
      governance._row('Can do', null, array_to_string(k.scopes, ', ')),
      governance._row('Works until', null, to_char(k.expires_at, 'FMDD Mon YYYY'))));
  end if;
  select * into w from institution.webhook where id = (p ->> 'webhook_id')::uuid and institution_id = p_institution;
  if not found then raise exception 'webhook not found'; end if;
  foreach f in array array['label', 'endpoint_url', 'event_types'] loop
    continue when p_category = 'webhook.update' and not p ? f;
    v_old := case f when 'event_types' then (select string_agg(x, ', ' order by x) from jsonb_array_elements_text(w.event_types) x)
                    else to_jsonb(w) ->> f end;
    if p_category = 'webhook.create' then
      v_new := v_old; v_old := null;
    else
      v_new := case f when 'event_types' then (select string_agg(x, ', ' order by x) from jsonb_array_elements_text(p -> f) x)
                      else p ->> f end;
      v_before := v_before || jsonb_build_object(f, to_jsonb(w) -> f);
    end if;
    v_rows := v_rows || governance._row(case f when 'label' then 'Name' when 'endpoint_url' then 'Sends to' else 'Events' end, v_old, v_new);
  end loop;
  return jsonb_build_object('label', w.label, 'before', nullif(v_before, '{}'), 'rows', v_rows);
end $$;

CREATE FUNCTION institution.apply_integration_action(a governance.action) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
begin
  if a.category = 'api_key.create' then
    update institution.api_key
       set mc_status = 'approved', active = true, approved_at = now(),
           approved_by = (select m.auth_user_id from institution.member m where m.id = a.checker_id)
     where id = (a.payload ->> 'key_id')::uuid and institution_id = a.institution_id
       and mc_status = 'pending_approval' and revoked_at is null and expires_at > now();
  elsif a.category = 'webhook.create' then
    update institution.webhook set mc_status = 'approved', active = true
     where id = (a.payload ->> 'webhook_id')::uuid and institution_id = a.institution_id and mc_status = 'pending_approval';
  else
    update institution.webhook
       set label        = coalesce(a.payload ->> 'label', label),
           endpoint_url = coalesce(a.payload ->> 'endpoint_url', endpoint_url),
           event_types  = coalesce(a.payload -> 'event_types', event_types)
     where id = (a.payload ->> 'webhook_id')::uuid and institution_id = a.institution_id and mc_status = 'approved';
  end if;
  if not found then
    raise exception 'INTEGRATION_REFUSED: This was withdrawn or is no longer waiting. Reject the request.';
  end if;
end $$;

-- Rejected, or nobody approved in time: the key or endpoint says so.
CREATE FUNCTION institution.close_integration_request() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare v_note text := case new.status when 'expired' then 'Nobody approved it in time.' else nullif(btrim(new.checker_note), '') end;
begin
  if new.category = 'api_key.create' then
    update institution.api_key set mc_status = 'rejected', rejection_note = v_note
     where id = (new.payload ->> 'key_id')::uuid and institution_id = new.institution_id and mc_status = 'pending_approval';
  else
    update institution.webhook set mc_status = 'rejected', rejection_note = v_note
     where id = (new.payload ->> 'webhook_id')::uuid and institution_id = new.institution_id and mc_status = 'pending_approval';
  end if;
  return null;
end $$;
CREATE TRIGGER integration_request_closed AFTER UPDATE OF status ON governance.action
  FOR EACH ROW WHEN (OLD.status = 'pending' AND NEW.status IN ('rejected', 'expired')
                     AND NEW.category IN ('api_key.create', 'webhook.create'))
  EXECUTE FUNCTION institution.close_integration_request();

SELECT pg_temp.patch('governance.submit(text,text,uuid,jsonb,text,text)'::regprocedure,
$a$  if p_category like 'four_eyes.%' then
    if not v_ctx.is_admin$a$,
$b$  if split_part(p_category, '.', 1) in ('api_key', 'webhook') and not v_ctx.is_admin then
    raise exception 'INTEGRATION_REFUSED: Only an administrator can manage API keys and webhooks.';
  end if;

  if p_category like 'four_eyes.%' then
    if not v_ctx.is_admin$b$);

SELECT pg_temp.patch('governance.describe_change(text,uuid,jsonb)'::regprocedure,
$a$  when 'bid.withdraw' then$a$,
$b$  when 'api_key.create', 'webhook.create', 'webhook.update' then
    v_before := governance.describe_integration(p_category, p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'bid.withdraw' then$b$);

SELECT pg_temp.patch('governance.execute(uuid)'::regprocedure,
$a$  else
    perform institution._execute_action(p_action_id);$a$,
$b$  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then
    perform institution.apply_integration_action(a);

  else
    perform institution._execute_action(p_action_id);$b$);

SELECT pg_temp.patch('institution.approve_action(uuid,text)'::regprocedure,
$a$  if v_action.category like 'four_eyes.%'
     and not$a$,
$b$  if split_part(v_action.category, '.', 1) in ('four_eyes', 'api_key', 'webhook')
     and not$b$);
SELECT pg_temp.patch('institution.approve_action(uuid,text)'::regprocedure,
  'Only an institution admin can approve a change to controls', 'Only an administrator can approve this');

-- ── 4. The queue ─────────────────────────────────────────────────────────────

CREATE FUNCTION institution.queue_webhook_event(p_institution uuid, p_event text, p_data jsonb) RETURNS integer
  LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $$
  with event as (select gen_random_uuid() as id), queued as (
    insert into institution.webhook_delivery (webhook_id, institution_id, event_type, event_id, payload, next_retry_at)
    select w.id, w.institution_id, p_event, event.id, p_data, now()
      from institution.webhook w, event
     where w.institution_id = p_institution and w.mc_status = 'approved' and w.event_types ? p_event
    returning 1)
  select count(*)::int from queued
$$;
COMMENT ON FUNCTION institution.queue_webhook_event(uuid, text, jsonb) IS
  'Store one event for each of the bank''s endpoints that asked for it. Call it in the transaction that makes the change, so an event is never lost and never sent for a change that did not happen.';

CREATE FUNCTION marketplace.queue_bid_closed_event() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
begin
  perform institution.queue_webhook_event(new.institution_id, 'bid.rejected', jsonb_build_object(
    'bid_id', new.id, 'request_id', new.request_id, 'reason', coalesce(new.closed_reason, 'no_decision')));
  return null;
end $$;
CREATE TRIGGER bid_closed_event AFTER UPDATE OF status ON marketplace.bid
  FOR EACH ROW WHEN (OLD.status IN ('submitted', 'under_review') AND NEW.status IN ('rejected', 'expired'))
  EXECUTE FUNCTION marketplace.queue_bid_closed_event();

-- ── 5. Who may call what ─────────────────────────────────────────────────────

REVOKE EXECUTE ON FUNCTION
  institution.integration_admin(), institution.record_integration_event(uuid, text, uuid, text, text, uuid, text, jsonb),
  institution.apply_integration_action(governance.action), institution.close_integration_request(),
  governance.describe_integration(text, uuid, jsonb), institution.queue_webhook_event(uuid, text, jsonb),
  marketplace.queue_bid_closed_event(),
  institution.request_api_key(text, text, text, text[], integer), institution.revoke_api_key(uuid),
  institution.request_webhook(text, text, jsonb, text), institution.request_webhook_change(uuid, jsonb),
  institution.set_webhook_active(uuid, boolean), institution.delete_webhook(uuid)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION
  institution.request_api_key(text, text, text, text[], integer), institution.revoke_api_key(uuid),
  institution.request_webhook(text, text, jsonb, text), institution.request_webhook_change(uuid, jsonb),
  institution.set_webhook_active(uuid, boolean), institution.delete_webhook(uuid)
  TO authenticated;
GRANT EXECUTE ON FUNCTION institution.queue_webhook_event(uuid, text, jsonb) TO portal_service;

-- ── 6. Self-test ─────────────────────────────────────────────────────────────

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['institution.api_key', 'institution.webhook', 'institution.webhook_delivery'] LOOP
    IF has_table_privilege('authenticated', t, 'INSERT, UPDATE, DELETE') THEN
      RAISE EXCEPTION '116 self-test: bank sessions can still write %', t;
    END IF;
  END LOOP;
  IF has_column_privilege('authenticated', 'institution.webhook', 'signing_secret', 'SELECT') THEN
    RAISE EXCEPTION '116 self-test: bank sessions can read signing secrets';
  END IF;
  IF has_function_privilege('authenticated', 'institution.queue_webhook_event(uuid,text,jsonb)', 'EXECUTE')
     OR has_function_privilege('authenticated', 'institution.apply_integration_action(governance.action)', 'EXECUTE') THEN
    RAISE EXCEPTION '116 self-test: callable by the wrong role';
  END IF;
END $$;
