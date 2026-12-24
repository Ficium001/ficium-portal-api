-- 127 — Developers area: what the bank's calls add up to, and a warning when they start failing.
--
-- 1. institution.api_call says which call it was (its operationId in the bank API reference), so
--    the log can be read and filtered by "Place a bid" and not only by address.
-- 2. institution.api_usage: how many calls, by hour, key, call and error. The database adds to it
--    whenever calls are logged, so the graphs never read the log itself. Kept 400 days.
-- 3. institution.api_alert: tell the administrators when a share of the calls fails. On for every
--    bank at 25 %, without a row; a row is a choice of the bank, or a failure under way.
-- 4. Indexes for the searches of the new screens.
--
-- Calls logged before this file keep their place in the log and are not in the totals.

-- ── 1. Which call it was ─────────────────────────────────────────────────────

ALTER TABLE institution.api_call ADD COLUMN operation text;
COMMENT ON COLUMN institution.api_call.operation IS
  'The operationId of the call in the bank API reference. NULL: an address that does not exist.';

-- ── 2. Totals by hour ────────────────────────────────────────────────────────

CREATE TABLE institution.api_usage (
  institution_id uuid        NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  hour           timestamptz NOT NULL,
  api_key_id     uuid        NOT NULL REFERENCES institution.api_key(id) ON DELETE CASCADE,
  operation      text        NOT NULL,
  error          text        NOT NULL,
  calls          integer     NOT NULL,
  lat_b0         integer     NOT NULL,
  lat_b1         integer     NOT NULL,
  lat_b2         integer     NOT NULL,
  lat_b3         integer     NOT NULL,
  lat_b4         integer     NOT NULL,
  lat_b5         integer     NOT NULL,
  lat_b6         integer     NOT NULL,
  lat_b7         integer     NOT NULL,
  PRIMARY KEY (institution_id, hour, api_key_id, operation, error)
);
COMMENT ON TABLE institution.api_usage IS
  'Calls made with a bank''s API keys, added up by the database as they are logged. Kept 400 days.';
COMMENT ON COLUMN institution.api_usage.operation IS 'As in api_call. Empty: an address that does not exist.';
COMMENT ON COLUMN institution.api_usage.error IS 'The error code the caller got. Empty: the call worked.';
COMMENT ON COLUMN institution.api_usage.lat_b0 IS
  'Calls answered within 50 ms. b1 to b6: within 100, 250, 500, 1000, 2500, 5000 ms. b7: slower. As in integration.api_traffic_hour.';
CREATE INDEX api_usage_key_idx  ON institution.api_usage (api_key_id);
CREATE INDEX api_usage_hour_idx ON institution.api_usage USING brin (hour);

CREATE FUNCTION institution.count_api_calls() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
begin
  -- In one order everywhere, so two writers never wait for each other.
  insert into institution.api_usage as u
         (institution_id, hour, api_key_id, operation, error, calls, lat_b0, lat_b1, lat_b2, lat_b3, lat_b4, lat_b5, lat_b6, lat_b7)
  select c.institution_id, date_trunc('hour', c.at, 'UTC'), c.api_key_id, coalesce(c.operation, ''), coalesce(c.error, ''), count(*),
         count(*) filter (where c.duration_ms <= 50),
         count(*) filter (where c.duration_ms > 50 and c.duration_ms <= 100),
         count(*) filter (where c.duration_ms > 100 and c.duration_ms <= 250),
         count(*) filter (where c.duration_ms > 250 and c.duration_ms <= 500),
         count(*) filter (where c.duration_ms > 500 and c.duration_ms <= 1000),
         count(*) filter (where c.duration_ms > 1000 and c.duration_ms <= 2500),
         count(*) filter (where c.duration_ms > 2500 and c.duration_ms <= 5000),
         count(*) filter (where c.duration_ms > 5000)
    from logged c group by 1, 2, 3, 4, 5 order by 1, 2, 3, 4, 5
  on conflict (institution_id, hour, api_key_id, operation, error) do update
     set calls  = u.calls  + excluded.calls,
         lat_b0 = u.lat_b0 + excluded.lat_b0, lat_b1 = u.lat_b1 + excluded.lat_b1,
         lat_b2 = u.lat_b2 + excluded.lat_b2, lat_b3 = u.lat_b3 + excluded.lat_b3,
         lat_b4 = u.lat_b4 + excluded.lat_b4, lat_b5 = u.lat_b5 + excluded.lat_b5,
         lat_b6 = u.lat_b6 + excluded.lat_b6, lat_b7 = u.lat_b7 + excluded.lat_b7;
  return null;
end $$;
CREATE TRIGGER counted AFTER INSERT ON institution.api_call
  REFERENCING NEW TABLE AS logged FOR EACH STATEMENT EXECUTE FUNCTION institution.count_api_calls();

-- ── 3. The alert ─────────────────────────────────────────────────────────────

CREATE TABLE institution.api_alert (
  institution_id uuid     PRIMARY KEY REFERENCES institution.institution(id) ON DELETE CASCADE,
  enabled        boolean  NOT NULL DEFAULT true,
  percent        smallint NOT NULL DEFAULT 25 CHECK (percent BETWEEN 5 AND 100),
  failing_since  timestamptz
);
COMMENT ON TABLE institution.api_alert IS
  'Tell the bank''s administrators when this share of its API calls fails. No row: on, at 25 %.';
COMMENT ON COLUMN institution.api_alert.failing_since IS 'They were told, and it is not over yet.';

CREATE FUNCTION institution.set_api_alert(p_enabled boolean, p_percent integer) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
declare who record;
begin
  who := institution.integration_admin();
  if p_enabled is null or p_percent is null or p_percent not between 5 and 100 then
    raise exception 'INTEGRATION_REFUSED: Choose a share from 5 to 100 percent.';
  end if;
  insert into institution.api_alert as a (institution_id, enabled, percent)
  values (who.institution_id, p_enabled, p_percent)
  on conflict (institution_id) do update
     set enabled = excluded.enabled, percent = excluded.percent,
         failing_since = case when excluded.enabled then a.failing_since end
   where (a.enabled, a.percent) is distinct from (excluded.enabled, excluded.percent);
  if found then
    perform institution.record_integration_event(who.member_id, who.member_role, who.institution_id, 'api_alert.changed',
      'api_alert', who.institution_id, case when p_enabled then p_percent || ' % of calls fail' else 'Switched off' end,
      jsonb_build_object('enabled', p_enabled, 'percent', p_percent));
  end if;
end $$;

-- ── 4. Indexes ───────────────────────────────────────────────────────────────

-- Calls about one deal or bid: its address starts with /v1/pipeline/<id> or /v1/bids/<id>.
CREATE INDEX api_call_path_idx ON institution.api_call (institution_id, path text_pattern_ops, at DESC);
-- Every event of the bank, newest first. It also serves the foreign key.
CREATE INDEX webhook_delivery_institution_idx ON institution.webhook_delivery (institution_id, created_at DESC, id DESC);
DROP INDEX institution.webhook_delivery_institution_id_fk_idx;

-- ── Who may do what ──────────────────────────────────────────────────────────

ALTER TABLE institution.api_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE institution.api_usage FORCE ROW LEVEL SECURITY;
CREATE POLICY api_usage_select ON institution.api_usage FOR SELECT TO authenticated
  USING (institution_id = (SELECT institution.current_institution_id()));
REVOKE ALL ON institution.api_usage FROM PUBLIC, anon, authenticated, portal_service;
GRANT SELECT ON institution.api_usage TO authenticated, ci_readonly;
GRANT SELECT, DELETE ON institution.api_usage TO portal_service;

ALTER TABLE institution.api_alert ENABLE ROW LEVEL SECURITY;
ALTER TABLE institution.api_alert FORCE ROW LEVEL SECURITY;
CREATE POLICY api_alert_select ON institution.api_alert FOR SELECT TO authenticated
  USING (institution_id = (SELECT institution.current_institution_id()));
REVOKE ALL ON institution.api_alert FROM PUBLIC, anon, authenticated, portal_service;
GRANT SELECT ON institution.api_alert TO authenticated, ci_readonly;
GRANT SELECT, INSERT, UPDATE ON institution.api_alert TO portal_service;

REVOKE EXECUTE ON FUNCTION institution.count_api_calls(), institution.set_api_alert(boolean, integer)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION institution.set_api_alert(boolean, integer) TO authenticated;

-- ── Self-test ────────────────────────────────────────────────────────────────

DO $$
BEGIN
  IF has_table_privilege('authenticated', 'institution.api_usage', 'INSERT, UPDATE, DELETE')
     OR has_table_privilege('portal_service', 'institution.api_usage', 'INSERT, UPDATE') THEN
    RAISE EXCEPTION '127 self-test: the totals can be changed';
  END IF;
  IF has_table_privilege('authenticated', 'institution.api_alert', 'INSERT, UPDATE, DELETE') THEN
    RAISE EXCEPTION '127 self-test: the alert can be changed without the audit trail';
  END IF;
END $$;
