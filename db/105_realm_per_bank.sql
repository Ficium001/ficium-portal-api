-- =============================================================================
-- 105 — One Keycloak realm per bank, and the bank's own sign-in security (ADR 0009).
--
--   institution.portal_slug       the bank's address: absa -> absa.portal.ficium.net
--   institution.keycloak_realm    its realm, bank-<slug>; NULL = still on the shared realm
--                                 `ficium` (portal-api core/member_context.py requires a
--                                 token's realm to equal this)
--   institution.security_policy   the approved policy (password rules, lockout, second
--                                 factor, timeouts); {} = Ficium's floor. portal-api's
--                                 identity sync applies it to the realm (core/realms.py)
--
-- security.policy_update: Setup > Security. LOCKED four-eyes (a bank can never make a
-- weaker sign-in alone, nor switch the second person off). The executor re-checks Ficium's
-- floor, so the database refuses a weaker policy whatever the API did.
-- =============================================================================

ALTER TABLE institution.institution
  ADD COLUMN IF NOT EXISTS portal_slug text,
  ADD COLUMN IF NOT EXISTS keycloak_realm text,
  ADD COLUMN IF NOT EXISTS security_policy jsonb NOT NULL DEFAULT '{}'::jsonb;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'institution_portal_slug_format') THEN
    ALTER TABLE institution.institution
      ADD CONSTRAINT institution_portal_slug_format
        CHECK (portal_slug IS NULL OR portal_slug ~ '^[a-z][a-z0-9-]{1,28}[a-z0-9]$'),
      ADD CONSTRAINT institution_keycloak_realm_matches_slug
        CHECK (keycloak_realm IS NULL OR keycloak_realm = 'bank-' || portal_slug),
      ADD CONSTRAINT institution_security_policy_object
        CHECK (jsonb_typeof(security_policy) = 'object');
  END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS institution_portal_slug_key
  ON institution.institution (portal_slug) WHERE portal_slug IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS institution_keycloak_realm_key
  ON institution.institution (keycloak_realm) WHERE keycloak_realm IS NOT NULL;

INSERT INTO governance.four_eyes_catalog
  (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES
  ('security.policy_update', 'Change sign-in security', 'Setup › Security', true, true,
   'Who can sign in, and how, always needs a second person.', 'inst:settings', 60)
ON CONFLICT (category) DO NOTHING;

-- Ficium's floor (ADR 0009). NULL = allowed; otherwise why not. Mirrors portal-api
-- core/realms.py policy_problems(); the executor below calls it.
CREATE OR REPLACE FUNCTION institution.security_policy_problem(p jsonb)
RETURNS text LANGUAGE plpgsql IMMUTABLE SET search_path TO '' AS $$
DECLARE
  k text; lo int; hi int; v int;
BEGIN
  IF p IS NULL OR jsonb_typeof(p) <> 'object' THEN RETURN 'not an object'; END IF;
  FOR k, lo, hi IN VALUES ('password_min_length', 12, 64), ('password_history', 5, 24),
                          ('password_expiry_days', 0, 365), ('lockout_after_failures', 3, 10),
                          ('idle_timeout_minutes', 5, 30), ('max_session_hours', 1, 10)
  LOOP
    IF NOT p ? k THEN CONTINUE; END IF;   -- missing = the floor value
    IF jsonb_typeof(p -> k) <> 'number' THEN RETURN k || ' must be a number'; END IF;
    v := (p ->> k)::int;
    IF v < lo OR v > hi THEN RETURN format('%s must be from %s to %s', k, lo, hi); END IF;
  END LOOP;
  IF p ? 'second_factor' AND (p ->> 'second_factor') NOT IN ('otp', 'passkey', 'either') THEN
    RETURN 'second_factor must be otp, passkey or either';
  END IF;
  RETURN NULL;
END $$;

DO $migration$
DECLARE
  def    text := pg_get_functiondef('governance.execute(uuid)'::regprocedure);
  anchor text := E'  elsif a.category = ''benefit.delete'' then\n';
  branch text := $branch$  elsif a.category = 'security.policy_update' then
    if institution.security_policy_problem(a.payload -> 'policy') is not null then
      raise exception 'Security policy refused: %',
        institution.security_policy_problem(a.payload -> 'policy');
    end if;
    update institution.institution
       set security_policy = a.payload -> 'policy', updated_at = now()
     where id = a.institution_id and keycloak_realm is not null;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'This bank does not have its own sign-in yet'; end if;

$branch$;
BEGIN
  IF position('security.policy_update' IN def) > 0 THEN
    RETURN;
  END IF;
  IF position(anchor IN def) = 0 THEN
    RAISE EXCEPTION '105: anchor (benefit.delete branch) not found in governance.execute';
  END IF;
  EXECUTE replace(def, anchor, branch || anchor);
END
$migration$;

DO $$
BEGIN
  IF institution.security_policy_problem('{"password_min_length": 8}') IS NULL THEN
    RAISE EXCEPTION '105 self-test: an 8-character minimum was allowed';
  END IF;
  IF institution.security_policy_problem('{"password_min_length": 14, "second_factor": "passkey", "idle_timeout_minutes": 15}') IS NOT NULL THEN
    RAISE EXCEPTION '105 self-test: a stricter policy was refused';
  END IF;
  IF institution.security_policy_problem('{"second_factor": "none"}') IS NULL THEN
    RAISE EXCEPTION '105 self-test: no second factor was allowed';
  END IF;
  IF position('security.policy_update' IN pg_get_functiondef('governance.execute(uuid)'::regprocedure)) = 0 THEN
    RAISE EXCEPTION '105 self-test: governance.execute has no security.policy_update branch';
  END IF;
END $$;
