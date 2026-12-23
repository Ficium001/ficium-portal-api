-- Undo 120: the function fails again on a connection a bank member used before.
CREATE OR REPLACE FUNCTION institution.current_institution_id()
RETURNS uuid LANGUAGE sql STABLE
SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
AS $$
  SELECT NULLIF(
    current_setting('request.jwt.claims', true)::jsonb ->> 'institution_id', ''
  )::uuid
$$;
