-- =============================================================================
-- 078 — Bank users can read their autobid settings (but never the engine secret).
--
-- Found by scripts/schema_lint.py rule E5 on its first run (2 Dec 2026):
-- autobid.institution_config has a read policy for `authenticated`
-- (ab_config_tenant_read, 076) but no GRANT to that role. RLS grants nothing on
-- its own, so GET /autobid/config, which reads through tenant_conn() as
-- `authenticated`, fails with "permission denied" (a 500 in the portal). Fourth
-- time this bug class has reached live; the lint now stops the next one in CI.
--
-- Column-level grant, on purpose: the table also holds engine_signing_secret,
-- the HMAC key Ficium signs calls to the bank's decision engine with. The API
-- reads and writes it only on the service session (test_engine, approve_config,
-- rotate_engine_secret). A whole-table grant would let any session of that bank
-- read its own secret; this grant leaves the secret column out.
-- Writes stay service-role only (four eyes in autobid.config_change).
-- =============================================================================

GRANT SELECT (
    institution_id, enabled, decision_mode, approval_mode, engine_url,
    engine_secret_set_at, engine_timeout_ms, engine_failure_mode,
    max_bids_per_day, max_amount_per_day, product_codes,
    version, changed_by, approved_by, updated_at
) ON autobid.institution_config TO authenticated;
