-- 130 — On-premise banks: their clients' data stays in the bank's own database.
--
-- institution.deployment_model = 'on_prem' now means something. Such a bank runs Ficium's connector
-- (connector/) beside its own database: Oracle, PostgreSQL, SQL Server or MySQL. Where this database would hold
-- who its client is, a document, or what its staff wrote about a client, it holds a reference instead:
--     [[bank:client:4f2a…:full_name]]      or, for a file, a path that starts with onprem/
-- The API asks the bank's connector for the value while it answers and never stores it (app/core/onprem/).
-- Nothing changes for any other bank.
--
-- 1. institution.connector: a bank's connector, enrolled with a one-time code and approved by a second
--    administrator who compares its fingerprint. Only its public keys are here.
-- 2. integration.connector_message: what waits for a connector, sealed with its key. Ficium cannot open it.
-- 3. Guards. For an on-premise bank this database refuses plain client data, whatever code sends it, and
--    refuses a bid while no connector is in place: an acceptance would have nowhere to go.
--
-- What stays here for such a bank too: its set-up and staff, requests and offers, deal numbers, stages and dates,
-- the chat (the client reads it in the Ficium app), and what is written to the client about their documents.

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '130: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

CREATE FUNCTION institution.keeps_own_data(p_institution uuid) RETURNS boolean
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
  select coalesce((select i.deployment_model = 'on_prem' from institution.institution i where i.id = p_institution), false)
$$;
COMMENT ON FUNCTION institution.keeps_own_data(uuid) IS
  'An on-premise bank: its client data is in its own database and only references to it are here.';

-- ── 1. The connector ─────────────────────────────────────────────────────────

CREATE TABLE institution.connector (
  id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  institution_id  uuid        NOT NULL REFERENCES institution.institution(id) ON DELETE RESTRICT,
  name            text        NOT NULL CHECK (char_length(btrim(name)) BETWEEN 1 AND 120),
  status          text        NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'active', 'replaced', 'stopped', 'rejected')),
  sign_key        text        NOT NULL UNIQUE CHECK (sign_key ~ '^[A-Za-z0-9+/]{43}=$'),
  seal_key        text        NOT NULL UNIQUE CHECK (seal_key ~ '^[A-Za-z0-9+/]{43}=$'),
  fingerprint     text        NOT NULL,
  requested_by    uuid        NOT NULL,
  approved_by     uuid,
  approved_at     timestamptz,
  ended_by        uuid,
  ended_at        timestamptz,
  rejection_note  text,
  version         text,
  database        text,
  last_seen_at    timestamptz,
  last_problem    text,
  last_problem_at timestamptz,
  warned_at       timestamptz,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT connector_approved CHECK (status NOT IN ('active', 'replaced') OR approved_at IS NOT NULL)
);
COMMENT ON TABLE institution.connector IS
  'The program an on-premise bank runs beside its own database. active: new data goes to it. replaced: it only collects what was sealed for it before.';
COMMENT ON COLUMN institution.connector.sign_key IS 'Ed25519 public key, base64. Every call the connector makes is signed with the private one, which never leaves the bank.';
COMMENT ON COLUMN institution.connector.seal_key IS 'X25519 public key, base64. What waits for the bank is sealed with it; only the connector can open it.';
COMMENT ON COLUMN institution.connector.fingerprint IS 'Of both keys. The connector shows the same one; the approver compares them.';
COMMENT ON COLUMN institution.connector.requested_by IS 'Identity subject of the administrator whose code it used. Opaque: identity service.';
COMMENT ON COLUMN institution.connector.approved_by IS 'Identity subject. Opaque: identity service.';
COMMENT ON COLUMN institution.connector.ended_by IS 'institution.member who stopped it.';
COMMENT ON COLUMN institution.connector.database IS 'What it said it runs on, for example Oracle 19.0.';
COMMENT ON COLUMN institution.connector.warned_at IS 'When the bank was told it is not reachable. NULL again once it is.';
CREATE INDEX connector_institution_id_fk_idx ON institution.connector (institution_id);
CREATE UNIQUE INDEX connector_one_active ON institution.connector (institution_id) WHERE status = 'active';
CREATE TRIGGER connector_touch BEFORE UPDATE ON institution.connector
  FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TABLE institution.connector_code (
  code_hash      text        PRIMARY KEY CHECK (code_hash ~ '^[0-9a-f]{64}$'),
  institution_id uuid        NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  created_by     uuid        NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  expires_at     timestamptz NOT NULL DEFAULT now() + interval '1 hour',
  used_at        timestamptz
);
COMMENT ON TABLE institution.connector_code IS
  'One-time codes that let a connector introduce itself for a bank. Only their SHA-256. Work for an hour, once. service-only.';
COMMENT ON COLUMN institution.connector_code.created_by IS 'Identity subject of the administrator who made it. Opaque: identity service.';
CREATE INDEX connector_code_institution_id_fk_idx ON institution.connector_code (institution_id);

-- ── 2. What waits for a connector ────────────────────────────────────────────

CREATE TABLE integration.connector_message (
  id             uuid        PRIMARY KEY,
  connector_id   uuid        NOT NULL REFERENCES institution.connector(id) ON DELETE RESTRICT,
  institution_id uuid        NOT NULL REFERENCES institution.institution(id) ON DELETE RESTRICT,
  about          text        NOT NULL CHECK (about IN ('client', 'document', 'deal', 'text', 'question')),
  reply_key      text,
  signatures     text[]      NOT NULL,
  size           integer     NOT NULL,
  status         text        NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'done', 'refused')),
  attempts       integer     NOT NULL DEFAULT 0,
  problem        text,
  next_try_at    timestamptz NOT NULL DEFAULT now(),
  created_at     timestamptz NOT NULL DEFAULT now(),
  ended_at       timestamptz,
  expires_at     timestamptz,
  CONSTRAINT connector_message_question CHECK ((about = 'question') = (reply_key IS NOT NULL)
                                               AND (reply_key IS NULL) = (expires_at IS NULL))
);
COMMENT ON TABLE integration.connector_message IS
  'Queue to the banks'' connectors. Something to keep stays until the bank has it in its database; a question ends in seconds. The content is in connector_part, sealed: Ficium cannot read it. service-only.';
COMMENT ON COLUMN integration.connector_message.reply_key IS 'A question: the one-time public key its answer is sealed with. The private one is only in the memory of the process that asked.';
COMMENT ON COLUMN integration.connector_message.signatures IS 'Ficium''s signature, one for each signing key in use. The connector does nothing without it.';
COMMENT ON COLUMN integration.connector_message.next_try_at IS 'Handed out from then on. Moved ahead while a connector works on it.';
CREATE INDEX connector_message_waiting_idx ON integration.connector_message (connector_id, (reply_key IS NULL), next_try_at) WHERE status = 'waiting';
CREATE INDEX connector_message_connector_id_fk_idx ON integration.connector_message (connector_id);
CREATE INDEX connector_message_institution_id_fk_idx ON integration.connector_message (institution_id, status);
CREATE INDEX connector_message_ended_idx ON integration.connector_message (ended_at) WHERE ended_at IS NOT NULL;
CREATE INDEX connector_message_expires_idx ON integration.connector_message (expires_at) WHERE expires_at IS NOT NULL;

CREATE TABLE integration.connector_part (
  message_id uuid    NOT NULL REFERENCES integration.connector_message(id) ON DELETE CASCADE,
  answer     boolean NOT NULL,
  seq        integer NOT NULL,
  body       bytea   NOT NULL,
  PRIMARY KEY (message_id, answer, seq)
);
-- Sealed bytes do not compress: do not try.
ALTER TABLE integration.connector_part ALTER COLUMN body SET STORAGE EXTERNAL;
COMMENT ON TABLE integration.connector_part IS
  'The sealed bytes of a message or of its answer, in pieces. Deleted as soon as the other side has them. service-only.';

-- The way into the queue, also for a bank's own session: it can queue for its own connector only. What it queues
-- does nothing unless Ficium signed it (the connector checks), so this opens no door to the bank's database.
CREATE FUNCTION institution.queue_for_connector(p_id uuid, p_connector uuid, p_about text, p_reply_key text,
                                                p_signatures text[], p_seconds double precision, p_size integer,
                                                p_first bytea) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare v_bank uuid;
begin
  select c.institution_id into v_bank from institution.connector c where c.id = p_connector and c.status = 'active';
  if v_bank is null or (current_setting('role') = 'authenticated'
                        and v_bank is distinct from institution.current_institution_id()) then
    raise exception 'ONPREM_NOT_CONNECTED';
  end if;
  insert into integration.connector_message (id, connector_id, institution_id, about, reply_key, signatures, size, expires_at)
  values (p_id, p_connector, v_bank, p_about, p_reply_key, p_signatures, p_size, now() + make_interval(secs => p_seconds));
  insert into integration.connector_part (message_id, answer, seq, body) values (p_id, false, 0, p_first);
end $$;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['institution.connector', 'institution.connector_code', 'integration.connector_message',
                           'integration.connector_part'] LOOP
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %s FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('REVOKE ALL ON %s FROM PUBLIC, anon, authenticated', t);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %s TO portal_service', t);
    EXECUTE format('GRANT SELECT ON %s TO ci_readonly', t);     -- its shape only: no policy, no rows (db/119)
  END LOOP;
END $$;
CREATE POLICY connector_select ON institution.connector FOR SELECT TO authenticated
  USING (institution_id = (SELECT institution.current_institution_id()));
GRANT SELECT ON institution.connector TO authenticated;

-- ── Enrolling, approving, stopping ───────────────────────────────────────────
-- Refusals start with INTEGRATION_REFUSED: and a sentence the API passes on (db/116).

CREATE FUNCTION institution.new_connector_code(p_hash text) RETURNS timestamptz
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; v timestamptz;
begin
  who := institution.integration_admin();
  if not institution.keeps_own_data(who.institution_id) then
    raise exception 'INTEGRATION_REFUSED: Your bank''s data is kept by Ficium. Ask Ficium to move your bank to on-premise first.';
  end if;
  delete from institution.connector_code where institution_id = who.institution_id and used_at is null;
  insert into institution.connector_code (code_hash, institution_id, created_by)
  values (p_hash, who.institution_id, auth.uid()) returning expires_at into v;
  perform institution.record_integration_event(who.member_id, who.member_role, who.institution_id, 'connector.code_made',
    'connector', null, 'Connection code');
  return v;
end $$;
COMMENT ON FUNCTION institution.new_connector_code(text) IS 'A new one-time code; an unused older one stops working.';

-- Called when a connector introduces itself. It runs as the administrator who made the code: that person asked.
CREATE FUNCTION institution.request_connector(p_code_hash text, p_name text, p_sign_key text, p_seal_key text,
                                              p_fingerprint text, p_version text, p_database text) RETURNS jsonb
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; v_id uuid;
begin
  who := institution.integration_admin();
  update institution.connector_code set used_at = now()
   where code_hash = p_code_hash and institution_id = who.institution_id and created_by = auth.uid()
     and used_at is null and expires_at > now();
  if not found then
    raise exception 'INTEGRATION_REFUSED: This code is wrong, used, or more than an hour old. Make a new one in the portal.';
  end if;
  if not institution.keeps_own_data(who.institution_id) then
    raise exception 'INTEGRATION_REFUSED: This bank is not on-premise at Ficium.';
  end if;
  insert into institution.connector (institution_id, name, sign_key, seal_key, fingerprint, requested_by, version, database)
  values (who.institution_id, btrim(p_name), p_sign_key, p_seal_key, p_fingerprint, auth.uid(), p_version, p_database)
  returning id into v_id;
  return jsonb_build_object('id', v_id,
    'bank', (select i.name from institution.institution i where i.id = who.institution_id),
    'action_id', governance.submit('connector.approve', 'connector', v_id, jsonb_build_object('connector_id', v_id)));
end $$;

CREATE FUNCTION institution.apply_connector_approval(a governance.action) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare v_id uuid := (a.payload ->> 'connector_id')::uuid;
begin
  if not exists (select 1 from institution.connector where id = v_id and institution_id = a.institution_id and status = 'pending') then
    raise exception 'INTEGRATION_REFUSED: This was withdrawn or is no longer waiting. Reject the request.';
  end if;
  update institution.connector set status = 'replaced', ended_at = now()
   where institution_id = a.institution_id and status = 'active';
  update institution.connector
     set status = 'active', approved_at = now(),
         approved_by = (select m.auth_user_id from institution.member m where m.id = a.checker_id)
   where id = v_id;
end $$;

CREATE FUNCTION institution.close_connector_request() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
begin
  update institution.connector
     set status = 'rejected', ended_at = now(),
         rejection_note = case new.status when 'expired' then 'Nobody approved it in time.' else nullif(btrim(new.checker_note), '') end
   where id = (new.payload ->> 'connector_id')::uuid and institution_id = new.institution_id and status = 'pending';
  return null;
end $$;
CREATE TRIGGER connector_request_closed AFTER UPDATE OF status ON governance.action
  FOR EACH ROW WHEN (OLD.status = 'pending' AND NEW.status IN ('rejected', 'expired') AND NEW.category = 'connector.approve')
  EXECUTE FUNCTION institution.close_connector_request();

CREATE FUNCTION institution.stop_connector(p_connector uuid) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record; v_name text;
begin
  who := institution.integration_admin();
  update institution.connector set status = 'stopped', ended_at = now(), ended_by = who.member_id
   where id = p_connector and institution_id = who.institution_id and status in ('pending', 'active', 'replaced')
  returning name into v_name;
  if not found then raise exception 'INTEGRATION_REFUSED: This connector does not exist or is already stopped.'; end if;
  update governance.action set status = 'cancelled', updated_at = now()
   where institution_id = who.institution_id and category = 'connector.approve' and status = 'pending'
     and payload ->> 'connector_id' = p_connector::text;
  perform institution.record_integration_event(who.member_id, who.member_role, who.institution_id, 'connector.stopped',
    'connector', p_connector, v_name);
end $$;

INSERT INTO governance.four_eyes_catalog
  (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES ('connector.approve', 'Connect your own database', 'Setup › Developers', true, true,
        'The connector receives your clients'' data; a second person always compares its fingerprint.', 'inst:settings', 73)
ON CONFLICT (category) DO NOTHING;

SELECT pg_temp.patch('governance.submit(text,text,uuid,jsonb,text,text)'::regprocedure,
  $a$in ('api_key', 'webhook') and not v_ctx.is_admin$a$, $b$in ('api_key', 'webhook', 'connector') and not v_ctx.is_admin$b$);
SELECT pg_temp.patch('institution.approve_action(uuid,text)'::regprocedure,
  $a$in ('four_eyes', 'api_key', 'webhook', 'approval', 'workflow')$a$,
  $b$in ('four_eyes', 'api_key', 'webhook', 'connector', 'approval', 'workflow')$b$);
SELECT pg_temp.patch('governance.execute(uuid)'::regprocedure,
$a$  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then$a$,
$b$  elsif a.category = 'connector.approve' then
    perform institution.apply_connector_approval(a);

  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then$b$);
SELECT pg_temp.patch('governance.describe_change(text,uuid,jsonb)'::regprocedure,
  $a$when 'api_key.create', 'webhook.create', 'webhook.update' then$a$,
  $b$when 'api_key.create', 'webhook.create', 'webhook.update', 'connector.approve' then$b$);
SELECT pg_temp.patch('governance.describe_integration(text,uuid,jsonb)'::regprocedure,
$a$begin
  if p_category = 'api_key.create' then$a$,
$b$begin
  if p_category = 'connector.approve' then
    return (select jsonb_build_object('label', c.name, 'before', null, 'rows', jsonb_build_array(
        governance._row('Name', null, c.name),
        governance._row('Fingerprint', null, c.fingerprint),
        governance._row('Your database', null, coalesce(c.database, 'not said')))
        || coalesce((select jsonb_build_array(governance._row('Replaces', null, o.name || ' (' || o.fingerprint || ')'))
                       from institution.connector o where o.institution_id = p_institution and o.status = 'active'), '[]'::jsonb))
              from institution.connector c where c.id = (p ->> 'connector_id')::uuid and c.institution_id = p_institution);
  end if;
  if p_category = 'api_key.create' then$b$);

-- ── 3. References instead of data ────────────────────────────────────────────

ALTER TABLE marketplace.bid_acceptance      ADD COLUMN bank_record uuid;
ALTER TABLE marketplace.identity_disclosure ADD COLUMN bank_record uuid;
COMMENT ON COLUMN marketplace.bid_acceptance.bank_record IS
  'On-premise bank: the client''s row in the bank''s own database (ficium_client.id). The other columns here then hold references. NULL: the data is here.';
COMMENT ON COLUMN marketplace.identity_disclosure.bank_record IS 'As marketplace.bid_acceptance.bank_record.';

SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)'::regprocedure,
$a$      full_name, email, phone, address, date_of_birth, document_number)$a$,
$b$      full_name, email, phone, address, date_of_birth, document_number, bank_record)$b$);
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)'::regprocedure,
$a$      p_phase2 ->> 'document_number')
    on conflict$a$,
$b$      p_phase2 ->> 'document_number', (p_phase2 ->> 'bank_record')::uuid)
    on conflict$b$);
-- From here on the client is this bank's. What they had shown to every bank with their request goes too.
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)'::regprocedure,
$a$    on conflict (request_id) do nothing;
$a$,
$b$    on conflict (request_id) do nothing;

    if institution.keeps_own_data(v_inst_id) then
      delete from marketplace.request_client where request_id = p_request_id;
    end if;
$b$);
SELECT pg_temp.patch('integration.apply_identity_disclosed(jsonb)'::regprocedure,
$a$     date_of_birth, document_number, disclosed_at, event_id)$a$,
$b$     date_of_birth, document_number, disclosed_at, event_id, bank_record)$b$);
SELECT pg_temp.patch('integration.apply_identity_disclosed(jsonb)'::regprocedure,
$a$(d ->> 'disclosed_at')::timestamptz, p_env ->> 'id')$a$,
$b$(d ->> 'disclosed_at')::timestamptz, p_env ->> 'id', (ident ->> 'bank_record')::uuid)$b$);

CREATE FUNCTION institution.is_bank_reference(p text) RETURNS boolean
  LANGUAGE sql IMMUTABLE SET search_path TO ''
AS $$
  select p ~ '^\[\[bank:(client|text|document):[0-9a-f]{32}:[a-z_]{2,20}\]\]$' or p ~ '^onprem/[0-9a-f-]{36}/[A-Za-z0-9/_.-]+$'
$$;
COMMENT ON FUNCTION institution.is_bank_reference(text) IS
  'A reference to something in an on-premise bank''s own database (app/core/onprem/refs.py), not the thing itself.';

-- The last lock: code that forgets an on-premise bank fails here instead of storing its client's data.
-- Arguments: how to find the bank from the row, then what to check: a column, or column.key inside jsonb.
CREATE FUNCTION institution.only_references() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare
  r      jsonb := to_jsonb(new);
  v_bank uuid;
  v      jsonb;
  v_text text;
  i      int;
begin
  v_bank := case tg_argv[0]
    when 'institution_id'    then (r ->> 'institution_id')::uuid
    when 'pipeline_id'       then (select lp.institution_id from marketplace.loan_pipeline lp where lp.id = (r ->> 'pipeline_id')::uuid)
    when 'envelope_id'       then (select e.institution_id from institution.esign_envelope e where e.id = (r ->> 'envelope_id')::uuid)
    when 'stage_instance_id' then (select ai.institution_id from institution.approval_stage_instance si
                                     join institution.approval_instance ai on ai.id = si.instance_id
                                    where si.id = (r ->> 'stage_instance_id')::uuid) end;
  if not institution.keeps_own_data(v_bank) then return new; end if;
  for i in 1 .. tg_nargs - 1 loop
    v := r #> string_to_array(tg_argv[i], '.');
    for v_text in select x.value #>> '{}' from jsonb_array_elements(case jsonb_typeof(v) when 'array' then v else jsonb_build_array(v) end) x loop
      -- "Deal declined: <reason>" and "Credit approval rejected." are the database's own words.
      v_text := regexp_replace(btrim(v_text), '^Deal (declined|withdrawn): ', '');
      if v_text not in ('', 'Credit approval rejected.') and not institution.is_bank_reference(v_text) then
        raise exception 'ONPREM_PLAIN_DATA: %.%.% must be a reference: this bank keeps its own client data',
          tg_table_schema, tg_table_name, tg_argv[i];
      end if;
    end loop;
  end loop;
  return new;
end $$;

CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON marketplace.bid_acceptance FOR EACH ROW
  EXECUTE FUNCTION institution.only_references('institution_id', 'full_name', 'email', 'phone', 'address', 'date_of_birth', 'document_number');
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON marketplace.identity_disclosure FOR EACH ROW
  EXECUTE FUNCTION institution.only_references('institution_id', 'full_name', 'email', 'phone', 'address', 'date_of_birth', 'document_number');
-- Documents. The note of one that was sent back or waived goes to the client, so only the other kind is kept there.
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON marketplace.deal_document FOR EACH ROW
  EXECUTE FUNCTION institution.only_references('institution_id', 'file_name', 'storage_path');
CREATE TRIGGER only_references_note BEFORE INSERT OR UPDATE ON marketplace.deal_document FOR EACH ROW
  WHEN (NEW.status = 'verified') EXECUTE FUNCTION institution.only_references('institution_id', 'review_note');
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON integration.document_upload FOR EACH ROW
  EXECUTE FUNCTION institution.only_references('institution_id', 'file_name', 'storage_path');
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON institution.doc_generation FOR EACH ROW
  EXECUTE FUNCTION institution.only_references('institution_id', 'output_docx_path', 'output_pdf_path',
    'data_snapshot.borrower_full_name', 'data_snapshot.borrower_email', 'data_snapshot.borrower_phone',
    'data_snapshot.borrower_address', 'data_snapshot.borrower_date_of_birth', 'data_snapshot.borrower_document_number');
-- Signing. The bank's own signers are its staff, who have their accounts here.
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON institution.esign_envelope FOR EACH ROW
  EXECUTE FUNCTION institution.only_references('institution_id', 'document_path', 'sealed_path');
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON institution.esign_signer FOR EACH ROW
  WHEN (NEW.party = 'borrower') EXECUTE FUNCTION institution.only_references('envelope_id', 'display_name', 'email', 'decline_reason');
CREATE TRIGGER only_references BEFORE INSERT ON institution.esign_event FOR EACH ROW
  EXECUTE FUNCTION institution.only_references('envelope_id', 'detail.to', 'detail.reason');
-- What staff write about a client.
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON marketplace.loan_pipeline FOR EACH ROW
  WHEN (NEW.closed_reason IS NOT NULL) EXECUTE FUNCTION institution.only_references('institution_id', 'closed_reason');
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON marketplace.pipeline_stage_instance FOR EACH ROW
  WHEN (NEW.notes IS NOT NULL OR NEW.rejection_reason IS NOT NULL)
  EXECUTE FUNCTION institution.only_references('pipeline_id', 'notes', 'rejection_reason');
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON marketplace.credit_decision FOR EACH ROW
  EXECUTE FUNCTION institution.only_references('institution_id', 'reason', 'external_reference', 'conditions');
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON institution.doc_requirement FOR EACH ROW
  WHEN (NEW.credit_decision_id IS NOT NULL) EXECUTE FUNCTION institution.only_references('institution_id', 'name');
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON institution.approval_instance FOR EACH ROW
  EXECUTE FUNCTION institution.only_references('institution_id', 'withdraw_reason', 'entity_snapshot.borrower_name', 'entity_snapshot.maker_notes');
CREATE TRIGGER only_references BEFORE INSERT ON institution.approval_action FOR EACH ROW
  WHEN (NEW.comment IS NOT NULL) EXECUTE FUNCTION institution.only_references('stage_instance_id', 'comment');
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON marketplace.deal_task FOR EACH ROW
  EXECUTE FUNCTION institution.only_references('institution_id', 'what', 'answer');
CREATE TRIGGER only_references BEFORE INSERT OR UPDATE ON marketplace.loan_booking FOR EACH ROW
  EXECUTE FUNCTION institution.only_references('institution_id', 'core_reference', 'notes', 'closure_reason');

-- No connector, no bids.
CREATE FUNCTION marketplace.guard_bid_connector() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
begin
  if institution.keeps_own_data(new.institution_id) and not exists (
       select 1 from institution.connector c where c.institution_id = new.institution_id and c.status = 'active') then
    raise exception 'BID_REFUSED: Your bank''s database is not connected yet. An administrator does this under Setup, On-premise.';
  end if;
  return new;
end $$;
CREATE TRIGGER trg_guard_bid_connector BEFORE INSERT ON marketplace.bid
  FOR EACH ROW EXECUTE FUNCTION marketplace.guard_bid_connector();

-- Where a bank's data is kept cannot change under data that is already there.
CREATE FUNCTION institution.client_records(p_institution uuid) RETURNS integer
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
  select ((select count(*) from marketplace.bid_acceptance x where x.institution_id = p_institution)
        + (select count(*) from marketplace.identity_disclosure x where x.institution_id = p_institution)
        + (select count(*) from marketplace.deal_document x where x.institution_id = p_institution and x.storage_path is not null)
        + (select count(*) from institution.esign_envelope x where x.institution_id = p_institution))::int
$$;
COMMENT ON FUNCTION institution.client_records(uuid) IS 'How many records of clients this bank has: here, or as references.';

-- Until now this was only a label. A bank that has it while its clients are here is a SaaS bank.
UPDATE institution.institution SET deployment_model = 'saas'
 WHERE deployment_model = 'on_prem' AND institution.client_records(id) > 0;

CREATE FUNCTION institution.guard_deployment_model() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
begin
  if (old.deployment_model = 'on_prem') <> (new.deployment_model = 'on_prem') and institution.client_records(new.id) > 0 then
    raise exception 'ONPREM_HAS_RECORDS: this bank already has % client records', institution.client_records(new.id);
  end if;
  return new;
end $$;
CREATE TRIGGER guard_deployment_model BEFORE UPDATE OF deployment_model ON institution.institution
  FOR EACH ROW EXECUTE FUNCTION institution.guard_deployment_model();

-- ── Who may call what ────────────────────────────────────────────────────────

REVOKE EXECUTE ON FUNCTION
  institution.keeps_own_data(uuid), institution.new_connector_code(text),
  institution.request_connector(text, text, text, text, text, text, text), institution.apply_connector_approval(governance.action),
  institution.close_connector_request(), institution.stop_connector(uuid), institution.is_bank_reference(text),
  institution.only_references(), marketplace.guard_bid_connector(), institution.client_records(uuid),
  institution.guard_deployment_model(),
  institution.queue_for_connector(uuid, uuid, text, text, text[], double precision, integer, bytea)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION institution.new_connector_code(text), institution.stop_connector(uuid),
  institution.request_connector(text, text, text, text, text, text, text) TO authenticated;
GRANT EXECUTE ON FUNCTION institution.queue_for_connector(uuid, uuid, text, text, text[], double precision, integer, bytea)
  TO authenticated, portal_service;
GRANT EXECUTE ON FUNCTION institution.keeps_own_data(uuid), institution.client_records(uuid) TO portal_service;

-- ── Self-test ────────────────────────────────────────────────────────────────

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['institution.connector', 'institution.connector_code', 'integration.connector_message',
                           'integration.connector_part'] LOOP
    IF has_table_privilege('authenticated', t, 'INSERT, UPDATE, DELETE') OR has_table_privilege('anon', t, 'SELECT') THEN
      RAISE EXCEPTION '130 self-test: % is open to bank sessions or to anybody', t;
    END IF;
  END LOOP;
  IF has_table_privilege('authenticated', 'institution.connector_code', 'SELECT')
     OR has_table_privilege('authenticated', 'integration.connector_message', 'SELECT')
     OR has_function_privilege('authenticated', 'institution.apply_connector_approval(governance.action)', 'EXECUTE') THEN
    RAISE EXCEPTION '130 self-test: reachable by the wrong role';
  END IF;
  IF NOT institution.is_bank_reference('[[bank:client:' || repeat('0a', 16) || ':full_name]]')
     OR institution.is_bank_reference('Ann [[bank:client:' || repeat('0a', 16) || ':full_name]]')
     OR institution.is_bank_reference('Ann') OR institution.is_bank_reference('deals/x.pdf')
     OR NOT institution.is_bank_reference('onprem/3f8a1b2c-5d4e-4f60-9a71-0b2c3d4e5f60/deals/x/y.pdf') THEN
    RAISE EXCEPTION '130 self-test: references are not told from data';
  END IF;
END $$;
