-- =============================================================================
-- 096 — Drop marketplace.acceptance (phase B5).
--
-- An early design for recording the borrower's acceptance (method, terms
-- version, IP) on the Portal DB. Nothing ever wrote or read it: it is empty on
-- live, no foreign key points at it, and no function, view, trigger or app code
-- in any repo names it (checked 2026-12-04). Acceptance is recorded where it
-- happens: marketplace.accept_bid writes marketplace.bid_acceptance (the
-- identity reveal to the winning bank) and the borrower app's acceptance is
-- logged in integration.acceptance_log. KJ decision, 2026-12-04.
--
-- Guarded: aborts if the table holds a row.
-- Rollback: db/rollback/096_rollback.sql (generated from db/baseline).
-- =============================================================================

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM marketplace.acceptance) THEN
    RAISE EXCEPTION '096: marketplace.acceptance holds rows: move or drop them deliberately first';
  END IF;
END $$;

DROP TABLE marketplace.acceptance;
