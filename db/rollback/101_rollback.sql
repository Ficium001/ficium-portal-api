-- Rollback of db/101: puts ficium-auth's schema, login and trigger back as they were.
-- Grants are NOT restored automatically: re-run the grant files for auth_portal
-- (ficium-auth 003, db/080, db/081, db/083) after this, then redeploy ficium-auth.

ALTER SCHEMA _retired_auth_portal_20261211 RENAME TO auth_portal;
ALTER ROLE ficium_auth LOGIN;

CREATE OR REPLACE FUNCTION institution.sync_member_login_state()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
BEGIN
  IF NEW.auth_user_id IS NULL THEN
    RETURN NEW;
  END IF;
  IF NEW.active IS DISTINCT FROM OLD.active THEN
    UPDATE auth_portal.auth_users SET is_active = NEW.active, updated_at = now() WHERE id = NEW.auth_user_id;
  END IF;
  IF NEW.email IS DISTINCT FROM OLD.email AND NEW.email IS NOT NULL THEN
    UPDATE auth_portal.auth_users SET email = lower(btrim(NEW.email)), updated_at = now() WHERE id = NEW.auth_user_id;
  END IF;
  RETURN NEW;
END $function$;

CREATE TRIGGER trg_member_sync_login_state AFTER UPDATE OF active, email ON institution.member
  FOR EACH ROW EXECUTE FUNCTION institution.sync_member_login_state();
