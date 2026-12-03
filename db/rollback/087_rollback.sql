-- Rollback 087. Retired types become required again (required_doc_types
-- without the retired filter): check can_bid afterwards.
CREATE OR REPLACE FUNCTION institution.required_doc_types(p_institution uuid)
  RETURNS SETOF institution.doc_type
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path TO ''
AS $$
  select dt.* from institution.doc_type dt
    join institution.institution i on i.id = p_institution
   where dt.is_mandatory
     and (dt.applies_to is null or i.institution_type = any (dt.applies_to))
   order by dt.sort_order
$$;
ALTER TABLE institution.doc DROP COLUMN uploaded_by_staff;
ALTER TABLE institution.doc_type
    DROP CONSTRAINT doc_type_applies_to_known,
    DROP CONSTRAINT doc_type_description_length,
    DROP CONSTRAINT doc_type_label_length,
    DROP CONSTRAINT doc_type_code_format,
    DROP COLUMN updated_by,
    DROP COLUMN updated_at,
    DROP COLUMN retired_at;
