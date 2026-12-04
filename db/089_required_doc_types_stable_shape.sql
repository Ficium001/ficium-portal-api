-- =============================================================================
-- 089 — required_doc_types returns its own five columns, not doc_type's row.
--
-- It returned SETOF institution.doc_type, so the compliance view that calls it
-- carried doc_type's column list. When 087 added columns to doc_type, a dump of
-- live printed the view with 11 columns and a cell rebuilt from db/ with 8, and
-- the daily schema-baseline check (correctly) went red. Any future doc_type
-- column would do the same. Now the function returns exactly what its callers
-- read (the compliance view: id, code; portal-api onboarding: id, code, label,
-- description; order), so doc_type can grow without touching either.
--
-- Same rule, same privileges: STABLE, SECURITY DEFINER, empty search_path,
-- EXECUTE for authenticated, portal_service and ci_readonly only. The view is
-- recreated with the same definition, security_barrier and grants. The bid guard
-- (marketplace.guard_bid_compliance) reads the view at run time: unaffected.
-- Rollback: db/rollback/089_rollback.sql.
-- =============================================================================

DROP VIEW institution.compliance;
DROP FUNCTION institution.required_doc_types(uuid);

CREATE FUNCTION institution.required_doc_types(p_institution uuid)
  RETURNS TABLE (id uuid, code text, label text, description text, sort_order integer)
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path TO ''
AS $$
  select dt.id, dt.code, dt.label, dt.description, dt.sort_order
    from institution.doc_type dt
    join institution.institution i on i.id = p_institution
   where dt.is_mandatory
     and dt.retired_at is null
     and (dt.applies_to is null or i.institution_type = any (dt.applies_to))
   order by dt.sort_order
$$;
COMMENT ON FUNCTION institution.required_doc_types(uuid) IS
  'Documents a bank must hold (mandatory, not retired, for its institution type). The one definition used by institution.compliance and portal-api onboarding.';
REVOKE ALL ON FUNCTION institution.required_doc_types(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION institution.required_doc_types(uuid) TO authenticated, portal_service, ci_readonly;

CREATE VIEW institution.compliance WITH (security_barrier = true) AS
 WITH base AS (
         SELECT i.id AS institution_id,
            i.approved = true AND i.suspended_at IS NULL AS is_approved,
            ARRAY( SELECT dt.code
                   FROM institution.required_doc_types(i.id) dt
                  WHERE NOT (EXISTS ( SELECT 1
                           FROM institution.doc d
                          WHERE d.institution_id = i.id AND d.doc_type_id = dt.id AND d.status = 'approved'::text
                            AND (d.expiry_date IS NULL OR d.expiry_date > CURRENT_DATE)))) AS missing_docs,
            ( SELECT w.waived_until
                   FROM institution.compliance_waiver w
                  WHERE w.institution_id = i.id AND w.revoked_at IS NULL AND w.waived_until > now()) AS waived_until
           FROM institution.institution i
          WHERE (CURRENT_USER <> ALL (ARRAY['authenticated'::name, 'anon'::name]))
             OR i.id = (( SELECT NULLIF(NULLIF(current_setting('request.jwt.claims'::text, true), ''::text)::jsonb ->> 'institution_id'::text, ''::text)::uuid AS "nullif"))
        )
 SELECT institution_id,
    is_approved,
    cardinality(missing_docs) = 0 AS is_compliant,
    missing_docs,
    is_approved AND (cardinality(missing_docs) = 0 OR waived_until IS NOT NULL) AS can_bid,
    waived_until
   FROM base;
COMMENT ON VIEW institution.compliance IS
  'Per bank: approved, missing required documents, waiver, and can_bid (the db/050 bid guard). Authenticated callers see only their own bank.';
REVOKE ALL ON institution.compliance FROM PUBLIC, anon;
GRANT SELECT ON institution.compliance TO authenticated, ci_readonly;
GRANT SELECT, INSERT, UPDATE, DELETE ON institution.compliance TO portal_service;
