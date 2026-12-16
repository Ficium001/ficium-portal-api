-- =============================================================================
-- 103 — Named or anonymous bids (contract 1.11.0).
--
-- Ficium decides, per bank, whether it bids with its name or anonymously. The rule is
-- reciprocal:
--   anonymous  the borrower is not told who bid until they accept; the bank sees an
--              anonymous borrower (today's Phase 1).
--   named      the borrower sees who bid (today's behaviour). If the borrower agreed
--              (request.published named_bidder_consent), the borrower side then sends
--              that bank, and only that bank, the borrower's identity
--              (request.identity_disclosed).
--
-- WHAT
--   1. institution.institution.bid_disclosure: set only by Ficium staff, through the
--      portal admin site's four-eyes channel (internal_admin `institution.set_bid_disclosure`).
--      A bank session can't change it (trigger), even though `authenticated` holds UPDATE
--      on the table.
--   2. marketplace.bid.disclosure: frozen from the bank's setting when the bid is placed.
--      Changing a bank's mode affects its NEXT bids only; a bid never flips.
--   3. integration.build_bid_payload: an anonymous bid goes out as "Anonymous institution",
--      no logo, institution_disclosure 'anonymous' (the contract enforces the label).
--   4. marketplace.request.named_bidder_consent: copied from request.published.
--   5. marketplace.identity_disclosure + integration.apply_identity_disclosed: stores a
--      disclosed identity only if the bank holds a named bid on that request and the
--      borrower consented; otherwise refuses (nothing stored). Each bank reads only its
--      own rows (RLS).
--
-- Default is 'named' everywhere, so applying this changes nothing until staff switch a
-- bank to anonymous or a borrower consents.
-- =============================================================================

-- 1. The bank's mode ----------------------------------------------------------
ALTER TABLE institution.institution
  ADD COLUMN IF NOT EXISTS bid_disclosure text NOT NULL DEFAULT 'named'
  CHECK (bid_disclosure IN ('named', 'anonymous'));

CREATE OR REPLACE FUNCTION institution.guard_bid_disclosure()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.bid_disclosure IS DISTINCT FROM OLD.bid_disclosure AND current_user = 'authenticated' THEN
    RAISE EXCEPTION 'BID_DISCLOSURE_STAFF_ONLY: only Ficium staff can change how a bank bids'
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS guard_bid_disclosure ON institution.institution;
CREATE TRIGGER guard_bid_disclosure BEFORE UPDATE OF bid_disclosure ON institution.institution
  FOR EACH ROW EXECUTE FUNCTION institution.guard_bid_disclosure();

-- 2. Each bid keeps the mode it was placed with -------------------------------
ALTER TABLE marketplace.bid
  ADD COLUMN IF NOT EXISTS disclosure text NOT NULL DEFAULT 'named'
  CHECK (disclosure IN ('named', 'anonymous'));

CREATE OR REPLACE FUNCTION marketplace.bid_set_disclosure()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    -- Whatever the caller sent, the bank's current setting decides.
    SELECT i.bid_disclosure INTO NEW.disclosure FROM institution.institution i WHERE i.id = NEW.institution_id;
    NEW.disclosure := coalesce(NEW.disclosure, 'named');
  ELSE
    NEW.disclosure := OLD.disclosure;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION marketplace.bid_set_disclosure() FROM PUBLIC, anon, authenticated;

DROP TRIGGER IF EXISTS bid_set_disclosure ON marketplace.bid;
CREATE TRIGGER bid_set_disclosure BEFORE INSERT OR UPDATE ON marketplace.bid
  FOR EACH ROW EXECUTE FUNCTION marketplace.bid_set_disclosure();

-- 3. What the borrower is told ----------------------------------------------
CREATE OR REPLACE FUNCTION integration.build_bid_payload(p_bid_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, integration AS $$
  SELECT jsonb_build_object(
    'bid_id', b.id, 'request_id', b.request_id, 'institution_id', b.institution_id,
    'institution_name', CASE WHEN b.disclosure = 'anonymous' THEN 'Anonymous institution' ELSE i.name END,
    'institution_logo_url', CASE WHEN b.disclosure = 'anonymous' THEN NULL ELSE i.logo_url END,
    'institution_disclosure', b.disclosure,
    'status', b.status, 'rate', b.rate, 'rate_type', b.rate_type, 'rate_valid_days', b.rate_valid_days,
    'amount_offered', b.amount_offered, 'currency', r.currency, 'term_months', b.term_months,
    'conditions', coalesce(b.conditions, '{}'::jsonb), 'fee_structure', coalesce(b.fee_structure, '{}'::jsonb),
    'benefits', coalesce((SELECT jsonb_agg(jsonb_strip_nulls(jsonb_build_object('title', bb.title, 'value_display', bb.value_display,
                 'is_guaranteed', bb.is_guaranteed, 'cat_code', bb.cat_code)
                 || integration.benefit_value(bb.value_amount, bb.value_unit, r.currency)) ORDER BY bb.is_guaranteed DESC, bb.id)
               FROM marketplace.bid_benefit bb WHERE bb.bid_id = b.id), '[]'::jsonb),
    'allocations', coalesce((SELECT jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
                 'product_type', integration.app_type_for_allocation(b.request_id, ba.product_id), 'product_label', cp.label,
                 'amount_offered', ba.amount_offered, 'rate', ba.rate, 'term_months', ba.term_months)) ORDER BY ba.product_id, ba.amount_offered)
               FROM marketplace.bid_allocation ba JOIN catalog.product cp ON cp.id = ba.product_id WHERE ba.bid_id = b.id), '[]'::jsonb),
    'submitted_at', b.submitted_at, 'expires_at', b.expires_at)
  FROM marketplace.bid b
  JOIN institution.institution i ON i.id = b.institution_id
  JOIN marketplace.request r ON r.id = b.request_id
  WHERE b.id = p_bid_id
$$;

-- 4. The borrower's consent ---------------------------------------------------
ALTER TABLE marketplace.request
  ADD COLUMN IF NOT EXISTS named_bidder_consent boolean NOT NULL DEFAULT false;

-- 5. Identities disclosed to named bidders ------------------------------------
CREATE TABLE IF NOT EXISTS marketplace.identity_disclosure (
  request_id      uuid        NOT NULL REFERENCES marketplace.request(id) ON DELETE CASCADE,
  institution_id  uuid        NOT NULL REFERENCES institution.institution(id),
  bid_id          uuid        NOT NULL REFERENCES marketplace.bid(id),
  consent_ref     text        NOT NULL CHECK (length(consent_ref) BETWEEN 1 AND 200),
  full_name       text        NOT NULL CHECK (length(btrim(full_name)) BETWEEN 1 AND 200),
  email           text,
  phone           text,
  address         text,
  date_of_birth   date,
  document_number text,
  disclosed_at    timestamptz NOT NULL,
  received_at     timestamptz NOT NULL DEFAULT now(),
  event_id        text        NOT NULL,
  PRIMARY KEY (request_id, institution_id)
);
CREATE INDEX IF NOT EXISTS identity_disclosure_institution_idx
  ON marketplace.identity_disclosure (institution_id, received_at DESC);

ALTER TABLE marketplace.identity_disclosure ENABLE ROW LEVEL SECURITY;
ALTER TABLE marketplace.identity_disclosure FORCE ROW LEVEL SECURITY;
REVOKE ALL ON marketplace.identity_disclosure FROM PUBLIC, anon, authenticated;

DROP POLICY IF EXISTS identity_disclosure_own ON marketplace.identity_disclosure;
CREATE POLICY identity_disclosure_own ON marketplace.identity_disclosure
  FOR SELECT TO authenticated
  USING (institution_id = (SELECT ctx.institution_id FROM institution.current_member_ctx_v2() ctx));
GRANT SELECT ON marketplace.identity_disclosure TO authenticated;

DROP POLICY IF EXISTS identity_disclosure_service ON marketplace.identity_disclosure;
CREATE POLICY identity_disclosure_service ON marketplace.identity_disclosure
  FOR ALL TO portal_service USING (true) WITH CHECK (true);
GRANT SELECT, INSERT ON marketplace.identity_disclosure TO portal_service;

CREATE OR REPLACE FUNCTION integration.apply_identity_disclosed(p_env jsonb)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  d       jsonb := p_env -> 'data';
  ident   jsonb := d -> 'disclosed_identity';
  v_req   uuid  := (d ->> 'request_id')::uuid;
  v_inst  uuid  := (d ->> 'institution_id')::uuid;
  v_bid   uuid  := (d ->> 'bid_id')::uuid;
BEGIN
  IF p_env ->> 'type' <> 'request.identity_disclosed' OR p_env ->> 'source' <> 'borrower' THEN
    RAISE EXCEPTION 'apply_identity_disclosed: unexpected % from %', p_env ->> 'type', p_env ->> 'source';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM marketplace.request r WHERE r.id = v_req AND r.named_bidder_consent) THEN
    RETURN 'refused:no_consent';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM marketplace.bid b
                  WHERE b.id = v_bid AND b.request_id = v_req AND b.institution_id = v_inst
                    AND b.disclosure = 'named') THEN
    RETURN 'refused:not_a_named_bidder';
  END IF;
  INSERT INTO marketplace.identity_disclosure
    (request_id, institution_id, bid_id, consent_ref, full_name, email, phone, address,
     date_of_birth, document_number, disclosed_at, event_id)
  VALUES (v_req, v_inst, v_bid, d ->> 'consent_ref', ident ->> 'full_name', ident ->> 'email',
          ident ->> 'phone', ident ->> 'address', (ident ->> 'date_of_birth')::date,
          ident ->> 'document_number', (d ->> 'disclosed_at')::timestamptz, p_env ->> 'id')
  ON CONFLICT (request_id, institution_id) DO NOTHING;
  RETURN 'stored';
END $$;
REVOKE ALL ON FUNCTION integration.apply_identity_disclosed(jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION integration.apply_identity_disclosed(jsonb) TO portal_service;
