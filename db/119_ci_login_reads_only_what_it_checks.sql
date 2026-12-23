-- =============================================================================
-- 119 — The read-only CI login sees only what the checks use.
--
-- db/079 let ci_readonly read every table past row level security. That included accepted
-- clients' names, contacts and ID numbers (marketplace.bid_acceptance, identity_disclosure),
-- chat messages, e-signature records, events between the systems and signing secrets, all
-- behind one password kept in GitHub.
--
-- Now it is an ordinary role: row level security applies, so a table shows it no rows unless a
-- policy says so, and every new table starts private (schema_lint E4 requires RLS on all).
--   Table SELECT stays: pg_dump --schema-only needs it to lock what it dumps (see db/106,
--   db/118), and without a policy it returns nothing.
--   Policies: two tables with no personal data, the migration ledger and hourly API counts.
--   Views ops.check_*: the other checks, with just the columns they read. They run with their
--   owner's rights on purpose and are granted to ci_readonly alone.
-- Used by scripts/reconcile.py, scripts/canary.py, scripts/migrate.py --check and
-- tests/test_go_live.py. A new check adds its own view or policy.
-- =============================================================================

CREATE VIEW ops.check_request AS
  SELECT id, status::text AS status, bid_window_closes_at FROM marketplace.request;
CREATE VIEW ops.check_bid AS
  SELECT b.id, b.request_id, b.status::text AS status,
         coalesce(i.modules, '[]'::jsonb) ? 'pipeline' AS deal_licensed
    FROM marketplace.bid b JOIN institution.institution i ON i.id = b.institution_id;
CREATE VIEW ops.check_deal AS
  SELECT request_id, bid_id, status::text AS status FROM marketplace.loan_pipeline;
CREATE VIEW ops.check_outbox AS
  SELECT status::text AS status, created_at, delivered_at, last_error FROM integration.outbox;
CREATE VIEW ops.check_live_bank AS
  SELECT i.name, c.missing_docs, c.waived_until, c.can_bid
    FROM institution.institution i JOIN institution.compliance c ON c.institution_id = i.id
   WHERE i.approved AND i.suspended_at IS NULL AND i.offboarded_at IS NULL;

DO $$
DECLARE v text;
BEGIN
  FOREACH v IN ARRAY ARRAY['check_request', 'check_bid', 'check_deal', 'check_outbox', 'check_live_bank'] LOOP
    EXECUTE format('REVOKE ALL ON ops.%I FROM PUBLIC, anon, authenticated', v);
    EXECUTE format('GRANT SELECT ON ops.%I TO ci_readonly', v);
    EXECUTE format('COMMENT ON VIEW ops.%I IS %L', v,
      'For the read-only CI checks (db/119). Runs with its owner''s rights: add no personal detail, grant to no one else.');
  END LOOP;
END $$;

CREATE POLICY schema_migration_ci ON ops.schema_migration FOR SELECT TO ci_readonly USING (true);
CREATE POLICY api_traffic_hour_ci ON integration.api_traffic_hour FOR SELECT TO ci_readonly USING (true);

-- Nothing checks these, and two old views still show request data with their owner's rights.
DROP POLICY chat_thread_ci ON marketplace.chat_thread;
DROP POLICY bid_version_ci ON marketplace.bid_version;
DROP POLICY setting_ci     ON marketplace.setting;
REVOKE SELECT ON integration.v_request_parity, integration.v_request_parity_summary FROM ci_readonly;

ALTER ROLE ci_readonly NOBYPASSRLS;
COMMENT ON ROLE ci_readonly IS
  'Read-only login for CI checks (schema-baseline, reconcile, canary, migrate --check). Row level security applies: it sees only ops.check_* and the tables with a policy for it. Password set by hand in the Supabase SQL editor, held in Doppler github-ci. See db/079, db/119.';

DO $$
BEGIN
  IF (SELECT rolbypassrls OR rolsuper FROM pg_roles WHERE rolname = 'ci_readonly') THEN
    RAISE EXCEPTION '119 self-test: ci_readonly still reads past row level security';
  END IF;
END $$;
