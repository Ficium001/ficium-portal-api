-- Undo 145. Deadlines count day and night again; a bank's working hours, its days off and the public holidays are lost, except what its sections used.
-- First bring the API back to the version before it. Deadlines already set stay as they are.
DO $do$
DECLARE e record; d text;
BEGIN
  FOR e IN SELECT * FROM (VALUES
    ('marketplace.stage_deadline_from_start()', 'select now() + make_interval(hours => d.sla_hours) into new.sla_due_at', 'select institution.work_due(d.institution_id, now(), d.sla_hours) into new.sla_due_at', 1, 1),
    ('marketplace.move_on(uuid)', 'started_at = now(), sla_due_at = now() + make_interval(hours => s.sla_hours), late_told_at', 'started_at = now(), late_told_at', 1, 2),
    ('marketplace.move_on(uuid)', 'd.only_when, d.sla_hours,', 'd.only_when,', 1, 3),
    ('marketplace.send_back(uuid,uuid,uuid,text,boolean)', 'sla_due_at = now() + make_interval(hours => d.sla_hours)', 'sla_due_at = institution.work_due(s.institution_id, now(), d.sla_hours)', 1, 4),
    ('marketplace.create_pipeline_from_acceptance(uuid,uuid,uuid,uuid)', 'now() + make_interval(hours => (sum(s.sla_hours) over (order by s.position))::int)',
     'institution.work_due(p_institution_id, now(), (sum(s.sla_hours) over (order by s.position))::int)', 1, 5),
    ('institution.approvals_advance(uuid,integer)', 'now() + make_interval(hours => v_next.sla_hours)', 'institution.work_due(v.iid, now(), v_next.sla_hours)', 1, 6),
    ('private.approvals_route(uuid,text,uuid,uuid,jsonb,uuid,uuid)', 'now() + make_interval(hours => v_stage.sla_hours)', 'institution.work_due(p_institution_id, now(), v_stage.sla_hours)', 1, 7),
    ('marketplace.run_steps()', 'marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused)', 'marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused, l.institution_id)', 1, 8),
    ('marketplace.look_at_client(uuid)', 'client_time = x.client_time + (now() - x.client_since)', 'client_time = x.client_time + institution.work_between(s.institution_id, x.client_since, now())', 1, 9),
    ('marketplace.look_at_client(uuid)', 'marketplace.due_now(x.sla_due_at, x.client_since, x.client_paused)', 'marketplace.due_now(x.sla_due_at, x.client_since, x.client_paused, s.institution_id)', 1, 10),
    -- Sections count in the bank's calendar.
    ('institution.settle_request(uuid,uuid,boolean,uuid)', 'due timestamptz; l jsonb;', 'due timestamptz; l jsonb; cal jsonb;', 1, 11),
    ('institution.settle_request(uuid,uuid,boolean,uuid)', 'SELECT timezone INTO zone FROM', 'SELECT timezone, CASE WHEN pol -> ''hours'' = ''true'' THEN work_calendar END INTO zone, cal FROM', 1, 12),
    ('institution.settle_request(uuid,uuid,boolean,uuid)', 'pol -> ''hours'', zone)', 'cal, zone)', 2, 13),
    ('governance.execute(uuid)', E'  elsif a.category = ''benefit.delete'' then\n',
     E'  elsif a.category = ''bank.work_calendar'' then\n    perform institution.set_work_hours(a.institution_id, a.payload -> ''calendar'');\n\n  elsif a.category = ''benefit.delete'' then\n', 1, 14),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''sla.client_contact'' then\n',
     E'  when ''bank.work_calendar'' then\n    v_before := governance.describe_work_calendar(p_institution, p);\n    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := v_before -> ''before'';\n\n  when ''sla.client_contact'' then\n', 1, 15)
  ) x(fn, was, becomes, times, n) ORDER BY n DESC LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF (length(d) - length(replace(d, e.becomes, ''))) / length(e.becomes) <> e.times THEN RAISE EXCEPTION '145 rollback: change not found % time(s) in %: %', e.times, e.fn, left(e.becomes, 60); END IF;
    EXECUTE replace(d, e.becomes, e.was);
  END LOOP;
END $do$;
DO $do$
DECLARE d text := pg_get_functiondef('institution.section_policy_problem(uuid,jsonb)'::regprocedure); l text;
BEGIN
  SELECT x INTO l FROM regexp_split_to_table(d, E'\n') x WHERE x LIKE '  IF nullif(p -> ''hours'', ''null'') <> ''true'' THEN%';
  IF l IS NULL THEN RAISE EXCEPTION '145 rollback: hours not found in the section check'; END IF;
  EXECUTE replace(d, l || E'\n', $block$  l := nullif(p -> 'hours', 'null');
  IF l IS NOT NULL THEN
    IF jsonb_typeof(l) <> 'object' OR l - ARRAY['days', 'from', 'to', 'closed'] <> '{}' OR jsonb_typeof(l -> 'days') IS DISTINCT FROM 'array' OR l -> 'days' = '[]'
       OR NOT '[1,2,3,4,5,6,7]'::jsonb @> (l -> 'days') THEN RETURN 'Choose the days you work.'; END IF;
    IF NOT coalesce(l ->> 'from' ~ '^([01]\d|2[0-3]):[0-5]\d$' AND l ->> 'to' ~ '^([01]\d|2[0-3]):[0-5]\d$', false) THEN RETURN 'Working hours look like 08:30.'; END IF;
    IF (l ->> 'to')::time - (l ->> 'from')::time < interval '1 hour' THEN RETURN 'The working day must last an hour or more.'; END IF;
    IF l ? 'closed' THEN
      IF jsonb_typeof(l -> 'closed') <> 'array' OR jsonb_array_length(l -> 'closed') > 60 THEN RETURN 'List up to 60 days off.'; END IF;
      FOR d IN SELECT x FROM jsonb_array_elements_text(l -> 'closed') x LOOP
        IF d IS NULL OR d !~ '^\d{4}-\d\d-\d\d$' THEN RETURN 'Days off look like 2027-01-01.'; END IF;
        BEGIN PERFORM d::date; EXCEPTION WHEN OTHERS THEN RETURN d || ' is not a date.'; END;
      END LOOP;
    END IF;
  END IF;
$block$);
END $do$;
CREATE OR REPLACE FUNCTION institution.after_work_hours(p_from timestamptz, p_hours numeric, h jsonb, p_zone text) RETURNS timestamptz
LANGUAGE plpgsql STABLE SET search_path TO 'pg_catalog' AS $$
DECLARE t timestamp := p_from AT TIME ZONE p_zone; left_ interval := p_hours * interval '1 hour'; a timestamp; b timestamp; n int := 0;
BEGIN
  IF nullif(h, 'null') IS NULL THEN RETURN p_from + left_; END IF;
  LOOP
    n := n + 1; IF n > 800 THEN RETURN p_from + left_; END IF;
    a := t::date + (h ->> 'from')::time; b := t::date + (h ->> 'to')::time;
    IF NOT (h -> 'days') @> to_jsonb(extract(isodow FROM t)::int) OR coalesce((h -> 'closed') ? t::date::text, false) OR t >= b THEN
      t := t::date + 1; CONTINUE; END IF;
    t := greatest(t, a);
    IF t + left_ <= b THEN RETURN (t + left_) AT TIME ZONE p_zone; END IF;
    left_ := left_ - (b - t); t := t::date + 1;
  END LOOP;
END $$;
CREATE OR REPLACE FUNCTION governance.work_hours_words(pol jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN pol IS NULL THEN NULL WHEN nullif(pol -> 'hours', 'null') IS NULL THEN 'Day and night' ELSE
    (SELECT string_agg((ARRAY['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'])[d::int], ', ' ORDER BY d::int) FROM jsonb_array_elements_text(pol -> 'hours' -> 'days') d)
    || ', ' || (pol -> 'hours' ->> 'from') || ' to ' || (pol -> 'hours' ->> 'to')
    || coalesce(', closed on ' || (SELECT string_agg(d, ', ' ORDER BY d) FROM jsonb_array_elements_text(pol -> 'hours' -> 'closed') d), '') END
$$;
UPDATE institution.section_policy p
   SET policy = jsonb_set(p.policy, '{hours}', coalesce((SELECT (i.work_hours - 'public' - 'changes') || jsonb_build_object('closed', coalesce((SELECT jsonb_agg(k ORDER BY k) FROM jsonb_object_keys(i.work_hours -> 'closed') k WHERE length(k) = 10), '[]'))
                                                  FROM institution.institution i WHERE i.id = p.institution_id), 'null'))
 WHERE p.policy -> 'hours' = 'true';
DROP FUNCTION marketplace.due_now(timestamptz, timestamptz, boolean, uuid);
DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('institution.is_open_on', 'institution.day_hours', 'institution.allowed_hours', 'institution.work_due', 'institution.work_between', 'institution.is_date', 'institution.work_hours_problem',
              'institution.calendar_from', 'institution.refresh_calendar', 'institution.set_work_hours', 'catalog.public_holidays_problem', 'catalog.same_days', 'catalog.set_public_holidays', 'catalog.public_holidays_online',
              'governance.calendar_words', 'governance.days_off_words', 'governance.holidays_kept', 'governance.holiday_changes_words', 'governance.describe_work_calendar') LOOP
    EXECUTE format('DROP FUNCTION %s', f);
  END LOOP;
END $$;
DELETE FROM governance.four_eyes_policy WHERE category = 'bank.work_calendar';
DELETE FROM governance.four_eyes_bank_lock WHERE category = 'bank.work_calendar';
DELETE FROM governance.four_eyes_catalog WHERE category = 'bank.work_calendar';
ALTER TABLE institution.institution DROP COLUMN work_calendar, DROP COLUMN work_hours;
DROP TABLE catalog.public_holiday_year;
COMMENT ON COLUMN marketplace.pipeline_stage_instance.client_time IS 'Time it was with the client before, since the step started.';
DELETE FROM ops.schema_migration WHERE filename = '145_work_calendar.sql';
