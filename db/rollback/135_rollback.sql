-- Undoes 135. What people chose about new-request emails is lost.
DROP TRIGGER portal_notifications_email ON public.portal_notifications;
DROP FUNCTION public.queue_offer_email(), marketplace.queue_request_emails(timestamptz), public.claim_portal_emails(integer), public.finish_portal_email(uuid, boolean);
DROP TABLE public.portal_email;
ALTER TABLE institution.member DROP COLUMN new_request_emails;
