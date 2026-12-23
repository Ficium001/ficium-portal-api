-- =============================================================================
-- 112 — Chat: the bank is told when a client writes, and writes only once it has an offer
--
-- What was wrong, and what this changes:
--
--   1. Nobody at the bank was told when a client's message arrived. Each thread now has one
--      row in marketplace.chat_thread: when it last moved, and since when the client has been
--      waiting. The portal counts waiting threads from it, and lists them. A waiting thread
--      also has one unread notification that counts up, so ten messages are not ten alerts,
--      and it is marked read when somebody replies.
--   2. A bank could write on any request, even without an offer. The client's app shows a
--      thread only for a bank that made an offer, so nobody ever saw those messages. A thread
--      is now open while the bank has a live offer, and stays open once that offer is accepted.
--      chat_thread_state() also says why a thread is closed, so the screens can.
--
-- Applied before the API that uses it: chat_thread_state() keeps its first two columns and
-- send_institution_message() its signature. Until that API is deployed, a bank writing without
-- an offer gets an error instead of a message nobody reads.
-- Independent of db/111 (either can be applied first).
-- =============================================================================

-- ── 1. When a thread is open ─────────────────────────────────────────────────

DROP FUNCTION marketplace.chat_thread_state(uuid, uuid);
CREATE FUNCTION marketplace.chat_thread_state(p_request_id uuid, p_institution_id uuid)
  RETURNS TABLE (is_open boolean, is_winner boolean, closed_reason text)
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
  SELECT s.won OR (s.live AND NOT s.taken),
         s.won,
         CASE WHEN s.won OR (s.live AND NOT s.taken) THEN NULL
              WHEN s.taken THEN 'other_accepted'   -- the client chose another bank
              WHEN s.offered THEN 'offer_ended'    -- withdrawn, expired or rejected
              ELSE 'no_offer' END                  -- nothing the client could have seen
    FROM (SELECT coalesce(bool_or(b.status = 'accepted' AND b.institution_id = p_institution_id), false)  AS won,
                 coalesce(bool_or(b.status = 'accepted' AND b.institution_id <> p_institution_id), false) AS taken,
                 coalesce(bool_or(b.status IN ('submitted', 'under_review') AND b.institution_id = p_institution_id), false) AS live,
                 coalesce(bool_or(b.status <> 'draft' AND b.institution_id = p_institution_id), false)    AS offered
            FROM marketplace.bid b
           WHERE b.request_id = p_request_id) s;
$$;
COMMENT ON FUNCTION marketplace.chat_thread_state(uuid, uuid) IS
  'Whether a bank may write on a request''s thread: while it has a live offer, and for good once that offer is accepted. closed_reason: other_accepted, offer_ended or no_offer; NULL when open.';

CREATE OR REPLACE FUNCTION marketplace.send_institution_message(
    p_request_id uuid, p_institution_id uuid, p_member_id uuid,
    p_template_code text, p_params jsonb, p_body text)
  RETURNS marketplace.request_message LANGUAGE plpgsql SECURITY DEFINER
  SET search_path TO 'pg_catalog', 'marketplace', 'integration'
AS $$
DECLARE st record; m marketplace.request_message%ROWTYPE; r marketplace.request%ROWTYPE;
BEGIN
  SELECT * INTO r FROM marketplace.request WHERE id = p_request_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'CHAT_REQUEST_NOT_FOUND'; END IF;
  SELECT * INTO st FROM marketplace.chat_thread_state(p_request_id, p_institution_id);
  IF NOT st.is_open THEN
    RAISE EXCEPTION '%', CASE st.closed_reason WHEN 'other_accepted' THEN 'CHAT_CLOSED'
                                               WHEN 'offer_ended'    THEN 'CHAT_OFFER_ENDED'
                                               ELSE 'CHAT_NO_OFFER' END;
  END IF;
  IF p_template_code IS NULL AND NOT st.is_winner THEN RAISE EXCEPTION 'CHAT_FREE_TEXT_NOT_ALLOWED'; END IF;
  INSERT INTO marketplace.request_message (id, request_id, institution_id, sender_side, kind, template_code, params, body, member_id)
  VALUES (gen_random_uuid(), p_request_id, p_institution_id, 'institution',
          CASE WHEN p_template_code IS NULL THEN 'free' ELSE 'structured' END, p_template_code,
          coalesce(p_params, '{}'::jsonb), p_body, p_member_id)
  RETURNING * INTO m;
  IF r.source = 'app' THEN
    PERFORM integration.enqueue('chat.message', p_request_id::text, jsonb_strip_nulls(jsonb_build_object(
      'message_id', m.id, 'request_id', m.request_id, 'institution_id', m.institution_id, 'sender_side', 'institution',
      'template_code', m.template_code, 'params', m.params, 'body', m.body, 'sent_at', m.created_at,
      'free_text_allowed', st.is_winner)), 'institution');
  END IF;
  RETURN m;
END $$;

-- ── 2. One row per thread: who is waiting ────────────────────────────────────

CREATE TABLE marketplace.chat_thread (
  request_id      uuid        NOT NULL REFERENCES marketplace.request (id) ON DELETE CASCADE,
  institution_id  uuid        NOT NULL REFERENCES institution.institution (id) ON DELETE RESTRICT,
  last_message_at timestamptz NOT NULL,
  waiting_since   timestamptz,
  PRIMARY KEY (request_id, institution_id)
);
COMMENT ON TABLE marketplace.chat_thread IS
  'Service-only. One row per chat thread (a request and a bank), kept by a trigger on request_message: when it last moved, and since when the client has waited for an answer.';
COMMENT ON COLUMN marketplace.chat_thread.waiting_since IS
  'Time of the client''s first unanswered message. NULL once the bank has replied, or can no longer reply because its offer ended.';
-- The bank's list, newest first, and its waiting threads: both read a few rows however many threads there are.
CREATE INDEX chat_thread_institution_recent_idx ON marketplace.chat_thread (institution_id, last_message_at DESC);
CREATE INDEX chat_thread_waiting_idx ON marketplace.chat_thread (institution_id, waiting_since) WHERE waiting_since IS NOT NULL;

ALTER TABLE marketplace.chat_thread ENABLE ROW LEVEL SECURITY;
ALTER TABLE marketplace.chat_thread FORCE  ROW LEVEL SECURITY;
CREATE POLICY chat_thread_service ON marketplace.chat_thread FOR ALL TO portal_service USING (true) WITH CHECK (true);
CREATE POLICY chat_thread_ci ON marketplace.chat_thread FOR SELECT TO ci_readonly USING (true);
REVOKE ALL ON marketplace.chat_thread FROM PUBLIC, anon, authenticated;
GRANT SELECT ON marketplace.chat_thread TO ci_readonly;
GRANT SELECT, INSERT, UPDATE, DELETE ON marketplace.chat_thread TO portal_service;

CREATE FUNCTION marketplace.request_message_touch_thread() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
DECLARE v_waits boolean := NEW.sender_side = 'borrower'
  AND (SELECT s.is_open FROM marketplace.chat_thread_state(NEW.request_id, NEW.institution_id) s);
BEGIN
  INSERT INTO marketplace.chat_thread AS t (request_id, institution_id, last_message_at, waiting_since)
  VALUES (NEW.request_id, NEW.institution_id, NEW.created_at, CASE WHEN v_waits THEN NEW.created_at END)
  ON CONFLICT (request_id, institution_id) DO UPDATE
     SET last_message_at = greatest(t.last_message_at, EXCLUDED.last_message_at),
         waiting_since   = CASE WHEN v_waits THEN coalesce(t.waiting_since, EXCLUDED.waiting_since) END;
  RETURN NULL;
END $$;
CREATE TRIGGER request_message_touch_thread AFTER INSERT ON marketplace.request_message
  FOR EACH ROW EXECUTE FUNCTION marketplace.request_message_touch_thread();

-- An offer that ended closes its thread, so nobody waits on it any more. This also keeps
-- chat_thread_waiting_idx down to threads somebody can act on.
CREATE FUNCTION marketplace.bid_ended_stop_waiting() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
BEGIN
  UPDATE marketplace.chat_thread t SET waiting_since = NULL
   WHERE t.request_id = NEW.request_id AND t.institution_id = NEW.institution_id AND t.waiting_since IS NOT NULL
     AND NOT (SELECT s.is_open FROM marketplace.chat_thread_state(t.request_id, t.institution_id) s);
  RETURN NULL;
END $$;
CREATE TRIGGER bid_ended_stop_waiting AFTER UPDATE OF status ON marketplace.bid
  FOR EACH ROW WHEN (NEW.status IN ('rejected', 'expired', 'withdrawn') AND OLD.status IS DISTINCT FROM NEW.status)
  EXECUTE FUNCTION marketplace.bid_ended_stop_waiting();

-- Threads that already exist.
INSERT INTO marketplace.chat_thread (request_id, institution_id, last_message_at, waiting_since)
SELECT l.request_id, l.institution_id, l.created_at,
       CASE WHEN l.sender_side = 'borrower' AND (SELECT s.is_open FROM marketplace.chat_thread_state(l.request_id, l.institution_id) s) THEN
         (SELECT min(m.created_at) FROM marketplace.request_message m
           WHERE m.request_id = l.request_id AND m.institution_id = l.institution_id AND m.sender_side = 'borrower'
             AND m.created_at > coalesce((SELECT max(x.created_at) FROM marketplace.request_message x
                                           WHERE x.request_id = l.request_id AND x.institution_id = l.institution_id
                                             AND x.sender_side = 'institution'), '-infinity')) END
  FROM (SELECT DISTINCT ON (request_id, institution_id) request_id, institution_id, created_at, sender_side
          FROM marketplace.request_message ORDER BY request_id, institution_id, created_at DESC, id DESC) l;

-- ── 3. The bank's conversations ──────────────────────────────────────────────

-- For the signed-in bank user (tenant session): their bank, their product scope. Waiting threads
-- first, longest wait first, then the most recent ones.
CREATE FUNCTION marketplace.my_chat_threads(p_waiting_only boolean DEFAULT false)
  RETURNS TABLE (request_id uuid, client_ref text, client_name text, product_label text, amount numeric, currency text,
                 last_message_at timestamptz, last_side text, last_body text, waiting_since timestamptz,
                 is_open boolean, is_winner boolean, closed_reason text)
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
  WITH me AS (SELECT ctx.institution_id, ctx.products FROM institution.current_member_ctx_v2() ctx),
  picked AS (
    (SELECT t.* FROM me JOIN marketplace.chat_thread t ON t.institution_id = me.institution_id
      WHERE t.waiting_since IS NOT NULL ORDER BY t.waiting_since LIMIT 200)
    UNION
    (SELECT t.* FROM me JOIN marketplace.chat_thread t ON t.institution_id = me.institution_id
      WHERE NOT p_waiting_only ORDER BY t.last_message_at DESC LIMIT 200)
  )
  SELECT t.request_id, r.consumer_ref, coalesce(a.full_name, d.full_name), p.label, r.amount, r.currency::text,
         t.last_message_at, l.sender_side, l.body, t.waiting_since, s.is_open, s.is_winner, s.closed_reason
    FROM me
    JOIN picked t ON true
    JOIN marketplace.request r ON r.id = t.request_id
    JOIN catalog.product p ON p.id = r.product_id
    CROSS JOIN LATERAL marketplace.chat_thread_state(t.request_id, t.institution_id) s
    CROSS JOIN LATERAL (SELECT m.sender_side, m.body FROM marketplace.request_message m
                         WHERE m.request_id = t.request_id AND m.institution_id = t.institution_id
                         ORDER BY m.created_at DESC, m.id DESC LIMIT 1) l
    LEFT JOIN marketplace.bid_acceptance a ON a.request_id = t.request_id AND a.institution_id = t.institution_id
    LEFT JOIN marketplace.identity_disclosure d ON d.request_id = t.request_id AND d.institution_id = t.institution_id
   WHERE me.products IS NULL OR cardinality(me.products) = 0 OR r.product_id = ANY (me.products)
   ORDER BY t.waiting_since NULLS LAST, t.last_message_at DESC;
$$;
COMMENT ON FUNCTION marketplace.my_chat_threads(boolean) IS
  'The signed-in bank user''s chat threads: threads waiting for the bank first, then the most recent. p_waiting_only: only the threads waiting for an answer.';

-- ── 4. Tell the bank ─────────────────────────────────────────────────────────

ALTER TABLE public.portal_notifications DROP CONSTRAINT IF EXISTS portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind = ANY (ARRAY[
  'bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced',
  'pipeline_approved', 'approval_needed', 'compliance_expiring', 'system', 'deal_booked',
  'deal_closed', 'booking_closed', 'client_message']));

-- At most one unread notification per thread; a further message updates it.
CREATE UNIQUE INDEX portal_notifications_client_message_unread_key
  ON public.portal_notifications (institution_id, (metadata ->> 'request_id'))
  WHERE kind = 'client_message' AND read_at IS NULL;

CREATE OR REPLACE FUNCTION integration.apply_chat_message(p_env jsonb) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog', 'integration', 'marketplace'
AS $$
DECLARE d jsonb := p_env -> 'data'; v_new uuid; r record;
BEGIN
  IF d ->> 'sender_side' <> 'borrower' THEN RAISE EXCEPTION 'apply_chat_message: borrower messages only'; END IF;
  INSERT INTO marketplace.request_message (id, request_id, institution_id, sender_side, kind, template_code, params, body, created_at)
  VALUES ((d ->> 'message_id')::uuid, (d ->> 'request_id')::uuid, (d ->> 'institution_id')::uuid, 'borrower',
          CASE WHEN d ->> 'template_code' IS NULL THEN 'free' ELSE 'structured' END, d ->> 'template_code',
          coalesce(d -> 'params', '{}'::jsonb), d ->> 'body', (d ->> 'sent_at')::timestamptz)
  ON CONFLICT (id) DO NOTHING
  RETURNING id INTO v_new;
  IF v_new IS NULL THEN RETURN; END IF;  -- already here: tell nobody twice
  -- Sent before the client's app knew the offer had ended: kept, but there is nothing to answer.
  PERFORM 1 FROM marketplace.chat_thread t
    WHERE t.request_id = (d ->> 'request_id')::uuid AND t.institution_id = (d ->> 'institution_id')::uuid
      AND t.waiting_since IS NOT NULL;
  IF NOT FOUND THEN RETURN; END IF;

  -- What it is about, never what it says: the message itself stays in the thread.
  SELECT coalesce('client ' || left(q.consumer_ref, 8), 'a client') AS who, p.label || ', ' || q.currency || ' ' || to_char(q.amount, 'FM999,999,999,999,990') AS about
    INTO r
    FROM marketplace.request q JOIN catalog.product p ON p.id = q.product_id
   WHERE q.id = (d ->> 'request_id')::uuid;
  INSERT INTO public.portal_notifications AS n (institution_id, kind, title, body, link, metadata)
  VALUES ((d ->> 'institution_id')::uuid, 'client_message', 'New message from ' || r.who, r.about,
          '/messages/' || (d ->> 'request_id'), jsonb_build_object('request_id', d ->> 'request_id', 'count', 1))
  ON CONFLICT (institution_id, (metadata ->> 'request_id')) WHERE kind = 'client_message' AND read_at IS NULL
  DO UPDATE SET title      = ((n.metadata ->> 'count')::int + 1) || ' new messages from ' || r.who,
                metadata   = n.metadata || jsonb_build_object('count', (n.metadata ->> 'count')::int + 1),
                created_at = now();
END $$;

-- Answered, or nothing left to answer: the thread's notification is done with.
CREATE FUNCTION marketplace.chat_thread_clear_alert() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
BEGIN
  UPDATE public.portal_notifications n SET read_at = now()
   WHERE n.institution_id = NEW.institution_id AND n.metadata ->> 'request_id' = NEW.request_id::text
     AND n.kind = 'client_message' AND n.read_at IS NULL;
  RETURN NULL;
END $$;
CREATE TRIGGER chat_thread_clear_alert AFTER UPDATE OF waiting_since ON marketplace.chat_thread
  FOR EACH ROW WHEN (OLD.waiting_since IS NOT NULL AND NEW.waiting_since IS NULL)
  EXECUTE FUNCTION marketplace.chat_thread_clear_alert();

-- ── 5. Who may call what ─────────────────────────────────────────────────────

REVOKE ALL ON FUNCTION marketplace.chat_thread_state(uuid, uuid), marketplace.my_chat_threads(boolean),
  marketplace.request_message_touch_thread(), marketplace.bid_ended_stop_waiting(),
  marketplace.chat_thread_clear_alert() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.chat_thread_state(uuid, uuid) TO portal_service;
GRANT EXECUTE ON FUNCTION marketplace.my_chat_threads(boolean) TO authenticated, portal_service;

DO $$
BEGIN
  IF has_function_privilege('anon', 'marketplace.my_chat_threads(boolean)', 'EXECUTE')
     OR has_function_privilege('anon', 'marketplace.chat_thread_state(uuid, uuid)', 'EXECUTE')
     OR has_function_privilege('authenticated', 'marketplace.chat_thread_state(uuid, uuid)', 'EXECUTE')
     OR has_function_privilege('authenticated', 'marketplace.send_institution_message(uuid, uuid, uuid, text, jsonb, text)', 'EXECUTE')
     OR has_function_privilege('authenticated', 'integration.apply_chat_message(jsonb)', 'EXECUTE') THEN
    RAISE EXCEPTION '112 self-test: a chat function is callable by the wrong role';
  END IF;
  IF has_table_privilege('authenticated', 'marketplace.chat_thread', 'SELECT') THEN
    RAISE EXCEPTION '112 self-test: bank sessions can read chat_thread directly';
  END IF;
  IF EXISTS (SELECT 1 FROM marketplace.request_message m WHERE NOT EXISTS (SELECT 1 FROM marketplace.chat_thread t
              WHERE t.request_id = m.request_id AND t.institution_id = m.institution_id)) THEN
    RAISE EXCEPTION '112 self-test: a thread with messages has no chat_thread row';
  END IF;
END $$;
