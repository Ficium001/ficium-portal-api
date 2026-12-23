-- Rollback for 112: chat as it was before (any request, no waiting list, no notification).
-- Deploy the API that does not use my_chat_threads() first.
BEGIN;
DROP TRIGGER IF EXISTS bid_ended_stop_waiting ON marketplace.bid;
DROP TRIGGER IF EXISTS request_message_touch_thread ON marketplace.request_message;
DROP FUNCTION IF EXISTS marketplace.bid_ended_stop_waiting();
DROP FUNCTION IF EXISTS marketplace.request_message_touch_thread();
DROP FUNCTION IF EXISTS marketplace.my_chat_threads(boolean);
DROP TABLE IF EXISTS marketplace.chat_thread;
DROP FUNCTION IF EXISTS marketplace.chat_thread_clear_alert();

DROP INDEX IF EXISTS public.portal_notifications_client_message_unread_key;
DELETE FROM public.portal_notifications WHERE kind = 'client_message';
ALTER TABLE public.portal_notifications DROP CONSTRAINT IF EXISTS portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind = ANY (ARRAY[
  'bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced',
  'pipeline_approved', 'approval_needed', 'compliance_expiring', 'system', 'deal_booked',
  'deal_closed', 'booking_closed']));

DROP FUNCTION IF EXISTS marketplace.chat_thread_state(uuid, uuid);
CREATE FUNCTION marketplace.chat_thread_state(p_request_id uuid, p_institution_id uuid)
RETURNS TABLE (is_open boolean, is_winner boolean) LANGUAGE sql STABLE SECURITY DEFINER
SET search_path TO 'pg_catalog', 'marketplace' AS $$
  SELECT NOT EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = p_request_id AND b.status = 'accepted')
         OR EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = p_request_id AND b.status = 'accepted'
                      AND b.institution_id = p_institution_id),
         EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = p_request_id AND b.status = 'accepted'
                   AND b.institution_id = p_institution_id);
$$;
CREATE OR REPLACE FUNCTION marketplace.send_institution_message(
    p_request_id uuid, p_institution_id uuid, p_member_id uuid,
    p_template_code text, p_params jsonb, p_body text)
RETURNS marketplace.request_message LANGUAGE plpgsql SECURITY DEFINER
SET search_path TO 'pg_catalog', 'marketplace', 'integration' AS $$
DECLARE st record; m marketplace.request_message%ROWTYPE; r marketplace.request%ROWTYPE;
BEGIN
  SELECT * INTO r FROM marketplace.request WHERE id = p_request_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'CHAT_REQUEST_NOT_FOUND'; END IF;
  SELECT * INTO st FROM marketplace.chat_thread_state(p_request_id, p_institution_id);
  IF NOT st.is_open THEN RAISE EXCEPTION 'CHAT_CLOSED'; END IF;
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
CREATE OR REPLACE FUNCTION integration.apply_chat_message(p_env jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog', 'integration', 'marketplace' AS $$
DECLARE d jsonb := p_env -> 'data';
BEGIN
  IF d ->> 'sender_side' <> 'borrower' THEN RAISE EXCEPTION 'apply_chat_message: borrower messages only'; END IF;
  INSERT INTO marketplace.request_message (id, request_id, institution_id, sender_side, kind, template_code, params, body, created_at)
  VALUES ((d ->> 'message_id')::uuid, (d ->> 'request_id')::uuid, (d ->> 'institution_id')::uuid, 'borrower',
          CASE WHEN d ->> 'template_code' IS NULL THEN 'free' ELSE 'structured' END, d ->> 'template_code',
          coalesce(d -> 'params', '{}'::jsonb), d ->> 'body', (d ->> 'sent_at')::timestamptz)
  ON CONFLICT (id) DO NOTHING;
END $$;
REVOKE ALL ON FUNCTION marketplace.chat_thread_state(uuid, uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.chat_thread_state(uuid, uuid) TO portal_service;
COMMIT;
