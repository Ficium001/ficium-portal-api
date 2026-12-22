-- =============================================================================
-- 111 — Bids: one set of rules for every channel, improved offers, true APR, markets
--
-- What was wrong, and what this changes:
--
--   1. A borrower could not accept once the bidding window closed (accept_bid wanted
--      status 'bidding'), although the app then told them to compare and accept. They now
--      have the market's acceptance period (7 days in Mauritius) after the window closes.
--   2. A lapsed offer could still be accepted, and portal offers recorded no validity at
--      all. Every offer now has an end date; accept_bid checks it; a sweep closes lapsed
--      offers and tells the borrower's app.
--   3. Offers from the portal skipped the product licence, the maker's module access and
--      the maker's product scope when four-eyes was on, and one request could have two
--      offers waiting for approval. marketplace.bid_problem() now answers for every
--      channel, at submission and again when the offer goes live.
--   4. An API offer went live with no second person whatever the bank's switch said.
--      marketplace.submit_for_key() sends it through the same governance action.
--   5. Offers can be improved once, in the borrower's favour only, before the window
--      closes. Every version of the terms is kept (marketplace.bid_version).
--   6. Fees, reference rate and validity are part of the offer; the monthly repayment,
--      total cost and APR are worked out here, in one place, for every channel.
--   7. Each market's rules are a row (catalog.market_rule), not code. A bank sees and
--      prices only requests in its own country, and only once that market is live.
--
-- Rates: marketplace.bid.rate and loan_pipeline.deal_rate held 4 decimals of a fraction,
-- so 8.125 % was stored as 8.13 %. Both now hold 6.
-- =============================================================================

-- ── 1. Markets ───────────────────────────────────────────────────────────────

ALTER TABLE catalog.country ADD COLUMN IF NOT EXISTS iso3 character(3);
UPDATE catalog.country c SET iso3 = v.iso3
  FROM (VALUES ('MU','MUS'),('IN','IND'),('SG','SGP'),('ZA','ZAF'),('KE','KEN'),('GB','GBR')) v(code, iso3)
 WHERE c.code = v.code;
CREATE UNIQUE INDEX IF NOT EXISTS country_iso3_key ON catalog.country (iso3);

-- Countries were listed whose currencies were not, so a request there could not be stored.
INSERT INTO catalog.currency (code, name, symbol, decimal_places)
SELECT v.code, v.name, v.symbol, 2
  FROM (VALUES ('SGD','Singapore Dollar','S$'),('ZAR','South African Rand','R'),('KES','Kenyan Shilling','KSh')) v(code, name, symbol)
 WHERE EXISTS (SELECT 1 FROM catalog.country c WHERE c.currency = v.code)
ON CONFLICT (code) DO NOTHING;

CREATE TABLE catalog.market_rule (
  country                character(2) PRIMARY KEY REFERENCES catalog.country(code),
  status                 text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','live')),
  acceptance_days        integer NOT NULL DEFAULT 7  CHECK (acceptance_days BETWEEN 0 AND 60),
  max_improvements       integer NOT NULL DEFAULT 1  CHECK (max_improvements BETWEEN 0 AND 10),
  default_validity_days  integer NOT NULL DEFAULT 30 CHECK (default_validity_days BETWEEN 1 AND 365),
  max_validity_days      integer NOT NULL DEFAULT 180 CHECK (max_validity_days BETWEEN 1 AND 365),
  apr_method             text NOT NULL DEFAULT 'nominal' CHECK (apr_method IN ('nominal','effective')),
  apr_label              text NOT NULL DEFAULT 'APR' CHECK (char_length(btrim(apr_label)) BETWEEN 2 AND 30),
  apr_note               text NOT NULL DEFAULT 'The yearly cost of the loan, with every fee counted.'
                              CHECK (char_length(apr_note) <= 300),
  disclosure             text NOT NULL DEFAULT 'bank_choice' CHECK (disclosure IN ('bank_choice','named_only')),
  late_charges_required  boolean NOT NULL DEFAULT false,
  reference_required     boolean NOT NULL DEFAULT false,
  locale                 text NOT NULL DEFAULT 'en',
  id_document_label      text NOT NULL DEFAULT 'ID number',
  notes                  text NOT NULL DEFAULT '',
  reviewed_by            text,
  reviewed_at            timestamptz,
  updated_at             timestamptz NOT NULL DEFAULT now(),
  updated_by             uuid,
  CHECK (default_validity_days <= max_validity_days)
);
COMMENT ON TABLE catalog.market_rule IS
  'Bidding rules per country. draft = nobody can bid there. Set live only after local legal review; record who and when in reviewed_by/reviewed_at.';

COMMENT ON COLUMN catalog.market_rule.apr_label IS
  'What borrowers and banks in this country read for the yearly cost with fees. Edited in the portal admin (market.set, four-eyes).';
COMMENT ON COLUMN catalog.market_rule.updated_by IS
  'Staff member (admin directory subject) who approved the last change. No foreign key: another database.';

INSERT INTO catalog.market_rule
  (country, status, apr_method, disclosure, late_charges_required, reference_required, locale, id_document_label, notes)
SELECT v.* FROM (VALUES
  ('MU'::character(2), 'live',  'nominal',   'bank_choice', false, false, 'en-MU', 'NIC',             'Existing behaviour. Legal review of APR wording still to be recorded.'),
  ('IN'::character(2), 'draft', 'nominal',   'named_only',  true,  false, 'en-IN', 'PAN',             'Draft reading of the RBI Digital Lending Directions 2025: named lenders, APR, monthly repayment, penal charges.'),
  ('KE'::character(2), 'draft', 'nominal',   'bank_choice', false, true,  'en-KE', 'National ID',     'Draft reading of the CBK risk-based pricing model: reference rate + premium, total cost of credit.'),
  ('SG'::character(2), 'draft', 'effective', 'bank_choice', false, false, 'en-SG', 'NRIC',            'Draft. Needs local legal review.'),
  ('ZA'::character(2), 'draft', 'nominal',   'bank_choice', false, false, 'en-ZA', 'ID number',       'Draft. Needs local legal review.'),
  ('GB'::character(2), 'draft', 'effective', 'bank_choice', false, false, 'en-GB', 'ID number',       'Draft. Needs local legal review.')
) v(country, status, apr_method, disclosure, late_charges_required, reference_required, locale, id_document_label, notes)
 WHERE EXISTS (SELECT 1 FROM catalog.country c WHERE c.code = v.country);

ALTER TABLE catalog.market_rule ENABLE ROW LEVEL SECURITY;
CREATE POLICY market_rule_read ON catalog.market_rule FOR SELECT TO authenticated USING (true);
CREATE POLICY market_rule_service ON catalog.market_rule FOR ALL TO portal_service USING (true) WITH CHECK (true);
CREATE POLICY market_rule_ci ON catalog.market_rule FOR SELECT TO ci_readonly USING (true);
REVOKE ALL ON catalog.market_rule FROM PUBLIC, anon, authenticated;
GRANT SELECT ON catalog.market_rule TO authenticated, ci_readonly;
GRANT SELECT, INSERT, UPDATE, DELETE ON catalog.market_rule TO portal_service;

-- The one country a bank operates in here. A banking licence is per country, so a group in
-- three countries is three institutions. institution.country holds MU or MUS; both match.
CREATE FUNCTION institution.home_market(p_institution uuid) RETURNS character(2)
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
  select c.code from institution.institution i
    join catalog.country c on upper(btrim(i.country)) in (c.code::text, c.iso3::text)
   where i.id = p_institution
$$;
REVOKE EXECUTE ON FUNCTION institution.home_market(uuid) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION institution.home_market(uuid) TO authenticated, portal_service;

-- How a product is priced. Only a loan repaid in instalments has a monthly repayment and an APR.
ALTER TABLE catalog.product ADD COLUMN IF NOT EXISTS pricing text NOT NULL DEFAULT 'pays_customer'
  CHECK (pricing IN ('instalment_loan','revolving','pays_customer'));
UPDATE catalog.product SET pricing = 'instalment_loan'
 WHERE code IN ('home_loan','personal_loan','vehicle_loan','business_loan','education_loan');
UPDATE catalog.product SET pricing = 'revolving' WHERE code = 'credit_card';

-- A bank sees open requests in its own country only.
DROP POLICY marketplace_request_select ON marketplace.request;
CREATE POLICY marketplace_request_select ON marketplace.request FOR SELECT TO authenticated USING (
  status = ANY (ARRAY['open'::text, 'bidding'::text])
  AND EXISTS (SELECT 1 FROM institution.current_member_ctx_v2() ctx
               WHERE ctx.institution_id IS NOT NULL
                 AND institution.is_live(ctx.institution_id)
                 AND request.country = institution.home_market(ctx.institution_id)
                 AND (ctx.products IS NULL OR array_length(ctx.products, 1) IS NULL
                      OR request.product_id = ANY (ctx.products))));
COMMENT ON POLICY marketplace_request_select ON marketplace.request IS
  'Open requests in the bank''s own country and the member''s product scope, for a live bank only (db/086, db/111).';

-- ── 2. Bid columns and version history ───────────────────────────────────────

DROP VIEW marketplace.my_bids;

ALTER TABLE marketplace.bid ALTER COLUMN rate TYPE numeric(9,6);
ALTER TABLE marketplace.loan_pipeline ALTER COLUMN deal_rate TYPE numeric(8,6);
ALTER TABLE marketplace.bid
  ADD COLUMN version integer NOT NULL DEFAULT 1,
  ADD COLUMN improved_at timestamptz,
  ADD COLUMN via_action_id uuid REFERENCES governance.action(id) ON DELETE SET NULL,
  ADD COLUMN closed_reason text CHECK (closed_reason IN
    ('another_offer','withdrawn','lapsed','client_cancelled','no_decision'));
CREATE INDEX bid_via_action_id_idx ON marketplace.bid (via_action_id) WHERE via_action_id IS NOT NULL;
CREATE INDEX bid_live_expires_idx ON marketplace.bid (expires_at) WHERE status IN ('submitted','under_review');

CREATE TABLE marketplace.bid_version (
  bid_id          uuid NOT NULL REFERENCES marketplace.bid(id) ON DELETE CASCADE,
  version         integer NOT NULL,
  institution_id  uuid NOT NULL REFERENCES institution.institution(id),
  rate            numeric(9,6) NOT NULL,
  rate_type       text NOT NULL,
  amount_offered  numeric(20,6) NOT NULL,
  term_months     integer NOT NULL,
  fee_structure   jsonb NOT NULL DEFAULT '{}',
  expires_at      timestamptz,
  action_id       uuid REFERENCES governance.action(id) ON DELETE SET NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (bid_id, version)
);
CREATE INDEX bid_version_institution_idx ON marketplace.bid_version (institution_id);
CREATE INDEX bid_version_action_idx ON marketplace.bid_version (action_id) WHERE action_id IS NOT NULL;
COMMENT ON TABLE marketplace.bid_version IS 'Every set of terms a borrower was shown for a bid. Written by trigger; never edited.';
ALTER TABLE marketplace.bid_version ENABLE ROW LEVEL SECURITY;
-- Same visibility as the bid itself: marketplace.bid's own policy decides (product scope included).
CREATE POLICY bid_version_select ON marketplace.bid_version FOR SELECT TO authenticated
  USING (EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.id = bid_version.bid_id));
CREATE POLICY bid_version_service ON marketplace.bid_version FOR ALL TO portal_service USING (true) WITH CHECK (true);
CREATE POLICY bid_version_ci ON marketplace.bid_version FOR SELECT TO ci_readonly USING (true);
REVOKE ALL ON marketplace.bid_version FROM PUBLIC, anon, authenticated;
GRANT SELECT ON marketplace.bid_version TO authenticated, ci_readonly;
GRANT SELECT, INSERT, UPDATE, DELETE ON marketplace.bid_version TO portal_service;

-- ── 3. The quote: what the borrower pays ─────────────────────────────────────

-- p_fees: [{"label","type":"fixed"|"percent","value","when":"upfront"|"monthly"}]
-- percent is of the amount offered, upfront only. Fees paid upfront are money the borrower
-- does not have the use of, so they raise the APR. Nominal APR = 12 x the monthly rate;
-- effective = compounded over the year. Rates are fractions.
CREATE FUNCTION marketplace.bid_quote(
  p_pricing text, p_rate numeric, p_amount numeric, p_term integer, p_fees jsonb, p_apr_method text)
  RETURNS jsonb LANGUAGE plpgsql IMMUTABLE SET search_path TO 'pg_catalog'
AS $$
declare
  f jsonb; v_amt numeric; v_lines jsonb := '[]'; v_up numeric := 0; v_mon numeric := 0;
  i float8 := p_rate::float8 / 12; pmt numeric; v_net float8; v_pay float8;
  lo float8 := 0; hi float8 := 1; mid float8; pv float8; v_apr numeric; v_total numeric;
begin
  for f in select value from jsonb_array_elements(coalesce(p_fees, '[]'::jsonb)) loop
    v_amt := case when f ->> 'type' = 'percent' then round(p_amount * (f ->> 'value')::numeric / 100, 2)
                  else round((f ->> 'value')::numeric, 2) end;
    if f ->> 'when' = 'monthly' then v_mon := v_mon + v_amt; else v_up := v_up + v_amt; end if;
    v_lines := v_lines || jsonb_build_object('label', f ->> 'label', 'when', coalesce(f ->> 'when', 'upfront'), 'amount', v_amt);
  end loop;

  if p_pricing <> 'instalment_loan' then
    return jsonb_build_object('pricing', p_pricing, 'fees', v_lines, 'upfront_fees', v_up, 'monthly_fees', v_mon);
  end if;

  pmt := round((case when i = 0 then p_amount::float8 / p_term
                     else p_amount::float8 * i / (1 - power(1 + i, -p_term)) end)::numeric, 2);
  v_total := round(pmt * p_term + v_mon * p_term + v_up, 2);
  v_net := (p_amount - v_up)::float8;
  v_pay := (pmt + v_mon)::float8;
  if v_net > 0 then
    for n in 1..80 loop
      mid := (lo + hi) / 2;
      pv := case when mid < 1e-12 then v_pay * p_term else v_pay * (1 - power(1 + mid, -p_term)) / mid end;
      if pv > v_net then lo := mid; else hi := mid; end if;
    end loop;
    v_apr := round((case when p_apr_method = 'effective' then power(1 + lo, 12) - 1 else lo * 12 end)::numeric, 4);
    -- Rounding the instalment to the cent must not show an APR a hair under the rate.
    if v_up = 0 and v_mon = 0 and p_apr_method = 'nominal' then v_apr := round(p_rate, 4); end if;
  end if;
  return jsonb_build_object('pricing', p_pricing, 'fees', v_lines, 'upfront_fees', v_up, 'monthly_fees', v_mon,
    'monthly_repayment', pmt, 'monthly_total', pmt + v_mon, 'total_repaid', v_total,
    'cost_of_credit', v_total - p_amount, 'apr', v_apr, 'apr_method', p_apr_method);
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.bid_quote(text, numeric, numeric, integer, jsonb, text) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION marketplace.bid_quote(text, numeric, numeric, integer, jsonb, text) TO authenticated, portal_service;

-- Checks the fee_structure a bank sent and returns the stored form, quote included.
-- Refuses rather than guesses: an unknown key could be a fee the APR would then leave out.
CREATE FUNCTION marketplace.bid_terms(
  p_institution uuid, p_request uuid, p_rate numeric, p_rate_type text, p_amount numeric, p_term integer, p_fee_structure jsonb)
  RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
declare
  fs jsonb := coalesce(p_fee_structure, '{}'); f jsonb; k text; v_fees jsonb := '[]';
  v_ref jsonb; rr record; v_margin numeric; r record; q jsonb; v_late text; v_up numeric := 0;
begin
  select rq.country, p.pricing, m.apr_method, m.apr_label, m.apr_note, m.late_charges_required, m.reference_required
    into r from marketplace.request rq
    join catalog.product p on p.id = rq.product_id
    left join catalog.market_rule m on m.country = rq.country
   where rq.id = p_request;
  if not found then raise exception 'BID_REFUSED: This request was not found.'; end if;

  if p_rate is null or p_rate < 0 or p_rate > 1 then
    raise exception 'BID_REFUSED: Give the rate as a fraction between 0 and 1 (0.0875 is 8.75 %%).';
  end if;
  if p_rate_type is null or p_rate_type not in ('fixed','variable') then
    raise exception 'BID_REFUSED: The rate must be fixed or variable.';
  end if;
  if coalesce(p_amount, 0) <= 0 then raise exception 'BID_REFUSED: Enter an amount above zero.'; end if;
  if coalesce(p_term, 0) <= 0 or p_term > 600 then raise exception 'BID_REFUSED: Enter a term between 1 and 600 months.'; end if;
  if jsonb_typeof(fs) <> 'object' then raise exception 'BID_REFUSED: fee_structure must be an object.'; end if;
  for k in select jsonb_object_keys(fs) loop
    if k not in ('fees','reference','late_charges','quote') then
      raise exception 'BID_REFUSED: fee_structure has an unknown field "%". Use fees, reference and late_charges.', left(k, 40);
    end if;
  end loop;

  if fs ? 'fees' and jsonb_typeof(fs -> 'fees') <> 'null' then
    if jsonb_typeof(fs -> 'fees') <> 'array' or jsonb_array_length(fs -> 'fees') > 12 then
      raise exception 'BID_REFUSED: fees must be a list of at most 12.';
    end if;
    for f in select value from jsonb_array_elements(fs -> 'fees') loop
      if jsonb_typeof(f) <> 'object' or char_length(btrim(coalesce(f ->> 'label', ''))) not between 1 and 60 then
        raise exception 'BID_REFUSED: Every fee needs a name of up to 60 characters.';
      end if;
      if coalesce(f ->> 'type', '') not in ('fixed','percent') or coalesce(f ->> 'when', 'upfront') not in ('upfront','monthly') then
        raise exception 'BID_REFUSED: The fee "%" must be fixed or percent, paid upfront or monthly.', f ->> 'label';
      end if;
      if jsonb_typeof(f -> 'value') is distinct from 'number' or (f ->> 'value')::numeric <= 0
         or (f ->> 'type' = 'percent' and ((f ->> 'value')::numeric > 100 or f ->> 'when' = 'monthly')) then
        raise exception 'BID_REFUSED: Check the value of the fee "%". A percentage is taken once, upfront.', f ->> 'label';
      end if;
      if coalesce(f ->> 'when', 'upfront') = 'upfront' then
        v_up := v_up + case when f ->> 'type' = 'percent' then p_amount * (f ->> 'value')::numeric / 100 else (f ->> 'value')::numeric end;
      end if;
      v_fees := v_fees || jsonb_build_object('label', btrim(f ->> 'label'), 'type', f ->> 'type',
                                             'value', f -> 'value', 'when', coalesce(f ->> 'when', 'upfront'));
    end loop;
    if v_up >= p_amount then raise exception 'BID_REFUSED: The upfront fees are as large as the amount offered.'; end if;
  end if;

  v_ref := fs -> 'reference';
  if v_ref is not null and jsonb_typeof(v_ref) <> 'null' then
    if jsonb_typeof(v_ref -> 'margin_pct') is distinct from 'number' then
      raise exception 'BID_REFUSED: Give the margin over the reference rate.';
    end if;
    v_margin := (v_ref ->> 'margin_pct')::numeric;
    select x.code, x.label, x.rate_pct into rr from institution.reference_rate x
     where x.institution_id = p_institution and x.code = v_ref ->> 'code' and x.is_active;
    if not found then raise exception 'BID_REFUSED: That reference rate is not one of your active reference rates.'; end if;
    if abs(rr.rate_pct + v_margin - p_rate * 100) > 0.005 then
      raise exception 'BID_REFUSED: % is now % %%, so % plus your margin is no longer the rate you entered. Price the offer again.',
        rr.label, trim_scale(rr.rate_pct), rr.label;
    end if;
    v_ref := jsonb_build_object('code', rr.code, 'label', rr.label, 'rate_pct', trim_scale(rr.rate_pct), 'margin_pct', trim_scale(v_margin));
  else
    v_ref := null;
  end if;
  if v_ref is null and r.reference_required and r.pricing <> 'pays_customer' then
    raise exception 'BID_REFUSED: In this market an offer must state the reference rate and your margin over it.';
  end if;

  v_late := nullif(btrim(coalesce(fs ->> 'late_charges', '')), '');
  if char_length(v_late) > 500 then raise exception 'BID_REFUSED: Keep the late payment charges under 500 characters.'; end if;
  if v_late is null and r.late_charges_required and r.pricing <> 'pays_customer' then
    raise exception 'BID_REFUSED: In this market an offer must state what late payment costs.';
  end if;

  q := marketplace.bid_quote(r.pricing, p_rate, p_amount, p_term, v_fees, coalesce(r.apr_method, 'nominal'));
  -- The wording travels with the figure: the borrower's app needs no copy of it, and an
  -- offer keeps the words it was made with when the country's setting changes later.
  if q ->> 'apr' is not null then
    q := q || jsonb_build_object('apr_label', coalesce(r.apr_label, 'APR'), 'apr_note', nullif(r.apr_note, ''));
  end if;
  return jsonb_strip_nulls(jsonb_build_object('fees', v_fees, 'reference', v_ref, 'late_charges', v_late, 'quote', q));
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.bid_terms(uuid, uuid, numeric, text, numeric, integer, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.bid_terms(uuid, uuid, numeric, text, numeric, integer, jsonb) TO portal_service;

-- Whatever writes a bid, its quote and its end date are worked out here.
CREATE FUNCTION marketplace.bid_set_terms() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
declare m record;
begin
  new.fee_structure := marketplace.bid_terms(new.institution_id, new.request_id, new.rate, new.rate_type,
                                             new.amount_offered, new.term_months, new.fee_structure);
  if tg_op = 'INSERT' or new.rate_valid_days is distinct from old.rate_valid_days then
    select coalesce(x.default_validity_days, 30) as d, coalesce(x.max_validity_days, 365) as mx into m
      from marketplace.request r left join catalog.market_rule x on x.country = r.country where r.id = new.request_id;
    new.rate_valid_days := coalesce(new.rate_valid_days, m.d);
    if new.rate_valid_days < 1 or new.rate_valid_days > m.mx then
      raise exception 'BID_REFUSED: An offer can stay valid for 1 to % days.', m.mx;
    end if;
    new.expires_at := now() + make_interval(days => new.rate_valid_days);
  end if;
  return new;
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.bid_set_terms() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER bid_set_terms BEFORE INSERT OR UPDATE OF rate, rate_type, amount_offered, term_months, fee_structure, rate_valid_days
  ON marketplace.bid FOR EACH ROW EXECUTE FUNCTION marketplace.bid_set_terms();

CREATE FUNCTION marketplace.bid_record_version() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
begin
  insert into marketplace.bid_version (bid_id, version, institution_id, rate, rate_type, amount_offered, term_months,
                                       fee_structure, expires_at, action_id)
  values (new.id, new.version, new.institution_id, new.rate, new.rate_type, new.amount_offered, new.term_months,
          new.fee_structure, new.expires_at, new.via_action_id);
  return null;
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.bid_record_version() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER bid_record_version_insert AFTER INSERT ON marketplace.bid
  FOR EACH ROW EXECUTE FUNCTION marketplace.bid_record_version();
CREATE TRIGGER bid_record_version_update AFTER UPDATE OF version ON marketplace.bid
  FOR EACH ROW WHEN (new.version IS DISTINCT FROM old.version) EXECUTE FUNCTION marketplace.bid_record_version();

-- An improved offer passes the same gates as a new one.
CREATE TRIGGER trg_guard_bid_window_terms BEFORE UPDATE OF version ON marketplace.bid
  FOR EACH ROW EXECUTE FUNCTION marketplace.guard_bid_window();
CREATE TRIGGER trg_guard_bid_compliance_terms BEFORE UPDATE OF version ON marketplace.bid
  FOR EACH ROW EXECUTE FUNCTION marketplace.guard_bid_compliance();
CREATE TRIGGER trg_guard_bid_product_limits_terms BEFORE UPDATE OF version ON marketplace.bid
  FOR EACH ROW EXECUTE FUNCTION marketplace.guard_bid_product_limits();

-- ── 4. May this bank bid on this request? ────────────────────────────────────

-- The bank-level rules, for every channel. NULL = yes; otherwise the reason, in plain words.
CREATE FUNCTION marketplace.bid_market_problem(p_institution uuid, p_request uuid) RETURNS text
  LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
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
  return null;
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.bid_market_problem(uuid, uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.bid_market_problem(uuid, uuid) TO portal_service;

CREATE FUNCTION marketplace.guard_bid_market() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
declare v text := marketplace.bid_market_problem(new.institution_id, new.request_id);
begin
  if v is not null then raise exception 'BID_REFUSED: %', v; end if;
  return new;
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.guard_bid_market() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER trg_guard_bid_market BEFORE INSERT OR UPDATE OF version ON marketplace.bid
  FOR EACH ROW EXECUTE FUNCTION marketplace.guard_bid_market();

-- The terms an improvement would leave the bid with: what the bank sent over what stands.
-- Conditions, late charges, term and rate type stay as the borrower already saw them.
CREATE FUNCTION marketplace.improved_terms(p_bid marketplace.bid, p jsonb) RETURNS jsonb
  LANGUAGE sql STABLE SET search_path TO 'pg_catalog'
AS $$
  select jsonb_build_object(
    'rate', coalesce(p -> 'rate', to_jsonb(p_bid.rate)), 'rate_type', p_bid.rate_type,
    'amount_offered', coalesce(p -> 'amount_offered', to_jsonb(p_bid.amount_offered)),
    'term_months', p_bid.term_months,
    'rate_valid_days', coalesce(p -> 'rate_valid_days', to_jsonb(p_bid.rate_valid_days)),
    'fee_structure', jsonb_strip_nulls(jsonb_build_object(
       'fees', coalesce(p -> 'fee_structure' -> 'fees', p_bid.fee_structure -> 'fees'),
       'reference', case when p ? 'fee_structure' then p -> 'fee_structure' -> 'reference' else p_bid.fee_structure -> 'reference' end,
       'late_charges', p_bid.fee_structure -> 'late_charges')))
$$;
REVOKE EXECUTE ON FUNCTION marketplace.improved_terms(marketplace.bid, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.improved_terms(marketplace.bid, jsonb) TO portal_service;

-- Everything that would stop this offer, checked before it is queued or placed.
-- p_kind: 'submit' (payload.request_id) or 'improve' (payload.bid_id). NULL = fine.
-- p_action: the action being executed, left out of the "already waiting" check.
CREATE FUNCTION marketplace.bid_problem(p_institution uuid, p_kind text, p jsonb, p_action uuid DEFAULT NULL) RETURNS text
  LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
declare
  r marketplace.request%rowtype; b marketplace.bid%rowtype; m catalog.market_rule%rowtype;
  c record; v text; t jsonb; qn jsonb; qo jsonb; v_req uuid; v_pricing text;
begin
  if p_kind = 'improve' then
    select * into b from marketplace.bid x where x.id = (p ->> 'bid_id')::uuid and x.institution_id = p_institution;
    if not found then return 'This offer was not found.'; end if;
    v_req := b.request_id;
  else
    v_req := (p ->> 'request_id')::uuid;
  end if;
  select * into r from marketplace.request x where x.id = v_req;
  if not found then return 'This request was not found.'; end if;
  if p_kind = 'improve' and b.status not in ('submitted','under_review') then
    return format('This offer is %s and can no longer be changed.', replace(b.status, '_', ' '));
  end if;
  if r.status <> 'bidding' or r.bid_window_closes_at <= now() then return 'Bidding on this request has closed.'; end if;

  v := marketplace.bid_market_problem(p_institution, v_req);
  if v is not null then return v; end if;
  select x.can_bid, x.is_approved, x.missing_docs into c from institution.compliance x where x.institution_id = p_institution;
  if not found or not coalesce(c.can_bid, false) then
    return case when not coalesce(c.is_approved, false) then 'Your bank is not approved to bid yet, or is suspended.'
                else 'Documents are missing or not approved: ' || array_to_string(c.missing_docs, ', ') || '.' end;
  end if;
  if exists (select 1 from governance.action a
              where a.institution_id = p_institution and a.status = 'pending' and a.expires_at > now()
                and a.id is distinct from p_action
                and ((a.category = 'bid.submit' and a.payload ->> 'request_id' = v_req::text)
                  or (a.category in ('bid.improve','bid.withdraw') and a.payload ->> 'bid_id' = b.id::text))) then
    return case when p_kind = 'improve' then 'A change to this offer is already waiting for approval.'
                else 'An offer on this request is already waiting for approval.' end;
  end if;

  if p_kind = 'submit' then
    if exists (select 1 from marketplace.bid x where x.institution_id = p_institution and x.request_id = v_req) then
      return 'Your bank already made an offer on this request.';
    end if;
    t := p;
  else
    select * into m from catalog.market_rule x where x.country = r.country;
    if b.version > m.max_improvements then
      return case when m.max_improvements = 0 then 'Offers cannot be changed in this market.'
                  else format('This offer has already been improved. The limit is %s.', m.max_improvements) end;
    end if;
    if exists (select 1 from marketplace.bid_allocation x where x.bid_id = b.id) then
      return 'An offer split across several products cannot be improved.';
    end if;
    t := marketplace.improved_terms(b, p);
  end if;

  -- Raises BID_REFUSED with the reason when the fees, reference or rate are not right.
  qn := marketplace.bid_terms(p_institution, v_req, (t ->> 'rate')::numeric, coalesce(t ->> 'rate_type', 'fixed'),
          (t ->> 'amount_offered')::numeric, (t ->> 'term_months')::int, t -> 'fee_structure') -> 'quote';
  select coalesce(x.max_validity_days, 365) into c from catalog.market_rule x where x.country = r.country;
  if (t ->> 'rate_valid_days') is not null and (t ->> 'rate_valid_days')::int not between 1 and c.coalesce then
    return format('An offer can stay valid for 1 to %s days.', c.coalesce);
  end if;
  v := marketplace.bid_limit_problem(p_institution, r.product_id, (t ->> 'rate')::numeric,
                                     (t ->> 'amount_offered')::numeric, (t ->> 'term_months')::int);
  if v is not null then return 'Outside your product limits: ' || v || '.'; end if;

  if p_kind = 'improve' then
    select x.pricing into v_pricing from catalog.product x where x.id = r.product_id;
    -- Compare like with like: the standing terms worked out by today's method.
    qo := marketplace.bid_quote(v_pricing, b.rate, b.amount_offered, b.term_months, b.fee_structure -> 'fees',
                                coalesce(m.apr_method, 'nominal'));
    if (t ->> 'amount_offered')::numeric < b.amount_offered then return 'An improved offer cannot be for less money.'; end if;
    if now() + make_interval(days => (t ->> 'rate_valid_days')::int) < b.expires_at
       and p ? 'rate_valid_days' then return 'An improved offer cannot end sooner than the one it replaces.'; end if;
    if v_pricing = 'pays_customer' then
      if (t ->> 'rate')::numeric < b.rate then return 'An improved offer cannot pay a lower rate.'; end if;
      if (qn ->> 'upfront_fees')::numeric > (qo ->> 'upfront_fees')::numeric
         or (qn ->> 'monthly_fees')::numeric > (qo ->> 'monthly_fees')::numeric then return 'An improved offer cannot add fees.'; end if;
      if (t ->> 'rate')::numeric = b.rate and (t ->> 'amount_offered')::numeric = b.amount_offered
         and (qn ->> 'upfront_fees') = (qo ->> 'upfront_fees') and (qn ->> 'monthly_fees') = (qo ->> 'monthly_fees') then
        return 'Nothing is better for the client yet. Raise the rate or the amount, or lower a fee.';
      end if;
    else
      if (t ->> 'rate')::numeric > b.rate then return 'An improved offer cannot have a higher rate.'; end if;
      if v_pricing = 'instalment_loan' then
        if (qn ->> 'apr') is null or (qn ->> 'apr')::numeric > (qo ->> 'apr')::numeric then
          return format('An improved offer cannot have a higher %s.', coalesce(m.apr_label, 'APR'));
        end if;
        -- The same loan must not cost more, even where rounding leaves the APR unchanged.
        if (t ->> 'amount_offered')::numeric = b.amount_offered
           and (qn ->> 'total_repaid')::numeric > (qo ->> 'total_repaid')::numeric then
          return 'An improved offer cannot cost the client more in total.';
        end if;
        if (t ->> 'amount_offered')::numeric = b.amount_offered
           and (qn ->> 'total_repaid')::numeric = (qo ->> 'total_repaid')::numeric then
          return 'Nothing is better for the client yet. Lower the rate or a fee, or raise the amount.';
        end if;
      elsif (qn ->> 'upfront_fees')::numeric > (qo ->> 'upfront_fees')::numeric
         or (qn ->> 'monthly_fees')::numeric > (qo ->> 'monthly_fees')::numeric then
        return 'An improved offer cannot add fees.';
      elsif (t ->> 'rate')::numeric = b.rate and (t ->> 'amount_offered')::numeric = b.amount_offered
         and (qn ->> 'upfront_fees') = (qo ->> 'upfront_fees') and (qn ->> 'monthly_fees') = (qo ->> 'monthly_fees') then
        return 'Nothing is better for the client yet. Lower the rate or a fee, or raise the amount.';
      end if;
    end if;
  end if;
  return null;
exception when raise_exception then
  return regexp_replace(sqlerrm, '^BID_REFUSED: ', '');
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.bid_problem(uuid, text, jsonb, uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.bid_problem(uuid, text, jsonb, uuid) TO portal_service;

-- Called where an offer enters: takes a lock per bank and request so two people pressing
-- Submit together cannot both pass, then refuses with the reason.
CREATE FUNCTION marketplace.require_bid_ok(p_institution uuid, p_category text, p jsonb, p_action uuid DEFAULT NULL) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
declare v text; v_req text;
begin
  v_req := coalesce(p ->> 'request_id', (select b.request_id::text from marketplace.bid b
                                           where b.id = (p ->> 'bid_id')::uuid and b.institution_id = p_institution), '');
  perform pg_advisory_xact_lock(hashtextextended('bid:' || p_institution::text || ':' || v_req, 0));
  v := marketplace.bid_problem(p_institution, case p_category when 'bid.improve' then 'improve' else 'submit' end, p, p_action);
  if v is not null then raise exception 'BID_REFUSED: %', v; end if;
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.require_bid_ok(uuid, text, jsonb, uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.require_bid_ok(uuid, text, jsonb, uuid) TO portal_service;

-- ── 5. Governance: place and improve ─────────────────────────────────────────

INSERT INTO governance.four_eyes_catalog (category, label, screen, maker_module, locked, default_on, sort_order)
VALUES ('bid.improve', 'Improve a bid', 'Bids', 'inst:marketplace', false, true, 15)
ON CONFLICT (category) DO NOTHING;

CREATE FUNCTION marketplace.place_from_action(a governance.action) RETURNS uuid
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
declare v_id uuid; l jsonb; p jsonb := a.payload;
begin
  perform marketplace.require_bid_ok(a.institution_id, 'bid.submit', p, a.id);
  insert into marketplace.bid (request_id, institution_id, submitted_by, rate, rate_type, rate_valid_days, amount_offered,
                               term_months, conditions, fee_structure, submitted_via, idempotency_key, via_action_id)
  values ((p ->> 'request_id')::uuid, a.institution_id,
          (select m.id from institution.member m where m.id = a.maker_id),
          (p ->> 'rate')::numeric, coalesce(p ->> 'rate_type', 'fixed'), (p ->> 'rate_valid_days')::int,
          (p ->> 'amount_offered')::numeric, (p ->> 'term_months')::int,
          coalesce(nullif(p -> 'conditions', 'null'), '{}'), coalesce(nullif(p -> 'fee_structure', 'null'), '{}'),
          coalesce(p ->> 'submitted_via', 'portal'), p ->> 'idempotency_key', a.id)
  returning id into v_id;
  -- Benefits are snapshotted by trg_snapshot_bid_benefits (db/028).
  if jsonb_typeof(p -> 'allocations') = 'array' then
    for l in select value from jsonb_array_elements(p -> 'allocations') loop
      insert into marketplace.bid_allocation (bid_id, product_id, amount_offered, rate, term_months)
      values (v_id, catalog.product_id_for_app_type(l ->> 'product_type'), (l ->> 'amount_offered')::numeric,
              nullif(l ->> 'rate', '')::numeric, nullif(l ->> 'term_months', '')::int);
    end loop;
  end if;
  return v_id;
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.place_from_action(governance.action) FROM PUBLIC, anon, authenticated;

CREATE FUNCTION marketplace.improve_from_action(a governance.action) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
declare b marketplace.bid%rowtype; t jsonb;
begin
  -- Same lock order as accept_bid (request, then bid): an acceptance and an improvement
  -- arriving together happen one after the other.
  perform 1 from marketplace.request r
    join marketplace.bid x on x.request_id = r.id
   where x.id = (a.payload ->> 'bid_id')::uuid and x.institution_id = a.institution_id for update of r;
  select * into b from marketplace.bid x
   where x.id = (a.payload ->> 'bid_id')::uuid and x.institution_id = a.institution_id for update;
  perform marketplace.require_bid_ok(a.institution_id, 'bid.improve', a.payload, a.id);
  t := marketplace.improved_terms(b, a.payload);
  update marketplace.bid
     set rate = (t ->> 'rate')::numeric, amount_offered = (t ->> 'amount_offered')::numeric,
         fee_structure = t -> 'fee_structure', version = version + 1, improved_at = now(), via_action_id = a.id,
         rate_valid_days = (t ->> 'rate_valid_days')::int,
         expires_at = case when a.payload ? 'rate_valid_days'
                           then now() + make_interval(days => (t ->> 'rate_valid_days')::int) else expires_at end
   where id = b.id;
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.improve_from_action(governance.action) FROM PUBLIC, anon, authenticated;

-- What the approver reads. Money in the request's currency.
CREATE FUNCTION governance.describe_bid(p_institution uuid, p_kind text, p jsonb) RETURNS jsonb
  LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
declare
  b marketplace.bid%rowtype; t jsonb; o jsonb; n jsonb; v_req uuid; r record; rows jsonb := '[]'; x jsonb; oq jsonb; nq jsonb;
  pct constant text := 'FM990.0099';
begin
  if p_kind = 'improve' then
    select * into b from marketplace.bid y where y.id = (p ->> 'bid_id')::uuid and y.institution_id = p_institution;
    if not found then raise exception 'bid not found'; end if;
    v_req := b.request_id; t := marketplace.improved_terms(b, p);
    o := b.fee_structure; oq := o -> 'quote';
  else
    v_req := (p ->> 'request_id')::uuid; t := p;
  end if;
  select q.currency::text as ccy, pr.label, coalesce(q.consumer_ref, left(q.id::text, 8)) as ref into r
    from marketplace.request q join catalog.product pr on pr.id = q.product_id where q.id = v_req;
  n := marketplace.bid_terms(p_institution, v_req, (t ->> 'rate')::numeric, coalesce(t ->> 'rate_type', 'fixed'),
         (t ->> 'amount_offered')::numeric, (t ->> 'term_months')::int, t -> 'fee_structure');
  nq := n -> 'quote';
  rows := rows
    || governance._row('Amount offered', case when b.id is not null then r.ccy || ' ' || to_char(b.amount_offered, 'FM999,999,999,990.00') end,
                       r.ccy || ' ' || to_char((t ->> 'amount_offered')::numeric, 'FM999,999,999,990.00'))
    || governance._row('Interest rate', case when b.id is not null then to_char(b.rate * 100, pct) || '% ' || b.rate_type end,
                       to_char((t ->> 'rate')::numeric * 100, pct) || '% ' || coalesce(t ->> 'rate_type', 'fixed'))
    || governance._row('Priced from', case when o ? 'reference' then (o -> 'reference' ->> 'label') || ' ' || (o -> 'reference' ->> 'rate_pct') || '% + ' || (o -> 'reference' ->> 'margin_pct') || '%' end,
                       case when n ? 'reference' then (n -> 'reference' ->> 'label') || ' ' || (n -> 'reference' ->> 'rate_pct') || '% + ' || (n -> 'reference' ->> 'margin_pct') || '%' end)
    || governance._row('Term', case when b.id is not null then b.term_months || ' months' end, (t ->> 'term_months') || ' months')
    || governance._row('Fees',
         (select string_agg((e ->> 'label') || ' ' || r.ccy || ' ' || to_char((e ->> 'amount')::numeric, 'FM999,999,990.00') || case when e ->> 'when' = 'monthly' then ' a month' else '' end, '; ') from jsonb_array_elements(oq -> 'fees') e),
         coalesce((select string_agg((e ->> 'label') || ' ' || r.ccy || ' ' || to_char((e ->> 'amount')::numeric, 'FM999,999,990.00') || case when e ->> 'when' = 'monthly' then ' a month' else '' end, '; ') from jsonb_array_elements(nq -> 'fees') e), 'None'))
    || governance._row('Monthly repayment', case when oq ? 'monthly_total' then r.ccy || ' ' || to_char((oq ->> 'monthly_total')::numeric, 'FM999,999,990.00') end,
                       case when nq ? 'monthly_total' then r.ccy || ' ' || to_char((nq ->> 'monthly_total')::numeric, 'FM999,999,990.00') end)
    || governance._row(coalesce(nq ->> 'apr_label', 'APR'), to_char((oq ->> 'apr')::numeric * 100, pct) || '%', to_char((nq ->> 'apr')::numeric * 100, pct) || '%')
    || governance._row('Valid for', case when b.id is not null and p ? 'rate_valid_days' then b.rate_valid_days || ' days' end,
                       case when p_kind = 'submit' or p ? 'rate_valid_days' then (t ->> 'rate_valid_days') || ' days' end)
    || governance._row('Late payment', null, case when p_kind = 'submit' then n ->> 'late_charges' end)
    || governance._row('Conditions', null, case when jsonb_typeof(p -> 'conditions') = 'string' then nullif(p ->> 'conditions', '')
         else nullif(coalesce(p -> 'conditions' ->> 'notes', p -> 'conditions' ->> 'text', ''), '') end);
  if jsonb_typeof(p -> 'allocations') = 'array' then
    for x in select value from jsonb_array_elements(p -> 'allocations') loop
      rows := rows || governance._row('Split: ' || replace(x ->> 'product_type', '_', ' '), null,
        r.ccy || ' ' || to_char((x ->> 'amount_offered')::numeric, 'FM999,999,999,990.00')
        || coalesce(' at ' || to_char(nullif(x ->> 'rate', '')::numeric * 100, pct) || '%', ''));
    end loop;
  end if;
  return jsonb_build_object('label', r.label || ' for ' || r.ref, 'rows', rows,
    'before', case when b.id is not null then jsonb_build_object('status', b.status, 'rate', b.rate, 'amount_offered', b.amount_offered,
                                                                 'term_months', b.term_months, 'version', b.version) end);
end $$;
REVOKE EXECUTE ON FUNCTION governance.describe_bid(uuid, text, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION governance.describe_bid(uuid, text, jsonb) TO portal_service;

-- Long live functions are patched in place, each edit anchored so a surprise stops the migration.
CREATE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '111: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

DO $mig$
DECLARE d text; a int; z int; fn regprocedure;
BEGIN
  -- describe_change: the bid.submit branch becomes describe_bid, for submit and improve.
  fn := 'governance.describe_change(text,uuid,jsonb)'::regprocedure;
  d := pg_get_functiondef(fn);
  a := position('  when ''bid.submit'' then' in d); z := position('  when ''bid.withdraw'' then' in d);
  IF a = 0 OR z <= a THEN RAISE EXCEPTION '111: describe_change is not as expected'; END IF;
  EXECUTE substr(d, 1, a - 1) ||
$new$  when 'bid.submit', 'bid.improve' then
    v_before := governance.describe_bid(p_institution, split_part(p_category, '.', 2), p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

$new$ || substr(d, z);
  PERFORM pg_temp.patch(fn, 'governance._money(v_before->>''amount_offered'')',
    '(select rq.currency || '' '' || to_char((v_before->>''amount_offered'')::numeric, ''FM999,999,999,990.00'')
                         from marketplace.bid bd join marketplace.request rq on rq.id = bd.request_id where bd.id = (p->>''bid_id'')::uuid)');

  -- _execute_action: place through place_from_action; new branch for improvements.
  fn := 'institution._execute_action(uuid)'::regprocedure;
  d := pg_get_functiondef(fn);
  a := position('    WHEN ''bid.submit'' THEN' in d); z := position('    WHEN ''bid.withdraw'' THEN' in d);
  IF a = 0 OR z <= a THEN RAISE EXCEPTION '111: _execute_action is not as expected'; END IF;
  EXECUTE substr(d, 1, a - 1) ||
$new$    WHEN 'bid.submit' THEN
      PERFORM marketplace.place_from_action(a);

    WHEN 'bid.improve' THEN
      PERFORM marketplace.improve_from_action(a);

$new$ || substr(d, z);
  PERFORM pg_temp.patch(fn, 'withdraw_reason = a.payload->>''reason''',
    'withdraw_reason = a.payload->>''reason'', closed_reason = ''withdrawn''');

  -- submit: the maker needs the screen's module whether or not a second person approves;
  -- a bid must be one the bank could place, in a product this person may price.
  fn := 'governance.submit(text,text,uuid,jsonb,text,text)'::regprocedure;
  PERFORM pg_temp.patch(fn, '  v_d := governance.describe_change(p_category, v_ctx.institution_id, p_payload);',
$new$  select * into v_cat from governance.four_eyes_catalog where category = p_category;
  if not v_ctx.is_admin
     and v_cat.maker_module is not null
     and not (v_cat.maker_module = any (coalesce(v_ctx.modules, '{}'))) then
    raise exception 'You do not have access to %', v_cat.label;
  end if;

  if p_category in ('bid.submit', 'bid.improve') then
    if exists (select 1 from institution.current_member_ctx_v2() c2, marketplace.request rq
                where rq.id = coalesce((p_payload ->> 'request_id')::uuid,
                                       (select b.request_id from marketplace.bid b where b.id = (p_payload ->> 'bid_id')::uuid))
                  and cardinality(c2.products) > 0 and not (rq.product_id = any (c2.products))) then
      raise exception 'BID_REFUSED: Your group does not price this product.';
    end if;
    perform marketplace.require_bid_ok(v_ctx.institution_id, p_category, p_payload);
  end if;

  v_d := governance.describe_change(p_category, v_ctx.institution_id, p_payload);$new$);
  PERFORM pg_temp.patch(fn, '    return v_id;
  end if;

  select * into v_cat from governance.four_eyes_catalog where category = p_category;
  if not v_ctx.is_admin
     and v_cat.maker_module is not null
     and not (v_cat.maker_module = any (coalesce(v_ctx.modules, ''{}''))) then
    raise exception ''You do not have access to %'', v_cat.label;
  end if;
', '    return v_id;
  end if;
');

  -- autobid: refused up front, with the reason in the activity log, instead of at approval.
  PERFORM pg_temp.patch('autobid.queue_bid(uuid,uuid,uuid,jsonb,text)'::regprocedure,
    '  v_d := governance.describe_change(''bid.submit'', p_institution_id, p_payload);',
    '  perform marketplace.require_bid_ok(p_institution_id, ''bid.submit'', p_payload);
  v_d := governance.describe_change(''bid.submit'', p_institution_id, p_payload);');

  -- A market where lenders must be named overrides the bank's choice.
  PERFORM pg_temp.patch('marketplace.bid_set_disclosure()'::regprocedure,
    '    NEW.disclosure := coalesce(NEW.disclosure, ''named'');',
    '    NEW.disclosure := coalesce(NEW.disclosure, ''named'');
    IF EXISTS (SELECT 1 FROM marketplace.request r JOIN catalog.market_rule m ON m.country = r.country
                WHERE r.id = NEW.request_id AND m.disclosure = ''named_only'') THEN
      NEW.disclosure := ''named'';
    END IF;');
END $mig$;

-- An offer sent with an API key: the same action, the same switch, the same audit trail as a
-- person's. The maker is the member who asked for the key, so they cannot approve it either.
CREATE FUNCTION marketplace.submit_for_key(p_key uuid, p_category text, p_payload jsonb) RETURNS jsonb
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
declare k record; v_id uuid; v_d jsonb; v_bid uuid; prev record;
begin
  if p_category not in ('bid.submit','bid.improve','bid.withdraw') then raise exception 'unsupported category %', p_category; end if;
  select ak.id, ak.institution_id, ak.label, m.id as member_id into k
    from institution.api_key ak
    left join institution.member m on m.auth_user_id = ak.requested_by and m.institution_id = ak.institution_id and m.active
   where ak.id = p_key and ak.active and ak.revoked_at is null;
  if not found then raise exception 'BID_REFUSED: This API key is not active.'; end if;
  if k.member_id is null then
    raise exception 'BID_REFUSED: The person who asked for this API key is no longer an active user. Issue a new key.';
  end if;
  p_payload := coalesce(p_payload, '{}') || jsonb_build_object('submitted_via', 'api', 'api_key_id', k.id);

  -- A retry with the same key gets the first answer.
  if p_payload ->> 'idempotency_key' is not null then
    perform pg_advisory_xact_lock(hashtextextended('idem:' || k.institution_id::text || ':' || (p_payload ->> 'idempotency_key'), 0));
    select a.id, a.status, a.payload, a.category into prev from governance.action a
     where a.institution_id = k.institution_id and a.category = p_category
       and a.payload ->> 'idempotency_key' = p_payload ->> 'idempotency_key'
     order by a.created_at desc limit 1;
    if found then
      if prev.payload is distinct from p_payload then
        raise exception 'BID_REFUSED: This Idempotency-Key was already used for a different offer.';
      end if;
      return jsonb_build_object('action_id', prev.id, 'status', case prev.status when 'approved' then 'executed' else prev.status end,
        'bid_id', coalesce((select b.id from marketplace.bid b where b.via_action_id = prev.id), (prev.payload ->> 'bid_id')::uuid), 'repeat', true);
    end if;
  end if;

  if p_category in ('bid.submit','bid.improve') then
    perform marketplace.require_bid_ok(k.institution_id, p_category, p_payload);
  end if;
  v_d := governance.describe_change(p_category, k.institution_id, p_payload);
  insert into governance.action (scope, category, label, risk, institution_id, maker_id, maker_role, resource_type, resource_id,
                                 payload, payload_before, resource_label, change)
  values ('institution', p_category, left('API: ' || coalesce(k.label, 'key'), 200), 'medium', k.institution_id, k.member_id, 'api_key',
          case when p_category = 'bid.submit' then 'request' else 'bid' end,
          coalesce(p_payload ->> 'bid_id', p_payload ->> 'request_id')::uuid, p_payload,
          nullif(v_d -> 'before', 'null'), v_d ->> 'label',
          jsonb_build_object('rows', v_d -> 'rows', 'described', v_d -> 'described'))
  returning id into v_id;
  if governance.four_eyes_required(k.institution_id, p_category) then
    return jsonb_build_object('action_id', v_id, 'status', 'pending', 'repeat', false);
  end if;
  update governance.action set status = 'approved', control = 'single', checked_at = now(), updated_at = now() where id = v_id;
  perform governance.execute(v_id);
  insert into audit.event (actor_id, actor_type, actor_role, institution_id, action, resource_type, resource_id, outcome,
                           governance_action_id, metadata)
  values (null, 'system', 'api_key', k.institution_id, p_category || '.executed_single_control', 'bid', null, 'success', v_id,
          jsonb_build_object('maker_id', k.member_id, 'api_key_id', k.id, 'control', 'single'));
  select b.id into v_bid from marketplace.bid b where b.via_action_id = v_id;
  return jsonb_build_object('action_id', v_id, 'status', 'executed', 'bid_id', coalesce(v_bid, (p_payload ->> 'bid_id')::uuid), 'repeat', false);
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.submit_for_key(uuid, text, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.submit_for_key(uuid, text, jsonb) TO portal_service;

-- ── 6. Accepting, lapsing, closing ───────────────────────────────────────────

-- The last moment a borrower can accept: the market's days after the window closes, never
-- past the offer's own end date.
CREATE FUNCTION marketplace.accept_by(p_bid uuid) RETURNS timestamptz
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
  select least(b.expires_at, r.bid_window_closes_at + make_interval(days => coalesce(m.acceptance_days, 7)))
    from marketplace.bid b join marketplace.request r on r.id = b.request_id
    left join catalog.market_rule m on m.country = r.country
   where b.id = p_bid
$$;
REVOKE EXECUTE ON FUNCTION marketplace.accept_by(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.accept_by(uuid) TO portal_service;

DO $mig$
DECLARE fn regprocedure := 'marketplace.accept_bid(uuid,uuid,uuid,jsonb)'::regprocedure;
BEGIN
  PERFORM pg_temp.patch(fn, 'where id = p_bid_id and request_id = p_request_id;', 'where id = p_bid_id and request_id = p_request_id
   for update;');
  PERFORM pg_temp.patch(fn, 'elsif v_req.status <> ''bidding'' then', 'elsif v_req.status not in (''bidding'', ''closed'') then');
  PERFORM pg_temp.patch(fn, '    raise exception ''Bid % cannot be accepted (status %)'', p_bid_id, v_bid.status;
',
'    raise exception ''Bid % cannot be accepted (status %)'', p_bid_id, v_bid.status;
  elsif marketplace.accept_by(p_bid_id) < now() then
    raise exception ''OFFER_LAPSED: bid % could be accepted until %'', p_bid_id, marketplace.accept_by(p_bid_id);
');
  PERFORM pg_temp.patch(fn, '           rejection_reason = ''Another offer was accepted by the client'',',
'           rejection_reason = ''Another offer was accepted by the client'', closed_reason = ''another_offer'',');
  PERFORM pg_temp.patch(fn, 'and status not in (''withdrawn'', ''rejected'');', 'and status in (''draft'', ''submitted'', ''under_review'');');

  fn := 'marketplace.close_expired_windows()'::regprocedure;
  PERFORM pg_temp.patch(fn, 'b.status NOT IN (''withdrawn'',''rejected'')', 'b.status IN (''submitted'',''under_review'')');
  PERFORM pg_temp.patch(fn, 'WHERE category = ''bid.submit'' AND status = ''pending'' AND payload->>''request_id'' = v_row.id::text;',
'WHERE status = ''pending''
       AND ((category = ''bid.submit'' AND payload->>''request_id'' = v_row.id::text)
         OR (category = ''bid.improve'' AND payload->>''bid_id'' IN
              (SELECT b.id::text FROM marketplace.bid b WHERE b.request_id = v_row.id)));');

  PERFORM pg_temp.patch('marketplace.expire_bids_on_request_end()'::regprocedure, 'set status = ''expired''',
    'set status = ''expired'', closed_reason = case when new.status in (''cancelled'', ''withdrawn'') then ''client_cancelled'' else ''no_decision'' end');

  -- The borrower's app shows the date it can really accept until.
  PERFORM pg_temp.patch('integration.build_bid_payload(uuid)'::regprocedure, '''expires_at'', b.expires_at)', '''expires_at'', marketplace.accept_by(b.id))');

  -- Country and currency come from the request, not from a constant. A request in a currency
  -- with no market here is refused, not relabelled as rupees. And an update to a request whose
  -- window has closed no longer re-opens it.
  fn := 'marketplace.ingest_request(uuid,uuid,text,numeric,integer,numeric,timestamptz,text,timestamptz,jsonb,text,jsonb)'::regprocedure;
  PERFORM pg_temp.patch(fn, 'v_alloc_changed boolean;', 'v_alloc_changed boolean;
  v_currency text; v_country text;');
  PERFORM pg_temp.patch(fn, '  v_anon_id := p_consumer_id;', '  v_currency := coalesce((SELECT s.currency FROM integration.request_shadow s WHERE s.request_id = p_app_request_id), ''MUR'');
  SELECT c.code INTO v_country FROM catalog.country c WHERE c.currency = v_currency AND c.active;
  IF v_country IS NULL THEN RAISE EXCEPTION ''No market for currency %'', v_currency; END IF;
  v_anon_id := p_consumer_id;');
  PERFORM pg_temp.patch(fn, 'v_product_id, ''MU'', ''MUR'',', 'v_product_id, v_country, v_currency,');
  PERFORM pg_temp.patch(fn, 'consumer_ref = EXCLUDED.consumer_ref, status = EXCLUDED.status,',
    'consumer_ref = EXCLUDED.consumer_ref,
    status = CASE WHEN r.status = ''closed'' AND EXCLUDED.status = ''bidding'' AND EXCLUDED.bid_window_closes_at <= now()
                  THEN r.status ELSE EXCLUDED.status END,');
END $mig$;

-- Offers past their date, and closed requests left with none. Bids tell the borrower's app
-- through their own trigger (bid.withdrawn, reason expired).
CREATE FUNCTION marketplace.expire_lapsed_offers() RETURNS integer
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog'
AS $$
declare n integer;
begin
  update marketplace.bid b set status = 'expired',
         closed_reason = case when b.expires_at < now() then 'lapsed' else 'no_decision' end
   where b.status in ('submitted','under_review') and marketplace.accept_by(b.id) < now();
  get diagnostics n = row_count;
  update marketplace.request r set status = 'expired', updated_at = now()
   where r.status = 'closed'
     and not exists (select 1 from marketplace.bid b where b.request_id = r.id and b.status in ('submitted','under_review'));
  return n;
end $$;
REVOKE EXECUTE ON FUNCTION marketplace.expire_lapsed_offers() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION marketplace.expire_lapsed_offers() TO portal_service;

-- ── 7. The bank's own list ───────────────────────────────────────────────────

CREATE VIEW marketplace.my_bids WITH (security_invoker = on) AS
SELECT b.id, b.request_id, b.institution_id, b.rate, b.rate_type, b.amount_offered, b.term_months, b.conditions,
       b.fee_structure, b.status, b.submitted_via, b.submitted_at, b.expires_at, b.created_at, r.product_id,
       r.amount AS requested_amount, r.currency, r.term_months AS requested_term_months, r.status AS request_status,
       r.bid_window_closes_at, r.consumer_ref, p.label AS product_label, pf.label AS product_family_label,
       b.rate_valid_days, b.withdrawn_at, b.withdraw_reason, b.rejected_at, b.rejection_reason, b.closed_reason,
       b.submitted_by, b.version, b.improved_at, b.via_action_id, b.disclosure, b.updated_at, r.country,
       p.code AS product_code, p.pricing,
       least(b.expires_at, r.bid_window_closes_at + make_interval(days => coalesce(m.acceptance_days, 7))) AS accept_by,
       (b.status IN ('submitted','under_review') AND r.status = 'bidding' AND r.bid_window_closes_at > now()
        AND b.version <= coalesce(m.max_improvements, 0)) AS can_improve
  FROM marketplace.bid b
  JOIN marketplace.request r ON r.id = b.request_id
  JOIN catalog.product p ON p.id = r.product_id
  JOIN catalog.product_family pf ON pf.id = p.family_id
  LEFT JOIN catalog.market_rule m ON m.country = r.country;
REVOKE ALL ON marketplace.my_bids FROM PUBLIC, anon, authenticated;
GRANT SELECT ON marketplace.my_bids TO authenticated, ci_readonly;
GRANT SELECT, INSERT, UPDATE, DELETE ON marketplace.my_bids TO portal_service;

-- Offers placed before this migration: give them an end date, a quote and a version 1.
UPDATE marketplace.bid SET fee_structure = '{}', rate_valid_days = coalesce(rate_valid_days, 30)
 WHERE status IN ('submitted','under_review');
UPDATE marketplace.bid SET expires_at = submitted_at + make_interval(days => coalesce(rate_valid_days, 30)) WHERE expires_at IS NULL;
INSERT INTO marketplace.bid_version (bid_id, version, institution_id, rate, rate_type, amount_offered, term_months, fee_structure, expires_at, created_at)
SELECT id, 1, institution_id, rate, rate_type, amount_offered, term_months, fee_structure, expires_at, submitted_at FROM marketplace.bid
ON CONFLICT DO NOTHING;

-- Two gaps the schema lint found in earlier files (db/107, db/109).
CREATE INDEX IF NOT EXISTS identity_disclosure_bid_id_idx ON marketplace.identity_disclosure (bid_id);
COMMENT ON COLUMN governance.four_eyes_bank_lock.command_id IS
  'Id of the staff command in the admin database that set the lock. No foreign key: another database.';

-- ── 8. Self-test ─────────────────────────────────────────────────────────────

DO $$
DECLARE q jsonb;
BEGIN
  -- The Reserve Bank of India's own worked example: 20,000 over 24 months at 15 %, 400 of fees -> APR 17.07 %.
  q := marketplace.bid_quote('instalment_loan', 0.15, 20000, 24, '[{"label":"Fees","type":"fixed","value":400,"when":"upfront"}]', 'nominal');
  IF abs((q ->> 'apr')::numeric - 0.1707) > 0.0002 OR abs((q ->> 'monthly_repayment')::numeric - 969.73) > 0.02 THEN
    RAISE EXCEPTION '111 self-test: quote is wrong: %', q;
  END IF;
  q := marketplace.bid_quote('instalment_loan', 0.0875, 1000000, 240, '[]', 'nominal');
  IF (q ->> 'apr')::numeric <> 0.0875 THEN RAISE EXCEPTION '111 self-test: APR without fees must equal the rate: %', q; END IF;
  IF has_function_privilege('anon', 'marketplace.submit_for_key(uuid,text,jsonb)', 'EXECUTE')
     OR has_function_privilege('authenticated', 'marketplace.submit_for_key(uuid,text,jsonb)', 'EXECUTE')
     OR has_function_privilege('authenticated', 'marketplace.place_from_action(governance.action)', 'EXECUTE')
     OR has_function_privilege('anon', 'institution.home_market(uuid)', 'EXECUTE') THEN
    RAISE EXCEPTION '111 self-test: a function is callable by the wrong role';
  END IF;
  IF has_table_privilege('authenticated', 'catalog.market_rule', 'UPDATE') OR has_table_privilege('authenticated', 'marketplace.bid_version', 'INSERT') THEN
    RAISE EXCEPTION '111 self-test: a table is writable by the wrong role';
  END IF;
END $$;
