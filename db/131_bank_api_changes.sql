-- 131 — The bank API reads what changed since the last time, page by page.
--
-- 1. updated_at of a deal, its stages, its documents and its booking is set by the database. The
--    code did it by hand, so one forgotten line would hide a change from a bank's nightly run.
-- 2. Indexes for the order the pages are read in: newest first, or oldest change first.

CREATE TRIGGER set_updated_at BEFORE UPDATE ON marketplace.loan_pipeline
  FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();
CREATE TRIGGER set_updated_at BEFORE UPDATE ON marketplace.pipeline_stage_instance
  FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();
CREATE TRIGGER set_updated_at BEFORE UPDATE ON marketplace.deal_document
  FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();
CREATE TRIGGER set_updated_at BEFORE UPDATE ON marketplace.loan_booking
  FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE INDEX bid_newest_idx  ON marketplace.bid (institution_id, submitted_at DESC, id DESC);
CREATE INDEX bid_changed_idx ON marketplace.bid (institution_id, updated_at, id);

CREATE INDEX loan_pipeline_newest_idx  ON marketplace.loan_pipeline (institution_id, started_at DESC, id DESC);
CREATE INDEX loan_pipeline_changed_idx ON marketplace.loan_pipeline (institution_id, updated_at);
CREATE INDEX loan_booking_changed_idx  ON marketplace.loan_booking (institution_id, updated_at);
CREATE INDEX deal_document_changed_idx ON marketplace.deal_document (institution_id, updated_at);
CREATE INDEX pipeline_stage_instance_changed_idx ON marketplace.pipeline_stage_instance (updated_at);

-- The new ones start with the same column, and serve these foreign keys too.
DROP INDEX marketplace.loan_pipeline_institution_id_fk_idx;
DROP INDEX marketplace.deal_document_institution_id_fk_idx;
