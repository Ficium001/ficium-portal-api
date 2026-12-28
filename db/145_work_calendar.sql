-- 145 — Working hours: a deadline counts only the time a bank is open.
--
-- WHY
--   A step with one day, started on Friday afternoon, was late on Saturday. Sections had working hours of their own (db/141), so a
--   bank would have kept the same holidays twice.
--
-- WHAT
--   institution.work_hours: the bank's choice, changed by two people (bank.work_calendar). Null: day and night, as before.
--     {"days": [1..7, Monday is 1], "from": "08:30", "to": "16:30",
--      "public": true,                                            the public holidays of its country are days off
--      "changes": {"2027-03-10": "2027-03-11", "2027-02-06": null},   one taken on another day, one worked
--      "closed": {"2027-08-13": "Staff day", "12-24": "Christmas Eve"}}   its own days off; month and day only: every year
--   catalog.public_holiday_year: the public holidays of a country, loaded online every day by the API (core/public_holidays.py).
--     A new year goes to the banks by itself. Once Ficium has checked it (admin site, two people), what is found online is only
--     shown there: sources differ, and some dates follow the moon.
--   institution.work_calendar: both put together. Everything counts in this one: {"days", "from", "to", "closed"}.
--   Time allowed is kept in hours as before, and 24 of them are one working day: 48 is two working days, 8 is eight working hours.
--   Counted in it: the steps of a deal, the stop while the client has it, the stages of a credit approval, the sections that say so
--   (their "hours" is now true or null) and the time a department took. A new calendar moves the deadlines of what is under way.
--   Not counted in it: how long a client was promised an answer (Ficium's rule, the same for every bank).
--
-- The API before this one runs on it as before.

ALTER TABLE institution.institution ADD COLUMN work_hours jsonb, ADD COLUMN work_calendar jsonb;
COMMENT ON COLUMN institution.institution.work_hours IS 'When this bank works, as it chose (db/145). Null: day and night. Changed only through governance (bank.work_calendar).';
COMMENT ON COLUMN institution.institution.work_calendar IS 'work_hours with the public holidays of its country in it: what deadlines count in. Written only by institution.refresh_calendar.';
COMMENT ON COLUMN marketplace.pipeline_stage_instance.client_time IS 'Working time it was with the client before, since the step started.';

CREATE TABLE catalog.public_holiday_year (
  country    character(2) NOT NULL REFERENCES catalog.country(code),
  year       integer NOT NULL CHECK (year BETWEEN 2020 AND 2100),
  days       jsonb NOT NULL,
  source     text NOT NULL,
  checked    boolean NOT NULL DEFAULT false,
  online     jsonb,
  online_at  timestamptz,
  updated_at timestamptz NOT NULL DEFAULT now(),
  updated_by uuid,
  PRIMARY KEY (country, year)
);
COMMENT ON TABLE catalog.public_holiday_year IS 'Public holidays per country and year, {"2027-03-12": "National Day"} (db/145). checked: by Ficium. online: what the online source says, if it is not the same.';
ALTER TABLE catalog.public_holiday_year ENABLE ROW LEVEL SECURITY;
ALTER TABLE catalog.public_holiday_year FORCE ROW LEVEL SECURITY;
GRANT SELECT ON catalog.public_holiday_year TO authenticated, portal_service;
CREATE POLICY public_holiday_read ON catalog.public_holiday_year FOR SELECT TO authenticated, portal_service USING (true);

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

-- 2. Public holidays, and the bank's choice ----------------------------------------------------
CREATE FUNCTION institution.is_date(p text) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
BEGIN
  IF p IS NULL OR p !~ '^\d{4}-\d\d-\d\d$' THEN RETURN false; END IF;
  PERFORM p::date; RETURN true;
EXCEPTION WHEN OTHERS THEN RETURN false;
END $$;
CREATE FUNCTION catalog.public_holidays_problem(p_year integer, p jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN jsonb_typeof(p) IS DISTINCT FROM 'object' OR (SELECT count(*) FROM jsonb_object_keys(p)) NOT BETWEEN 3 AND 40 THEN 'A year has 3 to 40 public holidays.'
    ELSE (SELECT CASE WHEN NOT institution.is_date(k) OR left(k, 4) <> p_year::text THEN k || ' is not a date in ' || p_year || '.' ELSE 'Give every holiday a name of up to 100 characters.' END
            FROM jsonb_each(p) o(k, v) WHERE NOT institution.is_date(k) OR left(k, 4) <> p_year::text OR jsonb_typeof(v) <> 'string' OR length(btrim(v #>> '{}')) NOT BETWEEN 1 AND 100 ORDER BY k LIMIT 1) END
$$;
/** The same dates: sources write the names in many ways. */
CREATE FUNCTION catalog.same_days(a jsonb, b jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT a IS NOT NULL AND b IS NOT NULL AND ARRAY(SELECT jsonb_object_keys(a) ORDER BY 1) = ARRAY(SELECT jsonb_object_keys(b) ORDER BY 1)
$$;
CREATE FUNCTION institution.work_hours_problem(p jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
DECLARE k text; v jsonb;
BEGIN
  IF nullif(p, 'null') IS NULL THEN RETURN NULL; END IF;
  IF jsonb_typeof(p) <> 'object' OR p - ARRAY['days', 'from', 'to', 'public', 'changes', 'closed'] <> '{}' OR jsonb_typeof(p -> 'public') IS DISTINCT FROM 'boolean' THEN
    RETURN 'Send the working days, the hours and the days off.'; END IF;
  IF jsonb_typeof(p -> 'days') IS DISTINCT FROM 'array' OR p -> 'days' = '[]' OR NOT '[1,2,3,4,5,6,7]'::jsonb @> (p -> 'days') THEN RETURN 'Choose the days you work.'; END IF;
  IF NOT coalesce(p ->> 'from' ~ '^([01]\d|2[0-3]):[0-5]\d$' AND p ->> 'to' ~ '^([01]\d|2[0-3]):[0-5]\d$', false) THEN RETURN 'Working hours look like 08:30.'; END IF;
  IF (p ->> 'to')::time - (p ->> 'from')::time < interval '1 hour' THEN RETURN 'The working day must last an hour or more.'; END IF;
  IF jsonb_typeof(p -> 'closed') IS DISTINCT FROM 'object' OR (SELECT count(*) FROM jsonb_object_keys(p -> 'closed')) > 100 THEN RETURN 'List up to 100 days off.'; END IF;
  FOR k, v IN SELECT * FROM jsonb_each(p -> 'closed') LOOP
    IF NOT institution.is_date(CASE WHEN length(k) = 5 THEN '2028-' || k ELSE k END) THEN RETURN k || ' is not a date. Days off look like 2027-02-06, or 12-25 for every year.'; END IF;
    IF jsonb_typeof(v) <> 'string' OR length(btrim(v #>> '{}')) NOT BETWEEN 1 AND 60 THEN RETURN 'Give every day off a name of up to 60 characters.'; END IF;
  END LOOP;
  IF jsonb_typeof(p -> 'changes') IS DISTINCT FROM 'object' OR (SELECT count(*) FROM jsonb_object_keys(p -> 'changes')) > 100 THEN RETURN 'Send the public holidays you change.'; END IF;
  FOR k, v IN SELECT * FROM jsonb_each(p -> 'changes') LOOP
    IF NOT institution.is_date(k) OR NOT (v = 'null' OR (jsonb_typeof(v) = 'string' AND institution.is_date(v #>> '{}'))) THEN RETURN 'A changed holiday needs a date, or none if you work that day.'; END IF;
  END LOOP;
  RETURN NULL;
END $$;
/** The bank's choice with the public holidays of its country in it: every day it is closed, with its name. */
CREATE FUNCTION institution.calendar_from(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT CASE WHEN nullif(p, 'null') IS NOT NULL THEN (p - 'public' - 'changes') || jsonb_build_object('closed',
      coalesce((SELECT jsonb_object_agg(x.day, x.name ORDER BY x.was) FROM (
          SELECT h.k AS was, CASE WHEN p -> 'changes' ? h.k THEN p -> 'changes' ->> h.k ELSE h.k END AS day, h.name
            FROM catalog.public_holiday_year y, jsonb_each_text(y.days) h(k, name)
           WHERE (p ->> 'public')::boolean AND y.country = institution.home_market(p_institution)) x WHERE x.day IS NOT NULL), '{}') || (p -> 'closed')) END
$$;
CREATE FUNCTION governance.calendar_words(h jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN nullif(h, 'null') IS NULL THEN 'Day and night, every day' ELSE
    (SELECT string_agg((ARRAY['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'])[d::int], ', ' ORDER BY d::int) FROM jsonb_array_elements_text(h -> 'days') d)
    || ', ' || (h ->> 'from') || ' to ' || (h ->> 'to') END
$$;
/** The days of p that are not in p_not, in words. */
CREATE FUNCTION governance.days_off_words(p jsonb, p_not jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT string_agg(btrim(v #>> '{}') || ', ' || CASE WHEN length(k) = 5 THEN to_char(('2028-' || k)::date, 'FMDD Mon') || ' every year' ELSE to_char(k::date, 'FMDD Mon YYYY') END, '; ' ORDER BY right(k, 5), k)
    FROM jsonb_each(coalesce(p, '{}')) o(k, v) WHERE (p_not -> k) IS DISTINCT FROM v
$$;
/** What a bank changed in the public holidays, in words. */
CREATE FUNCTION governance.holiday_changes_words(p_institution uuid, p jsonb) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT string_agg(coalesce(y.days ->> k, 'Holiday') || ', ' || to_char(k::date, 'FMDD Mon YYYY') || ': ' || CASE WHEN v = 'null' THEN 'we work' ELSE 'taken on ' || to_char((v #>> '{}')::date, 'FMDD Mon YYYY') END, '; ' ORDER BY k)
    FROM jsonb_each(coalesce(nullif(p, 'null') -> 'changes', '{}')) o(k, v)
    LEFT JOIN catalog.public_holiday_year y ON y.country = institution.home_market(p_institution) AND y.year = left(k, 4)::int
$$;
CREATE FUNCTION governance.holidays_kept(h jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path TO 'pg_catalog' AS $$
  SELECT CASE WHEN nullif(h, 'null') IS NULL THEN NULL WHEN (h ->> 'public')::boolean THEN 'Days off' ELSE 'Worked like any other day' END
$$;
CREATE FUNCTION governance.describe_work_calendar(p_institution uuid, p jsonb) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT jsonb_build_object('label', 'Working hours', 'before', jsonb_build_object('calendar', i.work_hours), 'rows', (SELECT coalesce(jsonb_agg(governance._row(x.f, x.a, x.b) ORDER BY x.n), '[]') FROM (VALUES
      (1, 'When deadlines count', governance.calendar_words(i.work_hours), governance.calendar_words(p -> 'calendar')),
      (2, 'Public holidays', governance.holidays_kept(i.work_hours), governance.holidays_kept(p -> 'calendar')),
      (3, 'Public holidays you changed', governance.holiday_changes_words(p_institution, i.work_hours), governance.holiday_changes_words(p_institution, p -> 'calendar')),
      (4, 'Your own days off added', NULL, governance.days_off_words(p -> 'calendar' -> 'closed', i.work_hours -> 'closed')),
      (5, 'Your own days off removed', governance.days_off_words(i.work_hours -> 'closed', p -> 'calendar' -> 'closed'), NULL)) x(n, f, a, b) WHERE x.a IS DISTINCT FROM x.b))
    FROM institution.institution i WHERE i.id = p_institution
$$;
/** Puts the bank's calendar together again, and gives new deadlines to what is under way, counted from when it started. False: the same as before. */
CREATE FUNCTION institution.refresh_calendar(p_institution uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE cal jsonb; was jsonb; r numeric; zone text;
BEGIN
  SELECT i.work_calendar, institution.calendar_from(i.id, i.work_hours), i.timezone INTO was, cal, zone FROM institution.institution i WHERE i.id = p_institution FOR UPDATE;
  IF cal IS NOT DISTINCT FROM was THEN RETURN false; END IF;
  r := institution.day_hours(cal) / institution.day_hours(was);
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
  RETURN true;
END $$;
CREATE FUNCTION institution.set_work_hours(p_institution uuid, p jsonb) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_problem text := institution.work_hours_problem(p);
BEGIN
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'WORK_CALENDAR_REFUSED: %', v_problem; END IF;
  UPDATE institution.institution SET work_hours = nullif(p, 'null'), updated_at = now() WHERE id = p_institution;
  PERFORM institution.refresh_calendar(p_institution);
END $$;

/** The holidays of a country for one year. Every bank there gets them, and hears of what changed from today on. */
CREATE FUNCTION catalog.set_public_holidays(p_country text, p_year integer, p_days jsonb, p_source text, p_checked boolean, p_by uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_problem text := catalog.public_holidays_problem(p_year, p_days); was jsonb; v_more text; v_less text; b record; v_today text := to_char(now(), 'YYYY-MM-DD');
BEGIN
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'HOLIDAYS_REFUSED: %', v_problem; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('public_holidays:' || p_country, 0));
  SELECT y.days INTO was FROM catalog.public_holiday_year y WHERE y.country = p_country AND y.year = p_year;
  INSERT INTO catalog.public_holiday_year AS y (country, year, days, source, checked, updated_by) VALUES (p_country, p_year, p_days, p_source, p_checked, p_by)
  ON CONFLICT (country, year) DO UPDATE SET days = excluded.days, source = excluded.source, checked = excluded.checked, updated_by = excluded.updated_by, updated_at = now(),
     online = CASE WHEN catalog.same_days(y.online, excluded.days) THEN NULL ELSE y.online END;
  SELECT governance.days_off_words((SELECT jsonb_object_agg(k, v) FROM jsonb_each(p_days) o(k, v) WHERE k >= v_today AND NOT coalesce(was ? k, false)), '{}'),
         governance.days_off_words((SELECT jsonb_object_agg(k, v) FROM jsonb_each(coalesce(was, '{}')) o(k, v) WHERE k >= v_today AND NOT p_days ? k), '{}') INTO v_more, v_less;
  FOR b IN SELECT i.id FROM institution.institution i WHERE (i.work_hours ->> 'public')::boolean AND institution.home_market(i.id) = p_country ORDER BY i.id LOOP
    IF institution.refresh_calendar(b.id) AND (v_more IS NOT NULL OR v_less IS NOT NULL) THEN
      INSERT INTO public.portal_notifications (institution_id, kind, title, body, link)
      VALUES (b.id, 'system', 'Public holidays ' || p_year || CASE WHEN was IS NULL THEN ' are in your calendar' ELSE ' changed' END,
              CASE WHEN was IS NULL THEN 'Deadlines skip them. You can change them in Setup › Working hours.' ELSE concat_ws('. ', 'Added: ' || v_more, 'Removed: ' || v_less) END, '/setup?section=institution&tab=hours');
    END IF;
  END LOOP;
END $$;
/** What the online source says now. new, updated: the banks have it. differs: Ficium checked another list, so it only sees this one. */
CREATE FUNCTION catalog.public_holidays_online(p_country text, p_year integer, p_days jsonb) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE y catalog.public_holiday_year%rowtype; v_same boolean; v_new boolean; v_problem text := catalog.public_holidays_problem(p_year, p_days);
BEGIN
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'HOLIDAYS_REFUSED: %', v_problem; END IF;
  SELECT * INTO y FROM catalog.public_holiday_year x WHERE x.country = p_country AND x.year = p_year FOR UPDATE;
  v_new := NOT FOUND; v_same := catalog.same_days(y.days, p_days);
  IF NOT v_same AND NOT coalesce(y.checked, false) THEN PERFORM catalog.set_public_holidays(p_country, p_year, p_days, 'Online', false, NULL); END IF;
  UPDATE catalog.public_holiday_year x SET online_at = now(), online = CASE WHEN x.checked AND NOT v_same THEN p_days END WHERE x.country = p_country AND x.year = p_year;
  RETURN CASE WHEN v_new THEN 'new' WHEN v_same THEN 'same' WHEN y.checked THEN 'differs' ELSE 'updated' END;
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
     E'  elsif a.category = ''bank.work_calendar'' then\n    perform institution.set_work_hours(a.institution_id, a.payload -> ''calendar'');\n\n  elsif a.category = ''benefit.delete'' then\n', 1),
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
-- Mauritius: 2026 as amended (General Notice 611 of 2026, and the Monday after Divali), 2027 as Cabinet set it on 28 August 2026.
INSERT INTO catalog.public_holiday_year (country, year, days, source, checked)
SELECT 'MU', v.year, v.days::jsonb, v.source, true FROM (VALUES
  (2026, '{"2026-01-01": "New Year", "2026-01-02": "New Year", "2026-02-01": "Abolition of Slavery, Thaipoosam Cavadee", "2026-02-15": "Maha Shivaratree", "2026-02-17": "Chinese Spring Festival",
    "2026-03-12": "Independence and Republic Day", "2026-03-19": "Ougadi", "2026-03-21": "Eid-Ul-Fitr", "2026-05-01": "Labour Day", "2026-08-15": "Assumption of the Blessed Virgin Mary", "2026-09-15": "Ganesh Chaturthi",
    "2026-11-02": "Arrival of Indentured Labourers", "2026-11-08": "Divali", "2026-11-09": "Day after Divali", "2026-12-25": "Christmas"}', 'General Notice 611 of 2026'),
  (2027, '{"2027-01-01": "New Year", "2027-01-02": "New Year", "2027-01-22": "Thaipoosam Cavadee", "2027-02-01": "Abolition of Slavery", "2027-02-06": "Chinese Spring Festival", "2027-03-06": "Maha Shivaratree",
    "2027-03-10": "Eid-Ul-Fitr", "2027-03-12": "Independence and Republic Day", "2027-04-07": "Ougadi", "2027-05-01": "Labour Day", "2027-09-05": "Ganesh Chaturthi", "2027-09-06": "Day after Ganesh Chaturthi",
    "2027-10-29": "Divali", "2027-11-01": "All Saints Day", "2027-11-02": "Arrival of Indentured Labourers", "2027-12-25": "Christmas"}', 'Cabinet, 28 August 2026')) v(year, days, source)
 WHERE EXISTS (SELECT 1 FROM catalog.country c WHERE c.code = 'MU');

-- A bank that had set hours for its sections keeps them, now for everything.
UPDATE institution.institution i
   SET work_hours = (p.policy -> 'hours') || jsonb_build_object('public', true, 'changes', '{}'::jsonb, 'closed', coalesce((SELECT jsonb_object_agg(x, 'Closed') FROM jsonb_array_elements_text(p.policy -> 'hours' -> 'closed') x), '{}'))
  FROM institution.section_policy p WHERE p.institution_id = i.id AND p.is_live AND jsonb_typeof(p.policy -> 'hours') = 'object';
UPDATE institution.section_policy SET policy = jsonb_set(policy, '{hours}', 'true') WHERE jsonb_typeof(policy -> 'hours') = 'object';
SELECT institution.refresh_calendar(id) FROM institution.institution WHERE work_hours IS NOT NULL;

DO $$ DECLARE f regprocedure; BEGIN
  FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname || '.' || p.proname IN ('institution.is_open_on', 'institution.day_hours', 'institution.allowed_hours', 'institution.work_due', 'institution.work_between', 'institution.is_date', 'institution.work_hours_problem',
              'institution.calendar_from', 'institution.refresh_calendar', 'institution.set_work_hours', 'catalog.public_holidays_problem', 'catalog.same_days', 'catalog.set_public_holidays', 'catalog.public_holidays_online',
              'governance.calendar_words', 'governance.days_off_words', 'governance.holidays_kept', 'governance.holiday_changes_words', 'governance.describe_work_calendar') LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION %s TO portal_service', f, f);
  END LOOP;
END $$;
REVOKE ALL ON FUNCTION marketplace.due_now(timestamptz, timestamptz, boolean, uuid) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION marketplace.due_now(timestamptz, timestamptz, boolean, uuid) TO authenticated, portal_service;  -- the lists of deals read it as the person who asks
