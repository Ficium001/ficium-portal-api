-- =============================================================================
-- 103 — Every bid stays inside the bank's own product limits.
--
-- institution.product_config carries the bank's limits per product (Products page:
-- min/max rate, amount, term, set within Ficium's caps). Until now nothing read them
-- when a bid was placed: a bank could set personal loans at 8-12 % and bid 5 %.
--
-- Two BEFORE INSERT guards, next to guard_bid_compliance / guard_bid_window, so every
-- way a bid is made is covered once: a portal bid on approval (approve_action
-- bid.submit), the public API (/v1), autobid (place_bid and queue_bid -> approval).
--   marketplace.bid             the headline rate / amount / term against the
--                               request's product
--   marketplace.bid_allocation  each basket line against its own product
-- A limit left empty (NULL) is not a limit. Rates are fractions (0.0875 = 8.75 %),
-- as bid.rate and product_config.min_rate/max_rate both are.
-- Message prefix BID_OUTSIDE_PRODUCT_LIMITS so the API can turn it into a 422.
-- Additive; no data changes (no bids exist outside limits: 0 bids, 14 Dec 2026).
-- =============================================================================

CREATE OR REPLACE FUNCTION marketplace.bid_limit_problem(
  p_institution_id uuid, p_product_id uuid,
  p_rate numeric, p_amount numeric, p_term integer
) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
DECLARE
  c record;
  label text;
BEGIN
  SELECT pc.min_rate, pc.max_rate, pc.min_amount, pc.max_amount,
         pc.min_term_months, pc.max_term_months, p.label
    INTO c
    FROM institution.product_config pc
    JOIN catalog.product p ON p.id = pc.product_id
   WHERE pc.institution_id = p_institution_id AND pc.product_id = p_product_id;
  IF NOT FOUND THEN
    RETURN NULL;   -- licensing is checked elsewhere (place_bid's product gate)
  END IF;
  label := coalesce(c.label, 'this product');

  IF p_rate IS NOT NULL AND c.min_rate IS NOT NULL AND p_rate < c.min_rate THEN
    RETURN format('the rate %s %% is below your minimum of %s %% for %s',
                  round(p_rate * 100, 2), round(c.min_rate * 100, 2), label);
  END IF;
  IF p_rate IS NOT NULL AND c.max_rate IS NOT NULL AND p_rate > c.max_rate THEN
    RETURN format('the rate %s %% is above your maximum of %s %% for %s',
                  round(p_rate * 100, 2), round(c.max_rate * 100, 2), label);
  END IF;
  IF p_amount IS NOT NULL AND c.min_amount IS NOT NULL AND p_amount < c.min_amount THEN
    RETURN format('the amount %s is below your minimum of %s for %s',
                  to_char(p_amount, 'FM999,999,999,990'), to_char(c.min_amount, 'FM999,999,999,990'), label);
  END IF;
  IF p_amount IS NOT NULL AND c.max_amount IS NOT NULL AND p_amount > c.max_amount THEN
    RETURN format('the amount %s is above your maximum of %s for %s',
                  to_char(p_amount, 'FM999,999,999,990'), to_char(c.max_amount, 'FM999,999,999,990'), label);
  END IF;
  IF p_term IS NOT NULL AND c.min_term_months IS NOT NULL AND p_term < c.min_term_months THEN
    RETURN format('the term of %s months is below your minimum of %s for %s',
                  p_term, c.min_term_months, label);
  END IF;
  IF p_term IS NOT NULL AND c.max_term_months IS NOT NULL AND p_term > c.max_term_months THEN
    RETURN format('the term of %s months is above your maximum of %s for %s',
                  p_term, c.max_term_months, label);
  END IF;
  RETURN NULL;
END $$;

REVOKE ALL ON FUNCTION marketplace.bid_limit_problem(uuid, uuid, numeric, numeric, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION marketplace.bid_limit_problem(uuid, uuid, numeric, numeric, integer)
  TO portal_service, service_role;


CREATE OR REPLACE FUNCTION marketplace.guard_bid_product_limits()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
DECLARE
  v_product uuid;
  v_problem text;
BEGIN
  SELECT product_id INTO v_product FROM marketplace.request WHERE id = NEW.request_id;
  IF v_product IS NULL THEN
    RETURN NEW;    -- basket requests: each line is checked on bid_allocation
  END IF;
  v_problem := marketplace.bid_limit_problem(
    NEW.institution_id, v_product, NEW.rate, NEW.amount_offered, NEW.term_months);
  IF v_problem IS NOT NULL THEN
    RAISE EXCEPTION USING errcode = 'P0001',
      message = 'BID_OUTSIDE_PRODUCT_LIMITS: ' || v_problem;
  END IF;
  RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION marketplace.guard_bid_allocation_product_limits()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
DECLARE
  v_institution uuid;
  v_problem text;
BEGIN
  SELECT institution_id INTO v_institution FROM marketplace.bid WHERE id = NEW.bid_id;
  IF v_institution IS NULL OR NEW.product_id IS NULL THEN
    RETURN NEW;
  END IF;
  v_problem := marketplace.bid_limit_problem(
    v_institution, NEW.product_id, NEW.rate, NEW.amount_offered, NEW.term_months);
  IF v_problem IS NOT NULL THEN
    RAISE EXCEPTION USING errcode = 'P0001',
      message = 'BID_OUTSIDE_PRODUCT_LIMITS: ' || v_problem;
  END IF;
  RETURN NEW;
END $$;

REVOKE ALL ON FUNCTION marketplace.guard_bid_product_limits() FROM PUBLIC;
REVOKE ALL ON FUNCTION marketplace.guard_bid_allocation_product_limits() FROM PUBLIC;

DROP TRIGGER IF EXISTS trg_guard_bid_product_limits ON marketplace.bid;
CREATE TRIGGER trg_guard_bid_product_limits
  BEFORE INSERT ON marketplace.bid
  FOR EACH ROW EXECUTE FUNCTION marketplace.guard_bid_product_limits();

DROP TRIGGER IF EXISTS trg_guard_bid_allocation_product_limits ON marketplace.bid_allocation;
CREATE TRIGGER trg_guard_bid_allocation_product_limits
  BEFORE INSERT ON marketplace.bid_allocation
  FOR EACH ROW EXECUTE FUNCTION marketplace.guard_bid_allocation_product_limits();

-- Self-test: the limit check itself, on throwaway values (no rows written).
DO $$
DECLARE
  pc record;
  got text;
BEGIN
  SELECT institution_id, product_id INTO pc FROM institution.product_config LIMIT 1;
  IF NOT FOUND THEN RETURN; END IF;
  -- An unknown product is not this guard's business.
  IF marketplace.bid_limit_problem(pc.institution_id, gen_random_uuid(), 0.05, 1000, 12) IS NOT NULL THEN
    RAISE EXCEPTION '103 self-test: unlicensed product reported as a limit problem';
  END IF;
  -- A negative rate is below any minimum that is set; with no minimum it passes.
  got := marketplace.bid_limit_problem(pc.institution_id, pc.product_id, -1, NULL, NULL);
  IF got IS NOT NULL AND got NOT LIKE 'the rate % is below your minimum%' THEN
    RAISE EXCEPTION '103 self-test: unexpected message %', got;
  END IF;
END $$;
