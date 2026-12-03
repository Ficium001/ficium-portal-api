-- Rollback 084. Fails if 'public' rows exist: delete or relabel them first
-- (audit rows are evidence, so decide that deliberately).
ALTER TABLE audit.event DROP CONSTRAINT event_actor_type_check;
ALTER TABLE audit.event ADD CONSTRAINT event_actor_type_check
  CHECK (actor_type = ANY (ARRAY['consumer', 'member', 'admin', 'system', 'api']));
COMMENT ON COLUMN audit.event.actor_type IS NULL;
