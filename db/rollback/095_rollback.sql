-- Rollback 095: recreate the six dropped tables as db/baseline had them (no migration
-- after the baseline touched them). Generated from db/baseline/schema.sql, dump order.

--
-- Name: product_document; Type: TABLE; Schema: catalog; Owner: -
--

CREATE TABLE catalog.product_document (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    product_id uuid NOT NULL,
    doc_key text NOT NULL,
    label text NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    required boolean DEFAULT true NOT NULL,
    allowed_mime_types text[] DEFAULT '{}'::text[] NOT NULL,
    max_size_bytes integer,
    sort_order integer DEFAULT 0 NOT NULL
);

--
-- Name: product_eligibility; Type: TABLE; Schema: catalog; Owner: -
--

CREATE TABLE catalog.product_eligibility (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    product_id uuid NOT NULL,
    country character(2),
    rules jsonb DEFAULT '{}'::jsonb NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    active boolean DEFAULT true NOT NULL
);

--
-- Name: product_parameter; Type: TABLE; Schema: catalog; Owner: -
--

CREATE TABLE catalog.product_parameter (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    product_id uuid NOT NULL,
    key text NOT NULL,
    label text NOT NULL,
    data_type text DEFAULT 'text'::text NOT NULL,
    required boolean DEFAULT false NOT NULL,
    options jsonb,
    validation jsonb,
    sort_order integer DEFAULT 0 NOT NULL,
    CONSTRAINT product_parameter_data_type_check CHECK ((data_type = ANY (ARRAY['text'::text, 'number'::text, 'boolean'::text, 'date'::text, 'select'::text, 'multiselect'::text])))
);

--
-- Name: institution_sla_config; Type: TABLE; Schema: institution; Owner: -
--

CREATE TABLE institution.institution_sla_config (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    institution_id uuid NOT NULL,
    product_id uuid,
    product_code text,
    bid_window_minutes integer,
    auto_withdraw_minutes integer,
    integration_mode text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE ONLY institution.institution_sla_config FORCE ROW LEVEL SECURITY;

--
-- Name: kyb_document; Type: TABLE; Schema: institution; Owner: -
--

CREATE TABLE institution.kyb_document (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    institution_id uuid NOT NULL,
    doc_type text NOT NULL,
    label text NOT NULL,
    storage_path text NOT NULL,
    mime_type text NOT NULL,
    file_size_bytes integer,
    status text DEFAULT 'pending'::text NOT NULL,
    rejection_reason text,
    reviewed_by uuid,
    reviewed_at timestamp with time zone,
    expires_at timestamp with time zone,
    uploaded_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT kyb_document_doc_type_check CHECK ((doc_type = ANY (ARRAY['certificate_of_incorporation'::text, 'business_registration'::text, 'regulator_license'::text, 'tax_certificate'::text, 'audited_accounts'::text, 'aml_policy'::text, 'beneficial_owner_declaration'::text, 'other'::text]))),
    CONSTRAINT kyb_document_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'under_review'::text, 'accepted'::text, 'rejected'::text])))
);

ALTER TABLE ONLY institution.kyb_document FORCE ROW LEVEL SECURITY;

--
-- Name: _identity_migration_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public._identity_migration_log (
    id bigint NOT NULL,
    run_at timestamp with time zone DEFAULT now(),
    schema_name text NOT NULL,
    table_name text NOT NULL,
    column_name text NOT NULL,
    old_uuid uuid NOT NULL,
    new_uuid uuid NOT NULL,
    email text NOT NULL,
    dry_run boolean NOT NULL
);

--
-- Name: _identity_migration_log_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public._identity_migration_log_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

--
-- Name: _identity_migration_log_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public._identity_migration_log_id_seq OWNED BY public._identity_migration_log.id;

--
-- Name: _identity_migration_log id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public._identity_migration_log ALTER COLUMN id SET DEFAULT nextval('public._identity_migration_log_id_seq'::regclass);

--
-- Name: product_document product_document_pkey; Type: CONSTRAINT; Schema: catalog; Owner: -
--

ALTER TABLE ONLY catalog.product_document
    ADD CONSTRAINT product_document_pkey PRIMARY KEY (id);

--
-- Name: product_document product_document_product_id_doc_key_key; Type: CONSTRAINT; Schema: catalog; Owner: -
--

ALTER TABLE ONLY catalog.product_document
    ADD CONSTRAINT product_document_product_id_doc_key_key UNIQUE (product_id, doc_key);

--
-- Name: product_eligibility product_eligibility_pkey; Type: CONSTRAINT; Schema: catalog; Owner: -
--

ALTER TABLE ONLY catalog.product_eligibility
    ADD CONSTRAINT product_eligibility_pkey PRIMARY KEY (id);

--
-- Name: product_parameter product_parameter_pkey; Type: CONSTRAINT; Schema: catalog; Owner: -
--

ALTER TABLE ONLY catalog.product_parameter
    ADD CONSTRAINT product_parameter_pkey PRIMARY KEY (id);

--
-- Name: product_parameter product_parameter_product_id_key_key; Type: CONSTRAINT; Schema: catalog; Owner: -
--

ALTER TABLE ONLY catalog.product_parameter
    ADD CONSTRAINT product_parameter_product_id_key_key UNIQUE (product_id, key);

--
-- Name: institution_sla_config institution_sla_config_pkey; Type: CONSTRAINT; Schema: institution; Owner: -
--

ALTER TABLE ONLY institution.institution_sla_config
    ADD CONSTRAINT institution_sla_config_pkey PRIMARY KEY (id);

--
-- Name: kyb_document kyb_document_pkey; Type: CONSTRAINT; Schema: institution; Owner: -
--

ALTER TABLE ONLY institution.kyb_document
    ADD CONSTRAINT kyb_document_pkey PRIMARY KEY (id);

--
-- Name: _identity_migration_log _identity_migration_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public._identity_migration_log
    ADD CONSTRAINT _identity_migration_log_pkey PRIMARY KEY (id);

--
-- Name: product_eligibility_country_fk_idx; Type: INDEX; Schema: catalog; Owner: -
--

CREATE INDEX product_eligibility_country_fk_idx ON catalog.product_eligibility USING btree (country);

--
-- Name: product_eligibility_product_id_fk_idx; Type: INDEX; Schema: catalog; Owner: -
--

CREATE INDEX product_eligibility_product_id_fk_idx ON catalog.product_eligibility USING btree (product_id);

--
-- Name: idx_kyb_doc_inst; Type: INDEX; Schema: institution; Owner: -
--

CREATE INDEX idx_kyb_doc_inst ON institution.kyb_document USING btree (institution_id, doc_type, status);

--
-- Name: idx_sla_config_inst; Type: INDEX; Schema: institution; Owner: -
--

CREATE INDEX idx_sla_config_inst ON institution.institution_sla_config USING btree (institution_id, product_id);

--
-- Name: institution_sla_config_product_id_fk_idx; Type: INDEX; Schema: institution; Owner: -
--

CREATE INDEX institution_sla_config_product_id_fk_idx ON institution.institution_sla_config USING btree (product_id);

--
-- Name: kyb_document_reviewed_by_fk_idx; Type: INDEX; Schema: institution; Owner: -
--

CREATE INDEX kyb_document_reviewed_by_fk_idx ON institution.kyb_document USING btree (reviewed_by);

--
-- Name: kyb_document_uploaded_by_fk_idx; Type: INDEX; Schema: institution; Owner: -
--

CREATE INDEX kyb_document_uploaded_by_fk_idx ON institution.kyb_document USING btree (uploaded_by);

--
-- Name: product_document product_document_product_id_fkey; Type: FK CONSTRAINT; Schema: catalog; Owner: -
--

ALTER TABLE ONLY catalog.product_document
    ADD CONSTRAINT product_document_product_id_fkey FOREIGN KEY (product_id) REFERENCES catalog.product(id) ON DELETE CASCADE;

--
-- Name: product_eligibility product_eligibility_country_fkey; Type: FK CONSTRAINT; Schema: catalog; Owner: -
--

ALTER TABLE ONLY catalog.product_eligibility
    ADD CONSTRAINT product_eligibility_country_fkey FOREIGN KEY (country) REFERENCES catalog.country(code);

--
-- Name: product_eligibility product_eligibility_product_id_fkey; Type: FK CONSTRAINT; Schema: catalog; Owner: -
--

ALTER TABLE ONLY catalog.product_eligibility
    ADD CONSTRAINT product_eligibility_product_id_fkey FOREIGN KEY (product_id) REFERENCES catalog.product(id) ON DELETE CASCADE;

--
-- Name: product_parameter product_parameter_product_id_fkey; Type: FK CONSTRAINT; Schema: catalog; Owner: -
--

ALTER TABLE ONLY catalog.product_parameter
    ADD CONSTRAINT product_parameter_product_id_fkey FOREIGN KEY (product_id) REFERENCES catalog.product(id) ON DELETE CASCADE;

--
-- Name: institution_sla_config institution_sla_config_institution_id_fkey; Type: FK CONSTRAINT; Schema: institution; Owner: -
--

ALTER TABLE ONLY institution.institution_sla_config
    ADD CONSTRAINT institution_sla_config_institution_id_fkey FOREIGN KEY (institution_id) REFERENCES institution.institution(id);

--
-- Name: kyb_document kyb_document_institution_id_fkey; Type: FK CONSTRAINT; Schema: institution; Owner: -
--

ALTER TABLE ONLY institution.kyb_document
    ADD CONSTRAINT kyb_document_institution_id_fkey FOREIGN KEY (institution_id) REFERENCES institution.institution(id) ON DELETE CASCADE;

--
-- Name: kyb_document kyb_document_reviewed_by_fkey; Type: FK CONSTRAINT; Schema: institution; Owner: -
--

ALTER TABLE ONLY institution.kyb_document
    ADD CONSTRAINT kyb_document_reviewed_by_fkey FOREIGN KEY (reviewed_by) REFERENCES auth_portal.auth_users(id) ON DELETE SET NULL;

--
-- Name: kyb_document kyb_document_uploaded_by_fkey; Type: FK CONSTRAINT; Schema: institution; Owner: -
--

ALTER TABLE ONLY institution.kyb_document
    ADD CONSTRAINT kyb_document_uploaded_by_fkey FOREIGN KEY (uploaded_by) REFERENCES institution.member(id);

--
-- Name: institution_sla_config sla_config_product_id_catalog_fkey; Type: FK CONSTRAINT; Schema: institution; Owner: -
--

ALTER TABLE ONLY institution.institution_sla_config
    ADD CONSTRAINT sla_config_product_id_catalog_fkey FOREIGN KEY (product_id) REFERENCES catalog.product(id) ON DELETE CASCADE;

--
-- Name: product_document catalog_read_all; Type: POLICY; Schema: catalog; Owner: -
--

CREATE POLICY catalog_read_all ON catalog.product_document FOR SELECT TO authenticated USING (true);

--
-- Name: product_eligibility catalog_read_all; Type: POLICY; Schema: catalog; Owner: -
--

CREATE POLICY catalog_read_all ON catalog.product_eligibility FOR SELECT TO authenticated USING (true);

--
-- Name: product_parameter catalog_read_all; Type: POLICY; Schema: catalog; Owner: -
--

CREATE POLICY catalog_read_all ON catalog.product_parameter FOR SELECT TO authenticated USING (true);

--
-- Name: product_document; Type: ROW SECURITY; Schema: catalog; Owner: -
--

ALTER TABLE catalog.product_document ENABLE ROW LEVEL SECURITY;

--
-- Name: product_eligibility; Type: ROW SECURITY; Schema: catalog; Owner: -
--

ALTER TABLE catalog.product_eligibility ENABLE ROW LEVEL SECURITY;

--
-- Name: product_parameter; Type: ROW SECURITY; Schema: catalog; Owner: -
--

ALTER TABLE catalog.product_parameter ENABLE ROW LEVEL SECURITY;

--
-- Name: institution_sla_config; Type: ROW SECURITY; Schema: institution; Owner: -
--

ALTER TABLE institution.institution_sla_config ENABLE ROW LEVEL SECURITY;

--
-- Name: kyb_document; Type: ROW SECURITY; Schema: institution; Owner: -
--

ALTER TABLE institution.kyb_document ENABLE ROW LEVEL SECURITY;

--
-- Name: kyb_document kyb_document_select; Type: POLICY; Schema: institution; Owner: -
--

CREATE POLICY kyb_document_select ON institution.kyb_document FOR SELECT TO authenticated USING ((institution_id = ( SELECT ctx.institution_id
   FROM institution.current_member_ctx() ctx(member_id, institution_id, is_admin, member_role, modules))));

--
-- Name: institution_sla_config tenant_isolation; Type: POLICY; Schema: institution; Owner: -
--

CREATE POLICY tenant_isolation ON institution.institution_sla_config TO authenticated USING ((institution_id = institution.current_institution_id())) WITH CHECK ((institution_id = institution.current_institution_id()));

--
-- Name: _identity_migration_log; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public._identity_migration_log ENABLE ROW LEVEL SECURITY;

--
-- Name: TABLE product_document; Type: ACL; Schema: catalog; Owner: -
--

GRANT SELECT ON TABLE catalog.product_document TO authenticated;

--
-- Name: TABLE product_eligibility; Type: ACL; Schema: catalog; Owner: -
--

GRANT SELECT ON TABLE catalog.product_eligibility TO authenticated;

--
-- Name: TABLE product_parameter; Type: ACL; Schema: catalog; Owner: -
--

GRANT SELECT ON TABLE catalog.product_parameter TO authenticated;

--
-- Name: TABLE institution_sla_config; Type: ACL; Schema: institution; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE institution.institution_sla_config TO authenticated;

--
-- Name: TABLE kyb_document; Type: ACL; Schema: institution; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE institution.kyb_document TO authenticated;

--
-- Name: TABLE _identity_migration_log; Type: ACL; Schema: public; Owner: -
--

GRANT ALL ON TABLE public._identity_migration_log TO service_role;

--
-- Name: SEQUENCE _identity_migration_log_id_seq; Type: ACL; Schema: public; Owner: -
--

GRANT ALL ON SEQUENCE public._identity_migration_log_id_seq TO authenticated;
GRANT ALL ON SEQUENCE public._identity_migration_log_id_seq TO service_role;

-- Grants as they stood after the baseline (a later lockdown revoked these).
REVOKE ALL ON SEQUENCE public._identity_migration_log_id_seq FROM anon;
REVOKE ALL ON TABLE public._identity_migration_log FROM authenticated;
