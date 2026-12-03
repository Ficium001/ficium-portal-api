-- =============================================================================
-- 086 — A bank sees the borrower marketplace only once it is live.
--
-- KJ (2026-12-03): a provisioned bank's admins get the whole portal straight
-- away (users, groups, templates, products, documents); only the marketplace
-- waits until Ficium approves the bank. "Live" = approved and not suspended,
-- the same definition institution.compliance uses for is_approved.
--
-- Until now the only thing that hid open borrower requests from an unapproved
-- bank was the portal's redirect to /pending: the read policy below admitted
-- any member of any bank. Bidding was already refused in the database
-- (db/050 guard: can_bid requires approval). Now:
--   * institution.is_live(id): one definition, used here and by portal-api
--     (marketplace routes, /v1 API, request.new webhooks, autobid).
--   * marketplace_request_select: open requests only for a live bank.
--     marketplace_request_select_own_bids is unchanged (a bank keeps seeing
--     requests it already bid on, e.g. after a suspension, for its deals).
-- Rollback: db/rollback/086_rollback.sql.
-- =============================================================================

CREATE OR REPLACE FUNCTION institution.is_live(p_institution_id uuid)
  RETURNS boolean
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path = ''
AS $$
  SELECT coalesce(
    (SELECT i.approved = true AND i.suspended_at IS NULL
       FROM institution.institution i WHERE i.id = p_institution_id),
    false)
$$;
COMMENT ON FUNCTION institution.is_live(uuid) IS
  'True when the bank is approved and not suspended: it may see the borrower marketplace, receive request.new and bid. Before that its admins can set everything else up.';
REVOKE ALL ON FUNCTION institution.is_live(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION institution.is_live(uuid) TO authenticated, portal_service;

DROP POLICY marketplace_request_select ON marketplace.request;
CREATE POLICY marketplace_request_select ON marketplace.request
  FOR SELECT TO authenticated
  USING (
    status = ANY (ARRAY['open'::text, 'bidding'::text])
    AND EXISTS (
      SELECT 1
        FROM institution.current_member_ctx_v2() ctx(member_id, institution_id, is_admin, member_role, modules, products)
       WHERE ctx.institution_id IS NOT NULL
         AND institution.is_live(ctx.institution_id)
         AND (ctx.products IS NULL OR array_length(ctx.products, 1) IS NULL
              OR request.product_id = ANY (ctx.products))
    )
  );
COMMENT ON POLICY marketplace_request_select ON marketplace.request IS
  'Open requests in the member''s product scope, for a live bank only (db/086).';
