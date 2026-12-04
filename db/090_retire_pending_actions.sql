-- =============================================================================
-- 090 — Retire institution.pending_actions (phase B: one four-eyes queue).
--
-- Bank user and group changes are submitted through governance.submit (db/040)
-- and wait in governance.action. institution.pending_actions is the older queue:
-- nothing writes to it, yet the Users and Groups screens listed it, so a bank
-- never saw its own pending changes. portal-api now lists governance.action
-- (app/core/pending.py). The table is empty on live.
--
-- Also dropped: institution._call_provision_user(pending_actions), the old
-- queue's executor helper. It takes the table's row type and nothing calls it
-- (no function, no app code).
-- Rollback: db/rollback/090_rollback.sql recreates both as the baseline had them.
-- =============================================================================

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM institution.pending_actions) THEN
    RAISE EXCEPTION 'institution.pending_actions is not empty: move or drop its rows deliberately first';
  END IF;
END $$;

DROP FUNCTION institution._call_provision_user(institution.pending_actions);
DROP TABLE institution.pending_actions;
