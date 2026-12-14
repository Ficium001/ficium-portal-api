-- Rollback for 105_realm_per_bank.sql (only before any bank has moved to its own realm).
DO $$
DECLARE
  def text := pg_get_functiondef('governance.execute(uuid)'::regprocedure);
  s int := position(E'  elsif a.category = ''security.policy_update'' then\n' IN def);
  e int := position(E'  elsif a.category = ''benefit.delete'' then\n' IN def);
BEGIN
  IF s = 0 THEN RETURN; END IF;
  EXECUTE substr(def, 1, s - 1) || substr(def, e);
END $$;
DELETE FROM governance.four_eyes_catalog WHERE category = 'security.policy_update';
DROP FUNCTION IF EXISTS institution.security_policy_problem(jsonb);
DROP INDEX IF EXISTS institution.institution_portal_slug_key;
DROP INDEX IF EXISTS institution.institution_keycloak_realm_key;
ALTER TABLE institution.institution
  DROP CONSTRAINT IF EXISTS institution_portal_slug_format,
  DROP CONSTRAINT IF EXISTS institution_keycloak_realm_matches_slug,
  DROP CONSTRAINT IF EXISTS institution_security_policy_object,
  DROP COLUMN IF EXISTS security_policy,
  DROP COLUMN IF EXISTS keycloak_realm,
  DROP COLUMN IF EXISTS portal_slug;
