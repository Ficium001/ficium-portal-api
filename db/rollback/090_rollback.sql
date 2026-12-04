-- Rollback 090: recreate institution.pending_actions and _call_provision_user as in db/baseline.

-- pending_actions; Type: TABLE; Schema: institution; Owner: -
CREATE TABLE institution.pending_actions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    action_category text NOT NULL,
    action_status text DEFAULT 'pending'::text NOT NULL,
    maker_id uuid NOT NULL,
    maker_role text DEFAULT ''::text NOT NULL,
    institution_id uuid NOT NULL,
    initiated_at timestamp with time zone DEFAULT now() NOT NULL,
    resource_type text NOT NULL,
    resource_id uuid,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    payload_before jsonb,
    checker_id uuid,
    checker_role text,
    checker_note text,
    checked_at timestamp with time zone,
    expires_at timestamp with time zone DEFAULT (now() + '7 days'::interval) NOT NULL,
    execution_status text DEFAULT 'pending'::text,
    executed_at timestamp with time zone,
    execution_error text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT pending_actions_action_status_check CHECK ((action_status = ANY (ARRAY['pending'::text, 'approved'::text, 'rejected'::text, 'expired'::text, 'cancelled'::text]))),
    CONSTRAINT pending_actions_execution_status_check CHECK ((execution_status = ANY (ARRAY['pending'::text, 'executing'::text, 'executed'::text, 'failed'::text])))
);

ALTER TABLE ONLY institution.pending_actions FORCE ROW LEVEL SECURITY;

-- _call_provision_user(institution.pending_actions); Type: FUNCTION; Schema: institution; Owner: -
CREATE FUNCTION institution._call_provision_user(p_action institution.pending_actions) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'institution', 'extensions'
    AS $$
DECLARE
  v_url  TEXT;
  v_body JSONB;
BEGIN
  v_url := current_setting('app.supabase_url', true)
    || '/functions/v1/provision-institution-user';

  v_body := jsonb_build_object(
    'action_id',       p_action.id,
    'institution_id',  p_action.institution_id,
    'email',           p_action.payload->>'email',
    'first_name',      p_action.payload->>'first_name',
    'last_name',       p_action.payload->>'last_name',
    'custom_group_id', p_action.payload->>'custom_group_id',
    'member_role',     p_action.payload->>'member_role'
  );

  PERFORM extensions.http_post(
    url     := v_url,
    body    := v_body::TEXT,
    headers := jsonb_build_object(
      'Content-Type',  'application/json',
      'Authorization', 'Bearer ' || current_setting('app.service_role_key', true)
    )
  );
END;
$$;

-- pending_actions pending_actions_pkey; Type: CONSTRAINT; Schema: institution; Owner: -
ALTER TABLE ONLY institution.pending_actions
    ADD CONSTRAINT pending_actions_pkey PRIMARY KEY (id);

-- idx_pending_actions_expiry; Type: INDEX; Schema: institution; Owner: -
CREATE INDEX idx_pending_actions_expiry ON institution.pending_actions USING btree (institution_id, expires_at) WHERE (action_status = 'pending'::text);

-- idx_pending_actions_institution; Type: INDEX; Schema: institution; Owner: -
CREATE INDEX idx_pending_actions_institution ON institution.pending_actions USING btree (institution_id, action_status, action_category);

-- pending_actions_checker_id_fk_idx; Type: INDEX; Schema: institution; Owner: -
CREATE INDEX pending_actions_checker_id_fk_idx ON institution.pending_actions USING btree (checker_id);

-- pending_actions_maker_id_fk_idx; Type: INDEX; Schema: institution; Owner: -
CREATE INDEX pending_actions_maker_id_fk_idx ON institution.pending_actions USING btree (maker_id);

-- pending_actions pending_actions_checker_id_fkey; Type: FK CONSTRAINT; Schema: institution; Owner: -
ALTER TABLE ONLY institution.pending_actions
    ADD CONSTRAINT pending_actions_checker_id_fkey FOREIGN KEY (checker_id) REFERENCES institution.member(id);

-- pending_actions pending_actions_institution_id_fkey; Type: FK CONSTRAINT; Schema: institution; Owner: -
ALTER TABLE ONLY institution.pending_actions
    ADD CONSTRAINT pending_actions_institution_id_fkey FOREIGN KEY (institution_id) REFERENCES institution.institution(id) ON DELETE CASCADE;

-- pending_actions pending_actions_maker_id_fkey; Type: FK CONSTRAINT; Schema: institution; Owner: -
ALTER TABLE ONLY institution.pending_actions
    ADD CONSTRAINT pending_actions_maker_id_fkey FOREIGN KEY (maker_id) REFERENCES institution.member(id);

-- pending_actions; Type: ROW SECURITY; Schema: institution; Owner: -
ALTER TABLE institution.pending_actions ENABLE ROW LEVEL SECURITY;

-- pending_actions pending_actions_insert; Type: POLICY; Schema: institution; Owner: -
CREATE POLICY pending_actions_insert ON institution.pending_actions FOR INSERT TO authenticated WITH CHECK (((institution_id = ( SELECT ctx.institution_id
   FROM institution.current_member_ctx() ctx(member_id, institution_id, is_admin, member_role, modules))) AND (maker_id = ( SELECT ctx.member_id
   FROM institution.current_member_ctx() ctx(member_id, institution_id, is_admin, member_role, modules)))));

-- pending_actions pending_actions_select; Type: POLICY; Schema: institution; Owner: -
CREATE POLICY pending_actions_select ON institution.pending_actions FOR SELECT TO authenticated USING ((institution_id = ( SELECT ctx.institution_id
   FROM institution.current_member_ctx() ctx(member_id, institution_id, is_admin, member_role, modules))));

-- pending_actions pending_actions_update; Type: POLICY; Schema: institution; Owner: -
CREATE POLICY pending_actions_update ON institution.pending_actions FOR UPDATE TO authenticated USING (((institution_id = ( SELECT ctx.institution_id
   FROM institution.current_member_ctx() ctx(member_id, institution_id, is_admin, member_role, modules))) AND ( SELECT ctx.is_admin
   FROM institution.current_member_ctx() ctx(member_id, institution_id, is_admin, member_role, modules))));

-- pending_actions tenant_isolation; Type: POLICY; Schema: institution; Owner: -
CREATE POLICY tenant_isolation ON institution.pending_actions TO authenticated USING ((institution_id = institution.current_institution_id())) WITH CHECK ((institution_id = institution.current_institution_id()));

-- TABLE pending_actions; Type: ACL; Schema: institution; Owner: -
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE institution.pending_actions TO authenticated;

-- FUNCTION _call_provision_user(p_action institution.pending_actions); Type: ACL; Schema: institution; Owner: -
REVOKE ALL ON FUNCTION institution._call_provision_user(p_action institution.pending_actions) FROM PUBLIC;

-- idx_pending_inst_status
CREATE INDEX idx_pending_inst_status ON institution.pending_actions USING btree (institution_id, action_status, initiated_at DESC);

COMMENT ON COLUMN institution.pending_actions.resource_id  IS 'Id of the record awaiting four-eyes; resource_type names its table. Opaque by design.';
