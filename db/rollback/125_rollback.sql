-- Undo 125: the nightly check goes back to institution.modules, and skips banks licensed in the admin site.

CREATE OR REPLACE VIEW ops.check_bid AS
  SELECT b.id, b.request_id, b.status::text AS status,
         coalesce(i.modules, '[]'::jsonb) ? 'pipeline' AS deal_licensed
    FROM marketplace.bid b JOIN institution.institution i ON i.id = b.institution_id;
REVOKE EXECUTE ON FUNCTION institution.licensed_modules(uuid) FROM ci_readonly;

CREATE OR REPLACE FUNCTION institution.has_module(p_module text) RETURNS boolean
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $$
  SELECT exists (
    SELECT 1 FROM institution.institution
    WHERE id = institution.get_my_institution_id()
      AND modules ? p_module
  );
$$;
