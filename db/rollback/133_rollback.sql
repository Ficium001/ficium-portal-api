-- Undo 133. Deploy the API from before it first. Answers already given stay in the audit log.
-- Offers still on hold behind an accepted one are closed, as they were before 133.
DROP TRIGGER credit_decision_answers ON marketplace.credit_decision;
DROP TRIGGER deal_end_answers ON marketplace.loan_pipeline;
UPDATE marketplace.bid b SET status = 'rejected', closed_reason = 'another_offer', rejected_at = now(),
       rejection_reason = 'Another offer was accepted by the client'
  FROM marketplace.request r WHERE r.id = b.request_id AND r.status = 'accepted' AND b.id <> r.winning_bid_id
   AND b.status IN ('draft', 'submitted', 'under_review');
CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '133 rollback: anchor not found exactly once: %', left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', $a$    update marketplace.request
       set status = 'accepted'$a$, $b$    update marketplace.bid
       set status = 'rejected',
           rejection_reason = 'Another offer was accepted by the client', closed_reason = 'another_offer',
           rejected_at = now(), updated_at = now()
     where request_id = p_request_id and id <> p_bid_id
       and status in ('draft', 'submitted', 'under_review');

    update marketplace.request
       set status = 'accepted'$b$);
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', 'document_number, answer_due_at)', 'document_number)');
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', $a$document_number',
      marketplace.answer_due(now(), (select i.answer_days from institution.institution i where i.id = v_inst_id)))
    on conflict (request_id) where released_at is null do nothing;$a$, $b$document_number')
    on conflict (request_id) do nothing;$b$);
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', $a$    'answer_due_at',    (select a.answer_due_at from marketplace.bid_acceptance a where a.bid_id = p_bid_id and a.answer is null),
$a$, '');
DROP FUNCTION marketplace.remind_answers(), marketplace.client_update(uuid, uuid, text, numeric, timestamptz),
  marketplace.deal_answers_acceptance(), marketplace.answer_acceptance(uuid, uuid, text, text, uuid),
  marketplace.settle_acceptance(uuid, text, text, uuid), marketplace.acceptance_state(uuid),
  marketplace.answer_reason_text(text), marketplace.answer_due(timestamptz, integer, text);
DELETE FROM marketplace.bid_acceptance WHERE released_at IS NOT NULL;   -- the client's details are already gone
ALTER TABLE marketplace.bid_acceptance DROP CONSTRAINT bid_acceptance_released, DROP CONSTRAINT bid_acceptance_answered;
DROP INDEX marketplace.uq_bid_acceptance_request, marketplace.bid_acceptance_unanswered_idx;
ALTER TABLE marketplace.bid_acceptance
  DROP COLUMN answer_due_at, DROP COLUMN reminded_at, DROP COLUMN late_at, DROP COLUMN answer, DROP COLUMN answer_reason,
  DROP COLUMN answered_at, DROP COLUMN answered_by, DROP COLUMN released_at, DROP COLUMN money, DROP COLUMN money_amount,
  DROP COLUMN money_at, ALTER COLUMN full_name SET NOT NULL, ALTER COLUMN email SET NOT NULL,
  ADD CONSTRAINT uq_bid_acceptance_request UNIQUE (request_id);
UPDATE marketplace.bid SET closed_reason = 'no_decision' WHERE closed_reason IN ('bank_declined', 'client_withdrew');
ALTER TABLE marketplace.bid DROP CONSTRAINT bid_closed_reason_check;
ALTER TABLE marketplace.bid ADD CONSTRAINT bid_closed_reason_check CHECK (closed_reason IN
  ('another_offer', 'withdrawn', 'lapsed', 'client_cancelled', 'no_decision'));
DELETE FROM public.portal_notifications WHERE kind IN ('answer_due', 'client_update');
ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind IN
  ('bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced', 'pipeline_approved',
   'approval_needed', 'compliance_expiring', 'system', 'deal_booked', 'deal_closed', 'booking_closed',
   'client_message', 'task_assigned', 'task_done', 'task_late'));
ALTER TABLE institution.institution DROP COLUMN answer_days;
