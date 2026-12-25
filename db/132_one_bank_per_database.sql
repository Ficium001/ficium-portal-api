-- 132 — A database can belong to one bank (ficium-infra ADR 0001: every bank its own API and database).
--
-- ops.cell names that bank; the API writes it when it starts with CELL_BANK (app/core/cell.py). From
-- then on no other bank can be stored here, whatever code tries. No row, as in the database the banks
-- share today: nothing changes.

CREATE TABLE ops.cell (
  one    boolean     PRIMARY KEY DEFAULT true CHECK (one),
  bank   text        NOT NULL CHECK (bank <> ''),
  since  timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE  ops.cell      IS 'The one bank this database belongs to. No row: a database banks share.';
COMMENT ON COLUMN ops.cell.bank IS 'institution.institution.portal_slug';

ALTER TABLE ops.cell ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON ops.cell FROM PUBLIC, anon, authenticated;
-- Said once. Giving a database to somebody else is done by hand, by its owner.
REVOKE ALL ON ops.cell FROM portal_service;
GRANT SELECT, INSERT ON ops.cell TO portal_service;

CREATE FUNCTION ops.one_bank_only() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
  v_bank text := (SELECT bank FROM ops.cell);
BEGIN
  IF v_bank IS NOT NULL AND NEW.portal_slug IS DISTINCT FROM v_bank THEN
    RAISE EXCEPTION 'This database belongs to % alone.', v_bank USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ops.one_bank_only() FROM PUBLIC, anon, authenticated;

CREATE TRIGGER one_bank_only BEFORE INSERT OR UPDATE OF portal_slug ON institution.institution
  FOR EACH ROW EXECUTE FUNCTION ops.one_bank_only();
