-- Undo 128. A rule being edited goes back to not bidding until its new version is approved.
DROP TRIGGER trg_rule_live_version ON autobid.rule;
DROP FUNCTION autobid.guard_live_version();
ALTER TABLE autobid.rule DROP COLUMN live_version_id, DROP COLUMN paused;
