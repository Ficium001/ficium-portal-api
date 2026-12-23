-- 124 — Tasks: ask a colleague, by name, to do something on a deal.
--
-- Nothing in the portal could be given to a person, and every notice went to the whole bank.
--
-- 1. marketplace.deal_task: what needs doing, who does it, who asked and by when. About the whole
--    deal, one stage of it, or one document (a condition of the credit approval is a document, db/122).
--    A task never holds a stage up: stages, documents and approvals keep their own rules.
-- 2. A task closes by itself once its stage is finished, its document is settled, or the deal is
--    declined or withdrawn, whichever part of the system did that. The triggers are here because
--    stages move from the portal, the bank API and the database.
-- 3. public.portal_notifications.member_id: a notice for one person. NULL stays "the whole bank".
--    Row-level security now hides a personal notice from everybody else.
--
-- Apply before the API that uses it. The API in use today writes no personal notice, so nothing
-- changes for anybody until then.

-- ── 1. Tasks ─────────────────────────────────────────────────────────────────

CREATE TABLE marketplace.deal_task (
  id             uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  institution_id uuid        NOT NULL REFERENCES institution.institution (id)               ON DELETE RESTRICT,
  pipeline_id    uuid        NOT NULL REFERENCES marketplace.loan_pipeline (id)             ON DELETE CASCADE,
  stage_id       uuid                 REFERENCES marketplace.pipeline_stage_instance (id)   ON DELETE CASCADE,
  document_id    uuid                 REFERENCES marketplace.deal_document (id)             ON DELETE CASCADE,
  what           text        NOT NULL CHECK (char_length(btrim(what)) BETWEEN 1 AND 500),
  assignee_id    uuid        NOT NULL REFERENCES institution.member (id)                    ON DELETE RESTRICT,
  asked_by       uuid        NOT NULL REFERENCES institution.member (id)                    ON DELETE RESTRICT,
  due_on         date,
  status         text        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'cancelled', 'closed')),
  answer         text        CHECK (char_length(answer) <= 1000),
  closed_by      uuid                 REFERENCES institution.member (id)                    ON DELETE RESTRICT,
  closed_at      timestamptz,
  late_told_at   timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT deal_task_about_one_thing CHECK (num_nonnulls(stage_id, document_id) <= 1),
  CONSTRAINT deal_task_closed_at       CHECK ((status = 'open') = (closed_at IS NULL)),
  CONSTRAINT deal_task_closed_by       CHECK ((status IN ('done', 'cancelled')) = (closed_by IS NOT NULL))
);
COMMENT ON TABLE marketplace.deal_task IS
  'One thing one colleague was asked to do on a deal. Asking three people makes three rows. Written by the API only.';
COMMENT ON COLUMN marketplace.deal_task.status IS
  'open; done (by the person asked); cancelled (by who asked, or an administrator); closed (by itself: its stage, document or deal was settled).';
COMMENT ON COLUMN marketplace.deal_task.stage_id     IS 'The stage it is about. NULL with document_id NULL: the whole deal.';
COMMENT ON COLUMN marketplace.deal_task.document_id  IS 'The document, or condition of the credit approval, it is about.';
COMMENT ON COLUMN marketplace.deal_task.due_on       IS 'Last day to do it, in the bank''s own time zone (institution.timezone).';
COMMENT ON COLUMN marketplace.deal_task.late_told_at IS 'When both people were told it is late. Told once.';

CREATE INDEX deal_task_institution_id_fk_idx ON marketplace.deal_task (institution_id);
CREATE INDEX deal_task_pipeline_id_fk_idx    ON marketplace.deal_task (pipeline_id);
CREATE INDEX deal_task_stage_id_fk_idx       ON marketplace.deal_task (stage_id);
CREATE INDEX deal_task_document_id_fk_idx    ON marketplace.deal_task (document_id);
CREATE INDEX deal_task_closed_by_fk_idx      ON marketplace.deal_task (closed_by);
CREATE INDEX deal_task_assignee_idx          ON marketplace.deal_task (assignee_id, status);   -- my tasks, and their count
CREATE INDEX deal_task_asked_by_idx          ON marketplace.deal_task (asked_by, status);      -- what I asked for
CREATE INDEX deal_task_late_idx              ON marketplace.deal_task (due_on) WHERE status = 'open' AND late_told_at IS NULL;

ALTER TABLE marketplace.deal_task ENABLE ROW LEVEL SECURITY;
ALTER TABLE marketplace.deal_task FORCE  ROW LEVEL SECURITY;
CREATE POLICY deal_task_tenant_read ON marketplace.deal_task FOR SELECT TO authenticated
  USING (institution_id = (SELECT ctx.institution_id FROM institution.current_member_ctx_v2() ctx));
REVOKE ALL ON marketplace.deal_task FROM PUBLIC, anon, authenticated;
GRANT SELECT ON marketplace.deal_task TO authenticated;
GRANT SELECT, INSERT, UPDATE ON marketplace.deal_task TO portal_service;

CREATE TRIGGER deal_task_touch BEFORE UPDATE ON marketplace.deal_task
  FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- ── 2. Closed by itself ──────────────────────────────────────────────────────

CREATE FUNCTION marketplace.close_settled_tasks() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
BEGIN
  IF TG_TABLE_NAME = 'pipeline_stage_instance' THEN
    UPDATE marketplace.deal_task SET status = 'closed', closed_at = now() WHERE stage_id = NEW.id AND status = 'open';
  ELSIF TG_TABLE_NAME = 'deal_document' THEN
    UPDATE marketplace.deal_task SET status = 'closed', closed_at = now() WHERE document_id = NEW.id AND status = 'open';
  ELSE
    UPDATE marketplace.deal_task SET status = 'closed', closed_at = now() WHERE pipeline_id = NEW.id AND status = 'open';
  END IF;
  RETURN NULL;
END $$;
COMMENT ON FUNCTION marketplace.close_settled_tasks() IS
  'Closes the open tasks of a stage that is finished, a document that is settled, or a deal that ended.';
REVOKE EXECUTE ON FUNCTION marketplace.close_settled_tasks() FROM PUBLIC, anon, authenticated;

CREATE TRIGGER close_settled_tasks AFTER UPDATE OF status ON marketplace.pipeline_stage_instance
  FOR EACH ROW WHEN (NEW.status IN ('completed', 'skipped') AND OLD.status IS DISTINCT FROM NEW.status)
  EXECUTE FUNCTION marketplace.close_settled_tasks();
CREATE TRIGGER close_settled_tasks AFTER UPDATE OF status ON marketplace.deal_document
  FOR EACH ROW WHEN (NEW.status IN ('verified', 'waived') AND OLD.status IS DISTINCT FROM NEW.status)
  EXECUTE FUNCTION marketplace.close_settled_tasks();
-- Not when a deal completes: work can remain after the payout, such as recording the booking.
CREATE TRIGGER close_settled_tasks AFTER UPDATE OF status ON marketplace.loan_pipeline
  FOR EACH ROW WHEN (NEW.status IN ('declined', 'withdrawn') AND OLD.status IS DISTINCT FROM NEW.status)
  EXECUTE FUNCTION marketplace.close_settled_tasks();

-- ── 3. A notice for one person ───────────────────────────────────────────────

ALTER TABLE public.portal_notifications
  ADD COLUMN member_id uuid REFERENCES institution.member (id) ON DELETE CASCADE;
COMMENT ON COLUMN public.portal_notifications.member_id IS
  'The one person this notice is for. NULL: everyone at the bank, with one read mark for all of them.';
CREATE INDEX portal_notifications_member_id_fk_idx ON public.portal_notifications (member_id) WHERE member_id IS NOT NULL;

ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind = ANY (ARRAY[
  'bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced',
  'pipeline_approved', 'approval_needed', 'compliance_expiring', 'system', 'deal_booked',
  'deal_closed', 'booking_closed', 'client_message', 'task_assigned', 'task_done', 'task_late']));

ALTER POLICY institution_members_read_own_notifications ON public.portal_notifications
  USING (institution_id = (SELECT ctx.institution_id FROM institution.current_member_ctx_v2() ctx)
         AND (member_id IS NULL OR member_id = (SELECT ctx.member_id FROM institution.current_member_ctx_v2() ctx)));
ALTER POLICY institution_members_mark_read ON public.portal_notifications
  USING (institution_id = (SELECT ctx.institution_id FROM institution.current_member_ctx_v2() ctx)
         AND (member_id IS NULL OR member_id = (SELECT ctx.member_id FROM institution.current_member_ctx_v2() ctx)))
  WITH CHECK (institution_id = (SELECT ctx.institution_id FROM institution.current_member_ctx_v2() ctx)
         AND (member_id IS NULL OR member_id = (SELECT ctx.member_id FROM institution.current_member_ctx_v2() ctx)));

-- A task that is over, or that went to somebody else, leaves nothing unread behind.
CREATE FUNCTION marketplace.deal_task_clear_notices() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $$
BEGIN
  UPDATE public.portal_notifications SET read_at = now()
   WHERE member_id IN (OLD.assignee_id, OLD.asked_by) AND read_at IS NULL AND metadata ->> 'task_id' = NEW.id::text;
  RETURN NULL;
END $$;
COMMENT ON FUNCTION marketplace.deal_task_clear_notices() IS
  'Marks a task''s notices read once it is no longer open, or no longer with the person they were for.';
REVOKE EXECUTE ON FUNCTION marketplace.deal_task_clear_notices() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER deal_task_clear_notices AFTER UPDATE OF status, assignee_id ON marketplace.deal_task
  FOR EACH ROW WHEN (NEW.status <> 'open' OR NEW.assignee_id <> OLD.assignee_id)
  EXECUTE FUNCTION marketplace.deal_task_clear_notices();
