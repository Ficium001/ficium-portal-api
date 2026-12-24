-- Undo 130. Only while no on-premise bank has clients: their data is in the bank's own database, and what is
-- here are references that nothing could read any more. Move such a bank's data first, or keep 130.
-- To only stop new connectors, unset CONNECTOR_SIGNING_KEY.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM institution.institution i WHERE i.deployment_model = 'on_prem' AND institution.client_records(i.id) > 0)
     OR EXISTS (SELECT 1 FROM integration.connector_message WHERE status <> 'done' AND reply_key IS NULL) THEN
    RAISE EXCEPTION 'An on-premise bank has clients, or something still waits for its connector.';
  END IF;
END $$;

DELETE FROM governance.action WHERE category = 'connector.approve';
DELETE FROM governance.four_eyes_catalog WHERE category = 'connector.approve';

DROP TRIGGER guard_deployment_model ON institution.institution;
DROP TRIGGER trg_guard_bid_connector ON marketplace.bid;
DROP TRIGGER only_references ON marketplace.bid_acceptance;
DROP TRIGGER only_references ON marketplace.identity_disclosure;
DROP TRIGGER only_references ON marketplace.deal_document;
DROP TRIGGER only_references_note ON marketplace.deal_document;
DROP TRIGGER only_references ON integration.document_upload;
DROP TRIGGER only_references ON institution.doc_generation;
DROP TRIGGER only_references ON institution.esign_envelope;
DROP TRIGGER only_references ON institution.esign_signer;
DROP TRIGGER only_references ON institution.esign_event;
DROP TRIGGER only_references ON marketplace.loan_pipeline;
DROP TRIGGER only_references ON marketplace.pipeline_stage_instance;
DROP TRIGGER only_references ON marketplace.credit_decision;
DROP TRIGGER only_references ON institution.doc_requirement;
DROP TRIGGER only_references ON institution.approval_instance;
DROP TRIGGER only_references ON institution.approval_action;
DROP TRIGGER only_references ON marketplace.deal_task;
DROP TRIGGER only_references ON marketplace.loan_booking;
DROP TRIGGER connector_request_closed ON governance.action;

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '130 rollback: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;


SELECT pg_temp.patch('integration.apply_identity_disclosed(jsonb)'::regprocedure,
$b$(d ->> 'disclosed_at')::timestamptz, p_env ->> 'id', (ident ->> 'bank_record')::uuid)$b$,
$a$(d ->> 'disclosed_at')::timestamptz, p_env ->> 'id')$a$);
SELECT pg_temp.patch('integration.apply_identity_disclosed(jsonb)'::regprocedure,
$b$     date_of_birth, document_number, disclosed_at, event_id, bank_record)$b$,
$a$     date_of_birth, document_number, disclosed_at, event_id)$a$);
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)'::regprocedure,
$b$    on conflict (request_id) do nothing;

    if institution.keeps_own_data(v_inst_id) then
      delete from marketplace.request_client where request_id = p_request_id;
    end if;
$b$,
$a$    on conflict (request_id) do nothing;
$a$);
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)'::regprocedure,
$b$      p_phase2 ->> 'document_number', (p_phase2 ->> 'bank_record')::uuid)
    on conflict$b$,
$a$      p_phase2 ->> 'document_number')
    on conflict$a$);
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)'::regprocedure,
$b$      full_name, email, phone, address, date_of_birth, document_number, bank_record)$b$,
$a$      full_name, email, phone, address, date_of_birth, document_number)$a$);
SELECT pg_temp.patch('governance.describe_integration(text,uuid,jsonb)'::regprocedure,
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
  if p_category = 'api_key.create' then$b$,
$a$begin
  if p_category = 'api_key.create' then$a$);
SELECT pg_temp.patch('governance.describe_change(text,uuid,jsonb)'::regprocedure,
$b$when 'api_key.create', 'webhook.create', 'webhook.update', 'connector.approve' then$b$,
$a$when 'api_key.create', 'webhook.create', 'webhook.update' then$a$);
SELECT pg_temp.patch('governance.execute(uuid)'::regprocedure,
$b$  elsif a.category = 'connector.approve' then
    perform institution.apply_connector_approval(a);

  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then$b$,
$a$  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then$a$);
SELECT pg_temp.patch('institution.approve_action(uuid,text)'::regprocedure,
$b$in ('four_eyes', 'api_key', 'webhook', 'connector', 'approval', 'workflow')$b$,
$a$in ('four_eyes', 'api_key', 'webhook', 'approval', 'workflow')$a$);
SELECT pg_temp.patch('governance.submit(text,text,uuid,jsonb,text,text)'::regprocedure,
$b$in ('api_key', 'webhook', 'connector') and not v_ctx.is_admin$b$,
$a$in ('api_key', 'webhook') and not v_ctx.is_admin$a$);

DROP FUNCTION institution.guard_deployment_model(), marketplace.guard_bid_connector(), institution.only_references(),
  institution.client_records(uuid), institution.is_bank_reference(text), institution.close_connector_request(),
  institution.apply_connector_approval(governance.action), institution.stop_connector(uuid),
  institution.request_connector(text, text, text, text, text, text, text), institution.new_connector_code(text),
  institution.queue_for_connector(uuid, uuid, text, text, text[], double precision, integer, bytea),
  institution.keeps_own_data(uuid);
ALTER TABLE marketplace.bid_acceptance DROP COLUMN bank_record;
ALTER TABLE marketplace.identity_disclosure DROP COLUMN bank_record;
DROP TABLE integration.connector_part, integration.connector_message, institution.connector_code, institution.connector;
