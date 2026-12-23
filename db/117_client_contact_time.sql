-- =============================================================================
-- 117 — Each bank sets how soon it contacts a client who accepted its offer (KJ, 23 Dec 2026).
--
-- Until now the client app promised "within 2 business days" for every bank. The promise is the
-- bank's: institution.institution.client_contact_days, in business days, 1 to 30. NULL (every bank
-- to start with) promises no time. marketplace.accept_bid returns it, so the client is shown what
-- the bank had promised at that moment.
--
-- Changed in Setup > Institution by an administrator, through four-eyes like the bank's other
-- rules (governance category sla.client_contact, on by default, not locked). The functions are
-- patched in place, so this file and db/116 can be applied in either order.
-- =============================================================================

CREATE OR REPLACE FUNCTION pg_temp.patch(p_fn regprocedure, p_from text, p_to text) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> 1 then
    raise exception '117: anchor not found exactly once in %: %', p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

ALTER TABLE institution.institution
  ADD COLUMN client_contact_days smallint CHECK (client_contact_days BETWEEN 1 AND 30);
COMMENT ON COLUMN institution.institution.client_contact_days IS
  'Business days within which this bank contacts a client who accepted its offer. NULL: the client is promised no time. Changed only through governance (sla.client_contact).';

INSERT INTO governance.four_eyes_catalog
  (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES
  ('sla.client_contact', 'Change client contact time', 'Setup › Institution', true, false, NULL,
   'inst:settings', 71);

SELECT pg_temp.patch('governance.execute(uuid)',
$a$  elsif a.category = 'benefit.delete' then
$a$,
$b$  elsif a.category = 'sla.client_contact' then
    if not (a.payload ? 'days') then raise exception 'Say how many business days, or null for none'; end if;
    update institution.institution
       set client_contact_days = (a.payload ->> 'days')::smallint, updated_at = now()
     where id = a.institution_id;

  elsif a.category = 'benefit.delete' then
$b$);

SELECT pg_temp.patch('governance.describe_change(text,uuid,jsonb)',
$a$  when 'four_eyes.disable' then
$a$,
$b$  when 'sla.client_contact' then
    v_label := 'Client contact time';
    select jsonb_build_object('days', i.client_contact_days) into v_before
      from institution.institution i where i.id = p_institution;
    v_rows := jsonb_build_array(governance._row('Clients are told',
      institution.contact_time_text((v_before ->> 'days')::int), institution.contact_time_text((p ->> 'days')::int)));

  when 'four_eyes.disable' then
$b$);

CREATE FUNCTION institution.contact_time_text(p_days integer) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN p_days IS NULL THEN 'No time promised'
              ELSE format('Contact within %s business day%s', p_days, CASE WHEN p_days = 1 THEN '' ELSE 's' END) END
$$;
REVOKE ALL ON FUNCTION institution.contact_time_text(integer) FROM PUBLIC, anon, authenticated;

SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)',
  'primary_contact_email, primary_contact_phone, logo_url',
  'primary_contact_email, primary_contact_phone, logo_url, client_contact_days');
SELECT pg_temp.patch('marketplace.accept_bid(uuid,uuid,uuid,jsonb)',
$a$    'logo_url',         v_inst.logo_url,
$a$,
$b$    'logo_url',         v_inst.logo_url,
    'contact_within_business_days', v_inst.client_contact_days,
$b$);
