-- 121 — Bank API: a log of every call, keys and secrets replaced without downtime, sealed secrets.
--
-- 1. institution.api_call: one row for each call a bank's key made. The API writes it in batches
--    (app/core/call_log.py) and deletes it after 90 days.
-- 2. A key can be replaced: the new one copies what the old one may do, a second administrator
--    approves it as usual, and from then both work until the overlap ends.
-- 3. A webhook's signing secret can be replaced: messages carry a signature from both for a while.
-- 4. Signing secrets are stored encrypted (app/core/sealed.py). The key is not in the database,
--    and the database refuses a secret that is not encrypted.
-- 5. Events that were not delivered can be sent again.
-- 6. The audit trail records that something was asked for, not only that it was approved.

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '121: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

-- ── 1. The call log ──────────────────────────────────────────────────────────

CREATE TABLE institution.api_call (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  api_key_id     uuid NOT NULL REFERENCES institution.api_key(id) ON DELETE CASCADE,
  at             timestamptz NOT NULL,
  request_id     text NOT NULL,
  method         text NOT NULL,
  path           text NOT NULL,
  status         smallint NOT NULL,
  duration_ms    integer NOT NULL,
  client_ip      inet,
  error          text,
  message        text
);
COMMENT ON TABLE institution.api_call IS
  'Every call made with a bank''s API key, refused ones included. No body, no query string. Kept 90 days.';
COMMENT ON COLUMN institution.api_call.error IS 'The error code the caller got. NULL: the call worked.';
CREATE INDEX api_call_institution_idx ON institution.api_call (institution_id, at DESC, id DESC);
CREATE INDEX api_call_key_idx         ON institution.api_call (api_key_id, at DESC, id DESC);
CREATE INDEX api_call_failed_idx      ON institution.api_call (institution_id, at DESC, id DESC) WHERE status >= 400;
CREATE INDEX api_call_request_idx     ON institution.api_call (request_id);
CREATE INDEX api_call_at_idx          ON institution.api_call USING brin (at);

ALTER TABLE institution.api_call ENABLE ROW LEVEL SECURITY;
ALTER TABLE institution.api_call FORCE ROW LEVEL SECURITY;
CREATE POLICY api_call_select ON institution.api_call FOR SELECT TO authenticated
  USING (institution_id = (SELECT institution.current_institution_id()));
REVOKE ALL ON institution.api_call FROM PUBLIC, anon, authenticated, portal_service;
GRANT SELECT ON institution.api_call TO authenticated, ci_readonly;
GRANT SELECT, INSERT, DELETE ON institution.api_call TO portal_service;

-- ── 2. Replacing a key ───────────────────────────────────────────────────────

ALTER TABLE institution.api_key
  ADD COLUMN replaces      uuid REFERENCES institution.api_key(id) ON DELETE SET NULL,
  ADD COLUMN overlap_days  smallint CHECK (overlap_days BETWEEN 1 AND 30),
  ADD COLUMN expiry_notice smallint;
CREATE INDEX api_key_replaces_idx ON institution.api_key (replaces) WHERE replaces IS NOT NULL;
COMMENT ON COLUMN institution.api_key.replaces IS 'The key this one takes over from.';
COMMENT ON COLUMN institution.api_key.overlap_days IS 'How long the replaced key keeps working once this one is approved.';
COMMENT ON COLUMN institution.api_key.expiry_notice IS 'The bank was last told this many days before the key ends (30 or 7).';

CREATE FUNCTION institution.replace_api_key(p_key uuid, p_prefix text, p_hash text, p_days integer, p_overlap integer)
  RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; k institution.api_key%rowtype; v jsonb;
begin
  who := institution.integration_admin();
  select * into k from institution.api_key where id = p_key and institution_id = who.institution_id for update;
  if not found or k.mc_status <> 'approved' or k.revoked_at is not null then
    raise exception 'INTEGRATION_REFUSED: Only a key that is in use can be replaced.';
  end if;
  if p_overlap is null or p_overlap not between 1 and 30 then
    raise exception 'INTEGRATION_REFUSED: The old key can keep working for 1 to 30 days.';
  end if;
  if exists (select 1 from institution.api_key n where n.replaces = p_key and n.revoked_at is null
                and n.mc_status in ('pending_approval', 'approved')) then
    raise exception 'INTEGRATION_REFUSED: This key already has a replacement.';
  end if;
  v := institution.request_api_key(k.label, p_prefix, p_hash, k.scopes, p_days, p_key, p_overlap);
  return v;
end $$;

-- request_api_key gains the two optional facts, set before the request is described for the approver.
DROP FUNCTION institution.request_api_key(text, text, text, text[], integer);
CREATE FUNCTION institution.request_api_key(p_label text, p_prefix text, p_hash text, p_scopes text[], p_days integer,
                                            p_replaces uuid DEFAULT NULL, p_overlap integer DEFAULT NULL)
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
  insert into institution.api_key (institution_id, label, key_prefix, key_hash, scopes, active, mc_status, requested_by,
                                   expires_at, replaces, overlap_days)
  values (who.institution_id, btrim(p_label), p_prefix, p_hash, p_scopes, false, 'pending_approval', auth.uid(),
          now() + make_interval(days => p_days), p_replaces, p_overlap)
  returning id into v_id;
  return jsonb_build_object('id', v_id, 'action_id',
    governance.submit('api_key.create', 'api_key', v_id, jsonb_build_object('key_id', v_id)));
end $$;

SELECT pg_temp.patch('governance.describe_integration(text,uuid,jsonb)'::regprocedure,
$a$      governance._row('Works until', null, to_char(k.expires_at, 'FMDD Mon YYYY'))));$a$,
$b$      governance._row('Works until', null, to_char(k.expires_at, 'FMDD Mon YYYY')))
      || case when k.replaces is null then '[]'::jsonb else jsonb_build_array(governance._row('Replaces', null,
           (select o.key_prefix from institution.api_key o where o.id = k.replaces)
           || '..., which stops ' || k.overlap_days || case k.overlap_days when 1 then ' day' else ' days' end || ' after approval')) end);$b$);

SELECT pg_temp.patch('institution.apply_integration_action(governance.action)'::regprocedure,
$a$       and mc_status = 'pending_approval' and revoked_at is null and expires_at > now();$a$,
$b$       and mc_status = 'pending_approval' and revoked_at is null and expires_at > now();
    if found then
      update institution.api_key o
         set expires_at = least(o.expires_at, now() + make_interval(days => n.overlap_days))
        from institution.api_key n
       where n.id = (a.payload ->> 'key_id')::uuid and o.id = n.replaces and o.institution_id = a.institution_id;
      return;
    end if;$b$);

-- ── 3 and 4. Signing secrets: two at a time, and encrypted ───────────────────
-- Live has no webhook and no decision engine yet, so there is nothing to convert. On a database
-- that has one, the constraint stops this file: replace those secrets first.

ALTER TABLE institution.webhook
  ADD COLUMN secret_set_at         timestamptz NOT NULL DEFAULT now(),
  ADD COLUMN previous_secret       text,
  ADD COLUMN previous_secret_until timestamptz,
  ADD CONSTRAINT webhook_signing_secret_sealed  CHECK (signing_secret LIKE 'enc:v1:%'),
  ADD CONSTRAINT webhook_previous_secret_sealed CHECK (previous_secret LIKE 'enc:v1:%'),
  ADD CONSTRAINT webhook_previous_secret_ends   CHECK ((previous_secret IS NULL) = (previous_secret_until IS NULL));
COMMENT ON COLUMN institution.webhook.previous_secret IS 'Also signs every message until previous_secret_until.';
GRANT SELECT (secret_set_at, previous_secret_until) ON institution.webhook TO authenticated;
ALTER TABLE autobid.institution_config
  ADD CONSTRAINT engine_signing_secret_sealed CHECK (engine_signing_secret LIKE 'enc:v1:%');

SELECT pg_temp.patch('institution.request_webhook(text,text,jsonb,text)'::regprocedure,
$a$  if p_secret !~ '^whsec_[A-Za-z0-9+/]{43}=$' then raise exception 'invalid signing secret'; end if;
$a$, '');

CREATE FUNCTION institution.replace_webhook_secret(p_webhook uuid, p_secret text, p_keep_days integer) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; v_label text;
begin
  who := institution.integration_admin();
  if p_keep_days is null or p_keep_days not between 0 and 30 then
    raise exception 'INTEGRATION_REFUSED: The old secret can stay in use for 0 to 30 days.';
  end if;
  update institution.webhook
     set previous_secret       = case when p_keep_days > 0 then signing_secret end,
         previous_secret_until = case when p_keep_days > 0 then now() + make_interval(days => p_keep_days) end,
         signing_secret = p_secret, secret_set_at = now()
   where id = p_webhook and institution_id = who.institution_id and mc_status = 'approved'
  returning label into v_label;
  if not found then raise exception 'INTEGRATION_REFUSED: This endpoint does not exist or is not approved.'; end if;
  perform institution.record_integration_event(who.member_id, who.member_role, who.institution_id, 'webhook.secret_replaced',
    'webhook', p_webhook, v_label, jsonb_build_object('old_secret_works_for_days', p_keep_days));
end $$;

CREATE FUNCTION institution.end_previous_webhook_secret(p_webhook uuid) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; v_label text;
begin
  who := institution.integration_admin();
  update institution.webhook set previous_secret = null, previous_secret_until = null
   where id = p_webhook and institution_id = who.institution_id and previous_secret is not null
  returning label into v_label;
  if not found then raise exception 'INTEGRATION_REFUSED: This endpoint has no old secret in use.'; end if;
  perform institution.record_integration_event(who.member_id, who.member_role, who.institution_id, 'webhook.old_secret_ended',
    'webhook', p_webhook, v_label);
end $$;

-- ── 5. Sending again ─────────────────────────────────────────────────────────

ALTER TABLE institution.webhook_delivery ADD COLUMN resent_at timestamptz;
COMMENT ON COLUMN institution.webhook_delivery.resent_at IS 'Last time an administrator asked for it to be sent again.';

CREATE FUNCTION institution.resend_webhook_events(p_webhook uuid, p_delivery uuid DEFAULT NULL) RETURNS integer
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; w institution.webhook%rowtype; n integer;
begin
  who := institution.integration_admin();
  select * into w from institution.webhook where id = p_webhook and institution_id = who.institution_id;
  if not found then raise exception 'INTEGRATION_REFUSED: This endpoint does not exist.'; end if;
  if not w.active then raise exception 'INTEGRATION_REFUSED: Resume this endpoint first, then send again.'; end if;
  update institution.webhook_delivery
     set status = 'pending', attempts = 0, next_retry_at = now(), claimed_until = null, delivered_at = null,
         response_status = null, response_body = null, resent_at = now()
   where webhook_id = p_webhook and event_type <> 'ping'
     and case when p_delivery is null then status in ('failed', 'abandoned')
              else id = p_delivery and status in ('failed', 'abandoned', 'delivered') end;
  get diagnostics n = row_count;
  if n = 0 then raise exception 'INTEGRATION_REFUSED: There is nothing to send again.'; end if;
  perform institution.record_integration_event(who.member_id, who.member_role, who.institution_id, 'webhook.events_resent',
    'webhook', p_webhook, w.label, jsonb_build_object('events', n, 'delivery_id', p_delivery));
  return n;
end $$;
COMMENT ON FUNCTION institution.resend_webhook_events(uuid, uuid) IS
  'One event, or without p_delivery every event that was not delivered. Same event ids, so the bank can ignore one it has.';

-- ── 6. The audit trail starts at the request ─────────────────────────────────

CREATE FUNCTION governance.audit_request() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
begin
  -- Without a second person it takes effect at once and is recorded as that.
  if governance.four_eyes_required(new.institution_id, new.category) then
    insert into audit.event (actor_id, actor_type, actor_role, institution_id, action, resource_type, resource_id,
                             resource_label, outcome, governance_action_id, metadata)
    select case when new.maker_role is distinct from 'api_key' then m.auth_user_id end,
           case when new.maker_role is distinct from 'api_key' then 'member' else 'api' end,
           new.maker_role, new.institution_id, new.category || '.requested', new.resource_type, new.resource_id,
           new.resource_label, 'logged', new.id,
           jsonb_strip_nulls(jsonb_build_object('maker_id', new.maker_id, 'api_key_id', new.payload ->> 'api_key_id'))
      from (select 1) one left join institution.member m on m.id = new.maker_id;
  end if;
  return null;
end $$;
CREATE TRIGGER request_audited AFTER INSERT ON governance.action
  FOR EACH ROW WHEN (NEW.status = 'pending' AND NEW.institution_id IS NOT NULL)
  EXECUTE FUNCTION governance.audit_request();

-- ── Who may call what ────────────────────────────────────────────────────────

REVOKE EXECUTE ON FUNCTION
  institution.request_api_key(text, text, text, text[], integer, uuid, integer),
  institution.replace_api_key(uuid, text, text, integer, integer),
  institution.replace_webhook_secret(uuid, text, integer), institution.end_previous_webhook_secret(uuid),
  institution.resend_webhook_events(uuid, uuid), governance.audit_request()
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION
  institution.request_api_key(text, text, text, text[], integer, uuid, integer),
  institution.replace_api_key(uuid, text, text, integer, integer),
  institution.replace_webhook_secret(uuid, text, integer), institution.end_previous_webhook_secret(uuid),
  institution.resend_webhook_events(uuid, uuid)
  TO authenticated;

-- ── Self-test ────────────────────────────────────────────────────────────────

DO $$
BEGIN
  IF has_table_privilege('authenticated', 'institution.api_call', 'INSERT, UPDATE, DELETE')
     OR has_table_privilege('portal_service', 'institution.api_call', 'UPDATE') THEN
    RAISE EXCEPTION '121 self-test: the call log can be changed';
  END IF;
  IF has_column_privilege('authenticated', 'institution.webhook', 'previous_secret', 'SELECT') THEN
    RAISE EXCEPTION '121 self-test: bank sessions can read signing secrets';
  END IF;
END $$;
