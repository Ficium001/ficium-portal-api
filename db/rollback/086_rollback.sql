-- Rollback 086: the open-requests policy without the live check, then the function.
DROP POLICY marketplace_request_select ON marketplace.request;
CREATE POLICY marketplace_request_select ON marketplace.request
  FOR SELECT TO authenticated
  USING (
    status = ANY (ARRAY['open'::text, 'bidding'::text])
    AND EXISTS (
      SELECT 1
        FROM institution.current_member_ctx_v2() ctx(member_id, institution_id, is_admin, member_role, modules, products)
       WHERE ctx.institution_id IS NOT NULL
         AND (ctx.products IS NULL OR array_length(ctx.products, 1) IS NULL
              OR request.product_id = ANY (ctx.products))
    )
  );
DROP FUNCTION institution.is_live(uuid);
