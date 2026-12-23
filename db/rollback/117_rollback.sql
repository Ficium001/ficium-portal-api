-- Undo 117: the functions go back to their text before it, then the column goes.
CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '117 rollback: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)', ', logo_url, client_contact_days', ', logo_url');
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)',
  E'    ''contact_within_business_days'', v_inst.client_contact_days,\n', '');
SELECT pg_temp.patch('governance.describe_change(text,uuid,jsonb)',
$a$  when 'sla.client_contact' then
    v_label := 'Client contact time';
    select jsonb_build_object('days', i.client_contact_days) into v_before
      from institution.institution i where i.id = p_institution;
    v_rows := jsonb_build_array(governance._row('Clients are told',
      institution.contact_time_text((v_before ->> 'days')::int), institution.contact_time_text((p ->> 'days')::int)));

$a$, '');
SELECT pg_temp.patch('governance.execute(uuid)',
$a$  elsif a.category = 'sla.client_contact' then
    if not (a.payload ? 'days') then raise exception 'Say how many business days, or null for none'; end if;
    update institution.institution
       set client_contact_days = (a.payload ->> 'days')::smallint, updated_at = now()
     where id = a.institution_id;

$a$, '');
DROP FUNCTION institution.contact_time_text(integer);
UPDATE governance.action SET status = 'cancelled', updated_at = now()
 WHERE category = 'sla.client_contact' AND status = 'pending';
DELETE FROM governance.four_eyes_policy WHERE category = 'sla.client_contact';
DELETE FROM governance.four_eyes_bank_lock WHERE category = 'sla.client_contact';
DELETE FROM governance.four_eyes_catalog WHERE category = 'sla.client_contact';
ALTER TABLE institution.institution DROP COLUMN client_contact_days;
