-- =============================================================================
-- 084 — audit.event: allow actor_type 'public' (anonymous visitors).
--
-- POST /access-requests (a bank applying from the public site) audits with
-- actor_type 'public': the caller is nobody we know yet, so 'consumer',
-- 'member', 'admin', 'system' and 'api' would all be false. The check
-- constraint never allowed it, so every application failed with a 500 at the
-- audit insert (found on UAT, Dec 3 2026) and no application was ever stored.
-- tests/test_audit_actor_types.py now checks every audit.event insert in app/
-- against this list, so a value the database refuses fails CI instead.
-- =============================================================================

ALTER TABLE audit.event DROP CONSTRAINT event_actor_type_check;
ALTER TABLE audit.event ADD CONSTRAINT event_actor_type_check
  CHECK (actor_type = ANY (ARRAY['consumer', 'member', 'admin', 'system', 'api', 'public']));

COMMENT ON COLUMN audit.event.actor_type IS
  'consumer (borrower), member (bank user), admin (Ficium staff), system (jobs, triggers), '
  'api (bank API key), public (anonymous visitor, e.g. an institution application).';
