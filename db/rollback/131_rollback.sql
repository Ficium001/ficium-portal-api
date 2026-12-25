-- Undo 131. Deploy the API from before it first or after, either way: it needs none of this to work.
CREATE INDEX loan_pipeline_institution_id_fk_idx ON marketplace.loan_pipeline (institution_id);
CREATE INDEX deal_document_institution_id_fk_idx ON marketplace.deal_document (institution_id);
DROP INDEX marketplace.bid_newest_idx, marketplace.bid_changed_idx, marketplace.loan_pipeline_newest_idx,
  marketplace.loan_pipeline_changed_idx, marketplace.loan_booking_changed_idx,
  marketplace.deal_document_changed_idx, marketplace.pipeline_stage_instance_changed_idx;
DROP TRIGGER set_updated_at ON marketplace.loan_pipeline;
DROP TRIGGER set_updated_at ON marketplace.pipeline_stage_instance;
DROP TRIGGER set_updated_at ON marketplace.deal_document;
DROP TRIGGER set_updated_at ON marketplace.loan_booking;
