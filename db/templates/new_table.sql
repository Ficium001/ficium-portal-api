-- =============================================================================
-- TEMPLATE — copy to db/NNN_<what_it_does>.sql (next free number) and edit.
-- Not a migration: it lives in db/templates/, which migrate.py does not read.
--
-- Every rule below is checked in CI by scripts/schema_lint.py on a cell built
-- from db/. Delete the comments you do not need; keep the header.
-- =============================================================================
-- NNN — <One line: what this adds and why.>
--
-- <Two or three lines a reader needs: which feature uses it, who writes it
--  (bank user via tenant_conn, or service session only), anything unusual.>
-- =============================================================================

CREATE TABLE <schema>.<thing> (
    id             uuid        PRIMARY KEY DEFAULT gen_random_uuid(),   -- E1: every table has a PK
    institution_id uuid        NOT NULL
                   REFERENCES institution.institution (id) ON DELETE RESTRICT,  -- tenant key, always RESTRICT
    -- In-database reference: declare it, with ON DELETE written out (E2).
    --   RESTRICT  provenance / evidence / financial records
    --   CASCADE   rows that only exist for their parent
    --   SET NULL  optional links that may disappear
    -- parent_id   uuid REFERENCES <schema>.<parent> (id) ON DELETE CASCADE,
    --
    -- Reference to something OUTSIDE this database (identity subject, borrower id,
    -- contract id): plain uuid, plus a COMMENT ON COLUMN below saying what and why (E2).
    -- created_by  uuid NOT NULL,
    --
    -- Money: numeric(18,2) + a currency code, never float.
    -- Status: text + CHECK (... IN (...)), not a Postgres enum (cheaper to extend).
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE <schema>.<thing> IS '<What one row is, in one line.>';                -- W2
-- COMMENT ON COLUMN <schema>.<thing>.created_by IS 'Identity subject who created it. Opaque: identity service.';

-- E3: an index led by every foreign-key column (the PK covers id).
CREATE INDEX <thing>_institution_id_fk_idx ON <schema>.<thing> (institution_id);
-- CREATE INDEX <thing>_parent_id_fk_idx  ON <schema>.<thing> (parent_id);

-- E4 + W1: RLS on and forced, so not even the owner bypasses it.
ALTER TABLE <schema>.<thing> ENABLE ROW LEVEL SECURITY;
ALTER TABLE <schema>.<thing> FORCE  ROW LEVEL SECURITY;

-- Bank users see their own bank's rows only.
CREATE POLICY <thing>_tenant ON <schema>.<thing> FOR ALL TO authenticated
    USING      (institution_id = (SELECT ctx.institution_id FROM institution.current_member_ctx_v2() ctx))
    WITH CHECK (institution_id = (SELECT ctx.institution_id FROM institution.current_member_ctx_v2() ctx));

-- E5: RLS grants nothing by itself. Grant exactly what tenant_conn() needs —
-- column-level if the table holds a secret. Service-only table instead? Skip the
-- policy and grant, and write "service-only" in the table comment (W3).
GRANT SELECT, INSERT, UPDATE ON <schema>.<thing> TO authenticated;
GRANT ALL ON <schema>.<thing> TO service_role;

-- updated_at kept honest on every UPDATE (a sync keyed on it depends on this).
CREATE TRIGGER <thing>_touch BEFORE UPDATE ON <schema>.<thing>
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();   -- the one shared copy; do not add another

-- Also in the same PR: db/rollback/NNN_rollback.sql if the change is not a pure add,
-- and the API router + tests that use it. Apply with scripts/migrate.py, never by hand.
