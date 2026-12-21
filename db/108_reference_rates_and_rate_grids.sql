-- =============================================================================
-- 108 — Reference rates, and autobid rules that price from them.
--
-- WHY
--   Banks price off a reference rate (the Bank of Mauritius Key Rate, their own
--   PLR, a savings base rate) plus a margin. Until now an autobid rule carried
--   fixed rates only, so every move in the reference meant editing and
--   re-approving every rule. Now a rule may say "reference KEY_RATE + margin",
--   and one approved change to the reference reprices every rule that uses it.
--
-- WHAT
--   1. institution.reference_rate: the bank's current reference rates, one row
--      per code (KEY_RATE, PLR, ...). Changed only by governance.execute, so
--      every change goes through four-eyes (catalogue entry below, on by default)
--      and carries the action that made it.
--   2. institution.reference_rate_history: append-only, one row per change, so
--      "which rate applied on date X" is always answerable.
--   3. governance.four_eyes_catalog 'product.reference_rate_set' (Setup ›
--      Products, maker module inst:products: the prefix 'product' already maps
--      to inst:products for checkers, app/api/approvals.py).
--   4. governance.execute gets one branch, patched in place before the
--      benefit.delete branch (same technique as db/104); fails if the anchor is
--      missing.
--   5. autobid.execution outcome 'declined_by_rule': a rule matched but its rate
--      grid says "don't bid" for this cell. Logged as its own outcome rather than
--      'error' or 'no_match', so the activity log tells the truth.
--
-- The rule side (rate grids, reference + margin) lives in the rule's action JSON
-- (autobid.rule_version.action, immutable once approved) and is validated in
-- app/core/autobid_rules.py; no column change is needed for it.
--
-- Additive. No rows exist; nothing changes until a bank sets a reference rate.
-- =============================================================================

-- 1. Current reference rates --------------------------------------------------
CREATE TABLE IF NOT EXISTS institution.reference_rate (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  institution_id  uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  code            text NOT NULL CHECK (code ~ '^[A-Z][A-Z0-9_]{1,23}$'),
  label           text NOT NULL CHECK (char_length(btrim(label)) BETWEEN 2 AND 80),
  rate_pct        numeric(7,4) NOT NULL CHECK (rate_pct >= 0 AND rate_pct <= 100),
  is_active       boolean NOT NULL DEFAULT true,
  effective_from  timestamptz NOT NULL DEFAULT now(),
  via_action_id   uuid REFERENCES governance.action(id),
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT reference_rate_institution_code_key UNIQUE (institution_id, code)
);

COMMENT ON TABLE institution.reference_rate IS
  'A bank''s reference rates (KEY_RATE, PLR, ...), % a year. Written only by governance.execute (product.reference_rate_set, four-eyes). Autobid rules may price as reference + margin (db/108).';

-- 2. History --------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS institution.reference_rate_history (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  institution_id  uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  code            text NOT NULL,
  label           text NOT NULL,
  rate_pct        numeric(7,4) NOT NULL,
  is_active       boolean NOT NULL,
  effective_from  timestamptz NOT NULL,
  via_action_id   uuid REFERENCES governance.action(id),
  recorded_at     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_reference_rate_history_lookup
  ON institution.reference_rate_history (institution_id, code, effective_from DESC);
CREATE INDEX IF NOT EXISTS idx_reference_rate_via_action
  ON institution.reference_rate (via_action_id);
CREATE INDEX IF NOT EXISTS idx_reference_rate_history_via_action
  ON institution.reference_rate_history (via_action_id);

COMMENT ON TABLE institution.reference_rate_history IS
  'Append-only: one row per approved reference-rate change (db/108).';

-- RLS: a bank reads only its own rates; nobody writes through a bank session.
ALTER TABLE institution.reference_rate ENABLE ROW LEVEL SECURITY;
ALTER TABLE institution.reference_rate FORCE ROW LEVEL SECURITY;
ALTER TABLE institution.reference_rate_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE institution.reference_rate_history FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS reference_rate_select_own ON institution.reference_rate;
CREATE POLICY reference_rate_select_own ON institution.reference_rate
  FOR SELECT TO authenticated
  USING (institution_id = institution.current_institution_id());

DROP POLICY IF EXISTS reference_rate_history_select_own ON institution.reference_rate_history;
CREATE POLICY reference_rate_history_select_own ON institution.reference_rate_history
  FOR SELECT TO authenticated
  USING (institution_id = institution.current_institution_id());

-- RLS alone grants nothing (db/README: the RLS-without-GRANT incidents).
GRANT SELECT ON institution.reference_rate, institution.reference_rate_history TO authenticated;
GRANT SELECT ON institution.reference_rate, institution.reference_rate_history TO ci_readonly;
GRANT SELECT, INSERT, UPDATE, DELETE
  ON institution.reference_rate, institution.reference_rate_history TO portal_service;

-- 3. Four-eyes catalogue --------------------------------------------------------
INSERT INTO governance.four_eyes_catalog
  (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES
  ('product.reference_rate_set', 'Change a reference rate', 'Setup › Products', true, false, NULL,
   'inst:products', 34)
ON CONFLICT (category) DO NOTHING;

-- 4. governance.execute branch ----------------------------------------------------
DO $migration$
DECLARE
  def    text := pg_get_functiondef('governance.execute(uuid)'::regprocedure);
  anchor text := E'  elsif a.category = ''benefit.delete'' then\n';
  branch text := $branch$  elsif a.category = 'product.reference_rate_set' then
    insert into institution.reference_rate
      (institution_id, code, label, rate_pct, is_active, effective_from, via_action_id)
    values (a.institution_id,
            a.payload -> 'reference_rate' ->> 'code',
            a.payload -> 'reference_rate' ->> 'label',
            (a.payload -> 'reference_rate' ->> 'rate_pct')::numeric,
            coalesce((a.payload -> 'reference_rate' ->> 'is_active')::boolean, true),
            now(), a.id)
    on conflict (institution_id, code) do update
       set label          = excluded.label,
           rate_pct       = excluded.rate_pct,
           is_active      = excluded.is_active,
           effective_from = excluded.effective_from,
           via_action_id  = excluded.via_action_id,
           updated_at     = now();
    insert into institution.reference_rate_history
      (institution_id, code, label, rate_pct, is_active, effective_from, via_action_id)
    select r.institution_id, r.code, r.label, r.rate_pct, r.is_active, r.effective_from, a.id
      from institution.reference_rate r
     where r.institution_id = a.institution_id
       and r.code = a.payload -> 'reference_rate' ->> 'code';

$branch$;
BEGIN
  IF position('product.reference_rate_set' IN def) > 0 THEN
    RETURN;   -- already applied
  END IF;
  IF position(anchor IN def) = 0 THEN
    RAISE EXCEPTION '108: anchor (benefit.delete branch) not found in governance.execute';
  END IF;
  EXECUTE replace(def, anchor, branch || anchor);
END
$migration$;

-- 5. Execution outcome ------------------------------------------------------------
ALTER TABLE autobid.execution DROP CONSTRAINT IF EXISTS execution_outcome_check;
ALTER TABLE autobid.execution ADD CONSTRAINT execution_outcome_check
  CHECK (outcome = ANY (ARRAY[
    'bid_placed', 'queued_for_approval', 'declined_by_engine', 'declined_by_rule', 'no_match',
    'suppressed_guardrail', 'suppressed_exposure', 'skipped_compliance',
    'skipped_product', 'engine_unavailable', 'error']));

-- Self-test ---------------------------------------------------------------------
DO $$
BEGIN
  IF position('product.reference_rate_set' IN pg_get_functiondef('governance.execute(uuid)'::regprocedure)) = 0 THEN
    RAISE EXCEPTION '108 self-test: governance.execute has no product.reference_rate_set branch';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM governance.four_eyes_catalog
                  WHERE category = 'product.reference_rate_set' AND default_on AND NOT locked) THEN
    RAISE EXCEPTION '108 self-test: catalogue entry missing';
  END IF;
END $$;
