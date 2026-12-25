-- =============================================================================
-- 135 — Emails to bank staff about clients (KJ, 25 Dec 2026).
--
-- Until now a bank heard of an accepted offer only by opening the portal, while the client waits for an
-- answer by a date.
--
--  * An accepted offer, an answer that is due or late, and what the client says afterwards are emailed at
--    once to the person who made the offer and to the bank's main administrator. Not optional.
--  * New requests: each person chooses at once, once a day (8:00 on working days) or not at all. Until they
--    choose, the main administrator gets the daily one and nobody else gets any.
--  * An email holds no client detail, rate or amount: those stay in the portal.
--  * Rows are sent by the API's background loop (app/core/bank_emails.py), and tried again when that fails.
-- =============================================================================

ALTER TABLE institution.member
  ADD COLUMN new_request_emails text CHECK (new_request_emails IN ('at_once', 'daily', 'off'));
COMMENT ON COLUMN institution.member.new_request_emails IS
  'Emails about new requests: at_once, daily or off. Null: not chosen, so daily for the main administrator and off for others.';

CREATE TABLE public.portal_email (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  institution_id uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  member_id      uuid NOT NULL REFERENCES institution.member(id) ON DELETE CASCADE,
  alert          text NOT NULL CHECK (alert IN ('accepted', 'answer_due', 'answer_late', 'client_update', 'new_request', 'new_requests')),
  ref            text NOT NULL,          -- what it is about: one email per person, alert and ref
  bid_id         uuid,
  product        text,
  how_many       integer,
  state          text NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting', 'sending', 'sent', 'failed')),
  attempts       smallint NOT NULL DEFAULT 0,
  due_at         timestamptz NOT NULL DEFAULT now(),
  created_at     timestamptz NOT NULL DEFAULT now(),
  done_at        timestamptz,
  UNIQUE (member_id, alert, ref)
);
CREATE INDEX portal_email_due_idx ON public.portal_email (due_at) WHERE state IN ('waiting', 'sending');
CREATE INDEX portal_email_institution_idx ON public.portal_email (institution_id);
COMMENT ON COLUMN public.portal_email.bid_id IS 'The offer it links to. No foreign key: an email already sent outlives it.';
COMMENT ON TABLE public.portal_email IS 'Emails to bank staff, waiting or sent. No client detail is ever stored here.';
ALTER TABLE public.portal_email ENABLE ROW LEVEL SECURITY;

-- What the bank is told in the portal about an offer of its own is emailed too.
CREATE FUNCTION public.queue_offer_email() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
  v_bid   uuid := (NEW.metadata ->> 'bid_id')::uuid;
  v_alert text := CASE NEW.kind WHEN 'bid_accepted' THEN 'accepted' WHEN 'client_update' THEN 'client_update'
                    ELSE CASE WHEN (NEW.metadata ->> 'late')::boolean THEN 'answer_late' ELSE 'answer_due' END END;
BEGIN
  INSERT INTO public.portal_email (institution_id, member_id, alert, ref, bid_id, product)
  SELECT NEW.institution_id, m.id, v_alert, CASE WHEN v_alert = 'client_update' THEN NEW.id ELSE v_bid END::text, v_bid, p.label
    FROM marketplace.bid b
    JOIN marketplace.request r ON r.id = b.request_id
    JOIN catalog.product p ON p.id = r.product_id
    JOIN institution.member m ON m.institution_id = b.institution_id AND m.active AND m.deactivated_at IS NULL
                             AND (m.is_primary_admin OR b.submitted_by IN (m.id, m.auth_user_id))
   WHERE b.id = v_bid AND b.institution_id = NEW.institution_id
  ON CONFLICT DO NOTHING;
  RETURN NEW;
EXCEPTION WHEN OTHERS THEN
  RAISE WARNING 'offer email not queued: %', SQLERRM;  -- an email never stops an acceptance
  RETURN NEW;
END $$;
CREATE TRIGGER portal_notifications_email AFTER INSERT ON public.portal_notifications
  FOR EACH ROW WHEN (NEW.kind IN ('bid_accepted', 'answer_due', 'client_update')) EXECUTE FUNCTION public.queue_offer_email();

-- New requests a bank may bid on: at once for those who asked, and one line a day for the others.
CREATE FUNCTION marketplace.queue_request_emails(p_now timestamptz DEFAULT now()) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE n integer; m integer;
BEGIN
  INSERT INTO public.portal_email (institution_id, member_id, alert, ref, product)
  SELECT i.id, p.id, 'new_request', r.id::text, c.label
    FROM institution.member p
    JOIN institution.institution i ON i.id = p.institution_id AND i.approved AND i.suspended_at IS NULL
    JOIN institution.product_config pc ON pc.institution_id = i.id AND pc.enabled
    JOIN marketplace.request r ON r.product_id = pc.product_id AND r.status = 'bidding' AND r.test_for IS NULL
                              AND r.created_at > p_now - interval '1 hour' AND r.bid_window_closes_at > p_now
    JOIN catalog.product c ON c.id = r.product_id
   WHERE p.new_request_emails = 'at_once' AND p.active AND p.deactivated_at IS NULL
  ON CONFLICT DO NOTHING;
  GET DIAGNOSTICS n = ROW_COUNT;

  INSERT INTO public.portal_email (institution_id, member_id, alert, ref, how_many)
  SELECT i.id, p.id, 'new_requests', l.today::date::text, x.n
    FROM institution.member p
    JOIN institution.institution i ON i.id = p.institution_id AND i.approved AND i.suspended_at IS NULL
    CROSS JOIN LATERAL (SELECT p_now AT TIME ZONE i.timezone AS today) l
    -- Since the last working day's email: on Monday that is Friday's.
    CROSS JOIN LATERAL (
      SELECT count(*)::int AS n FROM marketplace.request r JOIN institution.product_config pc
          ON pc.institution_id = i.id AND pc.enabled AND pc.product_id = r.product_id
       WHERE r.status = 'bidding' AND r.test_for IS NULL AND r.bid_window_closes_at > p_now
         AND r.created_at > ((l.today::date - CASE extract(isodow FROM l.today) WHEN 1 THEN 3 ELSE 1 END)::timestamp + interval '8 hours') AT TIME ZONE i.timezone
         AND NOT EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = r.id AND b.institution_id = i.id)) x
   WHERE coalesce(p.new_request_emails, CASE WHEN p.is_primary_admin THEN 'daily' ELSE 'off' END) = 'daily'
     AND p.active AND p.deactivated_at IS NULL AND x.n > 0
     AND extract(isodow FROM l.today) < 6 AND extract(hour FROM l.today) BETWEEN 8 AND 11
  ON CONFLICT DO NOTHING;
  GET DIAGNOSTICS m = ROW_COUNT;
  DELETE FROM public.portal_email WHERE done_at < now() - interval '90 days';
  RETURN n + m;
END $$;

/** Emails due now, ours for five minutes. */
CREATE FUNCTION public.claim_portal_emails(p_limit integer DEFAULT 50)
RETURNS TABLE (id uuid, alert text, email text, first_name text, portal_slug text, bid_id uuid, product text, how_many integer, answer_due_at timestamptz)
LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $$
  WITH due AS (
    SELECT e.id FROM public.portal_email e WHERE e.state IN ('waiting', 'sending') AND e.due_at <= now()
     ORDER BY e.due_at LIMIT p_limit FOR UPDATE SKIP LOCKED),
  mine AS (
    UPDATE public.portal_email e SET state = 'sending', attempts = e.attempts + 1, due_at = now() + interval '5 minutes'
      FROM due WHERE e.id = due.id RETURNING e.*)
  SELECT m.id, m.alert, p.email::text, nullif(split_part(btrim(coalesce(p.full_name, '')), ' ', 1), ''), i.portal_slug, m.bid_id, m.product, m.how_many, a.answer_due_at
    FROM mine m JOIN institution.member p ON p.id = m.member_id JOIN institution.institution i ON i.id = m.institution_id
    LEFT JOIN marketplace.bid_acceptance a ON a.bid_id = m.bid_id
$$;
CREATE FUNCTION public.finish_portal_email(p_id uuid, p_sent boolean) RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $$
  UPDATE public.portal_email
     SET state = CASE WHEN p_sent THEN 'sent' WHEN attempts >= 5 THEN 'failed' ELSE 'waiting' END,
         due_at = CASE WHEN p_sent THEN due_at ELSE now() + make_interval(mins => (power(4, attempts) / 2)::int) END,
         done_at = CASE WHEN p_sent OR attempts >= 5 THEN now() END
   WHERE id = p_id AND state = 'sending'
$$;
REVOKE ALL ON FUNCTION public.queue_offer_email(), marketplace.queue_request_emails(timestamptz), public.claim_portal_emails(integer), public.finish_portal_email(uuid, boolean) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.queue_request_emails(timestamptz), public.claim_portal_emails(integer), public.finish_portal_email(uuid, boolean) TO portal_service;
