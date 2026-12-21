-- Rollback for 109_controls_complete_bulk_and_bank_locks.sql.
-- Restores the one-control-per-request shape and the fixed autobid CHECKs. Run only
-- while no pending four_eyes.disable action uses "categories" and no autobid row was
-- approved by its own maker (the CHECKs below would refuse those rows).
DROP TRIGGER IF EXISTS trg_rule_version_four_eyes ON autobid.rule_version;
DROP TRIGGER IF EXISTS trg_config_change_four_eyes ON autobid.config_change;
DROP FUNCTION IF EXISTS autobid.guard_four_eyes();
ALTER TABLE autobid.rule_version ADD CONSTRAINT rule_version_check
  CHECK ((approved_by IS NULL) OR (submitted_by IS NULL) OR (approved_by <> submitted_by));
ALTER TABLE autobid.config_change ADD CONSTRAINT config_change_check
  CHECK ((decided_by IS NULL) OR (decided_by <> proposed_by));

DO $$
DECLARE def text := pg_get_functiondef(
  'marketplace.deal_document_act(uuid,uuid,text,uuid,text,text,text,text,bigint)'::regprocedure);
BEGIN
  EXECUTE replace(def,
    'IF d.uploaded_by = p_actor AND governance.four_eyes_required(d.institution_id, ''deal.document_verify'') THEN',
    'IF d.uploaded_by = p_actor THEN');
END $$;

-- governance.submit / execute / describe_change / enable_four_eyes / four_eyes_required:
-- re-run their definitions from db/063 and db/108 (four_eyes_required from db/040).
-- They keep working with the helpers below in place, so drop the helpers last.

UPDATE governance.four_eyes_catalog
   SET locked = true, locked_reason = 'A bid is a binding price offer to a customer.'
 WHERE category = 'bid.submit';
DROP TABLE IF EXISTS governance.four_eyes_bank_lock;
DELETE FROM governance.four_eyes_policy WHERE category IN (
  'autobid.rule_approve', 'autobid.settings_change', 'deal.stage_approve', 'deal.document_verify',
  'doc_template.publish', 'approval.template_activate', 'api_key.create');
DELETE FROM governance.four_eyes_catalog WHERE category IN (
  'autobid.rule_approve', 'autobid.settings_change', 'deal.stage_approve', 'deal.document_verify',
  'doc_template.publish', 'approval.template_activate', 'api_key.create');
