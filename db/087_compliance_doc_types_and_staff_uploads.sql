-- =============================================================================
-- 087 — Ficium staff define the required documents and can upload for a bank.
--
-- KJ (2026-12-03): on the portal admin site, compliance staff must be able to
-- define which documents a bank needs, and upload a document on a bank's
-- behalf when the bank sends it another way.
--
-- 1. institution.doc_type becomes staff-managed (portal-api internal_admin
--    doc_type.set, four-eyes: a change moves every bank's can_bid):
--      retired_at   a type is retired, never deleted (documents keep pointing
--                   at it; required_doc_types and the bank's list skip it)
--      updated_at / updated_by (staff login, FK like doc.reviewed_by_staff)
--    and checks: code ^[a-z][a-z0-9_]{2,40}$ (immutable in the app), label
--    2-120, description <= 500, applies_to only known institution types.
-- 2. institution.doc.uploaded_by_staff: Ficium staff uploaded it for the bank.
--    That person may not approve it (internal_admin document.review).
-- Rollback: db/rollback/087_rollback.sql.
-- =============================================================================

ALTER TABLE institution.doc_type
    ADD COLUMN retired_at timestamptz,
    ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN updated_by uuid REFERENCES auth_portal.auth_users (id),
    ADD CONSTRAINT doc_type_code_format CHECK (code ~ '^[a-z][a-z0-9_]{2,40}$'),
    ADD CONSTRAINT doc_type_label_length CHECK (length(btrim(label)) BETWEEN 2 AND 120),
    ADD CONSTRAINT doc_type_description_length CHECK (description IS NULL OR length(description) <= 500),
    ADD CONSTRAINT doc_type_applies_to_known CHECK (
      applies_to IS NULL OR (cardinality(applies_to) > 0 AND applies_to <@ ARRAY[
        'commercial_bank', 'fintech', 'micro_credit', 'leasing', 'insurance', 'cooperative', 'other']::text[]));

COMMENT ON COLUMN institution.doc_type.retired_at IS
  'Retired by Ficium staff: no longer required or offered. Never deleted, because documents point at it.';
COMMENT ON COLUMN institution.doc_type.updated_by IS
  'Ficium staff login (platform institution) who approved the last change.';
CREATE INDEX doc_type_updated_by_fk_idx ON institution.doc_type (updated_by);
COMMENT ON COLUMN institution.doc_type.applies_to IS
  'Institution types this document is required for; NULL = every type.';

CREATE OR REPLACE FUNCTION institution.required_doc_types(p_institution uuid)
  RETURNS SETOF institution.doc_type
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path TO ''
AS $$
  select dt.* from institution.doc_type dt
    join institution.institution i on i.id = p_institution
   where dt.is_mandatory
     and dt.retired_at is null
     and (dt.applies_to is null or i.institution_type = any (dt.applies_to))
   order by dt.sort_order
$$;

ALTER TABLE institution.doc ADD COLUMN uploaded_by_staff uuid REFERENCES auth_portal.auth_users (id);
COMMENT ON COLUMN institution.doc.uploaded_by_staff IS
  'Ficium staff login who uploaded this on the bank''s behalf (admin site). That person may not approve it (same column type as reviewed_by_staff).';
CREATE INDEX doc_uploaded_by_staff_fk_idx ON institution.doc (uploaded_by_staff);

-- portal_service already has table-level DML on institution (db/081), new columns included.
