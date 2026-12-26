-- 137 — A bank with its own database hears that another offer was accepted.
--
-- When a bank confirms an offer the client accepted, settle_acceptance() closes the other banks' offers. It can
-- only do so in its own database. For a bank that has its own (ficium-infra ADR 0001, 0012), the borrower side
-- says it: request.status_changed, accepted, with the reason "settled" (app/api/integration.py).
--
-- Where the winning offer is in this database, settle_acceptance() has done it already: nothing is left to do.

CREATE FUNCTION marketplace.another_offer_won(p_request uuid) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE n integer;
BEGIN
  PERFORM 1 FROM marketplace.request r WHERE r.id = p_request AND r.status = 'accepted' AND r.winning_bid_id IS NULL FOR UPDATE;
  IF NOT FOUND THEN RETURN 0; END IF;
  UPDATE marketplace.bid
     SET status = 'rejected', rejection_reason = 'Another offer was accepted by the client', closed_reason = 'another_offer',
         rejected_at = now(), updated_at = now()
   WHERE request_id = p_request AND status IN ('draft', 'submitted', 'under_review');
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END $$;
REVOKE ALL ON FUNCTION marketplace.another_offer_won(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.another_offer_won(uuid) TO portal_service;
