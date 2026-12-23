-- 123 — Counter-offers: a client who doesn't qualify for what they asked can be offered less.
--
-- A bank could always type a lower amount. Nothing told it which amount the client does qualify
-- for, nothing told the second person it was lower, and the client was not told why.
--
-- 1. institution.product_config.max_repayment_share: the bank's own limit on how much of a client's
--    income all repayments may take. Set with the other product limits (product.limits_update, two
--    people). It suggests an amount to the person pricing; it never refuses an offer, because the
--    income is what the client declared or Ficium read, not what the bank has checked.
-- 2. The second person reads what the client asked for and the reason, when the offer is lower.
--
-- The reason travels in bid.conditions.counter_reason, which already reaches the client's app.
-- The amount itself is worked out in app/core/counter_offer.py.

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '123: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

ALTER TABLE institution.product_config
  ADD COLUMN max_repayment_share numeric(5,4)
  CONSTRAINT product_config_max_repayment_share_check CHECK (max_repayment_share > 0 AND max_repayment_share <= 1);
COMMENT ON COLUMN institution.product_config.max_repayment_share IS
  'Most of a client''s monthly income all repayments may take, as a fraction (0.4 = 40 %). Suggests a counter-offer; refuses nothing. NULL: no limit set.';

-- A request made before this file has no max_repayment_share: it leaves the limit as it is.
SELECT pg_temp.patch('governance.execute(uuid)',
$a$           max_term_months = (a.payload -> 'limits' ->> 'max_term_months')::int,
$a$,
$b$           max_term_months = (a.payload -> 'limits' ->> 'max_term_months')::int,
           max_repayment_share = case when a.payload -> 'limits' ? 'max_repayment_share'
                                      then (a.payload -> 'limits' ->> 'max_repayment_share')::numeric
                                      else max_repayment_share end,
$b$);

SELECT pg_temp.patch('governance.describe_bid(uuid,text,jsonb)',
  'select q.currency::text as ccy, pr.label,', 'select q.currency::text as ccy, q.amount as asked, pr.label,');
SELECT pg_temp.patch('governance.describe_bid(uuid,text,jsonb)',
$a$  rows := rows
    || governance._row('Amount offered',$a$,
$b$  if p_kind = 'submit' and (t ->> 'amount_offered')::numeric < r.asked then
    rows := rows
      || governance._row('Counter-offer: client asked for', null, r.ccy || ' ' || to_char(r.asked, 'FM999,999,999,990.00'))
      || governance._row('Why less', null, coalesce(case when jsonb_typeof(p -> 'conditions') = 'object'
           then nullif(btrim(p -> 'conditions' ->> 'counter_reason'), '') end, 'No reason given to the client'));
  end if;
  rows := rows
    || governance._row('Amount offered',$b$);

DO $$
BEGIN
  IF position('max_repayment_share' IN pg_get_functiondef('governance.execute(uuid)'::regprocedure)) = 0
     OR position('Counter-offer' IN pg_get_functiondef('governance.describe_bid(uuid,text,jsonb)'::regprocedure)) = 0 THEN
    RAISE EXCEPTION '123 self-test: a function was not changed';
  END IF;
END $$;
