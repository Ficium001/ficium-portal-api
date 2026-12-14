-- Rollback of 102: originals back in institution with their old grants; webhook SELECT whole again.
DROP FUNCTION institution.approvals_cast(uuid, uuid, text, text, jsonb, uuid);
DROP FUNCTION institution.approvals_withdraw(uuid, uuid, text);
DROP FUNCTION institution.approvals_route(uuid, text, uuid, uuid, jsonb, uuid, uuid);
DROP FUNCTION institution.approvals_is_eligible(uuid, uuid);
DROP FUNCTION institution.esign_create_envelope(uuid, text, uuid, uuid, text, text, text, timestamptz, uuid, jsonb);
DROP FUNCTION institution.esign_append_event(uuid, uuid, text, jsonb, inet, text);

ALTER FUNCTION private.approvals_cast(uuid, uuid, text, text, jsonb, uuid)      SET SCHEMA institution;
ALTER FUNCTION private.approvals_withdraw(uuid, uuid, text)                     SET SCHEMA institution;
ALTER FUNCTION private.approvals_route(uuid, text, uuid, uuid, jsonb, uuid, uuid) SET SCHEMA institution;
ALTER FUNCTION private.approvals_is_eligible(uuid, uuid)                        SET SCHEMA institution;
ALTER FUNCTION private.esign_create_envelope(uuid, text, uuid, uuid, text, text, text, timestamptz, uuid, jsonb) SET SCHEMA institution;
ALTER FUNCTION private.esign_append_event(uuid, uuid, text, jsonb, inet, text)  SET SCHEMA institution;

GRANT EXECUTE ON FUNCTION
  institution.approvals_cast(uuid, uuid, text, text, jsonb, uuid),
  institution.approvals_withdraw(uuid, uuid, text),
  institution.approvals_route(uuid, text, uuid, uuid, jsonb, uuid, uuid),
  institution.approvals_is_eligible(uuid, uuid),
  institution.esign_create_envelope(uuid, text, uuid, uuid, text, text, text, timestamptz, uuid, jsonb),
  institution.esign_append_event(uuid, uuid, text, jsonb, inet, text),
  institution.esign_sign(uuid, inet, text),
  institution.esign_decline(uuid, text, inet, text)
TO authenticated, portal_service, service_role;
GRANT EXECUTE ON FUNCTION audit.log(text, uuid, text, uuid, text, uuid, text, jsonb) TO authenticated;

GRANT SELECT ON institution.webhook TO authenticated, ci_readonly;

DROP FUNCTION private.in_bank_session();
DROP FUNCTION private.refuse(text, text);
DROP SCHEMA private;

DELETE FROM ops.schema_migration WHERE filename = '102_bank_session_caller_guards.sql';
