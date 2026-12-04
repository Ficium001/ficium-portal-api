-- Rollback 096: recreate marketplace.acceptance as db/baseline had it (no migration after
-- the baseline touched it). Generated from db/baseline/schema.sql, dump order.

--
-- Name: acceptance; Type: TABLE; Schema: marketplace; Owner: -
--

CREATE TABLE marketplace.acceptance (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    request_id uuid NOT NULL,
    bid_id uuid NOT NULL,
    accepted_by_consumer uuid NOT NULL,
    acceptance_method text DEFAULT 'app'::text NOT NULL,
    terms_version text,
    ip inet,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    accepted_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT acceptance_acceptance_method_check CHECK ((acceptance_method = ANY (ARRAY['app'::text, 'api'::text, 'agent'::text])))
);

ALTER TABLE ONLY marketplace.acceptance FORCE ROW LEVEL SECURITY;

--
-- Name: acceptance acceptance_bid_id_key; Type: CONSTRAINT; Schema: marketplace; Owner: -
--

ALTER TABLE ONLY marketplace.acceptance
    ADD CONSTRAINT acceptance_bid_id_key UNIQUE (bid_id);

--
-- Name: acceptance acceptance_pkey; Type: CONSTRAINT; Schema: marketplace; Owner: -
--

ALTER TABLE ONLY marketplace.acceptance
    ADD CONSTRAINT acceptance_pkey PRIMARY KEY (id);

--
-- Name: acceptance acceptance_request_id_key; Type: CONSTRAINT; Schema: marketplace; Owner: -
--

ALTER TABLE ONLY marketplace.acceptance
    ADD CONSTRAINT acceptance_request_id_key UNIQUE (request_id);

--
-- Name: acceptance acceptance_bid_id_fkey; Type: FK CONSTRAINT; Schema: marketplace; Owner: -
--

ALTER TABLE ONLY marketplace.acceptance
    ADD CONSTRAINT acceptance_bid_id_fkey FOREIGN KEY (bid_id) REFERENCES marketplace.bid(id);

--
-- Name: acceptance acceptance_request_id_fkey; Type: FK CONSTRAINT; Schema: marketplace; Owner: -
--

ALTER TABLE ONLY marketplace.acceptance
    ADD CONSTRAINT acceptance_request_id_fkey FOREIGN KEY (request_id) REFERENCES marketplace.request(id);

--
-- Name: acceptance; Type: ROW SECURITY; Schema: marketplace; Owner: -
--

ALTER TABLE marketplace.acceptance ENABLE ROW LEVEL SECURITY;

--
-- Name: acceptance marketplace_acceptance_select; Type: POLICY; Schema: marketplace; Owner: -
--

CREATE POLICY marketplace_acceptance_select ON marketplace.acceptance FOR SELECT TO authenticated USING ((EXISTS ( SELECT 1
   FROM (marketplace.bid b
     JOIN institution.current_member_ctx() ctx(member_id, institution_id, is_admin, member_role, modules) ON ((ctx.institution_id = b.institution_id)))
  WHERE (b.id = acceptance.bid_id))));

--
-- Name: TABLE acceptance; Type: ACL; Schema: marketplace; Owner: -
--

GRANT SELECT ON TABLE marketplace.acceptance TO authenticated;
