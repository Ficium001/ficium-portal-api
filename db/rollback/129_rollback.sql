-- Undo 129. To only stop banks making test requests, unset TEST_REQUESTS: nothing else is needed.
-- Test requests, their bids and deals would pass for real ones after this, so it refuses while any
-- exist. Decide what becomes of them first.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM marketplace.request WHERE test_for IS NOT NULL) THEN
    RAISE EXCEPTION 'There are test requests. Remove them, or keep 129 and unset TEST_REQUESTS.';
  END IF;
END $$;

DROP FUNCTION marketplace.create_test_request(uuid, text, numeric, int, int, jsonb), marketplace.answer_test_request(uuid, uuid, text, jsonb);
DROP TRIGGER no_fee_on_a_test ON billing.commission_event;
DROP FUNCTION billing.no_fee_on_a_test();

CREATE OR REPLACE FUNCTION marketplace.bid_market_problem(p_institution uuid, p_request uuid)
 RETURNS text
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
declare r record;
begin
  select rq.country, rq.product_id, p.label, m.status as market, c.name as country_name into r
    from marketplace.request rq
    join catalog.product p on p.id = rq.product_id
    left join catalog.country c on c.code = rq.country
    left join catalog.market_rule m on m.country = rq.country
   where rq.id = p_request;
  if not found then return 'This request was not found.'; end if;
  if r.country is distinct from institution.home_market(p_institution) then
    return 'This request is in a country your bank does not serve on Ficium.';
  end if;
  if r.market is distinct from 'live' then
    return format('Bidding is not open in %s yet.', coalesce(r.country_name, r.country));
  end if;
  if not exists (select 1 from institution.product_config pc
                  where pc.institution_id = p_institution and pc.product_id = r.product_id and pc.enabled) then
    return format('Your bank is not licensed for %s on Ficium. Ask Ficium to switch it on.', r.label);
  end if;
  if 'pipeline' = any (institution.licensed_modules(p_institution))
     and marketplace.deal_template_for(p_institution, r.product_id) is null then
    return format('Your bank has no deal workflow for %s. An admin can add one in Setup › Workflows.', r.label);
  end if;
  return null;
end $function$

;

CREATE OR REPLACE FUNCTION integration.publish_bid(p_bid_id uuid)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog', 'integration'
AS $function$
DECLARE st text; rid uuid; d jsonb; n int; ever_placed boolean; last_type text; last_data jsonb;
BEGIN
  SELECT b.status, b.request_id INTO st, rid FROM marketplace.bid b WHERE b.id = p_bid_id;
  IF NOT FOUND THEN RETURN; END IF;
  ever_placed := EXISTS (SELECT 1 FROM integration.outbox o WHERE o.aggregate_id = p_bid_id::text AND o.type = 'bid.placed');
  SELECT o.type, o.envelope -> 'data' INTO last_type, last_data FROM integration.outbox o
   WHERE o.aggregate_id = p_bid_id::text ORDER BY o.sequence DESC LIMIT 1;
  IF st IN ('submitted','under_review') THEN
    d := integration.build_bid_payload(p_bid_id);
    IF last_type IN ('bid.placed','bid.updated') AND last_data = d THEN RETURN; END IF;   -- nothing a borrower sees changed
    UPDATE integration.outbox o SET envelope = jsonb_set(o.envelope, '{data}', d)
     WHERE o.id = (SELECT x.id FROM integration.outbox x WHERE x.aggregate_id = p_bid_id::text ORDER BY x.sequence DESC LIMIT 1)
       AND o.type IN ('bid.placed','bid.updated') AND o.status = 'pending' AND o.attempts = 0;
    GET DIAGNOSTICS n = ROW_COUNT;
    IF n = 0 THEN
      PERFORM integration.enqueue(CASE WHEN NOT ever_placed OR last_type = 'bid.withdrawn' THEN 'bid.placed' ELSE 'bid.updated' END,
                                  p_bid_id::text, d, 'institution');
    END IF;
  ELSIF st IN ('withdrawn','rejected','expired') THEN
    IF ever_placed AND last_type IS DISTINCT FROM 'bid.withdrawn' THEN
      PERFORM integration.enqueue('bid.withdrawn', p_bid_id::text,
              jsonb_build_object('bid_id', p_bid_id, 'request_id', rid, 'reason', st, 'at', now()), 'institution');
    END IF;
  END IF;
END $function$

;

CREATE OR REPLACE FUNCTION integration.build_market_intelligence()
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog', 'marketplace', 'catalog', 'integration'
AS $function$
  WITH live AS (
    SELECT b.*, p.code AS product_code, r.product_id
      FROM marketplace.bid b JOIN marketplace.request r ON r.id = b.request_id JOIN catalog.product p ON p.id = r.product_id
     WHERE b.status IN ('submitted', 'accepted') AND b.created_at > now() - interval '90 days'),
  rates AS (
    SELECT jsonb_strip_nulls(jsonb_build_object(
      'product_code', integration.app_type_for_product(product_code),
      'bid_count', count(DISTINCT id), 'request_count', count(DISTINCT request_id),
      'min_rate', round(min(rate)::numeric, 6), 'max_rate', round(max(rate)::numeric, 6),
      'avg_rate', round(avg(rate)::numeric, 6),
      'p25_rate', round((percentile_cont(0.25) WITHIN GROUP (ORDER BY rate))::numeric, 6),
      'p75_rate', round((percentile_cont(0.75) WITHIN GROUP (ORDER BY rate))::numeric, 6))) AS j
      FROM live GROUP BY product_code),
  outcomes AS (
    SELECT jsonb_strip_nulls(jsonb_build_object(
      'product_code', integration.app_type_for_product(p.code), 'total_acceptances', count(*),
      'avg_winning_rate', round(avg(b.rate)::numeric, 6), 'min_winning_rate', round(min(b.rate)::numeric, 6),
      'max_winning_rate', round(max(b.rate)::numeric, 6), 'avg_winning_amount', round(avg(b.amount_offered)::numeric, 0),
      'avg_winning_term_months', greatest(1, round(avg(b.term_months))::int),
      'rate_vs_market_avg', round((avg(b.rate) - (SELECT avg(l.rate) FROM live l WHERE l.product_id = r.product_id))::numeric, 6))) AS j
      FROM marketplace.request r JOIN marketplace.bid b ON b.id = r.winning_bid_id JOIN catalog.product p ON p.id = r.product_id
     WHERE r.accepted_at > now() - interval '90 days' GROUP BY p.code, r.product_id),
  comp AS (
    SELECT jsonb_build_object('product_code', integration.app_type_for_product(product_code),
      'active_institutions', count(DISTINCT institution_id),
      'avg_bids_per_request', round((count(*)::numeric / nullif(count(DISTINCT request_id), 0)), 1),
      'max_bids_per_request', max(per_req)) AS j
      FROM (SELECT l.*, count(*) OVER (PARTITION BY l.request_id) AS per_req FROM live l) x GROUP BY product_code)
  SELECT jsonb_build_object('as_of', current_date,
    'rates', coalesce((SELECT jsonb_agg(j ORDER BY j ->> 'product_code') FROM rates WHERE j ? 'product_code'), '[]'::jsonb),
    'outcomes', coalesce((SELECT jsonb_agg(j ORDER BY j ->> 'product_code') FROM outcomes WHERE j ? 'product_code'), '[]'::jsonb),
    'competitiveness', coalesce((SELECT jsonb_agg(j ORDER BY j ->> 'product_code') FROM comp
                                  WHERE j ->> 'product_code' IS NOT NULL), '[]'::jsonb));
$function$

;

CREATE OR REPLACE FUNCTION marketplace.request_own_reference()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path TO ''
AS $function$
BEGIN
  NEW.consumer_ref := left(NEW.id::text, 8);
  RETURN NEW;
END $function$

;

ALTER POLICY marketplace_request_select ON marketplace.request USING (((status = ANY (ARRAY['open'::text, 'bidding'::text])) AND (EXISTS ( SELECT 1
   FROM institution.current_member_ctx_v2() ctx(member_id, institution_id, is_admin, member_role, modules, products)
  WHERE ((ctx.institution_id IS NOT NULL) AND institution.is_live(ctx.institution_id) AND (request.country = institution.home_market(ctx.institution_id)) AND ((ctx.products IS NULL) OR (array_length(ctx.products, 1) IS NULL) OR (request.product_id = ANY (ctx.products))))))));

CREATE OR REPLACE VIEW ops.check_request AS SELECT id, status, bid_window_closes_at FROM marketplace.request;
DROP FUNCTION marketplace.is_test(uuid);
ALTER TABLE marketplace.request DROP CONSTRAINT request_test_check, DROP CONSTRAINT request_source_check;
ALTER TABLE marketplace.request ADD CONSTRAINT request_source_check CHECK (source = ANY (ARRAY['app'::text, 'api'::text, 'referral'::text]));
ALTER TABLE marketplace.request DROP COLUMN test_for;
