-- 145 — Working hours: a deadline counts only the time a bank is open.
--
-- WHY
--   A step with one day, started on Friday afternoon, was late on Saturday. Sections had working hours of their own (db/141), so a
--   bank would have kept the same holidays twice.
--
-- WHAT
--   institution.work_calendar, one per bank, changed by two people (bank.work_calendar). Null: day and night, as before.
--     {"days": [1..7, Monday is 1], "from": "08:30", "to": "16:30",
--      "closed": {"2027-02-06": "Chinese New Year", "12-25": "Christmas"}}     month and day only: every year
--   Time allowed is kept in hours as before, and 24 of them are one working day: 48 is two working days, 8 is eight working hours.
--   Counted in it: the steps of a deal, the stop while the client has it, the stages of a credit approval, the sections that say so
--   (their "hours" is now true or null) and the time a department took. A new calendar moves the deadlines of what is under way.
--   Not counted in it: how long a client was promised an answer (Ficium's rule, the same for every bank).
--
-- The API before this one runs on it as before.

ALTER TABLE institution.institution ADD COLUMN work_calendar jsonb;
COMMENT ON COLUMN institution.institution.work_calendar IS 'When this bank works (db/145). Null: day and night. Changed only through governance (bank.work_calendar).';
COMMENT ON COLUMN marketplace.pipeline_stage_instance.client_time IS 'Working time it was with the client before, since the step started.';

-- 1. Counting --------------------------------------------------------------------------
CREATE FUNCTION institution.is_open_on(h jsonb, p_day date) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT (h -> 'days') @> to_jsonb(extract(isodow FROM p_day)::int) AND NOT coalesce((h -> 'closed') ?| ARRAY[to_char(p_day, 'YYYY-MM-DD'), to_char(p_day, 'MM-DD')], false)
$$;
/** The length of a day, in hours. */
CREATE FUNCTION institution.day_hours(h jsonb) RETURNS numeric
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN nullif(h, 'null') IS NULL THEN 24 ELSE extract(epoch FROM (h ->> 'to')::time - (h ->> 'from')::time) / 3600 END
$$;
/** The moment when p_hours of work have passed. Round the clock without working hours. */
CREATE OR REPLACE FUNCTION institution.after_work_hours(p_from timestamptz, p_hours numeric, h jsonb, p_zone text) RETURNS timestamptz
LANGUAGE plpgsql STABLE SET search_path TO 'pg_catalog' AS $$
DECLARE t timestamp := p_from AT TIME ZONE p_zone; left_ interval := p_hours * interval '1 hour'; a timestamp; b timestamp; n int := 0;
BEGIN
  IF nullif(h, 'null') IS NULL THEN RETURN p_from + left_; END IF;
  LOOP
    n := n + 1; IF n > 4000 THEN RETURN p_from + left_; END IF;   -- a year of steps in a bank open one day a week
    a := t::date + (h ->> 'from')::time; b := t::date + (h ->> 'to')::time;
    IF NOT institution.is_open_on(h, t::date) OR t >= b THEN t := t::date + 1; CONTINUE; END IF;
    t := greatest(t, a);
    IF t + left_ <= b THEN RETURN (t + left_) AT TIME ZONE p_zone; END IF;
    left_ := left_ - (b - t); t := t::date + 1;
  END LOOP;
END $$;
/** Time allowed in hours of work: every 24 are one working day. */
CREATE FUNCTION institution.allowed_hours(p_hours integer, h jsonb) RETURNS numeric
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN nullif(h, 'null') IS NULL THEN p_hours ELSE (p_hours / 24) * institution.day_hours(h) + p_hours % 24 END
$$;
/** When something this bank allows p_hours for is due. */
CREATE FUNCTION institution.work_due(p_institution uuid, p_from timestamptz, p_hours integer) RETURNS timestamptz
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT institution.after_work_hours(p_from, institution.allowed_hours(p_hours, i.work_calendar), i.work_calendar, i.timezone) FROM institution.institution i WHERE i.id = p_institution
$$;
/** How much working time lies between two moments. */
CREATE FUNCTION institution.work_between(p_institution uuid, p_from timestamptz, p_to timestamptz) RETURNS interval
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT CASE WHEN p_from IS NULL OR p_to IS NULL THEN NULL WHEN p_to <= p_from THEN interval '0' WHEN i.work_calendar IS NULL THEN p_to - p_from ELSE
      coalesce((SELECT sum(greatest(least(d::date + (i.work_calendar ->> 'to')::time, p_to AT TIME ZONE i.timezone) - greatest(d::date + (i.work_calendar ->> 'from')::time, p_from AT TIME ZONE i.timezone), interval '0'))
                  FROM generate_series((p_from AT TIME ZONE i.timezone)::date::timestamp, (p_to AT TIME ZONE i.timezone)::date::timestamp, interval '1 day') d
                 WHERE institution.is_open_on(i.work_calendar, d::date)), interval '0') END
    FROM institution.institution i WHERE i.id = p_institution
$$;
/** The deadline as it stands: while it is stopped, the working time that was left stays left. */
CREATE FUNCTION marketplace.due_now(p_due timestamptz, p_since timestamptz, p_paused boolean, p_institution uuid) RETURNS timestamptz
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT CASE WHEN NOT coalesce(p_paused, false) OR p_since IS NULL THEN p_due
              WHEN p_since >= p_due THEN p_due + (now() - p_since)     -- it was late already, and is no later for it
              ELSE (SELECT institution.after_work_hours(now(), (extract(epoch FROM institution.work_between(i.id, p_since, p_due)) / 3600)::numeric, i.work_calendar, i.timezone)
                      FROM institution.institution i WHERE i.id = p_institution) END
$$;

-- 2. The bank's choice -------------------------------------------------------------------
CREATE FUNCTION institution.work_calendar_problem(p jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
DECLARE k text; v jsonb;
BEGIN
  IF nullif(p, 'null') IS NULL THEN RETURN NULL; END IF;
  IF jsonb_typeof(p) <> 'object' OR p - ARRAY['days', 'from', 'to', 'closed'] <> '{}' THEN RETURN 'Send the working days, the hours and the days off.'; END IF;
  IF jsonb_typeof(p -> 'days') IS DISTINCT FROM 'array' OR p -> 'days' = '[]' OR NOT '[1,2,3,4,5,6,7]'::jsonb @> (p -> 'days') THEN RETURN 'Choose the days you work.'; END IF;
  IF NOT coalesce(p ->> 'from' ~ '^([01]\d|2[0-3]):[0-5]\d$' AND p ->> 'to' ~ '^([01]\d|2[0-3]):[0-5]\d$', false) THEN RETURN 'Working hours look like 08:30.'; END IF;
  IF (p ->> 'to')::time - (p ->> 'from')::time < interval '1 hour' THEN RETURN 'The working day must last an hour or more.'; END IF;
  IF jsonb_typeof(p -> 'closed') IS DISTINCT FROM 'object' OR (SELECT count(*) FROM jsonb_object_keys(p -> 'closed')) > 100 THEN RETURN 'List up to 100 days off.'; END IF;
  FOR k, v IN SELECT * FROM jsonb_each(p -> 'closed') LOOP
    IF k !~ '^(\d{4}-)?\d\d-\d\d$' THEN RETURN 'Days off look like 2027-02-06, or 12-25 for every year.'; END IF;
    BEGIN PERFORM (CASE WHEN length(k) = 5 THEN '2028-' || k ELSE k END)::date; EXCEPTION WHEN OTHERS THEN RETURN k || ' is not a date.'; END;
    IF jsonb_typeof(v) <> 'string' OR length(btrim(v #>> '{}')) NOT BETWEEN 1 AND 60 THEN RETURN 'Give every day off a name of up to 60 characters.'; END IF;
  END LOOP;
  RETURN NULL;
END $$;
CREATE FUNCTION governance.calendar_words(h jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN nullif(h, 'null') IS NULL THEN 'Day and night, every day' ELSE
    (SELECT string_agg((ARRAY['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'])[d::int], ', ' ORDER BY d::int) FROM jsonb_array_elements_text(h -> 'days') d)
    || ', ' || (h ->> 'from') || ' to ' || (h ->> 'to') END
$$;
/** The days off in p that are not in p_not, in words. */
CREATE FUNCTION governance.days_off_words(p jsonb, p_not jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT string_agg(btrim(v #>> '{}') || ', ' || CASE WHEN length(k) = 5 THEN to_char(('2028-' || k)::date, 'FMDD Mon') || ' every year' ELSE to_char(k::date, 'FMDD Mon YYYY') END, '; ' ORDER BY right(k, 5), k)
    FROM jsonb_each(coalesce(p -> 'closed', '{}')) o(k, v) WHERE (p_not -> 'closed' -> k) IS DISTINCT FROM v
$$;
CREATE FUNCTION governance.describe_work_calendar(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('label', 'Working hours', 'before', jsonb_build_object('calendar', i.work_calendar), 'rows', (SELECT coalesce(jsonb_agg(governance._row(x.f, x.a, x.b) ORDER BY x.n), '[]') FROM (VALUES
      (1, 'When deadlines count', governance.calendar_words(i.work_calendar), governance.calendar_words(p -> 'calendar')),
      (2, 'Days off added', NULL, governance.days_off_words(p -> 'calendar', i.work_calendar)),
      (3, 'Days off removed', governance.days_off_words(i.work_calendar, p -> 'calendar'), NULL)) x(n, f, a, b) WHERE x.a IS DISTINCT FROM x.b))
    FROM institution.institution i WHERE i.id = p_institution
$$;
/** A new calendar, and new deadlines for what is under way, counted again from when it started. */
CREATE FUNCTION institution.set_work_calendar(p_institution uuid, p jsonb) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE cal jsonb := nullif(p, 'null'); v_problem text := institution.work_calendar_problem(p); r numeric; zone text;
BEGIN
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'WORK_CALENDAR_REFUSED: %', v_problem; END IF;
  SELECT institution.day_hours(cal) / institution.day_hours(i.work_calendar), i.timezone INTO r, zone FROM institution.institution i WHERE i.id = p_institution FOR UPDATE;
  UPDATE institution.institution SET work_calendar = cal, updated_at = now() WHERE id = p_institution;
  -- Two days with the client are two days in either calendar.
  IF r <> 1 THEN
    UPDATE marketplace.pipeline_stage_instance s SET client_time = s.client_time * r::float8 FROM marketplace.loan_pipeline l
     WHERE l.id = s.pipeline_id AND l.institution_id = p_institution AND s.client_time <> '0';
  END IF;
  UPDATE marketplace.pipeline_stage_instance s
     SET sla_due_at = institution.after_work_hours(s.started_at, institution.allowed_hours(d.sla_hours, cal) + CASE WHEN s.client_paused THEN (extract(epoch FROM s.client_time) / 3600)::numeric ELSE 0 END, cal, zone)
    FROM marketplace.loan_pipeline l, institution.pipeline_stage_def d
   WHERE l.id = s.pipeline_id AND l.institution_id = p_institution AND l.status = 'active' AND d.id = s.stage_def_id AND s.status IN ('active', 'awaiting_approval') AND s.started_at IS NOT NULL;
  -- Late no more: it is told again if it becomes late again.
  UPDATE marketplace.pipeline_stage_instance s SET late_told_at = NULL FROM marketplace.loan_pipeline l
   WHERE l.id = s.pipeline_id AND l.institution_id = p_institution AND s.status IN ('active', 'awaiting_approval') AND s.late_told_at IS NOT NULL
     AND marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused, p_institution) > now();
  UPDATE institution.approval_stage_instance s SET due_at = institution.work_due(p_institution, s.started_at, d.sla_hours)
    FROM institution.approval_instance i, institution.approval_stage_def d
   WHERE i.id = s.instance_id AND i.institution_id = p_institution AND d.id = s.stage_def_id AND s.status = 'active' AND s.due_at IS NOT NULL AND d.sla_hours IS NOT NULL;
END $$;
INSERT INTO governance.four_eyes_catalog (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES ('bank.work_calendar', 'Change working hours and days off', 'Setup › Working hours', true, false, NULL, 'inst:settings', 72);

-- 3. Everything that sets a deadline --------------------------------------------------------
DO $mig$
DECLARE e record; d text;
BEGIN
  FOR e IN SELECT * FROM (VALUES
    ('marketplace.stage_deadline_from_start()', 'select now() + make_interval(hours => d.sla_hours) into new.sla_due_at', 'select institution.work_due(d.institution_id, now(), d.sla_hours) into new.sla_due_at', 1),
    ('marketplace.move_on(uuid)', 'sla_due_at = now() + make_interval(hours => s.sla_hours), ', '', 1),   -- stage_deadline_from_start does it
    ('marketplace.move_on(uuid)', 'd.only_when, d.sla_hours,', 'd.only_when,', 1),
    ('marketplace.send_back(uuid,uuid,uuid,text,boolean)', 'sla_due_at = now() + make_interval(hours => d.sla_hours)', 'sla_due_at = institution.work_due(s.institution_id, now(), d.sla_hours)', 1),
    ('marketplace.create_pipeline_from_acceptance(uuid,uuid,uuid,uuid)', 'now() + make_interval(hours => (sum(s.sla_hours) over (order by s.position))::int)',
     'institution.work_due(p_institution_id, now(), (sum(s.sla_hours) over (order by s.position))::int)', 1),
    ('institution.approvals_advance(uuid,integer)', 'now() + make_interval(hours => v_next.sla_hours)', 'institution.work_due(v.iid, now(), v_next.sla_hours)', 1),
    ('private.approvals_route(uuid,text,uuid,uuid,jsonb,uuid,uuid)', 'now() + make_interval(hours => v_stage.sla_hours)', 'institution.work_due(p_institution_id, now(), v_stage.sla_hours)', 1),
    ('marketplace.run_steps()', 'marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused)', 'marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused, l.institution_id)', 1),
    ('marketplace.look_at_client(uuid)', 'client_time = x.client_time + (now() - x.client_since)', 'client_time = x.client_time + institution.work_between(s.institution_id, x.client_since, now())', 1),
    ('marketplace.look_at_client(uuid)', 'marketplace.due_now(x.sla_due_at, x.client_since, x.client_paused)', 'marketplace.due_now(x.sla_due_at, x.client_since, x.client_paused, s.institution_id)', 1),
    -- Sections count in the bank's calendar.
    ('institution.settle_request(uuid,uuid,boolean,uuid)', 'due timestamptz; l jsonb;', 'due timestamptz; l jsonb; cal jsonb;', 1),
    ('institution.settle_request(uuid,uuid,boolean,uuid)', 'SELECT timezone INTO zone FROM', 'SELECT timezone, CASE WHEN pol -> ''hours'' = ''true'' THEN work_calendar END INTO zone, cal FROM', 1),
    ('institution.settle_request(uuid,uuid,boolean,uuid)', 'pol -> ''hours'', zone)', 'cal, zone)', 2),
    ('governance.execute(uuid)', E'  elsif a.category = ''benefit.delete'' then\n',
     E'  elsif a.category = ''bank.work_calendar'' then\n    perform institution.set_work_calendar(a.institution_id, a.payload -> ''calendar'');\n\n  elsif a.category = ''benefit.delete'' then\n', 1),
    ('governance.describe_change(text,uuid,jsonb)', E'  when ''sla.client_contact'' then\n',
     E'  when ''bank.work_calendar'' then\n    v_before := governance.describe_work_calendar(p_institution, p);\n    v_label := v_before ->> ''label'';\n    v_rows := v_before -> ''rows'';\n    v_before := v_before -> ''before'';\n\n  when ''sla.client_contact'' then\n', 1)
  ) x(fn, was, becomes, times) LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF (length(d) - length(replace(d, e.was, ''))) / length(e.was) <> e.times THEN RAISE EXCEPTION '145: anchor not found % time(s) in %: %', e.times, e.fn, left(e.was, 60); END IF;
    EXECUTE replace(d, e.was, e.becomes);
  END LOOP;
  -- The check of a section policy: the whole block about its own hours goes, up to its last line.
  DECLARE v_from text := '  l := nullif(p -> ''hours'', ''null'');'; v_to text := '  RETURN institution.unknown_net_worth(p_institution, p);'; i int; j int;
  BEGIN
    d := pg_get_functiondef('institution.section_policy_problem(uuid,jsonb)'::regprocedure);
    i := strpos(d, v_from); j := strpos(d, v_to);
    IF i = 0 OR j <= i OR strpos(substr(d, j + 1), v_to) > 0 THEN RAISE EXCEPTION '145: hours not found in the section check'; END IF;
    EXECUTE left(d, i - 1) || E'  IF nullif(p -> ''hours'', ''null'') <> ''true'' THEN RETURN ''Working hours are set for the whole bank now, in Setup › Working hours. Reload the page.''; END IF;\n' || substr(d, j);
  END;
END $mig$;

CREATE OR REPLACE FUNCTION governance.work_hours_words(pol jsonb) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT CASE WHEN pol IS NULL THEN NULL WHEN nullif(pol -> 'hours', 'null') IS NULL THEN 'Day and night' ELSE 'In the bank''s working hours' END
$$;
-- A bank that had set hours for its sections keeps them, now for everything.
UPDATE institution.institution i
   SET work_calendar = (p.policy -> 'hours') || jsonb_build_object('closed', coalesce((SELECT jsonb_object_agg(x, 'Closed') FROM jsonb_array_elements_text(p.policy -> 'hours' -> 'closed') x), '{}'))
  FROM institution.section_policy p WHERE p.institution_id = i.id AND p.is_live AND jsonb_typeof(p.policy -> 'hours') = 'object';
UPDATE institution.section_policy SET policy = jsonb_set(policy, '{hours}', 'true') WHERE jsonb_typeof(policy -> 'hours') = 'object';
SELECT institution.set_work_calendar(id, work_calendar) FROM institution.institution WHERE work_calendar IS NOT NULL;

DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('institution.is_open_on', 'institution.day_hours', 'institution.allowed_hours', 'institution.work_due', 'institution.work_between',
              'institution.work_calendar_problem', 'governance.calendar_words', 'governance.days_off_words', 'governance.describe_work_calendar', 'institution.set_work_calendar') LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION %s TO portal_service', f, f);
  END LOOP;
END $$;
REVOKE ALL ON FUNCTION marketplace.due_now(timestamptz, timestamptz, boolean, uuid) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION marketplace.due_now(timestamptz, timestamptz, boolean, uuid) TO authenticated, portal_service;  -- the lists of deals read it as the person who asks
