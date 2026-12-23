-- Undo 124. Every task is lost, and so is every personal notice: the API before it would show
-- them to the whole bank. Roll the API back first.

DROP TRIGGER close_settled_tasks ON marketplace.pipeline_stage_instance;
DROP TRIGGER close_settled_tasks ON marketplace.deal_document;
DROP TRIGGER close_settled_tasks ON marketplace.loan_pipeline;
DROP TABLE marketplace.deal_task;
DROP FUNCTION marketplace.deal_task_clear_notices();
DROP FUNCTION marketplace.close_settled_tasks();

DELETE FROM public.portal_notifications WHERE member_id IS NOT NULL;
ALTER POLICY institution_members_read_own_notifications ON public.portal_notifications
  USING (institution_id IN (SELECT member.institution_id FROM institution.member
                             WHERE member.auth_user_id = (SELECT auth.uid() AS uid)));
ALTER POLICY institution_members_mark_read ON public.portal_notifications
  USING (institution_id IN (SELECT m.institution_id FROM institution.member m
                             WHERE m.auth_user_id = (SELECT auth.uid() AS uid)))
  WITH CHECK (institution_id IN (SELECT m.institution_id FROM institution.member m
                                  WHERE m.auth_user_id = (SELECT auth.uid() AS uid)));
ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check;
ALTER TABLE public.portal_notifications ADD CONSTRAINT portal_notifications_kind_check CHECK (kind = ANY (ARRAY[
  'bid_accepted', 'bid_rejected', 'bid_expired', 'request_closed', 'pipeline_advanced',
  'pipeline_approved', 'approval_needed', 'compliance_expiring', 'system', 'deal_booked',
  'deal_closed', 'booking_closed', 'client_message']));
ALTER TABLE public.portal_notifications DROP COLUMN member_id;
