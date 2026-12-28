-- Undo 144. The bank's choices about slow clients, the clients' time on each step and the replies to questions are lost.
-- First bring the API back to the version before it. Open questions become ordinary tasks.
DO $do$
DECLARE e record; d text;
BEGIN
  FOR e IN SELECT * FROM (VALUES
    ('governance.execute(uuid)', E'  elsif a.category = ''benefit.delete'' then\n',
     E'  elsif a.category = ''deals.client_wait'' then\n    if institution.client_wait_problem(a.payload) is not null then raise exception ''CLIENT_WAIT_REFUSED: %'', institution.client_wait_problem(a.payload); end if;\n    update institution.institution set client_wait = a.payload, updated_at = now() where id = a.institution_id;\n\n  elsif a.category = ''benefit.delete'' then\n'),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''sla.client_contact'' then\n',
     E'  when ''deals.client_wait'' then\n    v_before := governance.describe_client_wait(p_institution, p);\n    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := v_before -> ''before'';\n\n  when ''sla.client_contact'' then\n'),
    ('marketplace.run_steps()', 's.sla_due_at < now() AND s.late_told_at IS NULL AS late', 'marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused) < now() AND s.late_told_at IS NULL AS late')
  ) x(fn, was, becomes) LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF (length(d) - length(replace(d, e.becomes, ''))) / length(e.becomes) <> 1 THEN RAISE EXCEPTION '144 rollback: change not found once in %', e.fn; END IF;
    EXECUTE replace(d, e.becomes, e.was);
  END LOOP;
END $do$;
DROP TRIGGER on_deal_paper ON marketplace.deal_document;
DROP TRIGGER step_clock_new ON marketplace.pipeline_stage_instance;
DROP TRIGGER step_clock ON marketplace.pipeline_stage_instance;
-- Deadlines that stopped keep the time they had left.
UPDATE marketplace.pipeline_stage_instance SET sla_due_at = marketplace.due_now(sla_due_at, client_since, client_paused) WHERE client_since IS NOT NULL;
DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('marketplace.due_now', 'marketplace.client_papers', 'marketplace.look_at_client', 'marketplace.step_contacts', 'marketplace.tell_contacts', 'marketplace.on_deal_paper', 'marketplace.step_clock_new', 'marketplace.step_clock', 'marketplace.remind_client', 'marketplace.run_client_waits', 'marketplace.step_waiting', 'institution.client_wait_problem', 'institution.client_wait_words', 'governance.describe_client_wait') LOOP
    EXECUTE format('DROP FUNCTION %s', f);
  END LOOP;
END $$;
DELETE FROM governance.four_eyes_policy WHERE category = 'deals.client_wait';
DELETE FROM governance.four_eyes_bank_lock WHERE category = 'deals.client_wait';
DELETE FROM governance.four_eyes_catalog WHERE category = 'deals.client_wait';
DROP TABLE marketplace.deal_task_message;
ALTER TABLE marketplace.deal_task DROP CONSTRAINT deal_task_turn, DROP COLUMN question, DROP COLUMN turn;
DELETE FROM marketplace.step_event WHERE what IN ('with_client', 'from_client', 'reminded');
ALTER TABLE marketplace.step_event DROP CONSTRAINT step_event_what_check;
ALTER TABLE marketplace.step_event ADD CONSTRAINT step_event_what_check CHECK (what IN ('started', 'given', 'taken', 'put_back', 'submitted', 'refused', 'done', 'sent_back', 'reopened', 'skipped', 'late'));
DROP TRIGGER portal_notifications_step_email ON public.portal_notifications;
CREATE TRIGGER portal_notifications_step_email AFTER INSERT ON public.portal_notifications FOR EACH ROW
  WHEN (NEW.member_id IS NOT NULL AND NEW.kind IN ('step_given', 'step_to_check', 'step_back', 'step_late')) EXECUTE FUNCTION public.queue_step_email();
DELETE FROM public.portal_email WHERE alert IN ('client_done', 'client_slow');
ALTER TABLE public.portal_email DROP CONSTRAINT portal_email_alert_check;
ALTER TABLE public.portal_email ADD CONSTRAINT portal_email_alert_check CHECK (alert IN (
  'accepted', 'answer_due', 'answer_late', 'client_update', 'new_request', 'new_requests', 'step_given', 'step_to_check', 'step_back', 'step_late'));
DELETE FROM public.portal_notifications WHERE kind IN ('client_paper', 'client_done', 'client_slow', 'task_reply');
ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind IN (
  'bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced', 'pipeline_approved', 'approval_needed',
  'compliance_expiring', 'system', 'deal_booked', 'deal_closed', 'booking_closed', 'client_message', 'task_assigned', 'task_done',
  'task_late', 'answer_due', 'client_update', 'request_given', 'request_late', 'step_given', 'step_to_check', 'step_back', 'step_late'));
ALTER TABLE marketplace.pipeline_stage_instance DROP COLUMN client_since, DROP COLUMN client_paused, DROP COLUMN client_time, DROP COLUMN client_told_at,
  DROP COLUMN client_reminded_at, DROP COLUMN client_reminders;
ALTER TABLE institution.institution DROP COLUMN client_wait;
DELETE FROM ops.schema_migration WHERE filename = '144_waiting_for.sql';
