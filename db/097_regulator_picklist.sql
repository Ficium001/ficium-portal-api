-- =============================================================================
-- 097 — A bank's regulator comes from catalog.regulator (phase B5).
--
-- catalog.regulator lists the supervisors Ficium works with (BOM, FSC, RBI, MAS)
-- but nothing used it: the bank application (institution.access_request) and
-- the bank record (institution.institution) took the regulator as free text,
-- and the only value on live is the test string '4e4e'. KJ decision 2026-12-04:
-- the forms offer a picklist and both columns hold a catalog.regulator code.
--
--   1. Existing values that already name a regulator (code or full name, any
--      case) become its code.
--   2. Values known to be test data (only '4e4e', checked live 2026-12-04)
--      are cleared. Any OTHER unmatched value stops the migration: real
--      data is never thrown away silently. Add its regulator to the catalog
--      first, or clear it deliberately.
--   3. institution.regulator becomes text (was varchar; no rewrite) and both
--      columns get a foreign key to catalog.regulator(code), with an index.
--
-- NULL stays allowed: "my regulator is not listed" is a valid answer; Ficium
-- adds regulators to the catalog by migration.
-- Rollback: db/rollback/097_rollback.sql (drops the keys; cleared values are
-- not restored: they were test data).
-- =============================================================================

UPDATE institution.access_request a
   SET regulator = r.code
  FROM catalog.regulator r
 WHERE a.regulator IS NOT NULL AND a.regulator <> r.code
   AND (upper(btrim(a.regulator)) = r.code OR lower(btrim(a.regulator)) = lower(r.name));

UPDATE institution.institution i
   SET regulator = r.code
  FROM catalog.regulator r
 WHERE i.regulator IS NOT NULL AND i.regulator <> r.code
   AND (upper(btrim(i.regulator)) = r.code OR lower(btrim(i.regulator)) = lower(r.name));

UPDATE institution.access_request SET regulator = NULL WHERE regulator IN ('4e4e');
UPDATE institution.institution   SET regulator = NULL WHERE regulator IN ('4e4e');

DO $$
DECLARE
  v text;
BEGIN
  SELECT string_agg(DISTINCT x.regulator, ', ') INTO v
    FROM (SELECT regulator FROM institution.access_request
          UNION ALL SELECT regulator FROM institution.institution) x
   WHERE x.regulator IS NOT NULL
     AND NOT EXISTS (SELECT 1 FROM catalog.regulator r WHERE r.code = x.regulator);
  IF v IS NOT NULL THEN
    RAISE EXCEPTION '097: regulator values not in catalog.regulator: %. Add them to the catalog or clear them first.', v;
  END IF;
END $$;

ALTER TABLE institution.institution ALTER COLUMN regulator TYPE text;

ALTER TABLE institution.access_request
  ADD CONSTRAINT access_request_regulator_fkey
  FOREIGN KEY (regulator) REFERENCES catalog.regulator (code);
CREATE INDEX access_request_regulator_fk_idx ON institution.access_request (regulator);
COMMENT ON COLUMN institution.access_request.regulator IS
  'The applicant''s supervisor: a catalog.regulator code (BOM, FSC, ...). NULL = not listed (db/097).';

ALTER TABLE institution.institution
  ADD CONSTRAINT institution_regulator_fkey
  FOREIGN KEY (regulator) REFERENCES catalog.regulator (code);
CREATE INDEX institution_regulator_fk_idx ON institution.institution (regulator);
COMMENT ON COLUMN institution.institution.regulator IS
  'The bank''s supervisor: a catalog.regulator code (BOM, FSC, ...). NULL = not listed (db/097).';

COMMENT ON TABLE catalog.regulator IS
  'Financial supervisors a bank can name (code shown in forms with its name). Referenced by institution.institution.regulator and institution.access_request.regulator (db/097). Added to by migration.';
