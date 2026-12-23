-- =============================================================================
-- 120 — Which bank is signed in: "nobody" on a reused connection, never an error.
--
-- The API sets request.jwt.claims for one transaction. Afterwards Postgres leaves the setting
-- as an empty string on that connection, not unset, and ''::jsonb is an error. Work that runs
-- for no bank member (service sessions) then failed on any connection a member had used before:
-- the planner evaluates this function even where its result is not needed. Seen as "internal
-- error" when a deal is sent to a bank's own credit committee; the e-signature functions call
-- it too. auth.uid() on Supabase already reads the setting this way.
-- =============================================================================

CREATE OR REPLACE FUNCTION institution.current_institution_id()
RETURNS uuid LANGUAGE sql STABLE
SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
AS $$
  SELECT NULLIF(
    NULLIF(current_setting('request.jwt.claims', true), '')::jsonb ->> 'institution_id', ''
  )::uuid
$$;

DO $$
BEGIN
  PERFORM set_config('request.jwt.claims', '', true);
  IF institution.current_institution_id() IS NOT NULL THEN
    RAISE EXCEPTION '120 self-test: nobody is signed in, yet a bank was returned';
  END IF;
  PERFORM set_config('request.jwt.claims',
                     '{"institution_id":"00000000-0000-0000-0000-000000000120"}', true);
  IF institution.current_institution_id() IS DISTINCT FROM '00000000-0000-0000-0000-000000000120'::uuid THEN
    RAISE EXCEPTION '120 self-test: the signed-in bank is not returned';
  END IF;
  PERFORM set_config('request.jwt.claims', '', true);
END $$;
