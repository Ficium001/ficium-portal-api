-- Undo 121. Secrets stay encrypted: the API from before 121 cannot read them, so replace them after.

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '121 rollback: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

DROP TRIGGER request_audited ON governance.action;
DROP FUNCTION governance.audit_request();
DROP FUNCTION institution.resend_webhook_events(uuid, uuid);
ALTER TABLE institution.webhook_delivery DROP COLUMN resent_at;
DROP FUNCTION institution.end_previous_webhook_secret(uuid);
DROP FUNCTION institution.replace_webhook_secret(uuid, text, integer);
DROP FUNCTION institution.replace_api_key(uuid, text, text, integer, integer);

SELECT pg_temp.patch('governance.describe_integration(text,uuid,jsonb)'::regprocedure,
$b$      governance._row('Works until', null, to_char(k.expires_at, 'FMDD Mon YYYY')))
      || case when k.replaces is null then '[]'::jsonb else jsonb_build_array(governance._row('Replaces', null,
           (select o.key_prefix from institution.api_key o where o.id = k.replaces)
           || '..., which stops ' || k.overlap_days || case k.overlap_days when 1 then ' day' else ' days' end || ' after approval')) end);$b$,
$a$      governance._row('Works until', null, to_char(k.expires_at, 'FMDD Mon YYYY'))));$a$);
SELECT pg_temp.patch('institution.apply_integration_action(governance.action)'::regprocedure,
$b$       and mc_status = 'pending_approval' and revoked_at is null and expires_at > now();
    if found then
      update institution.api_key o
         set expires_at = least(o.expires_at, now() + make_interval(days => n.overlap_days))
        from institution.api_key n
       where n.id = (a.payload ->> 'key_id')::uuid and o.id = n.replaces and o.institution_id = a.institution_id;
      return;
    end if;$b$,
$a$       and mc_status = 'pending_approval' and revoked_at is null and expires_at > now();$a$);
-- An empty text has no place to go back to: anchor on the line after it.
SELECT pg_temp.patch('institution.request_webhook(text,text,jsonb,text)'::regprocedure,
$b$  insert into institution.webhook (institution_id,$b$,
$a$  if p_secret !~ '^whsec_[A-Za-z0-9+/]{43}=$' then raise exception 'invalid signing secret'; end if;
  insert into institution.webhook (institution_id,$a$);

DROP FUNCTION institution.request_api_key(text, text, text, text[], integer, uuid, integer);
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

REVOKE EXECUTE ON FUNCTION institution.request_api_key(text, text, text, text[], integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION institution.request_api_key(text, text, text, text[], integer) TO authenticated;

ALTER TABLE autobid.institution_config DROP CONSTRAINT engine_signing_secret_sealed;
ALTER TABLE institution.webhook
  DROP CONSTRAINT webhook_signing_secret_sealed, DROP CONSTRAINT webhook_previous_secret_sealed,
  DROP CONSTRAINT webhook_previous_secret_ends,
  DROP COLUMN previous_secret, DROP COLUMN previous_secret_until, DROP COLUMN secret_set_at;
ALTER TABLE institution.api_key DROP COLUMN replaces, DROP COLUMN overlap_days, DROP COLUMN expiry_notice;
DROP TABLE institution.api_call;
