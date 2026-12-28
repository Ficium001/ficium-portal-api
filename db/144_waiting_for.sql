-- 144 — What a step of a deal waits for: the client, or a colleague's answer.
--
-- WHY
--   A step that only misses the client's papers looked as if its owner held it up, and became late because of the client.
--   And a question to a colleague was one task with one answer: no conversation, and nothing on the deal said it was waiting.
--
-- WHAT
--   1. "With the client": a step under way, whose open required papers all have to come from the client. The time counts apart
--      (client_time), and the bank says whether its own deadline stops meanwhile.
--   2. institution.client_wait, the bank's choice (deals.client_wait, two people unless it switched that off):
--        {"pause": true, "tell_days": 3 | null, "remind_days": 4 | null, "remind_times": 2}
--      tell_days: whoever has the step hears that the client is slow. remind_days: the client is reminded by itself, every so many
--      days, at most remind_times. Reminders are chat messages from the bank, so the client gets the usual notice and email.
--   3. A question (deal_task.question) goes back and forth (deal_task_message) until who asked says it is answered. turn: whose move.
--
-- The API before this one runs on it as before.

ALTER TABLE institution.institution ADD COLUMN client_wait jsonb NOT NULL DEFAULT '{"pause": true, "tell_days": 3, "remind_days": null, "remind_times": 2}';
COMMENT ON COLUMN institution.institution.client_wait IS 'What happens while a deal waits for the client (db/144). Changed only through governance (deals.client_wait).';

ALTER TABLE marketplace.pipeline_stage_instance
  ADD COLUMN client_since timestamptz, ADD COLUMN client_paused boolean NOT NULL DEFAULT false, ADD COLUMN client_time interval NOT NULL DEFAULT '0',
  ADD COLUMN client_told_at timestamptz, ADD COLUMN client_reminded_at timestamptz, ADD COLUMN client_reminders smallint NOT NULL DEFAULT 0;
CREATE INDEX pipeline_stage_instance_client_idx ON marketplace.pipeline_stage_instance (client_since) WHERE client_since IS NOT NULL;
COMMENT ON COLUMN marketplace.pipeline_stage_instance.client_since IS 'With the client since then. Null: the bank''s move.';
COMMENT ON COLUMN marketplace.pipeline_stage_instance.client_paused IS 'Whether the deadline stops this time: the bank''s choice when it began.';
COMMENT ON COLUMN marketplace.pipeline_stage_instance.client_time IS 'Time it was with the client before, since the step started.';

ALTER TABLE marketplace.step_event DROP CONSTRAINT step_event_what_check;
ALTER TABLE marketplace.step_event ADD CONSTRAINT step_event_what_check CHECK (what IN ('started', 'given', 'taken', 'put_back', 'submitted', 'refused', 'done', 'sent_back',
  'reopened', 'skipped', 'late', 'with_client', 'from_client', 'reminded'));

ALTER TABLE marketplace.deal_task ADD COLUMN question boolean NOT NULL DEFAULT false, ADD COLUMN turn text CHECK (turn IN ('asked', 'asker')),
  ADD CONSTRAINT deal_task_turn CHECK (question = (turn IS NOT NULL));
COMMENT ON COLUMN marketplace.deal_task.turn IS 'Of a question: whose move it is, the person asked or the one who asked.';
CREATE TABLE marketplace.deal_task_message (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  task_id        uuid NOT NULL REFERENCES marketplace.deal_task(id) ON DELETE CASCADE,
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  by_member      uuid NOT NULL REFERENCES institution.member(id) ON DELETE RESTRICT,
  body           text NOT NULL CHECK (char_length(btrim(body)) BETWEEN 1 AND 1000),
  at             timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX deal_task_message_task_idx ON marketplace.deal_task_message (task_id, id);
CREATE INDEX deal_task_message_institution_idx ON marketplace.deal_task_message (institution_id);
CREATE INDEX deal_task_message_by_idx ON marketplace.deal_task_message (by_member);
COMMENT ON TABLE marketplace.deal_task_message IS 'The replies to a question about a deal. Staff only: the client never sees them.';
ALTER TABLE marketplace.deal_task_message ENABLE ROW LEVEL SECURITY;
ALTER TABLE marketplace.deal_task_message FORCE ROW LEVEL SECURITY;
GRANT SELECT ON marketplace.deal_task_message TO authenticated;
GRANT SELECT, INSERT ON marketplace.deal_task_message TO portal_service;
CREATE POLICY own_bank ON marketplace.deal_task_message FOR SELECT TO authenticated USING (institution_id = institution.current_institution_id());
CREATE POLICY section_wall ON marketplace.deal_task_message AS RESTRICTIVE FOR SELECT TO authenticated
  USING ((SELECT institution.no_section_walls()) OR EXISTS (SELECT 1 FROM marketplace.deal_task t WHERE t.id = task_id));

ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind IN (
  'bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced', 'pipeline_approved', 'approval_needed',
  'compliance_expiring', 'system', 'deal_booked', 'deal_closed', 'booking_closed', 'client_message', 'task_assigned', 'task_done',
  'task_late', 'answer_due', 'client_update', 'request_given', 'request_late', 'step_given', 'step_to_check', 'step_back', 'step_late',
  'client_paper', 'client_done', 'client_slow', 'task_reply'));
ALTER TABLE public.portal_email DROP CONSTRAINT portal_email_alert_check;
ALTER TABLE public.portal_email ADD CONSTRAINT portal_email_alert_check CHECK (alert IN (
  'accepted', 'answer_due', 'answer_late', 'client_update', 'new_request', 'new_requests', 'step_given', 'step_to_check', 'step_back', 'step_late',
  'client_done', 'client_slow'));
DROP TRIGGER portal_notifications_step_email ON public.portal_notifications;
CREATE TRIGGER portal_notifications_step_email AFTER INSERT ON public.portal_notifications FOR EACH ROW
  WHEN (NEW.member_id IS NOT NULL AND NEW.kind IN ('step_given', 'step_to_check', 'step_back', 'step_late', 'client_done', 'client_slow')) EXECUTE FUNCTION public.queue_step_email();

-- With the client ---------------------------------------------------------------------------
/** The deadline as it stands: while it is stopped it moves along with the clock. */
CREATE FUNCTION marketplace.due_now(p_due timestamptz, p_since timestamptz, p_paused boolean) RETURNS timestamptz
LANGUAGE sql STABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN p_paused AND p_since IS NOT NULL THEN p_due + (now() - p_since) ELSE p_due END
$$;
/** What the client still has to send before anybody at the bank can go on with this step, or null. */
CREATE FUNCTION marketplace.client_papers(p_stage uuid) RETURNS text[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT array_agg(r.name ORDER BY r.position, r.name)
    FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active'
    JOIN marketplace.deal_document dd ON dd.pipeline_id = s.pipeline_id
    JOIN institution.doc_requirement r ON r.id = dd.requirement_id AND r.stage_def_id = s.stage_def_id AND r.mandatory
   WHERE s.id = p_stage AND s.status = 'active' AND dd.status NOT IN ('verified', 'waived')
  HAVING bool_and(r.provided_by = 'borrower' AND dd.status IN ('required', 'rejected'))
$$;
/** Starts or stops the client's time on a step, if it changed hands. */
CREATE FUNCTION marketplace.look_at_client(p_stage uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE s record; v_theirs boolean := marketplace.client_papers(p_stage) IS NOT NULL;
BEGIN
  SELECT x.client_since, x.status, l.institution_id INTO s FROM marketplace.pipeline_stage_instance x JOIN marketplace.loan_pipeline l ON l.id = x.pipeline_id WHERE x.id = p_stage;
  IF NOT FOUND OR v_theirs = (s.client_since IS NOT NULL) THEN RETURN; END IF;
  IF v_theirs THEN
    UPDATE marketplace.pipeline_stage_instance x SET client_since = now(), client_told_at = NULL, client_reminded_at = NULL, client_reminders = 0,
           client_paused = (SELECT (i.client_wait ->> 'pause')::boolean FROM institution.institution i WHERE i.id = s.institution_id) WHERE x.id = p_stage AND x.client_since IS NULL;
    IF FOUND THEN PERFORM marketplace.step_note(p_stage, 'with_client', NULL, NULL, array_to_string(marketplace.client_papers(p_stage), ', ')); END IF;
  ELSE
    UPDATE marketplace.pipeline_stage_instance x SET client_since = NULL, client_time = x.client_time + (now() - x.client_since),
           sla_due_at = marketplace.due_now(x.sla_due_at, x.client_since, x.client_paused) WHERE x.id = p_stage AND x.client_since IS NOT NULL;
    IF FOUND AND s.status = 'active' THEN PERFORM marketplace.step_note(p_stage, 'from_client', NULL, NULL, NULL); END IF;
  END IF;
END $$;

/** Who at the bank hears about the client: who has the step, else the heads of its department, else who has the client. Null: everybody. */
CREATE FUNCTION marketplace.step_contacts(p_stage uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce(
      (SELECT jsonb_build_array(m.id) FROM institution.member m WHERE m.id = s.owner_id AND m.active),
      CASE WHEN s.status IN ('active', 'awaiting_approval') THEN institution.department_of(institution.live_departments(l.institution_id), s.department_key) -> 'heads' END,
      (SELECT jsonb_build_array(q.owner_id) FROM marketplace.request_section q JOIN institution.member m ON m.id = q.owner_id AND m.active WHERE q.request_id = l.request_id AND q.institution_id = l.institution_id),
      (SELECT jsonb_build_array(m.id) FROM marketplace.bid b JOIN institution.member m ON m.institution_id = l.institution_id AND b.submitted_by IN (m.id, m.auth_user_id) AND m.active WHERE b.id = l.bid_id LIMIT 1))
    FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id WHERE s.id = p_stage
$$;

/** The same as tell_step, and when it is nobody's (an automatic offer, no department) everybody who works on deals reads it. */
CREATE FUNCTION marketplace.tell_contacts(p_stage uuid, p_kind text, p_title text, p_more text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_who jsonb := marketplace.step_contacts(p_stage);
BEGIN
  IF v_who IS NOT NULL THEN PERFORM marketplace.tell_step(p_stage, v_who, p_kind, p_title, p_more); RETURN; END IF;
  INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
  SELECT l.institution_id, p_kind, p_title, p_more, '/deals/' || l.id, jsonb_build_object('pipeline_id', l.id, 'stage_id', p_stage)
    FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id WHERE s.id = p_stage;
END $$;

CREATE FUNCTION marketplace.on_deal_paper() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_stage uuid; r record; v_left integer;
BEGIN
  SELECT s.id, q.name, q.provided_by, q.mandatory INTO r FROM institution.doc_requirement q
    LEFT JOIN marketplace.pipeline_stage_instance s ON s.pipeline_id = NEW.pipeline_id AND s.stage_def_id = q.stage_def_id WHERE q.id = NEW.requirement_id;
  v_stage := r.id;
  IF v_stage IS NULL THEN SELECT l.current_stage_id INTO v_stage FROM marketplace.loan_pipeline l WHERE l.id = NEW.pipeline_id;
  ELSE PERFORM marketplace.look_at_client(v_stage); END IF;
  -- Sent by the client: nobody at the bank is named on it.
  IF v_stage IS NULL OR TG_OP = 'INSERT' OR NEW.status <> 'received' OR NEW.uploaded_by IS NOT NULL OR r.provided_by <> 'borrower' THEN RETURN NULL; END IF;
  SELECT count(*) INTO v_left FROM marketplace.deal_document dd JOIN institution.doc_requirement q ON q.id = dd.requirement_id
   WHERE dd.pipeline_id = NEW.pipeline_id AND q.mandatory AND q.provided_by = 'borrower' AND dd.status IN ('required', 'rejected')
     AND q.stage_def_id IS NOT DISTINCT FROM (SELECT x.stage_def_id FROM institution.doc_requirement x WHERE x.id = NEW.requirement_id);
  -- One unread notice per step, not one per paper.
  DELETE FROM public.portal_notifications n WHERE n.kind = 'client_paper' AND n.read_at IS NULL AND n.metadata ->> 'stage_id' = v_stage::text;
  PERFORM marketplace.tell_contacts(v_stage, CASE WHEN v_left = 0 THEN 'client_done' ELSE 'client_paper' END,
    CASE WHEN v_left = 0 THEN 'The client sent everything: check it' ELSE 'The client sent ' || r.name END, CASE WHEN v_left > 0 THEN 'Still to come: ' || v_left END);
  RETURN NULL;
END $$;
CREATE TRIGGER on_deal_paper AFTER INSERT OR UPDATE OF status ON marketplace.deal_document FOR EACH ROW EXECUTE FUNCTION marketplace.on_deal_paper();

/** A step that starts, or starts again, has spent no time with the client yet. */
CREATE FUNCTION marketplace.step_clock_new() RETURNS trigger
LANGUAGE plpgsql SET search_path TO '' AS $$
BEGIN
  NEW.client_since := NULL; NEW.client_time := '0'; NEW.client_told_at := NULL; NEW.client_reminded_at := NULL; NEW.client_reminders := 0;
  RETURN NEW;
END $$;
CREATE TRIGGER step_clock_new BEFORE UPDATE OF status ON marketplace.pipeline_stage_instance FOR EACH ROW
  WHEN (NEW.status = 'active' AND OLD.status IN ('pending', 'completed', 'skipped')) EXECUTE FUNCTION marketplace.step_clock_new();
CREATE FUNCTION marketplace.step_clock() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN PERFORM marketplace.look_at_client(NEW.id); RETURN NULL; END $$;
CREATE TRIGGER step_clock AFTER UPDATE OF status ON marketplace.pipeline_stage_instance FOR EACH ROW
  WHEN (OLD.status IS DISTINCT FROM NEW.status) EXECUTE FUNCTION marketplace.step_clock();

/** A message from the bank, in the chat, naming what is still to come. p_member null: by itself. */
CREATE FUNCTION marketplace.remind_client(p_stage uuid, p_member uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE s record; v_papers text[]; v_body text;
BEGIN
  SELECT x.*, l.request_id, l.institution_id, p.label AS product INTO s FROM marketplace.pipeline_stage_instance x JOIN marketplace.loan_pipeline l ON l.id = x.pipeline_id
    JOIN marketplace.request q ON q.id = l.request_id JOIN catalog.product p ON p.id = q.product_id WHERE x.id = p_stage FOR UPDATE OF x;
  IF NOT FOUND THEN RAISE EXCEPTION 'STEP_NOT_FOUND'; END IF;
  v_papers := marketplace.client_papers(p_stage);
  IF v_papers IS NULL THEN RAISE EXCEPTION 'STEP_REFUSED: This step is not waiting for the client.'; END IF;
  IF s.client_reminded_at > now() - interval '20 hours' THEN RAISE EXCEPTION 'STEP_REFUSED: The client was already reminded in the last day.'; END IF;
  v_body := left('To go on with your ' || lower(s.product) || ', we still need from you: ' || array_to_string(v_papers, ', '), 1900)
         || '. You can send ' || CASE WHEN cardinality(v_papers) = 1 THEN 'it' ELSE 'them' END || ' in the app, on the page of this request.';
  PERFORM marketplace.send_institution_message(s.request_id, s.institution_id, p_member, NULL, '{}', v_body);
  UPDATE marketplace.pipeline_stage_instance SET client_reminded_at = now(), client_reminders = client_reminders + 1 WHERE id = p_stage;
  PERFORM marketplace.step_note(p_stage, 'reminded', NULL, p_member, NULL);
END $$;

/** Every few minutes: put right what no trigger saw, tell the bank about a slow client, and remind clients where the bank wants it. */
CREATE FUNCTION marketplace.run_client_waits() RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE r record; told int := 0; reminded int := 0; fixed int := 0;
BEGIN
  IF NOT pg_try_advisory_xact_lock(hashtextextended('run_client_waits', 0)) THEN RETURN NULL; END IF;
  FOR r IN SELECT s.id FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active'
            WHERE s.status = 'active' AND (s.client_since IS NOT NULL) <> (marketplace.client_papers(s.id) IS NOT NULL) LIMIT 1000 LOOP
    PERFORM marketplace.look_at_client(r.id);
    fixed := fixed + 1;
  END LOOP;
  FOR r IN SELECT s.id, s.client_since, s.client_told_at, s.client_reminders, coalesce(s.client_reminded_at, s.client_since) AS last_at,
                  (i.client_wait ->> 'tell_days')::int AS tell, (i.client_wait ->> 'remind_days')::int AS remind, (i.client_wait ->> 'remind_times')::int AS times,
                  extract(hour FROM now() AT TIME ZONE i.timezone) BETWEEN 8 AND 17 AS daytime
             FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active' JOIN institution.institution i ON i.id = l.institution_id
            WHERE s.status = 'active' AND s.client_since IS NOT NULL ORDER BY s.client_since LIMIT 5000 FOR UPDATE OF s SKIP LOCKED LOOP
    IF r.tell IS NOT NULL AND r.client_told_at IS NULL AND r.client_since < now() - make_interval(days => r.tell) THEN
      UPDATE marketplace.pipeline_stage_instance SET client_told_at = now() WHERE id = r.id;
      PERFORM marketplace.tell_contacts(r.id, 'client_slow', 'The client is slow: ' || extract(day FROM now() - r.client_since) || CASE WHEN now() - r.client_since < interval '2 days' THEN ' day' ELSE ' days' END,
                                        'Not sent yet: ' || array_to_string(marketplace.client_papers(r.id), ', '));
      told := told + 1;
    END IF;
    IF r.remind IS NOT NULL AND r.daytime AND r.client_reminders < r.times AND r.last_at < now() - make_interval(days => r.remind) THEN
      BEGIN
        PERFORM marketplace.remind_client(r.id, NULL);
        reminded := reminded + 1;
      EXCEPTION WHEN OTHERS THEN  -- a closed chat must not stop the others; counted, so it is not tried for ever
        UPDATE marketplace.pipeline_stage_instance SET client_reminders = client_reminders + 1, client_reminded_at = now() WHERE id = r.id;
        RAISE WARNING 'client not reminded: %', SQLERRM;
      END;
    END IF;
  END LOOP;
  RETURN jsonb_build_object('slow', told, 'reminded', reminded, 'fixed', fixed);
END $$;

/** What a step waits for outside the hands of its owner, for the screens. */
CREATE FUNCTION marketplace.step_waiting(p_stage uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT nullif(jsonb_strip_nulls(jsonb_build_object(
    'client', CASE WHEN s.client_since IS NOT NULL THEN jsonb_build_object('since', s.client_since, 'papers', coalesce(marketplace.client_papers(s.id), '{}'),
                'paused', s.client_paused, 'reminded_at', s.client_reminded_at, 'reminders', s.client_reminders) END,
    'question', (SELECT jsonb_build_object('id', t.id, 'who', coalesce(nullif(btrim(m.full_name), ''), m.email), 'since', coalesce((SELECT max(x.at) FROM marketplace.deal_task_message x WHERE x.task_id = t.id), t.created_at))
                   FROM marketplace.deal_task t JOIN institution.member m ON m.id = t.assignee_id
                  WHERE t.pipeline_id = s.pipeline_id AND t.status = 'open' AND t.turn = 'asked'
                    AND (t.stage_id = s.id OR t.document_id IN (SELECT dd.id FROM marketplace.deal_document dd JOIN institution.doc_requirement r ON r.id = dd.requirement_id
                                                                 WHERE dd.pipeline_id = s.pipeline_id AND r.stage_def_id = s.stage_def_id))
                  ORDER BY t.created_at LIMIT 1))), '{}')
    FROM marketplace.pipeline_stage_instance s WHERE s.id = p_stage AND s.status IN ('active', 'awaiting_approval')
$$;

-- The bank's choice -----------------------------------------------------------------------------
CREATE FUNCTION institution.client_wait_problem(p jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN jsonb_typeof(p) IS DISTINCT FROM 'object' OR p - ARRAY['pause', 'tell_days', 'remind_days', 'remind_times'] <> '{}'
                OR NOT p ?& ARRAY['pause', 'tell_days', 'remind_days', 'remind_times'] OR jsonb_typeof(p -> 'pause') <> 'boolean' THEN 'Send every choice.'
              WHEN EXISTS (SELECT 1 FROM unnest(ARRAY['tell_days', 'remind_days']) k WHERE NOT (p -> k = 'null' OR (p ->> k) ~ '^([1-9]|[12][0-9]|30)$')) THEN 'Choose 1 to 30 days, or none.'
              WHEN NOT coalesce((p ->> 'remind_times') ~ '^[1-5]$', false) THEN 'Remind a client 1 to 5 times.' END
$$;
CREATE FUNCTION institution.client_wait_words(p jsonb, p_what integer) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE p_what
    WHEN 1 THEN CASE WHEN (p ->> 'pause')::boolean THEN 'Its deadline stops' ELSE 'Its deadline goes on' END
    WHEN 2 THEN coalesce('Whoever has the step is told after ' || (p ->> 'tell_days') || CASE p ->> 'tell_days' WHEN '1' THEN ' day' ELSE ' days' END, 'Nobody is told')
    ELSE coalesce('By itself every ' || (p ->> 'remind_days') || CASE p ->> 'remind_days' WHEN '1' THEN ' day' ELSE ' days' END || ', at most ' || (p ->> 'remind_times') || CASE p ->> 'remind_times' WHEN '1' THEN ' time' ELSE ' times' END, 'Only when someone at the bank does it') END
$$;
CREATE FUNCTION governance.describe_client_wait(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('label', 'Waiting for the client', 'before', i.client_wait, 'rows', (SELECT jsonb_agg(governance._row(x.label, x.was, x.now) ORDER BY x.n) FROM (
    SELECT k.n, k.label, institution.client_wait_words(i.client_wait, k.n) AS was, institution.client_wait_words(p, k.n) AS now
      FROM (VALUES (1, 'While a step waits for the client'), (2, 'When the client is slow'), (3, 'Reminding the client')) k(n, label)) x WHERE x.was IS DISTINCT FROM x.now))
    FROM institution.institution i WHERE i.id = p_institution
$$;
INSERT INTO governance.four_eyes_catalog (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES ('deals.client_wait', 'Change what happens while a deal waits for the client', 'Setup › Deal workflows', true, false, NULL, 'inst:pipeline', 48);

DO $mig$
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
    IF (length(d) - length(replace(d, e.was, ''))) / length(e.was) <> 1 THEN RAISE EXCEPTION '144: anchor not found once in %', e.fn; END IF;
    EXECUTE replace(d, e.was, e.becomes);
  END LOOP;
END $mig$;

DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('marketplace.due_now', 'marketplace.client_papers', 'marketplace.look_at_client', 'marketplace.step_contacts', 'marketplace.tell_contacts', 'marketplace.on_deal_paper',
              'marketplace.step_clock_new', 'marketplace.step_clock', 'marketplace.remind_client', 'marketplace.run_client_waits', 'marketplace.step_waiting', 'institution.client_wait_problem',
              'institution.client_wait_words', 'governance.describe_client_wait') LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION %s TO portal_service', f, f);
  END LOOP;
END $$;
-- The lists of deals read it as the person who asks.
GRANT EXECUTE ON FUNCTION marketplace.due_now(timestamptz, timestamptz, boolean) TO authenticated;

-- Steps under way now.
DO $$ DECLARE r record; BEGIN
  FOR r IN SELECT s.id FROM marketplace.pipeline_stage_instance s WHERE s.status = 'active' LOOP PERFORM marketplace.look_at_client(r.id); END LOOP;
END $$;
