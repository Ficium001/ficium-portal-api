-- =============================================================================
-- 102 — Owner-rights approval, e-signature and audit functions check who calls them.
--
-- Nine SECURITY DEFINER functions took the acting member or bank as a parameter and
-- trusted it, while `authenticated` (every bank session, core/db.py tenant_session) could
-- EXECUTE them. portal-api always passes the session's own ids, so normal use is safe; a
-- bank session that ran its own SQL could approve, withdraw or open an envelope as anyone.
-- Not reachable today (the Portal Data API exposes no schema, checked 14 Dec 2026); this
-- makes the database the backstop. Knowledge Centre lint, high.
--
-- How, without rewriting any function body:
--   - The six that portal-api calls in a bank session move to schema `private` unchanged,
--     and a thin wrapper with the same name and arguments takes their place. The wrapper
--     checks the ids against the session, then calls the original.
--   - The check applies only when the session role is `authenticated` (a bank session).
--     portal_service, service_role and postgres pass straight through, as do the
--     functions' calls to each other from a service session.
--   - The three that no bank session needs (esign_sign and esign_decline run from the
--     public signing link as portal_service; audit.log has no caller) lose EXECUTE for
--     `authenticated`, like db/100.
--   - institution.webhook.signing_secret and secret_hash are no longer readable by bank
--     sessions or ci_readonly (column grants); portal-api reads the secret as
--     portal_service only.
--
-- What each wrapper checks in a bank session:
--   approvals_cast, approvals_withdraw   actor = the signed-in member (auth.uid())
--   approvals_route                      bank = the session's bank (the maker may be
--                                         another member: routing someone's entity)
--   approvals_is_eligible                stage belongs to the session's bank (the actor
--                                         may be a delegator: approvals_cast asks for them)
--   esign_create_envelope                bank = the session's bank, created_by = the member
--   esign_append_event                   envelope belongs to the session's bank
-- A mismatch raises PORTAL_CALLER_MISMATCH (SQLSTATE 42501).
--
-- Self-test at the end runs as a bank session and is rolled back with its sub-blocks.
-- Rollback: db/rollback/102_rollback.sql.
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS private;
REVOKE ALL ON SCHEMA private FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
    EXECUTE 'REVOKE ALL ON SCHEMA private FROM anon';
  END IF;
  EXECUTE 'REVOKE ALL ON SCHEMA private FROM authenticated';
END $$;

-- ── The check ────────────────────────────────────────────────────────────────
-- True in a bank session. SECURITY DEFINER changes current_user, not the session role,
-- so this still tells a bank session apart from portal_service inside the wrappers.
CREATE FUNCTION private.in_bank_session() RETURNS boolean
  LANGUAGE sql STABLE SET search_path TO ''
AS $$ SELECT current_setting('role', true) = 'authenticated' $$;

CREATE FUNCTION private.refuse(p_fn text, p_what text) RETURNS void
  LANGUAGE plpgsql SET search_path TO ''
AS $$
BEGIN
  RAISE EXCEPTION 'PORTAL_CALLER_MISMATCH: % %', p_fn, p_what USING ERRCODE = '42501';
END $$;

-- ── Move the six originals out of the way ────────────────────────────────────
ALTER FUNCTION institution.approvals_cast(uuid, uuid, text, text, jsonb, uuid)      SET SCHEMA private;
ALTER FUNCTION institution.approvals_withdraw(uuid, uuid, text)                     SET SCHEMA private;
ALTER FUNCTION institution.approvals_route(uuid, text, uuid, uuid, jsonb, uuid, uuid) SET SCHEMA private;
ALTER FUNCTION institution.approvals_is_eligible(uuid, uuid)                        SET SCHEMA private;
ALTER FUNCTION institution.esign_create_envelope(uuid, text, uuid, uuid, text, text, text, timestamptz, uuid, jsonb) SET SCHEMA private;
ALTER FUNCTION institution.esign_append_event(uuid, uuid, text, jsonb, inet, text)  SET SCHEMA private;

-- ── Wrappers (same names and arguments) ──────────────────────────────────────
CREATE FUNCTION institution.approvals_cast(
  p_stage_instance uuid, p_actor uuid, p_action text, p_comment text DEFAULT NULL::text,
  p_checklist jsonb DEFAULT NULL::jsonb, p_acting_as uuid DEFAULT NULL::uuid
) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
BEGIN
  IF private.in_bank_session() AND p_actor IS DISTINCT FROM auth.uid() THEN
    PERFORM private.refuse('approvals_cast', 'actor is not the signed-in member');
  END IF;
  RETURN private.approvals_cast(p_stage_instance, p_actor, p_action, p_comment, p_checklist, p_acting_as);
END $$;

CREATE FUNCTION institution.approvals_withdraw(p_instance uuid, p_actor uuid, p_reason text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
BEGIN
  IF private.in_bank_session() AND p_actor IS DISTINCT FROM auth.uid() THEN
    PERFORM private.refuse('approvals_withdraw', 'actor is not the signed-in member');
  END IF;
  PERFORM private.approvals_withdraw(p_instance, p_actor, p_reason);
END $$;

CREATE FUNCTION institution.approvals_route(
  p_institution_id uuid, p_entity_type text, p_entity_id uuid, p_entity_maker uuid,
  p_snapshot jsonb, p_template_id uuid, p_doa_rule_id uuid
) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
BEGIN
  IF private.in_bank_session()
     AND p_institution_id IS DISTINCT FROM institution.current_institution_id() THEN
    PERFORM private.refuse('approvals_route', 'bank is not the session''s bank');
  END IF;
  RETURN private.approvals_route(p_institution_id, p_entity_type, p_entity_id, p_entity_maker,
                                 p_snapshot, p_template_id, p_doa_rule_id);
END $$;

CREATE FUNCTION institution.approvals_is_eligible(p_stage_instance uuid, p_actor uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
BEGIN
  IF private.in_bank_session() AND EXISTS (
       SELECT 1 FROM institution.approval_stage_instance si
         JOIN institution.approval_instance i ON i.id = si.instance_id
        WHERE si.id = p_stage_instance
          AND i.institution_id IS DISTINCT FROM institution.current_institution_id()) THEN
    PERFORM private.refuse('approvals_is_eligible', 'stage belongs to another bank');
  END IF;
  RETURN private.approvals_is_eligible(p_stage_instance, p_actor);
END $$;

CREATE FUNCTION institution.esign_create_envelope(
  p_institution_id uuid, p_entity_type text, p_entity_id uuid, p_approval_instance uuid,
  p_title text, p_document_path text, p_document_sha256 text,
  p_expires_at timestamp with time zone, p_created_by uuid, p_signers jsonb
) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
BEGIN
  IF private.in_bank_session() THEN
    IF p_institution_id IS DISTINCT FROM institution.current_institution_id() THEN
      PERFORM private.refuse('esign_create_envelope', 'bank is not the session''s bank');
    END IF;
    IF p_created_by IS DISTINCT FROM auth.uid() THEN
      PERFORM private.refuse('esign_create_envelope', 'created_by is not the signed-in member');
    END IF;
  END IF;
  RETURN private.esign_create_envelope(p_institution_id, p_entity_type, p_entity_id,
           p_approval_instance, p_title, p_document_path, p_document_sha256,
           p_expires_at, p_created_by, p_signers);
END $$;

CREATE FUNCTION institution.esign_append_event(
  p_envelope uuid, p_signer uuid, p_event text, p_detail jsonb DEFAULT '{}'::jsonb,
  p_ip inet DEFAULT NULL::inet, p_ua text DEFAULT NULL::text
) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
BEGIN
  IF private.in_bank_session() AND EXISTS (
       SELECT 1 FROM institution.esign_envelope e
        WHERE e.id = p_envelope
          AND e.institution_id IS DISTINCT FROM institution.current_institution_id()) THEN
    PERFORM private.refuse('esign_append_event', 'envelope belongs to another bank');
  END IF;
  RETURN private.esign_append_event(p_envelope, p_signer, p_event, p_detail, p_ip, p_ua);
END $$;

-- ── Grants: wrappers as the originals had them; originals for the owner only ─
DO $$
DECLARE f text; r text;
BEGIN
  FOREACH f IN ARRAY ARRAY[
    'approvals_cast(uuid, uuid, text, text, jsonb, uuid)',
    'approvals_withdraw(uuid, uuid, text)',
    'approvals_route(uuid, text, uuid, uuid, jsonb, uuid, uuid)',
    'approvals_is_eligible(uuid, uuid)',
    'esign_create_envelope(uuid, text, uuid, uuid, text, text, text, timestamptz, uuid, jsonb)',
    'esign_append_event(uuid, uuid, text, jsonb, inet, text)'] LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION private.%s FROM PUBLIC', f);
    EXECUTE format('REVOKE ALL ON FUNCTION institution.%s FROM PUBLIC', f);
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
      EXECUTE format('REVOKE ALL ON FUNCTION private.%s FROM anon', f);
      EXECUTE format('REVOKE ALL ON FUNCTION institution.%s FROM anon', f);
    END IF;
    FOREACH r IN ARRAY ARRAY['authenticated', 'portal_service', 'service_role'] LOOP
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
        EXECUTE format('REVOKE ALL ON FUNCTION private.%s FROM %I', f, r);
        EXECUTE format('GRANT EXECUTE ON FUNCTION institution.%s TO %I', f, r);
      END IF;
    END LOOP;
  END LOOP;
END $$;
REVOKE ALL ON FUNCTION private.in_bank_session(), private.refuse(text, text) FROM PUBLIC;

-- ── Not needed by bank sessions at all ───────────────────────────────────────
REVOKE EXECUTE ON FUNCTION institution.esign_sign(uuid, inet, text)            FROM authenticated, PUBLIC;
REVOKE EXECUTE ON FUNCTION institution.esign_decline(uuid, text, inet, text)   FROM authenticated, PUBLIC;
REVOKE EXECUTE ON FUNCTION audit.log(text, uuid, text, uuid, text, uuid, text, jsonb) FROM authenticated, PUBLIC;

-- ── Webhook secrets: readable by portal_service only ─────────────────────────
DO $$
DECLARE r text; cols text;
BEGIN
  SELECT string_agg(quote_ident(column_name), ', ' ORDER BY ordinal_position) INTO cols
    FROM information_schema.columns
   WHERE table_schema = 'institution' AND table_name = 'webhook'
     AND column_name NOT IN ('signing_secret', 'secret_hash');
  FOREACH r IN ARRAY ARRAY['authenticated', 'ci_readonly'] LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r)
       AND has_table_privilege(r, 'institution.webhook', 'SELECT') THEN
      EXECUTE format('REVOKE SELECT ON institution.webhook FROM %I', r);
      EXECUTE format('GRANT SELECT (%s) ON institution.webhook TO %I', cols, r);
    END IF;
  END LOOP;
END $$;

-- ── Self-checks ──────────────────────────────────────────────────────────────
DO $$
DECLARE bad text;
BEGIN
  SELECT string_agg(p.oid::regprocedure::text, ', ') INTO bad
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
   WHERE n.nspname = 'private' AND p.prosecdef
     AND (has_function_privilege('authenticated', p.oid, 'EXECUTE')
          OR has_function_privilege('portal_service', p.oid, 'EXECUTE'));
  IF bad IS NOT NULL THEN RAISE EXCEPTION '102: originals still callable around their wrapper: %', bad; END IF;

  IF has_function_privilege('authenticated', 'institution.esign_sign(uuid, inet, text)', 'EXECUTE')
     OR has_function_privilege('authenticated', 'institution.esign_decline(uuid, text, inet, text)', 'EXECUTE')
     OR has_function_privilege('authenticated', 'audit.log(text, uuid, text, uuid, text, uuid, text, jsonb)', 'EXECUTE') THEN
    RAISE EXCEPTION '102: esign_sign / esign_decline / audit.log still callable by bank sessions';
  END IF;
  IF has_column_privilege('authenticated', 'institution.webhook', 'signing_secret', 'SELECT') THEN
    RAISE EXCEPTION '102: bank sessions can still read institution.webhook.signing_secret';
  END IF;
  IF NOT has_function_privilege('portal_service', 'institution.approvals_cast(uuid, uuid, text, text, jsonb, uuid)', 'EXECUTE')
     OR NOT has_function_privilege('authenticated', 'institution.approvals_cast(uuid, uuid, text, text, jsonb, uuid)', 'EXECUTE') THEN
    RAISE EXCEPTION '102: wrapper grants missing';
  END IF;
END $$;

-- As a bank session (member A of bank I): another member's id or another bank is refused;
-- the session's own ids get past the check (the original then fails on the made-up stage).
DO $$
DECLARE
  a uuid := gen_random_uuid(); b uuid := gen_random_uuid();
  i uuid := gen_random_uuid(); j uuid := gen_random_uuid();
  msg text;
BEGIN
  PERFORM set_config('request.jwt.claims',
    json_build_object('sub', a, 'institution_id', i, 'role', 'authenticated')::text, true);
  PERFORM set_config('role', 'authenticated', true);

  BEGIN
    PERFORM institution.approvals_cast(gen_random_uuid(), b, 'approve');
    RAISE EXCEPTION '102 self-test: approvals_cast accepted another member';
  EXCEPTION WHEN insufficient_privilege THEN
    GET STACKED DIAGNOSTICS msg = MESSAGE_TEXT;
    IF msg NOT LIKE 'PORTAL_CALLER_MISMATCH%' THEN RAISE; END IF;
  END;

  BEGIN
    PERFORM institution.approvals_withdraw(gen_random_uuid(), b, 'x');
    RAISE EXCEPTION '102 self-test: approvals_withdraw accepted another member';
  EXCEPTION WHEN insufficient_privilege THEN
    GET STACKED DIAGNOSTICS msg = MESSAGE_TEXT;
    IF msg NOT LIKE 'PORTAL_CALLER_MISMATCH%' THEN RAISE; END IF;
  END;

  BEGIN
    PERFORM institution.approvals_route(j, 'facility', gen_random_uuid(), a, '{}'::jsonb, NULL, NULL);
    RAISE EXCEPTION '102 self-test: approvals_route accepted another bank';
  EXCEPTION WHEN insufficient_privilege THEN
    GET STACKED DIAGNOSTICS msg = MESSAGE_TEXT;
    IF msg NOT LIKE 'PORTAL_CALLER_MISMATCH%' THEN RAISE; END IF;
  END;

  BEGIN
    PERFORM institution.esign_create_envelope(j, 'facility', gen_random_uuid(), NULL, 't', 'p', 'h',
                                              now(), a, '[]'::jsonb);
    RAISE EXCEPTION '102 self-test: esign_create_envelope accepted another bank';
  EXCEPTION WHEN insufficient_privilege THEN
    GET STACKED DIAGNOSTICS msg = MESSAGE_TEXT;
    IF msg NOT LIKE 'PORTAL_CALLER_MISMATCH%' THEN RAISE; END IF;
  END;

  -- The session's own member gets past the check: whatever the original says next,
  -- it is not the caller check.
  BEGIN
    PERFORM institution.approvals_cast(gen_random_uuid(), a, 'approve');
  EXCEPTION WHEN OTHERS THEN
    GET STACKED DIAGNOSTICS msg = MESSAGE_TEXT;
    IF msg LIKE 'PORTAL_CALLER_MISMATCH%' THEN
      RAISE EXCEPTION '102 self-test: approvals_cast refused the signed-in member';
    END IF;
  END;

  PERFORM set_config('role', 'none', true);
  PERFORM set_config('request.jwt.claims', '', true);
END $$;
