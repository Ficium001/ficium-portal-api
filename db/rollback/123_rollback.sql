-- Undo 123. Every bank's repayment limit is lost. Offers keep the reason they were sent with.
-- Roll the API back first.

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '123 rollback: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

SELECT pg_temp.patch('governance.describe_bid(uuid,text,jsonb)',
$b$  if p_kind = 'submit' and (t ->> 'amount_offered')::numeric < r.asked then
    rows := rows
      || governance._row('Counter-offer: client asked for', null, r.ccy || ' ' || to_char(r.asked, 'FM999,999,999,990.00'))
      || governance._row('Why less', null, coalesce(case when jsonb_typeof(p -> 'conditions') = 'object'
           then nullif(btrim(p -> 'conditions' ->> 'counter_reason'), '') end, 'No reason given to the client'));
  end if;
  rows := rows
    || governance._row('Amount offered',$b$,
$a$  rows := rows
    || governance._row('Amount offered',$a$);
SELECT pg_temp.patch('governance.execute(uuid)',
$b$           max_term_months = (a.payload -> 'limits' ->> 'max_term_months')::int,
           max_repayment_share = case when a.payload -> 'limits' ? 'max_repayment_share'
                                      then (a.payload -> 'limits' ->> 'max_repayment_share')::numeric
                                      else max_repayment_share end,
$b$,
$a$           max_term_months = (a.payload -> 'limits' ->> 'max_term_months')::int,
$a$);
SELECT pg_temp.patch('governance.describe_bid(uuid,text,jsonb)',
  'select q.currency::text as ccy, q.amount as asked, pr.label,', 'select q.currency::text as ccy, pr.label,');

ALTER TABLE institution.product_config DROP COLUMN max_repayment_share;
