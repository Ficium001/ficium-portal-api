-- 129 — Test requests: a bank tries its set-up, by hand or by API, from the request to the booking.
--
-- A test request is an ordinary one that no client made. It goes through the same guards, approvals,
-- workflow and events as a real one, so what works on it works. What keeps it apart:
--   * only the bank it was made for sees it or can bid on it (test_for);
--   * nothing about it reaches the client's side: no bid, deal or message event;
--   * no fee is charged, and it is in no market figure;
--   * its reference starts with TEST on every screen.
-- The API makes them only where TEST_REQUESTS=true. Without that this file changes nothing.

ALTER TABLE marketplace.request ADD COLUMN test_for uuid REFERENCES institution.institution(id) ON DELETE CASCADE;
COMMENT ON COLUMN marketplace.request.test_for IS 'A test request: the only bank that sees it. NULL: a real client made it.';
CREATE INDEX request_test_for_idx ON marketplace.request (test_for, created_at DESC) WHERE test_for IS NOT NULL;
ALTER TABLE marketplace.request DROP CONSTRAINT request_source_check;
ALTER TABLE marketplace.request ADD CONSTRAINT request_source_check
  CHECK (source = ANY (ARRAY['app'::text, 'api'::text, 'referral'::text, 'test'::text]));
ALTER TABLE marketplace.request ADD CONSTRAINT request_test_check CHECK ((source = 'test') = (test_for IS NOT NULL));

CREATE FUNCTION marketplace.is_test(p_request uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT EXISTS (SELECT 1 FROM marketplace.request r WHERE r.id = p_request AND r.test_for IS NOT NULL)
$$;

-- ── Only its own bank ────────────────────────────────────────────────────────

ALTER POLICY marketplace_request_select ON marketplace.request USING (
  status = ANY (ARRAY['open'::text, 'bidding'::text]) AND EXISTS (
    SELECT 1 FROM institution.current_member_ctx_v2() ctx(member_id, institution_id, is_admin, member_role, modules, products)
     WHERE ctx.institution_id IS NOT NULL AND institution.is_live(ctx.institution_id)
       AND (request.test_for IS NULL OR request.test_for = ctx.institution_id)
       AND request.country = institution.home_market(ctx.institution_id)
       AND (ctx.products IS NULL OR array_length(ctx.products, 1) IS NULL OR request.product_id = ANY (ctx.products))));

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '129: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

-- Every bid goes through this one, by hand, by API or by Autobid.
SELECT pg_temp.patch('marketplace.bid_market_problem(uuid,uuid)',
  $a$   where rq.id = p_request;$a$,
  $b$   where rq.id = p_request and (rq.test_for is null or rq.test_for = p_institution);$b$);

-- ── Nothing outside ──────────────────────────────────────────────────────────

-- Messages, declines and closed windows already go out only for source 'app'. Deals go out only
-- after an acceptance by the client's side, which a test has not. Bids are the ones left.
SELECT pg_temp.patch('integration.publish_bid(uuid)',
  $a$  IF NOT FOUND THEN RETURN; END IF;$a$,
  $b$  IF NOT FOUND OR marketplace.is_test(rid) THEN RETURN; END IF;$b$);

CREATE FUNCTION billing.no_fee_on_a_test() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  IF marketplace.is_test(NEW.request_id) THEN RETURN NULL; END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER no_fee_on_a_test BEFORE INSERT ON billing.commission_event
  FOR EACH ROW EXECUTE FUNCTION billing.no_fee_on_a_test();

SELECT pg_temp.patch('integration.build_market_intelligence()',
  $a$WHERE b.status IN ('submitted', 'accepted') AND$a$, $b$WHERE r.test_for IS NULL AND b.status IN ('submitted', 'accepted') AND$b$);
SELECT pg_temp.patch('integration.build_market_intelligence()',
  $a$WHERE r.accepted_at >$a$, $b$WHERE r.test_for IS NULL AND r.accepted_at >$b$);

-- The nightly check asks that every request here is also in the client app. Tests are not.
CREATE OR REPLACE VIEW ops.check_request AS
  SELECT id, status, bid_window_closes_at FROM marketplace.request WHERE test_for IS NULL;

CREATE OR REPLACE FUNCTION marketplace.request_own_reference() RETURNS trigger LANGUAGE plpgsql
 SET search_path TO '' AS $$
BEGIN
  NEW.consumer_ref := CASE WHEN NEW.test_for IS NULL THEN left(NEW.id::text, 8) ELSE 'TEST-' || upper(left(NEW.id::text, 3)) END;
  RETURN NEW;
END $$;

-- ── Making one, and answering as its client ──────────────────────────────────

CREATE FUNCTION marketplace.create_test_request(
  p_institution uuid, p_product_type text, p_amount numeric, p_term_months int, p_hours int, p_facts jsonb) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
  v_id      constant uuid := gen_random_uuid();
  v_product uuid := catalog.product_id_for_app_type(p_product_type);
  v_country text := institution.home_market(p_institution);
BEGIN
  IF NOT institution.is_live(p_institution) THEN
    RAISE EXCEPTION 'TEST_REFUSED: Ficium must approve your bank before it can bid, on a test too.';
  END IF;
  IF v_product IS NULL OR NOT EXISTS (SELECT 1 FROM institution.product_config pc
       WHERE pc.institution_id = p_institution AND pc.product_id = v_product AND pc.enabled) THEN
    RAISE EXCEPTION 'TEST_REFUSED: Your bank does not have this product on Ficium.';
  END IF;
  -- One at a time per bank, so the limit holds.
  PERFORM pg_advisory_xact_lock(hashtext('test_request:' || p_institution::text));
  IF (SELECT count(*) FROM marketplace.request r
       WHERE r.test_for = p_institution AND r.status = 'bidding' AND r.bid_window_closes_at > now()) >= 50 THEN
    RAISE EXCEPTION 'TEST_REFUSED: 50 test requests are open. Answer or cancel some first.';
  END IF;
  INSERT INTO marketplace.request (id, consumer_id, product_id, country, currency, amount, term_months, params, status,
      bid_window_opens_at, bid_window_closes_at, idempotency_key, source, metadata, ficium_risk_tier, test_for)
  SELECT v_id, gen_random_uuid(), v_product, v_country, c.currency, p_amount, p_term_months,
         jsonb_build_object('app_product_type', p_product_type), 'bidding', now(), now() + make_interval(hours => p_hours),
         v_id::text, 'test', p_facts, p_facts ->> 'risk_tier', p_institution
    FROM catalog.country c WHERE c.code = v_country;
  RETURN v_id;
END $$;

-- accept: as if the client took this bank's offer. reject: they took another bank's.
-- cancel: they no longer want it.
CREATE FUNCTION marketplace.answer_test_request(p_institution uuid, p_request uuid, p_answer text, p_client jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE r marketplace.request%ROWTYPE; v_bid uuid;
BEGIN
  SELECT * INTO r FROM marketplace.request x WHERE x.id = p_request AND x.test_for = p_institution FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'TEST_NOT_FOUND'; END IF;
  IF r.status NOT IN ('bidding', 'closed') THEN
    RAISE EXCEPTION 'TEST_REFUSED: This test request is %. Make a new one.', r.status;
  END IF;
  SELECT b.id INTO v_bid FROM marketplace.bid b
   WHERE b.request_id = p_request AND b.institution_id = p_institution AND b.status IN ('submitted', 'under_review');
  IF v_bid IS NULL AND p_answer IN ('accept', 'reject') THEN
    RAISE EXCEPTION 'TEST_REFUSED: There is no offer to answer yet. An offer that waits for approval has not reached the client.';
  END IF;
  IF p_answer = 'accept' THEN
    RETURN marketplace.accept_bid(p_request, v_bid, r.consumer_id, p_client) || jsonb_build_object('bid_id', v_bid);
  ELSIF p_answer = 'reject' THEN
    UPDATE marketplace.bid SET status = 'rejected', closed_reason = 'another_offer', rejected_at = now(), updated_at = now(),
           rejection_reason = 'Another offer was accepted by the client' WHERE id = v_bid;
  ELSIF p_answer IS DISTINCT FROM 'cancel' THEN
    RAISE EXCEPTION 'TEST_REFUSED: The answer is accept, reject or cancel.';
  END IF;
  UPDATE marketplace.request SET status = 'cancelled', cancelled_at = now(), cancellation_reason = 'test: ' || p_answer, updated_at = now()
   WHERE id = p_request;
  RETURN jsonb_build_object('bid_id', v_bid);
END $$;

REVOKE EXECUTE ON FUNCTION marketplace.is_test(uuid), billing.no_fee_on_a_test(),
  marketplace.create_test_request(uuid, text, numeric, int, int, jsonb),
  marketplace.answer_test_request(uuid, uuid, text, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.create_test_request(uuid, text, numeric, int, int, jsonb),
  marketplace.answer_test_request(uuid, uuid, text, jsonb) TO portal_service;
