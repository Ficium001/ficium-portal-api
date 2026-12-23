-- Undo 119: ci_readonly reads every table again. Put the scripts back first.
ALTER ROLE ci_readonly BYPASSRLS;
COMMENT ON ROLE ci_readonly IS
  'Read-only login for CI checks (schema-baseline, reconcile, canary, migrate --check). Password set by hand in the Supabase SQL editor, held in Doppler github-ci. Writes nothing. See db/079.';
GRANT SELECT ON integration.v_request_parity, integration.v_request_parity_summary TO ci_readonly;
CREATE POLICY chat_thread_ci ON marketplace.chat_thread FOR SELECT TO ci_readonly USING (true);
CREATE POLICY bid_version_ci ON marketplace.bid_version FOR SELECT TO ci_readonly USING (true);
CREATE POLICY setting_ci     ON marketplace.setting     FOR SELECT TO ci_readonly USING (true);
DROP POLICY schema_migration_ci ON ops.schema_migration;
DROP POLICY api_traffic_hour_ci ON integration.api_traffic_hour;
DROP VIEW ops.check_request, ops.check_bid, ops.check_deal, ops.check_outbox, ops.check_live_bank;
