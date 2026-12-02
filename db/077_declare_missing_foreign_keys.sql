-- =============================================================================
-- 077 — Declare the missing foreign keys, and say why the rest have none.
--
-- The December 2026 database review found 71 uuid *_id columns on the Portal
-- DB with no foreign key. Most important: institution_id, the tenant key, was
-- unchecked on 21 tables. Nothing stopped a row pointing at a bank that does
-- not exist, and nothing in the schema listed everywhere a bank's data lives.
--
-- Rule this file applies (see db/README.md, "References"):
--   * A reference to a row in THIS database is a declared foreign key, with
--     its ON DELETE behaviour written out, and an index whose first column is
--     the referencing column.
--   * A reference to something outside this database (identity subjects,
--     borrower ids, integration contract ids) is an opaque uuid, and carries a
--     COMMENT saying where it points and why there is no foreign key.
--
-- ON DELETE choices:
--   RESTRICT  institution_id everywhere. A bank is never deleted row by row;
--             offboarding deletes the whole cell database (ADR 0001).
--   RESTRICT  api_key_id on credit_decision / loan_booking. The key that made
--             a booking is provenance. A revoked key with history stays;
--             DELETE /api-keys/{id} now answers 409 for such a key.
--   RESTRICT  autobid.execution -> rule / rule_version. The ledger keeps the
--             exact rule version that decided. Rules are retired, not deleted.
--   RESTRICT  doc_generation -> esign_envelope. Signing evidence is kept.
--   CASCADE   autobid.claim -> marketplace.request. A claim is only a lock on
--             one request; it means nothing without the request.
--
-- Checked on live before writing (2 Dec 2026): 0 orphan rows for all 29 keys.
-- Every key is added validated: tables are small today, and a new cell builds
-- this file on an empty database. Plain CREATE INDEX (not CONCURRENTLY)
-- because the runner applies each file in one transaction.
-- =============================================================================

-- ---------------------------------------------------------------------------
-- A. Indexes for referencing columns that have none leading an index yet
-- ---------------------------------------------------------------------------
CREATE INDEX IF NOT EXISTS claim_request_id_fk_idx               ON autobid.claim (request_id);
CREATE INDEX IF NOT EXISTS execution_rule_id_fk_idx              ON autobid.execution (rule_id);
CREATE INDEX IF NOT EXISTS execution_rule_version_id_fk_idx      ON autobid.execution (rule_version_id);
CREATE INDEX IF NOT EXISTS approval_delegation_institution_id_fk_idx ON institution.approval_delegation (institution_id);
CREATE INDEX IF NOT EXISTS approval_outbox_institution_id_fk_idx ON institution.approval_outbox (institution_id);
CREATE INDEX IF NOT EXISTS doc_generation_esign_envelope_id_fk_idx ON institution.doc_generation (esign_envelope_id);
CREATE INDEX IF NOT EXISTS esign_envelope_institution_id_fk_idx  ON institution.esign_envelope (institution_id);
CREATE INDEX IF NOT EXISTS pipeline_stage_def_institution_id_fk_idx ON institution.pipeline_stage_def (institution_id);
CREATE INDEX IF NOT EXISTS bid_acceptance_institution_id_fk_idx  ON marketplace.bid_acceptance (institution_id);
CREATE INDEX IF NOT EXISTS credit_decision_institution_id_fk_idx ON marketplace.credit_decision (institution_id);
CREATE INDEX IF NOT EXISTS credit_decision_api_key_id_fk_idx     ON marketplace.credit_decision (api_key_id);
CREATE INDEX IF NOT EXISTS deal_document_institution_id_fk_idx   ON marketplace.deal_document (institution_id);
CREATE INDEX IF NOT EXISTS loan_booking_api_key_id_fk_idx        ON marketplace.loan_booking (api_key_id);
CREATE INDEX IF NOT EXISTS loan_booking_closed_api_key_id_fk_idx ON marketplace.loan_booking (closed_api_key_id);
CREATE INDEX IF NOT EXISTS loan_pipeline_institution_id_fk_idx   ON marketplace.loan_pipeline (institution_id);
CREATE INDEX IF NOT EXISTS request_decline_institution_id_fk_idx ON marketplace.request_decline (institution_id);
CREATE INDEX IF NOT EXISTS request_message_institution_id_fk_idx ON marketplace.request_message (institution_id);

-- ---------------------------------------------------------------------------
-- B. The tenant key: institution_id -> institution.institution
-- ---------------------------------------------------------------------------
ALTER TABLE autobid.claim                        ADD CONSTRAINT claim_institution_id_fkey                FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE autobid.exposure                     ADD CONSTRAINT exposure_institution_id_fkey             FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE autobid.rule                         ADD CONSTRAINT rule_institution_id_fkey                 FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE autobid.rule_version                 ADD CONSTRAINT rule_version_institution_id_fkey         FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE autobid.execution                    ADD CONSTRAINT execution_institution_id_fkey            FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE entitlements.institution_entitlement ADD CONSTRAINT institution_entitlement_institution_id_fkey FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE entitlements.usage_event             ADD CONSTRAINT usage_event_institution_id_fkey          FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE institution.approval_committee       ADD CONSTRAINT approval_committee_institution_id_fkey   FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE institution.approval_delegation      ADD CONSTRAINT approval_delegation_institution_id_fkey  FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE institution.approval_instance        ADD CONSTRAINT approval_instance_institution_id_fkey    FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE institution.approval_outbox          ADD CONSTRAINT approval_outbox_institution_id_fkey      FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE institution.approval_template        ADD CONSTRAINT approval_template_institution_id_fkey    FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE institution.doa_rule                 ADD CONSTRAINT doa_rule_institution_id_fkey             FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE institution.esign_envelope           ADD CONSTRAINT esign_envelope_institution_id_fkey       FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE institution.pipeline_stage_def       ADD CONSTRAINT pipeline_stage_def_institution_id_fkey   FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE marketplace.bid_acceptance           ADD CONSTRAINT bid_acceptance_institution_id_fkey       FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE marketplace.credit_decision          ADD CONSTRAINT credit_decision_institution_id_fkey      FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE marketplace.deal_document            ADD CONSTRAINT deal_document_institution_id_fkey        FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE marketplace.loan_booking             ADD CONSTRAINT loan_booking_institution_id_fkey         FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE marketplace.loan_pipeline            ADD CONSTRAINT loan_pipeline_institution_id_fkey        FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE marketplace.request_decline          ADD CONSTRAINT request_decline_institution_id_fkey      FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;
ALTER TABLE marketplace.request_message          ADD CONSTRAINT request_message_institution_id_fkey      FOREIGN KEY (institution_id) REFERENCES institution.institution (id) ON DELETE RESTRICT;

-- ---------------------------------------------------------------------------
-- C. Other in-database references
-- ---------------------------------------------------------------------------
ALTER TABLE marketplace.credit_decision ADD CONSTRAINT credit_decision_api_key_id_fkey        FOREIGN KEY (api_key_id)        REFERENCES institution.api_key (id) ON DELETE RESTRICT;
ALTER TABLE marketplace.loan_booking    ADD CONSTRAINT loan_booking_api_key_id_fkey           FOREIGN KEY (api_key_id)        REFERENCES institution.api_key (id) ON DELETE RESTRICT;
ALTER TABLE marketplace.loan_booking    ADD CONSTRAINT loan_booking_closed_api_key_id_fkey    FOREIGN KEY (closed_api_key_id) REFERENCES institution.api_key (id) ON DELETE RESTRICT;
ALTER TABLE autobid.execution           ADD CONSTRAINT execution_rule_id_fkey                 FOREIGN KEY (rule_id)           REFERENCES autobid.rule (id)         ON DELETE RESTRICT;
ALTER TABLE autobid.execution           ADD CONSTRAINT execution_rule_version_id_fkey         FOREIGN KEY (rule_version_id)   REFERENCES autobid.rule_version (id) ON DELETE RESTRICT;
ALTER TABLE institution.doc_generation  ADD CONSTRAINT doc_generation_esign_envelope_id_fkey  FOREIGN KEY (esign_envelope_id) REFERENCES institution.esign_envelope (id) ON DELETE RESTRICT;
ALTER TABLE autobid.claim               ADD CONSTRAINT claim_request_id_fkey                  FOREIGN KEY (request_id)        REFERENCES marketplace.request (id)  ON DELETE CASCADE;

-- ---------------------------------------------------------------------------
-- D. Columns that deliberately have no foreign key — documented in place
-- ---------------------------------------------------------------------------
COMMENT ON COLUMN audit.event.actor_id IS
  'Identity subject (ficium-auth today, Keycloak after ADR 0008) of whoever acted, or NULL for the system. No FK: audit rows must outlive the actor, and the subject lives in the identity service, not this database.';
COMMENT ON COLUMN institution.approval_action.actor_id IS
  'Identity subject of the person who acted. No FK: an approval record must outlive the member, and the subject lives in the identity service.';
COMMENT ON COLUMN marketplace.deal_document_event.actor_id IS
  'Identity subject of the person who acted. No FK: append-only evidence must outlive the actor.';
COMMENT ON COLUMN institution.committee_member.member_id IS
  'Identity subject (member.auth_user_id), NOT institution.member.id: the approval functions compare it with the signed-in subject. No FK because auth_user_id is not unique across banks. To be renamed subject_id with the identity move (ADR 0008).';
COMMENT ON COLUMN marketplace.request_message.member_id IS
  'Identity subject of the bank user who sent the message (never shown to the borrower). No FK: the subject lives in the identity service. To be renamed subject_id with the identity move (ADR 0008).';
COMMENT ON COLUMN institution.member.system_group_id IS
  'Unused (no rows set it). One of four overlapping role/group columns on member; to be removed when roles are consolidated. Do not start using it.';
COMMENT ON COLUMN autobid.execution.bid_id IS
  'The bid this execution placed, if any. No FK: the decision ledger is append-only and partitioned by month; it must outlive any later change to the bid.';
COMMENT ON COLUMN autobid.execution.loan_request_id IS
  'The marketplace request evaluated. No FK: the decision ledger must outlive the request (retention runs per partition).';

-- ---------------------------------------------------------------------------
-- E. Every other *_id uuid without a foreign key, by kind. After this file the
--    query in db/README.md ("References") returns no rows on a fresh cell.
-- ---------------------------------------------------------------------------
-- Identity subjects (live in the identity service, not this database)
COMMENT ON COLUMN institution.member.auth_user_id          IS 'Identity subject of this member (ficium-auth today, Keycloak after ADR 0008). Opaque: the identity service owns it.';
COMMENT ON COLUMN governance.action.maker_id               IS 'Identity subject of the maker. Opaque: four-eyes evidence outlives the person.';
COMMENT ON COLUMN governance.action.checker_id             IS 'Identity subject of the checker. Opaque: four-eyes evidence outlives the person.';
COMMENT ON COLUMN institution.approval_instance.entity_maker_id IS 'Identity subject who created the entity under approval (used for maker <> checker). Opaque.';
COMMENT ON COLUMN audit.event.session_id                   IS 'Identity-service session id at the time of the event. Opaque.';

-- "Any record" pointers: the type column next to them says which table
COMMENT ON COLUMN audit.event.resource_id                  IS 'Id of the audited record; resource_type names its table. Opaque by design (one log, many tables).';
COMMENT ON COLUMN governance.action.resource_id            IS 'Id of the record the action changes; category names its kind. Opaque by design.';
COMMENT ON COLUMN institution.pending_actions.resource_id  IS 'Id of the record awaiting four-eyes; resource_type names its table. Opaque by design.';
COMMENT ON COLUMN institution.approval_instance.entity_id  IS 'Id of the record under approval; entity_type names its table. Opaque by design.';
COMMENT ON COLUMN institution.doc_generation.entity_id     IS 'Id of the record the document was generated for; entity_type names its table. Opaque by design.';
COMMENT ON COLUMN institution.esign_envelope.entity_id     IS 'Id of the record being signed for; entity_type names its table. Opaque by design.';

-- Outside this database
COMMENT ON COLUMN marketplace.request.consumer_id          IS 'Borrower id in the App DB (never revealed to banks before acceptance). Opaque: other database.';
COMMENT ON COLUMN marketplace.loan_pipeline.consumer_id    IS 'Borrower id in the App DB. Opaque: other database.';
COMMENT ON COLUMN institution.webhook_delivery.event_id    IS 'Idempotency id sent to the bank''s webhook receiver; not a row. Opaque.';
COMMENT ON COLUMN billing.commission_rule.command_id       IS 'Admin command (admin DB on Neon) that created this rule. Opaque: other database.';
COMMENT ON COLUMN billing.commission_rule.end_command_id   IS 'Admin command (admin DB on Neon) that ended this rule. Opaque: other database.';

-- Integration contract (ficium-integration): ids from the other side of the contract
COMMENT ON COLUMN integration.acceptance_log.request_id    IS 'Contract id of the request (borrower side). Opaque: integration boundary.';
COMMENT ON COLUMN integration.acceptance_log.bid_id        IS 'Contract id of the bid. Opaque: integration boundary, log outlives the bid.';
COMMENT ON COLUMN integration.admin_command_log.command_id IS 'Admin command id from the admin DB. Opaque: integration boundary.';
COMMENT ON COLUMN integration.document_upload.institution_id IS 'Bank the upload is for, as named in the contract message. Opaque: integration boundary (inbox rows are stored before they are applied).';
COMMENT ON COLUMN integration.document_upload.requirement_id IS 'Contract id of the document requirement. Opaque: integration boundary.';
COMMENT ON COLUMN integration.document_upload.upload_id    IS 'Contract id of the upload on the borrower side. Opaque: integration boundary.';
COMMENT ON COLUMN integration.request_shadow.request_id    IS 'Contract id of the borrower request. Opaque: integration boundary.';
COMMENT ON COLUMN integration.request_shadow.anon_borrower_id IS 'Pseudonymous borrower id (salted hash). Opaque by design: identity is revealed only on acceptance.';

-- Being retired (identity moves to Keycloak, ADR 0008; admin moved to Neon)
COMMENT ON COLUMN auth_portal.auth_users.institution_id         IS 'Retiring with auth_portal (ADR 0008). No FK added: the schema leaves this database.';
COMMENT ON COLUMN auth_portal.auth_audit_events.institution_id  IS 'Retiring with auth_portal (ADR 0008). No FK added.';
COMMENT ON COLUMN auth_portal.ip_allowlist.institution_id       IS 'Retiring with auth_portal (ADR 0008). No FK added.';
COMMENT ON COLUMN portal_admin.admin_users.auth_user_id         IS 'Retiring: portal admin lives in the Neon admin DB. No FK added.';
COMMENT ON COLUMN portal_admin.admin_audit_log.actor_id         IS 'Retiring: portal admin lives in the Neon admin DB. No FK added.';
COMMENT ON COLUMN portal_admin.admin_audit_log.resource_id      IS 'Retiring: portal admin lives in the Neon admin DB. No FK added.';
COMMENT ON COLUMN portal_admin.admin_dual_control_actions.resource_id IS 'Retiring: portal admin lives in the Neon admin DB. No FK added.';
COMMENT ON COLUMN portal_admin.commission_event.institution_id  IS 'Retiring: superseded by billing.*; to be moved row by row then dropped. No FK added.';
COMMENT ON COLUMN portal_admin.commission_event.request_id      IS 'Retiring: superseded by billing.*. No FK added.';
