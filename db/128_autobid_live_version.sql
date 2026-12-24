-- 128 — An approved autobid rule keeps bidding while a new version of it is written and approved.
--
-- Saving an edit moved the rule to 'draft', and only 'active' rules bid: one person stopped a live
-- rule by drafting a change to it, and nothing said so. Now the rule holds two versions:
--   current_version_id  the latest one written. `status` is about this one, as before.
--   live_version_id     the last one approved: what bids. It moves only when another is approved.
-- `paused` stops the rule whatever is being edited, and an approval does not undo it.
--
-- Apply before the API that uses it. The API in use today does not know the new columns, and an
-- approval made with it would not reach live_version_id: deploy the API straight after.

ALTER TABLE autobid.rule
  ADD COLUMN live_version_id uuid,
  ADD COLUMN paused boolean NOT NULL DEFAULT false;
COMMENT ON COLUMN autobid.rule.live_version_id IS
  'The approved version that bids. NULL: never approved. Another version may be in the making (current_version_id).';
COMMENT ON COLUMN autobid.rule.paused IS 'Stopped by a person. Stays so until a person resumes it.';

UPDATE autobid.rule SET live_version_id = current_version_id, paused = (status = 'paused')
 WHERE status IN ('active', 'paused');

ALTER TABLE autobid.rule ADD CONSTRAINT rule_live_version_fk
  FOREIGN KEY (live_version_id) REFERENCES autobid.rule_version(id);
CREATE INDEX rule_live_version_id_fk_idx ON autobid.rule (live_version_id);
CREATE INDEX rule_bidding_idx ON autobid.rule (institution_id, priority, created_at)
  WHERE live_version_id IS NOT NULL AND NOT paused AND status <> 'retired';

-- Whoever writes it: what bids was approved, and belongs to this rule.
CREATE FUNCTION autobid.guard_live_version() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  IF NEW.live_version_id IS NOT NULL AND NOT EXISTS (
       SELECT 1 FROM autobid.rule_version v
        WHERE v.id = NEW.live_version_id AND v.rule_id = NEW.id AND v.approved_at IS NOT NULL) THEN
    RAISE EXCEPTION 'autobid.rule: only an approved version of this rule can bid'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
REVOKE EXECUTE ON FUNCTION autobid.guard_live_version() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER trg_rule_live_version BEFORE INSERT OR UPDATE OF live_version_id ON autobid.rule
  FOR EACH ROW EXECUTE FUNCTION autobid.guard_live_version();

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM autobid.rule WHERE status = 'active' AND (live_version_id IS NULL OR paused)) THEN
    RAISE EXCEPTION '128 self-test: an active rule would stop bidding';
  END IF;
END $$;
