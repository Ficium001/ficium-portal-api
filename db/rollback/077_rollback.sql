-- Rollback for 077_declare_missing_foreign_keys.sql
-- Drops the 29 foreign keys and 17 indexes 077 added. The column comments are left in place:
-- they describe the columns and change no behaviour. Run, then delete the 077 ledger row:
--   DELETE FROM ops.schema_migration WHERE filename = '077_declare_missing_foreign_keys.sql';
BEGIN;

ALTER TABLE autobid.claim                        DROP CONSTRAINT IF EXISTS claim_institution_id_fkey;
ALTER TABLE autobid.claim                        DROP CONSTRAINT IF EXISTS claim_request_id_fkey;
ALTER TABLE autobid.exposure                     DROP CONSTRAINT IF EXISTS exposure_institution_id_fkey;
ALTER TABLE autobid.rule                         DROP CONSTRAINT IF EXISTS rule_institution_id_fkey;
ALTER TABLE autobid.rule_version                 DROP CONSTRAINT IF EXISTS rule_version_institution_id_fkey;
ALTER TABLE autobid.execution                    DROP CONSTRAINT IF EXISTS execution_institution_id_fkey;
ALTER TABLE autobid.execution                    DROP CONSTRAINT IF EXISTS execution_rule_id_fkey;
ALTER TABLE autobid.execution                    DROP CONSTRAINT IF EXISTS execution_rule_version_id_fkey;
ALTER TABLE entitlements.institution_entitlement DROP CONSTRAINT IF EXISTS institution_entitlement_institution_id_fkey;
ALTER TABLE entitlements.usage_event             DROP CONSTRAINT IF EXISTS usage_event_institution_id_fkey;
ALTER TABLE institution.approval_committee       DROP CONSTRAINT IF EXISTS approval_committee_institution_id_fkey;
ALTER TABLE institution.approval_delegation      DROP CONSTRAINT IF EXISTS approval_delegation_institution_id_fkey;
ALTER TABLE institution.approval_instance        DROP CONSTRAINT IF EXISTS approval_instance_institution_id_fkey;
ALTER TABLE institution.approval_outbox          DROP CONSTRAINT IF EXISTS approval_outbox_institution_id_fkey;
ALTER TABLE institution.approval_template        DROP CONSTRAINT IF EXISTS approval_template_institution_id_fkey;
ALTER TABLE institution.doa_rule                 DROP CONSTRAINT IF EXISTS doa_rule_institution_id_fkey;
ALTER TABLE institution.esign_envelope           DROP CONSTRAINT IF EXISTS esign_envelope_institution_id_fkey;
ALTER TABLE institution.pipeline_stage_def       DROP CONSTRAINT IF EXISTS pipeline_stage_def_institution_id_fkey;
ALTER TABLE institution.doc_generation           DROP CONSTRAINT IF EXISTS doc_generation_esign_envelope_id_fkey;
ALTER TABLE marketplace.bid_acceptance           DROP CONSTRAINT IF EXISTS bid_acceptance_institution_id_fkey;
ALTER TABLE marketplace.credit_decision          DROP CONSTRAINT IF EXISTS credit_decision_institution_id_fkey;
ALTER TABLE marketplace.credit_decision          DROP CONSTRAINT IF EXISTS credit_decision_api_key_id_fkey;
ALTER TABLE marketplace.deal_document            DROP CONSTRAINT IF EXISTS deal_document_institution_id_fkey;
ALTER TABLE marketplace.loan_booking             DROP CONSTRAINT IF EXISTS loan_booking_institution_id_fkey;
ALTER TABLE marketplace.loan_booking             DROP CONSTRAINT IF EXISTS loan_booking_api_key_id_fkey;
ALTER TABLE marketplace.loan_booking             DROP CONSTRAINT IF EXISTS loan_booking_closed_api_key_id_fkey;
ALTER TABLE marketplace.loan_pipeline            DROP CONSTRAINT IF EXISTS loan_pipeline_institution_id_fkey;
ALTER TABLE marketplace.request_decline          DROP CONSTRAINT IF EXISTS request_decline_institution_id_fkey;
ALTER TABLE marketplace.request_message          DROP CONSTRAINT IF EXISTS request_message_institution_id_fkey;

DROP INDEX IF EXISTS autobid.claim_request_id_fk_idx;
DROP INDEX IF EXISTS autobid.execution_rule_id_fk_idx;
DROP INDEX IF EXISTS autobid.execution_rule_version_id_fk_idx;
DROP INDEX IF EXISTS institution.approval_delegation_institution_id_fk_idx;
DROP INDEX IF EXISTS institution.approval_outbox_institution_id_fk_idx;
DROP INDEX IF EXISTS institution.doc_generation_esign_envelope_id_fk_idx;
DROP INDEX IF EXISTS institution.esign_envelope_institution_id_fk_idx;
DROP INDEX IF EXISTS institution.pipeline_stage_def_institution_id_fk_idx;
DROP INDEX IF EXISTS marketplace.bid_acceptance_institution_id_fk_idx;
DROP INDEX IF EXISTS marketplace.credit_decision_institution_id_fk_idx;
DROP INDEX IF EXISTS marketplace.credit_decision_api_key_id_fk_idx;
DROP INDEX IF EXISTS marketplace.deal_document_institution_id_fk_idx;
DROP INDEX IF EXISTS marketplace.loan_booking_api_key_id_fk_idx;
DROP INDEX IF EXISTS marketplace.loan_booking_closed_api_key_id_fk_idx;
DROP INDEX IF EXISTS marketplace.loan_pipeline_institution_id_fk_idx;
DROP INDEX IF EXISTS marketplace.request_decline_institution_id_fk_idx;
DROP INDEX IF EXISTS marketplace.request_message_institution_id_fk_idx;

COMMIT;
