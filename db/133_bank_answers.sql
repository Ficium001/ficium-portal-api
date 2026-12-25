-- =============================================================================
-- 133 — After a client accepts an offer, the bank says yes or no by a date (KJ, 25 Dec 2026).
--
-- Until now an acceptance closed every other offer at once, and only a bank with the Deals module could
-- say no. A bank without it could not even be accepted: the contract wanted a deal id, and it has none.
--
--  * marketplace.bid_acceptance holds the answer and its due date: institution.answer_days working days,
--    5 unless Ficium sets another number for that bank.
--  * The client's other offers stay live, each until its own date, and close when the bank says yes.
--  * No: the request opens again, the bank's offer ends (closed_reason bank_declined), and the client's
--    details are erased here.
--  * With the Deals module the credit decision answers. The bank can also answer by hand.
--  * The client can say they changed their mind, did not sign, or whether the money arrived.
--
-- The app hears of the answer as contract event acceptance.answered (1.15.0): deploy the app first.
-- =============================================================================

ALTER TABLE institution.institution
  ADD COLUMN answer_days smallint NOT NULL DEFAULT 5 CHECK (answer_days BETWEEN 1 AND 30);
COMMENT ON COLUMN institution.institution.answer_days IS
  'Working days this bank has to say yes or no to a client who accepted its offer. Set by Ficium (portal admin site).';

ALTER TABLE marketplace.bid_acceptance
  ALTER COLUMN full_name DROP NOT NULL,
  ALTER COLUMN email     DROP NOT NULL,
  ADD COLUMN answer_due_at  timestamptz,
  ADD COLUMN reminded_at    timestamptz,
  ADD COLUMN late_at        timestamptz,
  ADD COLUMN answer         text CHECK (answer IN ('confirmed', 'declined', 'withdrawn')),
  ADD COLUMN answer_reason  text CHECK (answer_reason IN
    ('repayments_too_high', 'information_unconfirmed', 'repayment_history', 'client_unreachable', 'other')),
  ADD COLUMN answered_at    timestamptz,
  ADD COLUMN answered_by    uuid,
  ADD COLUMN released_at    timestamptz,
  ADD COLUMN money          text CHECK (money IN ('arrived', 'not_yet', 'different')),
  ADD COLUMN money_amount   numeric(20,6) CHECK (money_amount > 0),
  ADD COLUMN money_at       timestamptz,
  ADD CONSTRAINT bid_acceptance_answered CHECK ((answer IS NULL) = (answered_at IS NULL)),
  ADD CONSTRAINT bid_acceptance_released CHECK (released_at IS NULL OR
    (full_name IS NULL AND email IS NULL AND phone IS NULL AND address IS NULL AND date_of_birth IS NULL AND document_number IS NULL));
COMMENT ON COLUMN marketplace.bid_acceptance.answer IS
  'confirmed / declined: the bank. withdrawn: the client changed their mind or did not sign.';
COMMENT ON COLUMN marketplace.bid_acceptance.released_at IS
  'The bank no longer has this client: their details were erased from this row.';

-- Accepted under the old rule: the other offers are closed already, so nothing is left to answer.
UPDATE marketplace.bid_acceptance SET answer = 'confirmed', answered_at = revealed_at;

-- One acceptance at a time, not one for ever.
ALTER TABLE marketplace.bid_acceptance DROP CONSTRAINT uq_bid_acceptance_request;
CREATE UNIQUE INDEX uq_bid_acceptance_request ON marketplace.bid_acceptance (request_id) WHERE released_at IS NULL;
CREATE INDEX bid_acceptance_unanswered_idx ON marketplace.bid_acceptance (answer_due_at) WHERE answer IS NULL;

ALTER TABLE marketplace.bid DROP CONSTRAINT bid_closed_reason_check;
ALTER TABLE marketplace.bid ADD CONSTRAINT bid_closed_reason_check CHECK (closed_reason IN
  ('another_offer', 'withdrawn', 'lapsed', 'client_cancelled', 'no_decision', 'bank_declined', 'client_withdrew'));

ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind IN
  ('bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced', 'pipeline_approved',
   'approval_needed', 'compliance_expiring', 'system', 'deal_booked', 'deal_closed', 'booking_closed',
   'client_message', 'task_assigned', 'task_done', 'task_late', 'answer_due', 'client_update'));

-- The end of the p_days-th working day after p_from, in the bank's own market. Weekends only: public holidays are not known here.
CREATE FUNCTION marketplace.answer_due(p_from timestamptz, p_days integer, p_zone text DEFAULT 'Indian/Mauritius')
RETURNS timestamptz LANGUAGE sql STABLE SET search_path TO 'pg_catalog' AS $$
  SELECT ((d::date + 1)::timestamp - interval '1 second') AT TIME ZONE p_zone
    FROM generate_series((p_from AT TIME ZONE p_zone)::date + 1, (p_from AT TIME ZONE p_zone)::date + p_days * 2 + 7, interval '1 day') d
   WHERE extract(isodow FROM d) < 6
   ORDER BY d OFFSET p_days - 1 LIMIT 1
$$;

CREATE FUNCTION marketplace.answer_reason_text(p_reason text) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE p_reason
    WHEN 'repayments_too_high'     THEN 'Repayments too high for the income'
    WHEN 'information_unconfirmed' THEN 'We couldn''t confirm the information'
    WHEN 'repayment_history'       THEN 'Repayment history'
    WHEN 'client_unreachable'      THEN 'We couldn''t reach the client'
    ELSE 'Another reason' END
$$;

-- What an answer does. Every way to answer ends here: by hand, by API, by credit decision, by the client.
CREATE FUNCTION marketplace.settle_acceptance(p_bid uuid, p_answer text, p_reason text, p_actor uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE a marketplace.bid_acceptance%ROWTYPE; r marketplace.request%ROWTYPE; v_deal uuid;
BEGIN
  -- Request first, then the rest: the order accept_bid() locks in.
  SELECT q.* INTO r FROM marketplace.request q JOIN marketplace.bid b ON b.request_id = q.id WHERE b.id = p_bid FOR UPDATE OF q;
  SELECT * INTO a FROM marketplace.bid_acceptance x WHERE x.bid_id = p_bid AND x.released_at IS NULL FOR UPDATE;
  IF a.id IS NULL THEN RETURN false; END IF;
  -- Only the client can still leave after a yes: nothing is final until they sign.
  IF a.answer IS NOT NULL AND NOT (a.answer = 'confirmed' AND p_answer = 'withdrawn') THEN RETURN false; END IF;

  IF p_answer = 'confirmed' THEN
    UPDATE marketplace.bid_acceptance SET answer = 'confirmed', answered_at = now(), answered_by = p_actor WHERE id = a.id;
    UPDATE marketplace.bid
       SET status = 'rejected', rejection_reason = 'Another offer was accepted by the client', closed_reason = 'another_offer',
           rejected_at = now(), updated_at = now()
     WHERE request_id = a.request_id AND id <> p_bid AND status IN ('draft', 'submitted', 'under_review');
  ELSE
    UPDATE marketplace.bid_acceptance
       SET answer = p_answer, answer_reason = p_reason, answered_at = now(), answered_by = p_actor, released_at = now(),
           full_name = NULL, email = NULL, phone = NULL, address = NULL, date_of_birth = NULL, document_number = NULL
     WHERE id = a.id;
    UPDATE marketplace.bid
       SET status = 'rejected', rejected_at = now(), updated_at = now(),
           closed_reason = CASE p_answer WHEN 'declined' THEN 'bank_declined' ELSE 'client_withdrew' END,
           rejection_reason = CASE p_answer WHEN 'declined' THEN marketplace.answer_reason_text(p_reason) ELSE 'The client changed their mind' END
     WHERE id = p_bid;
    UPDATE marketplace.request
       SET status = CASE WHEN bid_window_closes_at > now() THEN 'bidding' ELSE 'closed' END,
           winning_bid_id = NULL, accepted_at = NULL, updated_at = now()
     WHERE id = a.request_id AND status = 'accepted' AND winning_bid_id = p_bid;
    -- Its deal, if it has one, ends with it. The deal's own trigger comes back here and finds the answer given.
    SELECT lp.id INTO v_deal FROM marketplace.loan_pipeline lp WHERE lp.bid_id = p_bid AND lp.status = 'active';
    IF v_deal IS NOT NULL THEN
      PERFORM marketplace.close_deal(v_deal, a.institution_id, CASE p_answer WHEN 'declined' THEN 'declined' ELSE 'withdrawn' END,
        CASE p_answer WHEN 'declined' THEN marketplace.answer_reason_text(p_reason) ELSE 'The client changed their mind' END, p_actor);
    END IF;
  END IF;

  IF p_answer <> 'withdrawn' AND r.source = 'app' THEN
    PERFORM integration.enqueue('acceptance.answered', p_bid::text, jsonb_strip_nulls(jsonb_build_object(
      'bid_id', p_bid, 'request_id', a.request_id, 'answer', p_answer, 'reason', p_reason, 'answered_at', now())), 'institution');
  END IF;
  RETURN true;
END $$;

-- The bank's own yes or no.
CREATE FUNCTION marketplace.answer_acceptance(p_bid uuid, p_institution uuid, p_answer text, p_reason text, p_actor uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE a marketplace.bid_acceptance%ROWTYPE;
BEGIN
  IF p_answer NOT IN ('confirmed', 'declined') OR (p_answer = 'declined') <> (p_reason IS NOT NULL) THEN
    RAISE EXCEPTION 'ANSWER_INVALID';
  END IF;
  PERFORM 1 FROM marketplace.request q JOIN marketplace.bid b ON b.request_id = q.id
    WHERE b.id = p_bid AND b.institution_id = p_institution FOR UPDATE OF q;
  SELECT * INTO a FROM marketplace.bid_acceptance x WHERE x.bid_id = p_bid AND x.institution_id = p_institution;
  IF a.id IS NULL THEN RAISE EXCEPTION 'ANSWER_NOT_FOUND'; END IF;
  IF a.answer IS NOT NULL THEN
    IF a.answer = p_answer AND a.answer_reason IS NOT DISTINCT FROM p_reason THEN RETURN to_jsonb(marketplace.acceptance_state(p_bid)); END IF;
    RAISE EXCEPTION 'ANSWER_GIVEN: %', a.answer;
  END IF;
  PERFORM marketplace.settle_acceptance(p_bid, p_answer, p_reason, p_actor);
  RETURN to_jsonb(marketplace.acceptance_state(p_bid));
END $$;

-- Where an acceptance stands. Nothing about the client in here.
CREATE FUNCTION marketplace.acceptance_state(p_bid uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('accepted_at', a.revealed_at, 'due_at', a.answer_due_at, 'answer', a.answer, 'reason', a.answer_reason,
           'reason_text', CASE WHEN a.answer = 'declined' THEN marketplace.answer_reason_text(a.answer_reason) END,
           'answered_at', a.answered_at, 'money', a.money, 'money_amount', a.money_amount, 'money_at', a.money_at)
    FROM marketplace.bid_acceptance a WHERE a.bid_id = p_bid
$$;

-- Banks that work the deal on Ficium answer through it.
CREATE FUNCTION marketplace.deal_answers_acceptance() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_bid uuid;
BEGIN
  IF TG_TABLE_NAME = 'credit_decision' THEN
    SELECT lp.bid_id INTO v_bid FROM marketplace.loan_pipeline lp WHERE lp.id = NEW.pipeline_id;
    PERFORM marketplace.settle_acceptance(v_bid, 'confirmed', NULL, NEW.recorded_by);
  ELSIF NEW.status = 'completed' THEN
    PERFORM marketplace.settle_acceptance(NEW.bid_id, 'confirmed', NULL, NULL);
  ELSE
    PERFORM marketplace.settle_acceptance(NEW.bid_id, 'declined', 'other', NEW.closed_by);
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER credit_decision_answers AFTER INSERT ON marketplace.credit_decision
  FOR EACH ROW WHEN (NEW.outcome IN ('approved', 'approved_with_conditions')) EXECUTE FUNCTION marketplace.deal_answers_acceptance();
CREATE TRIGGER deal_end_answers AFTER UPDATE OF status ON marketplace.loan_pipeline
  FOR EACH ROW WHEN (NEW.status IN ('completed', 'declined', 'withdrawn') AND OLD.status IS DISTINCT FROM NEW.status)
  EXECUTE FUNCTION marketplace.deal_answers_acceptance();

-- What the client says after accepting (contract event acceptance.client_update).
CREATE FUNCTION marketplace.client_update(p_bid uuid, p_request uuid, p_outcome text, p_amount numeric, p_at timestamptz)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE a marketplace.bid_acceptance%ROWTYPE; v_title text; v_body text;
BEGIN
  SELECT * INTO a FROM marketplace.bid_acceptance x WHERE x.bid_id = p_bid AND x.request_id = p_request;
  IF a.id IS NULL THEN RETURN 'unknown'; END IF;
  IF a.released_at IS NOT NULL THEN RETURN 'already_released'; END IF;
  IF p_outcome IN ('withdrawn', 'not_signed') THEN
    PERFORM marketplace.settle_acceptance(p_bid, 'withdrawn', NULL, NULL);
    v_title := CASE p_outcome WHEN 'withdrawn' THEN 'The client changed their mind' ELSE 'The client did not sign' END;
    v_body  := 'The offer is closed and the client''s details are no longer in your portal.';
  ELSE
    UPDATE marketplace.bid_acceptance
       SET money = CASE p_outcome WHEN 'money_arrived' THEN 'arrived' WHEN 'money_not_yet' THEN 'not_yet' ELSE 'different' END,
           money_amount = p_amount, money_at = p_at
     WHERE id = a.id;
    IF p_outcome = 'money_arrived' THEN RETURN 'stored'; END IF;
    v_title := CASE p_outcome WHEN 'money_not_yet' THEN 'Your client says the money hasn''t arrived' ELSE 'Your client received a different amount' END;
    v_body  := CASE p_outcome WHEN 'money_not_yet' THEN 'Tell them when to expect it.' ELSE 'Check it against the offer you made.' END;
  END IF;
  INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
  VALUES (a.institution_id, 'client_update', v_title, v_body, '/bids/' || p_bid,
          jsonb_build_object('bid_id', p_bid, 'request_id', p_request, 'outcome', p_outcome));
  RETURN 'stored';
END $$;

-- One reminder the day before the answer is due, one notice when it is late.
CREATE FUNCTION marketplace.remind_answers() RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE n integer;
BEGIN
  WITH due AS (
    UPDATE marketplace.bid_acceptance a
       SET reminded_at = coalesce(a.reminded_at, now()), late_at = CASE WHEN a.answer_due_at < now() THEN now() END
     WHERE a.answer IS NULL
       AND ((a.answer_due_at < now() AND a.late_at IS NULL)
         OR (a.answer_due_at BETWEEN now() AND now() + interval '24 hours' AND a.reminded_at IS NULL))
    RETURNING a.institution_id, a.bid_id, a.request_id, a.late_at IS NOT NULL AS late)
  INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
  SELECT d.institution_id, 'answer_due',
         CASE WHEN d.late THEN 'Your answer to a client is late' ELSE 'Answer your client by tomorrow' END,
         CASE WHEN d.late THEN 'The client has been told, and can take another offer.' ELSE 'Say whether you will lend. The client sees the date.' END,
         '/bids/' || d.bid_id, jsonb_build_object('bid_id', d.bid_id, 'request_id', d.request_id, 'late', d.late)
    FROM due d;
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END $$;

REVOKE ALL ON FUNCTION marketplace.answer_due(timestamptz, integer, text), marketplace.answer_reason_text(text),
  marketplace.settle_acceptance(uuid, text, text, uuid), marketplace.answer_acceptance(uuid, uuid, text, text, uuid),
  marketplace.acceptance_state(uuid), marketplace.deal_answers_acceptance(),
  marketplace.client_update(uuid, uuid, text, numeric, timestamptz), marketplace.remind_answers()
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.answer_acceptance(uuid, uuid, text, text, uuid), marketplace.acceptance_state(uuid),
  marketplace.client_update(uuid, uuid, text, numeric, timestamptz), marketplace.remind_answers() TO portal_service;

-- accept_bid: the others stay live, and the answer gets its date.
CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '133: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', $a$    update marketplace.bid
       set status = 'rejected',
           rejection_reason = 'Another offer was accepted by the client', closed_reason = 'another_offer',
           rejected_at = now(), updated_at = now()
     where request_id = p_request_id and id <> p_bid_id
       and status in ('draft', 'submitted', 'under_review');

$a$, '');
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)',
  'full_name, email, phone, address, date_of_birth, document_number)', 'full_name, email, phone, address, date_of_birth, document_number, answer_due_at)');
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', $a$      p_phase2 ->> 'document_number')
    on conflict (request_id) do nothing;$a$, $b$      p_phase2 ->> 'document_number',
      marketplace.answer_due(now(), (select i.answer_days from institution.institution i where i.id = v_inst_id)))
    on conflict (request_id) where released_at is null do nothing;$b$);
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', $a$    'pipeline_id',      v_pipeline_id,
$a$, $b$    'pipeline_id',      v_pipeline_id,
    'answer_due_at',    (select a.answer_due_at from marketplace.bid_acceptance a where a.bid_id = p_bid_id and a.answer is null),
$b$);
