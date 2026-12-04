-- Rollback 091: drop the display-name function. Roll back the portal-api change
-- that calls it first (it would otherwise fail on every screen that shows a name).
DROP FUNCTION institution.user_display_name(uuid, uuid);
