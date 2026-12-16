-- Rollback for 106_ci_readonly_can_lock_webhook.sql
REVOKE MAINTAIN ON institution.webhook FROM ci_readonly;
