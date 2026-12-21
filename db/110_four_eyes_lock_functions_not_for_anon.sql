-- =============================================================================
-- 110 — The two lock helpers from db/109 are not callable by anon.
--
-- db/109 created governance.four_eyes_locked() and governance.four_eyes_lock_reason()
-- as SECURITY DEFINER without revoking the default EXECUTE that PUBLIC gets on a new
-- function, so a signed-out caller could ask whether a bank has a control locked and
-- read Ficium's reason. Caught by tests/test_integration.py
-- (test_no_definer_function_executable_by_anon) on the first run after 109 went live.
--
-- Same grants as governance.four_eyes_required, which they sit beside.
-- =============================================================================

REVOKE EXECUTE ON FUNCTION governance.four_eyes_locked(uuid, text) FROM PUBLIC, anon;
REVOKE EXECUTE ON FUNCTION governance.four_eyes_lock_reason(uuid, text) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION governance.four_eyes_locked(uuid, text) TO authenticated, portal_service;
GRANT EXECUTE ON FUNCTION governance.four_eyes_lock_reason(uuid, text) TO authenticated, portal_service;

DO $$
BEGIN
  IF has_function_privilege('anon', 'governance.four_eyes_locked(uuid, text)', 'EXECUTE')
     OR has_function_privilege('anon', 'governance.four_eyes_lock_reason(uuid, text)', 'EXECUTE') THEN
    RAISE EXCEPTION '110 self-test: anon can still execute a lock helper';
  END IF;
  IF NOT has_function_privilege('authenticated', 'governance.four_eyes_locked(uuid, text)', 'EXECUTE') THEN
    RAISE EXCEPTION '110 self-test: authenticated lost execute';
  END IF;
END $$;
