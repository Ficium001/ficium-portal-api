-- Rollback 092: recreate the legacy portal_admin admin subsystem as db/baseline had it.
-- Generated from db/baseline/schema.sql (pg_dump blocks, dump order), plus:
-- the doc.reviewed_by column (re-added at the end of the table), the 5 seed
-- roles, and the COMMENTs db/077 added. Roll back the portal-api change too if
-- anything should call these again (nothing did).
SET check_function_bodies = false;

DROP POLICY audit_insert ON audit.event;

ALTER TABLE institution.doc ADD COLUMN reviewed_by uuid;

--
-- Name: _execute_dual_control_action(uuid); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin._execute_dual_control_action(p_action_id uuid) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
    AS $$
DECLARE
  v_action portal_admin.admin_dual_control_actions%ROWTYPE;
  v_payload JSONB;
BEGIN
  SELECT * INTO v_action FROM portal_admin.admin_dual_control_actions WHERE id = p_action_id;
  v_payload := v_action.payload;

  UPDATE portal_admin.admin_dual_control_actions
  SET status = 'executed', executed_at = now()
  WHERE id = p_action_id;

  CASE v_action.action_category

    WHEN 'user.suspend' THEN
      UPDATE portal_admin.admin_users SET
        status='suspended', suspended_at=now(), suspended_by=v_action.checker_id,
        suspension_reason=v_payload->>'suspension_reason', updated_at=now()
      WHERE id = (v_payload->>'admin_user_id')::UUID;

    WHEN 'user.unlock' THEN
      UPDATE portal_admin.admin_users SET
        status='active', locked_at=NULL, locked_reason=NULL,
        failed_login_count=0, updated_at=now()
      WHERE id = (v_payload->>'admin_user_id')::UUID;

    WHEN 'user.reset_password' THEN
      UPDATE portal_admin.admin_users SET force_password_reset=TRUE, updated_at=now()
      WHERE id = (v_payload->>'admin_user_id')::UUID;

    WHEN 'user.role_change' THEN
      UPDATE portal_admin.admin_users SET role_slug=v_payload->>'new_role_slug', updated_at=now()
      WHERE id = (v_payload->>'admin_user_id')::UUID;

    WHEN 'user.deactivate' THEN
      UPDATE portal_admin.admin_users SET status='deactivated', updated_at=now()
      WHERE id = (v_payload->>'admin_user_id')::UUID;
      UPDATE portal_admin.admin_sessions SET is_active=FALSE, ended_at=now(), end_reason='forced'
      WHERE admin_user_id = (v_payload->>'admin_user_id')::UUID AND is_active=TRUE;

    WHEN 'user.force_logout' THEN
      UPDATE portal_admin.admin_sessions SET is_active=FALSE, ended_at=now(), end_reason='forced'
      WHERE admin_user_id = (v_payload->>'admin_user_id')::UUID AND is_active=TRUE;

    WHEN 'group.create' THEN
      INSERT INTO portal_admin.user_groups
        (slug,label,description,user_type,module_permissions,is_system,created_by)
      VALUES (v_payload->>'slug', v_payload->>'label', COALESCE(v_payload->>'description',''),
        COALESCE(v_payload->>'user_type','institution'),
        ARRAY(SELECT jsonb_array_elements_text(v_payload->'module_permissions')), FALSE, v_action.checker_id)
      ON CONFLICT (slug) DO NOTHING;

    WHEN 'group.update_modules' THEN
      UPDATE portal_admin.user_groups SET
        module_permissions=ARRAY(SELECT jsonb_array_elements_text(v_payload->'module_permissions')), updated_at=now()
      WHERE id=(v_payload->>'group_id')::UUID AND is_system=FALSE;

    WHEN 'role.create' THEN
      INSERT INTO portal_admin.user_groups
        (slug,label,description,module_permissions,is_system,created_by)
      VALUES (v_payload->>'slug', v_payload->>'label', COALESCE(v_payload->>'description',''),
        ARRAY(SELECT jsonb_array_elements_text(v_payload->'permissions')), FALSE, v_action.checker_id)
      ON CONFLICT (slug) DO NOTHING;

    WHEN 'institution.approve' THEN
      UPDATE institution.institution SET
        approved=TRUE, onboarding_stage='approved', updated_at=now()
      WHERE id=(v_payload->>'institution_id')::UUID;

    WHEN 'institution.suspend' THEN
      UPDATE institution.institution SET
        approved=FALSE, onboarding_stage='suspended', updated_at=now()
      WHERE id=(v_payload->>'institution_id')::UUID;

    WHEN 'institution.modules_update' THEN
      UPDATE institution.institution SET
        modules=ARRAY(SELECT jsonb_array_elements_text(v_payload->'modules')), updated_at=now()
      WHERE id=(v_payload->>'institution_id')::UUID;

    ELSE
      INSERT INTO portal_admin.admin_audit_log
        (action_category,event_label,dual_control_id,outcome,outcome_note)
      VALUES ('execution.unknown','Unknown action category: '||v_action.action_category,
              p_action_id,'logged','No executor registered for this category');

  END CASE;

  EXCEPTION WHEN OTHERS THEN
    UPDATE portal_admin.admin_dual_control_actions
    SET execution_error = SQLERRM, status = 'approved'
    WHERE id = p_action_id;
    RAISE;
END;
$$;

--
-- Name: admin_approve_dual_control(uuid, text); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.admin_approve_dual_control(p_action_id uuid, p_note text DEFAULT NULL::text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
    AS $$
DECLARE
  v_admin   portal_admin.admin_users%ROWTYPE;
  v_action  portal_admin.admin_dual_control_actions%ROWTYPE;
  v_session portal_admin.admin_sessions%ROWTYPE;
BEGIN
  SELECT * INTO v_admin FROM portal_admin.admin_users
  WHERE auth_user_id = auth.uid() AND status = 'active' LIMIT 1;
  IF NOT FOUND THEN RAISE EXCEPTION 'Unauthorised'; END IF;

  SELECT * INTO v_action FROM portal_admin.admin_dual_control_actions
  WHERE id = p_action_id AND status = 'pending' FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'Action not found or not pending'; END IF;

  -- Block self-approval
  IF v_action.maker_id = v_admin.id THEN
    INSERT INTO portal_admin.admin_audit_log
      (actor_id, actor_email, actor_role, action_category, event_label, dual_control_id, outcome, outcome_note)
    VALUES
      (v_admin.id, v_admin.email, v_admin.role_slug, 'dual_control.self_approval_blocked',
       'Self-approval attempt blocked', p_action_id, 'blocked',
       'Maker cannot approve their own action');
    RAISE EXCEPTION 'Self-approval is not permitted';
  END IF;

  -- Block expired
  IF v_action.expires_at < now() THEN
    RAISE EXCEPTION 'Action has expired';
  END IF;

  -- Check checker has dual_control:approve permission
  IF NOT portal_admin.has_permission('dual_control:approve') THEN
    RAISE EXCEPTION 'Insufficient permissions to approve dual-control actions';
  END IF;

  SELECT * INTO v_session FROM portal_admin.admin_sessions
  WHERE admin_user_id = v_admin.id AND is_active = TRUE
  ORDER BY last_active_at DESC LIMIT 1;

  -- Approve
  UPDATE portal_admin.admin_dual_control_actions SET
    status       = 'approved',
    checker_id   = v_admin.id,
    checker_email= v_admin.email,
    checker_role = v_admin.role_slug,
    checker_note = p_note,
    checker_ip   = COALESCE(v_session.ip_address, '0.0.0.0'::INET),
    checked_at   = now()
  WHERE id = p_action_id;

  -- Execute the action
  PERFORM portal_admin._execute_dual_control_action(p_action_id);

  -- Audit
  INSERT INTO portal_admin.admin_audit_log
    (actor_id, actor_email, actor_role, actor_ip, action_category, event_label,
     resource_type, resource_id, dual_control_id, outcome, outcome_note)
  VALUES
    (v_admin.id, v_admin.email, v_admin.role_slug,
     COALESCE(v_session.ip_address, '0.0.0.0'::INET),
     v_action.action_category, 'Dual-control action approved: ' || v_action.action_label,
     v_action.resource_type, v_action.resource_id, p_action_id, 'success', p_note);
END;
$$;

--
-- Name: admin_reject_dual_control(uuid, text); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.admin_reject_dual_control(p_action_id uuid, p_note text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
    AS $$
DECLARE
  v_admin  portal_admin.admin_users%ROWTYPE;
  v_action portal_admin.admin_dual_control_actions%ROWTYPE;
BEGIN
  SELECT * INTO v_admin FROM portal_admin.admin_users
  WHERE auth_user_id = auth.uid() AND status = 'active' LIMIT 1;
  IF NOT FOUND THEN RAISE EXCEPTION 'Unauthorised'; END IF;

  SELECT * INTO v_action FROM portal_admin.admin_dual_control_actions
  WHERE id = p_action_id AND status = 'pending' FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'Action not found or not pending'; END IF;

  IF v_action.maker_id = v_admin.id THEN RAISE EXCEPTION 'Cannot reject your own action — use cancel instead'; END IF;

  UPDATE portal_admin.admin_dual_control_actions SET
    status        = 'rejected',
    checker_id    = v_admin.id,
    checker_email = v_admin.email,
    checker_role  = v_admin.role_slug,
    checker_note  = p_note,
    checked_at    = now()
  WHERE id = p_action_id;

  INSERT INTO portal_admin.admin_audit_log
    (actor_id, actor_email, actor_role, action_category, event_label,
     resource_type, resource_id, dual_control_id, outcome, outcome_note)
  VALUES
    (v_admin.id, v_admin.email, v_admin.role_slug,
     v_action.action_category, 'Dual-control action rejected: ' || v_action.action_label,
     v_action.resource_type, v_action.resource_id, p_action_id, 'rejected', p_note);
END;
$$;

--
-- Name: admin_submit_dual_control(text, text, text, text, uuid, text, jsonb, jsonb); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.admin_submit_dual_control(action_category text, action_label text, risk text, resource_type text, resource_id uuid DEFAULT NULL::uuid, resource_label text DEFAULT NULL::text, payload jsonb DEFAULT '{}'::jsonb, payload_before jsonb DEFAULT NULL::jsonb) RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
    AS $$
DECLARE
  v_admin     portal_admin.admin_users%ROWTYPE;
  v_action_id UUID;
  v_session   portal_admin.admin_sessions%ROWTYPE;
BEGIN
  SELECT * INTO v_admin FROM portal_admin.admin_users
  WHERE auth_user_id = auth.uid() AND status = 'active'
  LIMIT 1;
  IF NOT FOUND THEN RAISE EXCEPTION 'Unauthorised'; END IF;

  SELECT * INTO v_session FROM portal_admin.admin_sessions
  WHERE admin_user_id = v_admin.id AND is_active = TRUE
  ORDER BY last_active_at DESC LIMIT 1;

  INSERT INTO portal_admin.admin_dual_control_actions (
    action_category, action_label, risk, maker_id, maker_email, maker_role,
    maker_ip, resource_type, resource_id, resource_label, payload, payload_before
  ) VALUES (
    action_category, action_label, risk::portal_admin.action_risk,
    v_admin.id, v_admin.email, v_admin.role_slug,
    COALESCE(v_session.ip_address, '0.0.0.0'::INET),
    resource_type, resource_id, resource_label, payload, payload_before
  ) RETURNING id INTO v_action_id;

  INSERT INTO portal_admin.admin_audit_log (
    actor_id, actor_email, actor_role, actor_ip,
    action_category, event_label, resource_type, resource_id,
    dual_control_id, outcome, outcome_note
  ) VALUES (
    v_admin.id, v_admin.email, v_admin.role_slug,
    COALESCE(v_session.ip_address, '0.0.0.0'::INET),
    action_category, 'Dual-control action submitted: ' || action_label,
    resource_type, resource_id, v_action_id,
    'logged', 'Awaiting second admin approval'
  );

  RETURN v_action_id;
END;
$$;

--
-- Name: check_failed_logins(); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.check_failed_logins() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
    AS $$
BEGIN
  IF NEW.failed_login_count >= 5 AND OLD.status = 'active' THEN
    NEW.status     := 'locked';
    NEW.locked_at  := now();
    NEW.locked_reason := 'Exceeded 5 failed login attempts — auto-locked';
    INSERT INTO portal_admin.admin_audit_log
      (actor_id, action_category, event_label, resource_type, resource_id, outcome, outcome_note)
    VALUES
      (NEW.id, 'security.auto_lock', 'Account auto-locked after 5 failed logins', 'admin_user', NEW.id, 'success', 'Threshold: 5 attempts');
  END IF;
  RETURN NEW;
END;
$$;

--
-- Name: expire_dual_control_actions(); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.expire_dual_control_actions() RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
    AS $$
DECLARE
  expired_count INT;
BEGIN
  WITH expired AS (
    UPDATE portal_admin.admin_dual_control_actions
    SET status = 'expired'
    WHERE status = 'pending' AND expires_at < now()
    RETURNING id, action_label, maker_id
  )
  INSERT INTO portal_admin.admin_audit_log
    (action_category, event_label, resource_type, resource_id, outcome, outcome_note)
  SELECT
    'dual_control.expire',
    'Dual control action expired: ' || action_label,
    'admin_dual_control_action',
    id,
    'expired',
    'TTL elapsed without checker decision'
  FROM expired;

  GET DIAGNOSTICS expired_count = ROW_COUNT;
  RETURN expired_count;
END;
$$;

--
-- Name: get_institutions(); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.get_institutions() RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
    AS $$
BEGIN
  IF NOT portal_admin.is_admin() THEN
    RAISE EXCEPTION 'Unauthorized';
  END IF;
  RETURN (
    SELECT jsonb_agg(row_to_json(i))
    FROM (
      SELECT
        i.id, i.name, i.legal_name, i.institution_type,
        i.onboarding_stage, i.compliance_status,
        i.approved, i.approved_at, i.suspended_at, i.suspension_reason,
        i.primary_contact_name, i.primary_contact_email,
        i.website, i.country, i.regulator, i.modules,
        i.created_at, i.updated_at,
        COALESCE(
          (SELECT COUNT(*) FROM institution.member m WHERE m.institution_id = i.id AND m.status = 'active'),
          0
        ) AS member_count
      FROM institution.institution i
      ORDER BY i.created_at DESC
    ) i
  );
END;
$$;

--
-- Name: get_my_group(); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.get_my_group() RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'portal_admin', 'institution', 'pg_temp'
    AS $$
DECLARE v_group portal_admin.user_groups%ROWTYPE;
BEGIN
  SELECT g.* INTO v_group FROM portal_admin.user_groups g
    JOIN portal_admin.admin_users u ON u.group_id = g.id
   WHERE u.auth_user_id = auth.uid() AND u.status = 'active' LIMIT 1;
  IF FOUND THEN RETURN row_to_json(v_group)::jsonb; END IF;

  SELECT g.* INTO v_group FROM portal_admin.user_groups g
    JOIN institution.member m ON m.group_id = g.id
   WHERE m.auth_user_id = auth.uid() LIMIT 1;
  IF FOUND THEN RETURN row_to_json(v_group)::jsonb; END IF;
  RETURN NULL;
END;
$$;

--
-- Name: get_user_display_name(uuid); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.get_user_display_name(p_auth_user_id uuid) RETURNS text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'portal_admin', 'pg_temp'
    AS $$
  SELECT COALESCE(display_name, email) FROM portal_admin.admin_users WHERE auth_user_id = p_auth_user_id LIMIT 1
$$;

--
-- Name: get_user_groups(); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.get_user_groups() RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
    AS $$
BEGIN
  RETURN (
    SELECT jsonb_agg(
      jsonb_build_object(
        'id', g.id, 'slug', g.slug, 'label', g.label, 'description', g.description,
        'user_type', g.user_type, 'module_permissions', g.module_permissions,
        'is_system', g.is_system,
        'member_count', (
          SELECT COUNT(*) FROM portal_admin.admin_users u
          WHERE u.group_id = g.id AND u.status != 'deactivated'
        ) + (
          SELECT COUNT(*) FROM institution.member m
          WHERE m.group_id = g.id AND m.active = TRUE
        ),
        'created_by', g.created_by, 'created_at', g.created_at, 'updated_at', g.updated_at
      )
      ORDER BY g.user_type, g.is_system DESC, g.label
    )
    FROM portal_admin.user_groups g
  );
END;
$$;

--
-- Name: has_permission(text); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.has_permission(p_key text) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'portal_admin', 'pg_temp'
    AS $$
  SELECT EXISTS (
    SELECT 1
      FROM portal_admin.admin_users u
      JOIN portal_admin.admin_roles r
        ON r.id = COALESCE(u.custom_role_id, (SELECT r2.id FROM portal_admin.admin_roles r2 WHERE r2.slug = u.role_slug))
     WHERE u.auth_user_id = auth.uid()
       AND u.status = 'active'
       AND ('*' = ANY(r.permissions) OR p_key = ANY(r.permissions)))
$$;

--
-- Name: is_admin(); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.is_admin() RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'portal_admin', 'pg_temp'
    AS $$
  SELECT EXISTS (SELECT 1 FROM portal_admin.admin_users WHERE auth_user_id = auth.uid() AND status = 'active')
$$;

--
-- Name: my_permissions(); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.my_permissions() RETURNS text[]
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
    AS $$
  SELECT COALESCE(
    (SELECT permissions FROM portal_admin.admin_roles
     WHERE slug = portal_admin.my_role_slug() LIMIT 1),
    '{}'::TEXT[]
  )
$$;

--
-- Name: my_role_slug(); Type: FUNCTION; Schema: portal_admin; Owner: -
--

CREATE FUNCTION portal_admin.my_role_slug() RETURNS text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
    AS $$
  SELECT role_slug FROM portal_admin.admin_users
  WHERE auth_user_id = auth.uid() AND status = 'active'
  LIMIT 1
$$;

--
-- Name: detect_portal_user_type(uuid); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.detect_portal_user_type(p_auth_user_id uuid) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
    AS $$
DECLARE v_type TEXT;
BEGIN
  SELECT 'admin' INTO v_type
  FROM portal_admin.admin_users
  WHERE auth_user_id = p_auth_user_id AND status = 'active'
  LIMIT 1;
  IF FOUND THEN RETURN v_type; END IF;

  SELECT 'institution' INTO v_type
  FROM institution.member
  WHERE auth_user_id = p_auth_user_id AND active = TRUE
  LIMIT 1;
  IF FOUND THEN RETURN v_type; END IF;

  RETURN 'unknown';
END;
$$;

--
-- Name: get_admin_audit(integer, text, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.get_admin_audit(p_limit integer DEFAULT 100, p_outcome text DEFAULT NULL::text, p_category text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'portal_admin', 'public'
    AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM portal_admin.admin_users WHERE auth_user_id = auth.uid() AND status = 'active')
  THEN RAISE EXCEPTION 'Unauthorised'; END IF;
  RETURN (SELECT jsonb_agg(to_jsonb(e) ORDER BY e.created_at DESC)
    FROM (SELECT * FROM portal_admin.admin_audit_log
      WHERE (p_outcome IS NULL OR outcome = p_outcome::portal_admin.audit_outcome)
        AND (p_category IS NULL OR action_category ILIKE p_category || '%')
      ORDER BY created_at DESC LIMIT p_limit) e);
END; $$;

--
-- Name: get_admin_dual_control(text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.get_admin_dual_control(p_status text DEFAULT 'pending'::text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'portal_admin', 'public'
    AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM portal_admin.admin_users WHERE auth_user_id = auth.uid() AND status = 'active')
  THEN RAISE EXCEPTION 'Unauthorised'; END IF;
  RETURN (SELECT jsonb_agg(to_jsonb(a) ORDER BY a.initiated_at DESC)
    FROM portal_admin.admin_dual_control_actions a
    WHERE p_status = 'all' OR a.status = p_status::portal_admin.dual_control_status);
END; $$;

--
-- Name: get_admin_me(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.get_admin_me() RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'portal_admin', 'public'
    AS $$
DECLARE v_uid UUID; v_result JSONB;
BEGIN
  v_uid := auth.uid();
  SELECT to_jsonb(u) INTO v_result FROM portal_admin.admin_users u
  WHERE u.auth_user_id = v_uid AND u.status = 'active' LIMIT 1;
  RETURN v_result;
END; $$;

--
-- Name: get_admin_metrics(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.get_admin_metrics() RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'portal_admin', 'public'
    AS $$
DECLARE
  v_result JSONB;
BEGIN
  SELECT jsonb_build_object(
    'total_admins',    (SELECT COUNT(*) FROM portal_admin.admin_users),
    'active_admins',   (SELECT COUNT(*) FROM portal_admin.admin_users WHERE status = 'active'),
    'locked_accounts', (SELECT COUNT(*) FROM portal_admin.admin_users WHERE status = 'locked'),
    'active_sessions', (SELECT COUNT(*) FROM portal_admin.admin_sessions WHERE is_active = TRUE),
    'pending_dc',      (SELECT COUNT(*) FROM portal_admin.admin_dual_control_actions WHERE status = 'pending'),
    'recent_audit',    (
      SELECT jsonb_agg(jsonb_build_object('outcome', outcome))
      FROM (
        SELECT outcome FROM portal_admin.admin_audit_log
        ORDER BY created_at DESC LIMIT 100
      ) sub
    )
  ) INTO v_result;

  RETURN v_result;
END;
$$;

--
-- Name: get_admin_roles(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.get_admin_roles() RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'portal_admin', 'public'
    AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM portal_admin.admin_users WHERE auth_user_id = auth.uid() AND status = 'active')
  THEN RAISE EXCEPTION 'Unauthorised'; END IF;
  RETURN (SELECT jsonb_agg(to_jsonb(r) ORDER BY r.is_system DESC, r.slug) FROM portal_admin.admin_roles r);
END; $$;

--
-- Name: get_admin_sessions(boolean); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.get_admin_sessions(p_active_only boolean DEFAULT false) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'portal_admin', 'public'
    AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM portal_admin.admin_users WHERE auth_user_id = auth.uid() AND status = 'active')
  THEN RAISE EXCEPTION 'Unauthorised'; END IF;
  RETURN (SELECT jsonb_agg(jsonb_build_object('id',s.id,'admin_user_id',s.admin_user_id,
    'ip_address',s.ip_address,'user_agent',s.user_agent,'country',s.country,'city',s.city,
    'started_at',s.started_at,'last_active_at',s.last_active_at,'ended_at',s.ended_at,
    'end_reason',s.end_reason,'is_active',s.is_active,'admin_email',u.email,
    'admin_name',u.display_name,'admin_role',u.role_slug) ORDER BY s.last_active_at DESC)
    FROM portal_admin.admin_sessions s JOIN portal_admin.admin_users u ON u.id = s.admin_user_id
    WHERE NOT p_active_only OR s.is_active = TRUE LIMIT 200);
END; $$;

--
-- Name: get_admin_users(text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.get_admin_users(p_status text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'portal_admin', 'public'
    AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM portal_admin.admin_users WHERE auth_user_id = auth.uid() AND status = 'active')
  THEN RAISE EXCEPTION 'Unauthorised'; END IF;
  RETURN (SELECT jsonb_agg(to_jsonb(u) ORDER BY u.created_at DESC) FROM portal_admin.admin_users u
    WHERE p_status IS NULL OR u.status = p_status::portal_admin.admin_user_status);
END; $$;

--
-- Name: admin_audit_log; Type: TABLE; Schema: portal_admin; Owner: -
--

CREATE TABLE portal_admin.admin_audit_log (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    session_id uuid,
    actor_id uuid,
    actor_email text,
    actor_role text,
    actor_ip inet,
    action_category text NOT NULL,
    event_label text NOT NULL,
    resource_type text,
    resource_id uuid,
    resource_label text,
    dual_control_id uuid,
    state_before jsonb,
    state_after jsonb,
    outcome portal_admin.audit_outcome DEFAULT 'logged'::portal_admin.audit_outcome NOT NULL,
    outcome_note text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: admin_dual_control_actions; Type: TABLE; Schema: portal_admin; Owner: -
--

CREATE TABLE portal_admin.admin_dual_control_actions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    action_category text NOT NULL,
    action_label text NOT NULL,
    risk portal_admin.action_risk DEFAULT 'medium'::portal_admin.action_risk NOT NULL,
    maker_id uuid NOT NULL,
    maker_email text NOT NULL,
    maker_role text NOT NULL,
    maker_ip inet NOT NULL,
    resource_type text NOT NULL,
    resource_id uuid,
    resource_label text,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    payload_before jsonb,
    status portal_admin.dual_control_status DEFAULT 'pending'::portal_admin.dual_control_status NOT NULL,
    checker_id uuid,
    checker_email text,
    checker_role text,
    checker_note text,
    checker_ip inet,
    checked_at timestamp with time zone,
    initiated_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone DEFAULT (now() + '08:00:00'::interval) NOT NULL,
    executed_at timestamp with time zone,
    execution_error text,
    CONSTRAINT no_self_approval CHECK (((checker_id IS NULL) OR (checker_id <> maker_id)))
);

--
-- Name: admin_roles; Type: TABLE; Schema: portal_admin; Owner: -
--

CREATE TABLE portal_admin.admin_roles (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    slug text NOT NULL,
    label text NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    permissions text[] DEFAULT '{}'::text[] NOT NULL,
    is_system boolean DEFAULT false NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: admin_sessions; Type: TABLE; Schema: portal_admin; Owner: -
--

CREATE TABLE portal_admin.admin_sessions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    admin_user_id uuid NOT NULL,
    ip_address inet NOT NULL,
    user_agent text DEFAULT ''::text NOT NULL,
    country text,
    city text,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    last_active_at timestamp with time zone DEFAULT now() NOT NULL,
    ended_at timestamp with time zone,
    end_reason text,
    is_active boolean DEFAULT true NOT NULL,
    CONSTRAINT valid_end_reason CHECK (((end_reason = ANY (ARRAY['logout'::text, 'timeout'::text, 'forced'::text, 'expired'::text])) OR (end_reason IS NULL)))
);

--
-- Name: admin_users; Type: TABLE; Schema: portal_admin; Owner: -
--

CREATE TABLE portal_admin.admin_users (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    auth_user_id uuid NOT NULL,
    email text NOT NULL,
    display_name text NOT NULL,
    role_slug text DEFAULT 'support'::text NOT NULL,
    custom_role_id uuid,
    status portal_admin.admin_user_status DEFAULT 'pending_mfa'::portal_admin.admin_user_status NOT NULL,
    mfa_enabled boolean DEFAULT false NOT NULL,
    mfa_verified_at timestamp with time zone,
    last_login_at timestamp with time zone,
    last_login_ip inet,
    failed_login_count integer DEFAULT 0 NOT NULL,
    locked_at timestamp with time zone,
    locked_reason text,
    suspended_at timestamp with time zone,
    suspended_by uuid,
    suspension_reason text,
    password_changed_at timestamp with time zone,
    force_password_reset boolean DEFAULT true NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    group_id uuid,
    CONSTRAINT custom_role_requires_id CHECK (((role_slug <> 'custom'::text) OR (custom_role_id IS NOT NULL))),
    CONSTRAINT valid_role_slug CHECK ((role_slug = ANY (ARRAY['super_admin'::text, 'institution_mgr'::text, 'compliance'::text, 'support'::text, 'auditor'::text, 'custom'::text])))
);

--
-- Name: admin_audit_log admin_audit_log_pkey; Type: CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_audit_log
    ADD CONSTRAINT admin_audit_log_pkey PRIMARY KEY (id);

--
-- Name: admin_dual_control_actions admin_dual_control_actions_pkey; Type: CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_dual_control_actions
    ADD CONSTRAINT admin_dual_control_actions_pkey PRIMARY KEY (id);

--
-- Name: admin_roles admin_roles_pkey; Type: CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_roles
    ADD CONSTRAINT admin_roles_pkey PRIMARY KEY (id);

--
-- Name: admin_roles admin_roles_slug_key; Type: CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_roles
    ADD CONSTRAINT admin_roles_slug_key UNIQUE (slug);

--
-- Name: admin_sessions admin_sessions_pkey; Type: CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_sessions
    ADD CONSTRAINT admin_sessions_pkey PRIMARY KEY (id);

--
-- Name: admin_users admin_users_auth_user_id_key; Type: CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_users
    ADD CONSTRAINT admin_users_auth_user_id_key UNIQUE (auth_user_id);

--
-- Name: admin_users admin_users_email_key; Type: CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_users
    ADD CONSTRAINT admin_users_email_key UNIQUE (email);

--
-- Name: admin_users admin_users_pkey; Type: CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_users
    ADD CONSTRAINT admin_users_pkey PRIMARY KEY (id);

--
-- Name: doc_reviewed_by_fk_idx; Type: INDEX; Schema: institution; Owner: -
--

CREATE INDEX doc_reviewed_by_fk_idx ON institution.doc USING btree (reviewed_by);

--
-- Name: admin_audit_log_session_id_fk_idx; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX admin_audit_log_session_id_fk_idx ON portal_admin.admin_audit_log USING btree (session_id);

--
-- Name: admin_dual_control_actions_checker_id_fk_idx; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX admin_dual_control_actions_checker_id_fk_idx ON portal_admin.admin_dual_control_actions USING btree (checker_id);

--
-- Name: admin_users_custom_role_id_fk_idx; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX admin_users_custom_role_id_fk_idx ON portal_admin.admin_users USING btree (custom_role_id);

--
-- Name: admin_users_suspended_by_fk_idx; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX admin_users_suspended_by_fk_idx ON portal_admin.admin_users USING btree (suspended_by);

--
-- Name: idx_admin_sessions_active; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_admin_sessions_active ON portal_admin.admin_sessions USING btree (is_active) WHERE (is_active = true);

--
-- Name: idx_admin_sessions_started; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_admin_sessions_started ON portal_admin.admin_sessions USING btree (started_at DESC);

--
-- Name: idx_admin_sessions_user; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_admin_sessions_user ON portal_admin.admin_sessions USING btree (admin_user_id);

--
-- Name: idx_admin_users_group; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_admin_users_group ON portal_admin.admin_users USING btree (group_id);

--
-- Name: idx_admin_users_status; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_admin_users_status ON portal_admin.admin_users USING btree (status);

--
-- Name: idx_audit_actor; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_audit_actor ON portal_admin.admin_audit_log USING btree (actor_id);

--
-- Name: idx_audit_category; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_audit_category ON portal_admin.admin_audit_log USING btree (action_category);

--
-- Name: idx_audit_created; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_audit_created ON portal_admin.admin_audit_log USING btree (created_at DESC);

--
-- Name: idx_audit_dc; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_audit_dc ON portal_admin.admin_audit_log USING btree (dual_control_id) WHERE (dual_control_id IS NOT NULL);

--
-- Name: idx_audit_outcome; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_audit_outcome ON portal_admin.admin_audit_log USING btree (outcome);

--
-- Name: idx_dc_category; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_dc_category ON portal_admin.admin_dual_control_actions USING btree (action_category);

--
-- Name: idx_dc_expires; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_dc_expires ON portal_admin.admin_dual_control_actions USING btree (expires_at) WHERE (status = 'pending'::portal_admin.dual_control_status);

--
-- Name: idx_dc_maker; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_dc_maker ON portal_admin.admin_dual_control_actions USING btree (maker_id);

--
-- Name: idx_dc_status; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE INDEX idx_dc_status ON portal_admin.admin_dual_control_actions USING btree (status);

--
-- Name: uq_dual_control_pending_resource; Type: INDEX; Schema: portal_admin; Owner: -
--

CREATE UNIQUE INDEX uq_dual_control_pending_resource ON portal_admin.admin_dual_control_actions USING btree (action_category, resource_id) WHERE (status = 'pending'::portal_admin.dual_control_status);

--
-- Name: admin_audit_log audit_log_no_delete; Type: RULE; Schema: portal_admin; Owner: -
--

CREATE RULE audit_log_no_delete AS
    ON DELETE TO portal_admin.admin_audit_log DO INSTEAD NOTHING;

--
-- Name: admin_audit_log audit_log_no_update; Type: RULE; Schema: portal_admin; Owner: -
--

CREATE RULE audit_log_no_update AS
    ON UPDATE TO portal_admin.admin_audit_log DO INSTEAD NOTHING;

--
-- Name: admin_users admin_users_failed_login_lock; Type: TRIGGER; Schema: portal_admin; Owner: -
--

CREATE TRIGGER admin_users_failed_login_lock BEFORE UPDATE OF failed_login_count ON portal_admin.admin_users FOR EACH ROW EXECUTE FUNCTION portal_admin.check_failed_logins();

--
-- Name: admin_users admin_users_updated_at; Type: TRIGGER; Schema: portal_admin; Owner: -
--

CREATE TRIGGER admin_users_updated_at BEFORE UPDATE ON portal_admin.admin_users FOR EACH ROW EXECUTE FUNCTION portal_admin.set_updated_at();

--
-- Name: doc doc_reviewed_by_fkey; Type: FK CONSTRAINT; Schema: institution; Owner: -
--

ALTER TABLE ONLY institution.doc
    ADD CONSTRAINT doc_reviewed_by_fkey FOREIGN KEY (reviewed_by) REFERENCES portal_admin.admin_users(id) ON DELETE SET NULL;

--
-- Name: admin_audit_log admin_audit_log_dual_control_id_fkey; Type: FK CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_audit_log
    ADD CONSTRAINT admin_audit_log_dual_control_id_fkey FOREIGN KEY (dual_control_id) REFERENCES portal_admin.admin_dual_control_actions(id);

--
-- Name: admin_audit_log admin_audit_log_session_id_fkey; Type: FK CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_audit_log
    ADD CONSTRAINT admin_audit_log_session_id_fkey FOREIGN KEY (session_id) REFERENCES portal_admin.admin_sessions(id);

--
-- Name: admin_dual_control_actions admin_dual_control_actions_checker_id_fkey; Type: FK CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_dual_control_actions
    ADD CONSTRAINT admin_dual_control_actions_checker_id_fkey FOREIGN KEY (checker_id) REFERENCES portal_admin.admin_users(id);

--
-- Name: admin_dual_control_actions admin_dual_control_actions_maker_id_fkey; Type: FK CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_dual_control_actions
    ADD CONSTRAINT admin_dual_control_actions_maker_id_fkey FOREIGN KEY (maker_id) REFERENCES portal_admin.admin_users(id);

--
-- Name: admin_sessions admin_sessions_admin_user_id_fkey; Type: FK CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_sessions
    ADD CONSTRAINT admin_sessions_admin_user_id_fkey FOREIGN KEY (admin_user_id) REFERENCES portal_admin.admin_users(id) ON DELETE CASCADE;

--
-- Name: admin_users admin_users_custom_role_id_fkey; Type: FK CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_users
    ADD CONSTRAINT admin_users_custom_role_id_fkey FOREIGN KEY (custom_role_id) REFERENCES portal_admin.admin_roles(id);

--
-- Name: admin_users admin_users_group_id_fkey; Type: FK CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_users
    ADD CONSTRAINT admin_users_group_id_fkey FOREIGN KEY (group_id) REFERENCES portal_admin.user_groups(id);

--
-- Name: admin_users admin_users_suspended_by_fkey; Type: FK CONSTRAINT; Schema: portal_admin; Owner: -
--

ALTER TABLE ONLY portal_admin.admin_users
    ADD CONSTRAINT admin_users_suspended_by_fkey FOREIGN KEY (suspended_by) REFERENCES portal_admin.admin_users(id);

--
-- Name: event audit_admin_select; Type: POLICY; Schema: audit; Owner: -
--

CREATE POLICY audit_admin_select ON audit.event FOR SELECT TO authenticated USING (portal_admin.is_admin());

--
-- Name: event audit_insert; Type: POLICY; Schema: audit; Owner: -
--

CREATE POLICY audit_insert ON audit.event FOR INSERT TO authenticated WITH CHECK (((( SELECT auth.role() AS role) = 'service_role'::text) OR portal_admin.is_admin() OR (institution_id = ( SELECT ctx.institution_id
   FROM institution.current_member_ctx() ctx(member_id, institution_id, is_admin, member_role, modules)))));

--
-- Name: action governance_platform_select; Type: POLICY; Schema: governance; Owner: -
--

CREATE POLICY governance_platform_select ON governance.action FOR SELECT TO authenticated USING (((scope = 'platform'::text) AND portal_admin.is_admin()));

--
-- Name: action governance_platform_update; Type: POLICY; Schema: governance; Owner: -
--

CREATE POLICY governance_platform_update ON governance.action FOR UPDATE TO authenticated USING (((scope = 'platform'::text) AND portal_admin.has_permission('dual_control:approve'::text)));

--
-- Name: admin_audit_log; Type: ROW SECURITY; Schema: portal_admin; Owner: -
--

ALTER TABLE portal_admin.admin_audit_log ENABLE ROW LEVEL SECURITY;

--
-- Name: admin_dual_control_actions; Type: ROW SECURITY; Schema: portal_admin; Owner: -
--

ALTER TABLE portal_admin.admin_dual_control_actions ENABLE ROW LEVEL SECURITY;

--
-- Name: admin_roles; Type: ROW SECURITY; Schema: portal_admin; Owner: -
--

ALTER TABLE portal_admin.admin_roles ENABLE ROW LEVEL SECURITY;

--
-- Name: admin_roles admin_roles_select; Type: POLICY; Schema: portal_admin; Owner: -
--

CREATE POLICY admin_roles_select ON portal_admin.admin_roles FOR SELECT TO authenticated USING (portal_admin.is_admin());

--
-- Name: admin_roles admin_roles_write; Type: POLICY; Schema: portal_admin; Owner: -
--

CREATE POLICY admin_roles_write ON portal_admin.admin_roles TO authenticated USING ((( SELECT auth.role() AS role) = 'service_role'::text));

--
-- Name: admin_sessions; Type: ROW SECURITY; Schema: portal_admin; Owner: -
--

ALTER TABLE portal_admin.admin_sessions ENABLE ROW LEVEL SECURITY;

--
-- Name: admin_sessions admin_sessions_select; Type: POLICY; Schema: portal_admin; Owner: -
--

CREATE POLICY admin_sessions_select ON portal_admin.admin_sessions FOR SELECT TO authenticated USING (portal_admin.is_admin());

--
-- Name: admin_sessions admin_sessions_write; Type: POLICY; Schema: portal_admin; Owner: -
--

CREATE POLICY admin_sessions_write ON portal_admin.admin_sessions TO authenticated USING ((portal_admin.is_admin() OR (( SELECT auth.role() AS role) = 'service_role'::text)));

--
-- Name: admin_users; Type: ROW SECURITY; Schema: portal_admin; Owner: -
--

ALTER TABLE portal_admin.admin_users ENABLE ROW LEVEL SECURITY;

--
-- Name: admin_users admin_users_self_select; Type: POLICY; Schema: portal_admin; Owner: -
--

CREATE POLICY admin_users_self_select ON portal_admin.admin_users FOR SELECT TO authenticated USING ((auth_user_id = ( SELECT auth.uid() AS uid)));

--
-- Name: admin_users admin_users_update; Type: POLICY; Schema: portal_admin; Owner: -
--

CREATE POLICY admin_users_update ON portal_admin.admin_users FOR UPDATE TO authenticated USING ((( SELECT auth.role() AS role) = 'service_role'::text));

--
-- Name: admin_audit_log audit_select; Type: POLICY; Schema: portal_admin; Owner: -
--

CREATE POLICY audit_select ON portal_admin.admin_audit_log FOR SELECT TO authenticated USING (portal_admin.has_permission('audit:view'::text));

--
-- Name: admin_dual_control_actions dc_select; Type: POLICY; Schema: portal_admin; Owner: -
--

CREATE POLICY dc_select ON portal_admin.admin_dual_control_actions FOR SELECT TO authenticated USING (portal_admin.is_admin());

--
-- Name: admin_dual_control_actions dc_write; Type: POLICY; Schema: portal_admin; Owner: -
--

CREATE POLICY dc_write ON portal_admin.admin_dual_control_actions TO authenticated USING ((( SELECT auth.role() AS role) = 'service_role'::text));

--
-- Name: FUNCTION _execute_dual_control_action(p_action_id uuid); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin._execute_dual_control_action(p_action_id uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin._execute_dual_control_action(p_action_id uuid) TO service_role;

--
-- Name: FUNCTION admin_approve_dual_control(p_action_id uuid, p_note text); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.admin_approve_dual_control(p_action_id uuid, p_note text) FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.admin_approve_dual_control(p_action_id uuid, p_note text) TO authenticated;
GRANT ALL ON FUNCTION portal_admin.admin_approve_dual_control(p_action_id uuid, p_note text) TO service_role;

--
-- Name: FUNCTION admin_reject_dual_control(p_action_id uuid, p_note text); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.admin_reject_dual_control(p_action_id uuid, p_note text) FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.admin_reject_dual_control(p_action_id uuid, p_note text) TO authenticated;
GRANT ALL ON FUNCTION portal_admin.admin_reject_dual_control(p_action_id uuid, p_note text) TO service_role;

--
-- Name: FUNCTION admin_submit_dual_control(action_category text, action_label text, risk text, resource_type text, resource_id uuid, resource_label text, payload jsonb, payload_before jsonb); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.admin_submit_dual_control(action_category text, action_label text, risk text, resource_type text, resource_id uuid, resource_label text, payload jsonb, payload_before jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.admin_submit_dual_control(action_category text, action_label text, risk text, resource_type text, resource_id uuid, resource_label text, payload jsonb, payload_before jsonb) TO service_role;

--
-- Name: FUNCTION check_failed_logins(); Type: ACL; Schema: portal_admin; Owner: -
--

GRANT ALL ON FUNCTION portal_admin.check_failed_logins() TO authenticated;
GRANT ALL ON FUNCTION portal_admin.check_failed_logins() TO service_role;

--
-- Name: FUNCTION expire_dual_control_actions(); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.expire_dual_control_actions() FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.expire_dual_control_actions() TO service_role;

--
-- Name: FUNCTION get_institutions(); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.get_institutions() FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.get_institutions() TO service_role;

--
-- Name: FUNCTION get_my_group(); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.get_my_group() FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.get_my_group() TO authenticated;
GRANT ALL ON FUNCTION portal_admin.get_my_group() TO service_role;

--
-- Name: FUNCTION get_user_display_name(p_auth_user_id uuid); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.get_user_display_name(p_auth_user_id uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.get_user_display_name(p_auth_user_id uuid) TO authenticated;
GRANT ALL ON FUNCTION portal_admin.get_user_display_name(p_auth_user_id uuid) TO service_role;

--
-- Name: FUNCTION get_user_groups(); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.get_user_groups() FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.get_user_groups() TO authenticated;
GRANT ALL ON FUNCTION portal_admin.get_user_groups() TO service_role;

--
-- Name: FUNCTION has_permission(p_key text); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.has_permission(p_key text) FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.has_permission(p_key text) TO authenticated;
GRANT ALL ON FUNCTION portal_admin.has_permission(p_key text) TO service_role;

--
-- Name: FUNCTION is_admin(); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.is_admin() FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.is_admin() TO authenticated;
GRANT ALL ON FUNCTION portal_admin.is_admin() TO service_role;

--
-- Name: FUNCTION my_permissions(); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.my_permissions() FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.my_permissions() TO service_role;

--
-- Name: FUNCTION my_role_slug(); Type: ACL; Schema: portal_admin; Owner: -
--

REVOKE ALL ON FUNCTION portal_admin.my_role_slug() FROM PUBLIC;
GRANT ALL ON FUNCTION portal_admin.my_role_slug() TO service_role;

--
-- Name: FUNCTION detect_portal_user_type(p_auth_user_id uuid); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.detect_portal_user_type(p_auth_user_id uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION public.detect_portal_user_type(p_auth_user_id uuid) TO service_role;

--
-- Name: FUNCTION get_admin_audit(p_limit integer, p_outcome text, p_category text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.get_admin_audit(p_limit integer, p_outcome text, p_category text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.get_admin_audit(p_limit integer, p_outcome text, p_category text) TO service_role;

--
-- Name: FUNCTION get_admin_dual_control(p_status text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.get_admin_dual_control(p_status text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.get_admin_dual_control(p_status text) TO service_role;

--
-- Name: FUNCTION get_admin_me(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.get_admin_me() FROM PUBLIC;
GRANT ALL ON FUNCTION public.get_admin_me() TO service_role;

--
-- Name: FUNCTION get_admin_metrics(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.get_admin_metrics() FROM PUBLIC;
GRANT ALL ON FUNCTION public.get_admin_metrics() TO service_role;

--
-- Name: FUNCTION get_admin_roles(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.get_admin_roles() FROM PUBLIC;
GRANT ALL ON FUNCTION public.get_admin_roles() TO service_role;

--
-- Name: FUNCTION get_admin_sessions(p_active_only boolean); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.get_admin_sessions(p_active_only boolean) FROM PUBLIC;
GRANT ALL ON FUNCTION public.get_admin_sessions(p_active_only boolean) TO service_role;

--
-- Name: FUNCTION get_admin_users(p_status text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.get_admin_users(p_status text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.get_admin_users(p_status text) TO service_role;

--
-- Name: TABLE admin_audit_log; Type: ACL; Schema: portal_admin; Owner: -
--

GRANT SELECT ON TABLE portal_admin.admin_audit_log TO authenticated;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE portal_admin.admin_audit_log TO service_role;

--
-- Name: TABLE admin_dual_control_actions; Type: ACL; Schema: portal_admin; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE portal_admin.admin_dual_control_actions TO authenticated;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE portal_admin.admin_dual_control_actions TO service_role;

--
-- Name: TABLE admin_roles; Type: ACL; Schema: portal_admin; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE portal_admin.admin_roles TO authenticated;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE portal_admin.admin_roles TO service_role;

--
-- Name: TABLE admin_sessions; Type: ACL; Schema: portal_admin; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE portal_admin.admin_sessions TO authenticated;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE portal_admin.admin_sessions TO service_role;

--
-- Name: TABLE admin_users; Type: ACL; Schema: portal_admin; Owner: -
--

GRANT SELECT ON TABLE portal_admin.admin_users TO authenticated;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE portal_admin.admin_users TO service_role;


-- The 5 seed roles (live data on 2026-12-04).
INSERT INTO portal_admin.admin_roles (id, slug, label, description, permissions, is_system, created_at, created_by, updated_at) VALUES
  ('d3feaf28-b929-4684-a404-32f4b1ccd69b', 'auditor', 'Auditor', 'Audit log read-only access', ARRAY['audit:view', 'audit:export', 'dual_control:view', 'sessions:view']::text[], true, '2026-06-10 09:17:59.036593+00', '00000000-0000-0000-0000-000000000000', '2026-06-10 09:17:59.036593+00'),
  ('4f88e9a9-5dfd-4f2d-8bfa-9ae9335cdd42', 'compliance', 'Compliance Officer', 'Read-only compliance and audit access', ARRAY['institutions:view', 'audit:view', 'audit:export', 'dual_control:view', 'sessions:view']::text[], true, '2026-06-10 09:17:59.036593+00', '00000000-0000-0000-0000-000000000000', '2026-06-10 09:17:59.036593+00'),
  ('a1beacdb-4eae-4d7d-9047-1ad99ae232e3', 'institution_mgr', 'Institution Manager', 'Manage institutions and approve applications', ARRAY['institutions:view', 'institutions:approve', 'institutions:suspend', 'institutions:modules', 'audit:view', 'dual_control:approve', 'dual_control:view']::text[], true, '2026-06-10 09:17:59.036593+00', '00000000-0000-0000-0000-000000000000', '2026-06-10 09:17:59.036593+00'),
  ('252d5d12-f17d-42b9-8537-a76e0bd41f54', 'super_admin', 'Super Admin', 'Full system access', ARRAY['*']::text[], true, '2026-06-10 09:17:59.036593+00', '00000000-0000-0000-0000-000000000000', '2026-06-10 09:17:59.036593+00'),
  ('0e1d4978-7126-479d-bfe4-d640eca8fee8', 'support', 'Support', 'User support — unlock/reset only', ARRAY['users:view', 'users:unlock', 'users:reset_password', 'users:force_logout', 'institutions:view', 'audit:view', 'dual_control:view']::text[], true, '2026-06-10 09:17:59.036593+00', '00000000-0000-0000-0000-000000000000', '2026-06-10 09:17:59.036593+00');

-- COMMENTs added after the baseline by db/077.
COMMENT ON COLUMN portal_admin.admin_users.auth_user_id         IS 'Retiring: portal admin lives in the Neon admin DB. No FK added.';
COMMENT ON COLUMN portal_admin.admin_audit_log.actor_id         IS 'Retiring: portal admin lives in the Neon admin DB. No FK added.';
COMMENT ON COLUMN portal_admin.admin_audit_log.resource_id      IS 'Retiring: portal admin lives in the Neon admin DB. No FK added.';
COMMENT ON COLUMN portal_admin.admin_dual_control_actions.resource_id IS 'Retiring: portal admin lives in the Neon admin DB. No FK added.';

-- Grants as they stood after the baseline (a later lockdown revoked authenticated).
REVOKE ALL ON FUNCTION public.detect_portal_user_type(uuid) FROM authenticated;
REVOKE ALL ON FUNCTION public.get_admin_audit(integer, text, text) FROM authenticated;
REVOKE ALL ON FUNCTION public.get_admin_dual_control(text) FROM authenticated;
REVOKE ALL ON FUNCTION public.get_admin_me() FROM authenticated;
REVOKE ALL ON FUNCTION public.get_admin_metrics() FROM authenticated;
REVOKE ALL ON FUNCTION public.get_admin_roles() FROM authenticated;
REVOKE ALL ON FUNCTION public.get_admin_sessions(boolean) FROM authenticated;
REVOKE ALL ON FUNCTION public.get_admin_users(text) FROM authenticated;
