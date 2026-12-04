-- =============================================================================
-- 093 — Move the last live objects out of portal_admin (phase B3, step 1).
--
-- After db/092 the portal_admin schema holds only things that belong elsewhere:
--   * user_groups (8 rows): the Ficium-defined groups a bank member can be in
--     (institution_admin, bank_officer, ...). Banks' own groups live in
--     institution."group". Moved to institution and renamed system_group, so
--     the two read side by side: institution.system_group / institution."group".
--   * commission_event (0 rows): one fee per booked deal, written by
--     marketplace.record_loan_booking / advance_pipeline_stage and read by
--     billing.commission_adjustment. It is billing's: moved to billing.
--   * set_updated_at(): identical to institution.set_updated_at(); its two
--     triggers are repointed and it is dropped.
--   * update_group_modules(): nothing calls it (any repo, any function). Dropped.
--
-- ALTER TABLE ... SET SCHEMA keeps each table's rows, OID, indexes,
-- constraints, foreign keys (both directions), RLS policies and grants.
-- Functions name tables in their bodies, so the 8 that did are recreated
-- here with only that name changed, and their search_path no longer lists
-- portal_admin (bodies were already fully qualified; advance_pipeline_stage
-- also loses 'admin', a schema dropped in db/073).
--
-- Tightened while moving:
--   * system_group: authenticated loses INSERT/UPDATE/DELETE and the
--     groups_write policy goes (it required auth.role() = 'service_role',
--     which an authenticated session never is: writes were impossible
--     anyway). Banks read it (groups_select); Ficium changes it by migration.
--
-- Zero downtime: portal_admin.user_groups and portal_admin.commission_event
-- stay for now as read-only security_invoker views over the moved tables, so
-- the portal-api build running during the switch keeps working. db/094 drops
-- them and the schema after the portal-api change that uses the new names is
-- deployed.
-- Rollback: db/rollback/093_rollback.sql.
-- =============================================================================

-- 1. Tables.
ALTER TABLE portal_admin.user_groups SET SCHEMA institution;
ALTER TABLE institution.user_groups RENAME TO system_group;
ALTER INDEX institution.user_groups_pkey RENAME TO system_group_pkey;
ALTER INDEX institution.user_groups_slug_key RENAME TO system_group_slug_key;
ALTER INDEX institution.idx_user_groups_user_type RENAME TO idx_system_group_user_type;
ALTER TABLE institution.system_group
  RENAME CONSTRAINT user_groups_user_type_check TO system_group_user_type_check;
COMMENT ON TABLE institution.system_group IS
  'Ficium-defined groups a bank member can belong to (member.group_id): slug, label, module_permissions. A bank''s own groups are institution."group" (member.custom_group_id), which take precedence. Changed by migration only (db/093; was portal_admin.user_groups).';
DROP POLICY groups_write ON institution.system_group;
REVOKE INSERT, UPDATE, DELETE ON institution.system_group FROM authenticated;

ALTER TABLE portal_admin.commission_event SET SCHEMA billing;
COMMENT ON TABLE billing.commission_event IS
  'Ficium''s fee for one booked deal (one row per pipeline): computed by billing.compute_fee at booking, clawed back through billing.commission_adjustment (db/072). Moved from portal_admin (db/093).';
COMMENT ON COLUMN billing.commission_event.request_id IS
  'The borrower request. No FK declared (reviewed in db/077).';
COMMENT ON COLUMN billing.commission_event.institution_id IS
  'The bank charged. No FK declared (reviewed in db/077).';

-- 2. updated_at triggers: one shared function.
DROP TRIGGER user_groups_updated_at ON institution.system_group;
CREATE TRIGGER system_group_updated_at BEFORE UPDATE ON institution.system_group
  FOR EACH ROW EXECUTE FUNCTION institution.set_updated_at();
DROP TRIGGER inst_groups_updated_at ON institution."group";
CREATE TRIGGER inst_groups_updated_at BEFORE UPDATE ON institution."group"
  FOR EACH ROW EXECUTE FUNCTION institution.set_updated_at();
DROP FUNCTION portal_admin.set_updated_at();
DROP FUNCTION portal_admin.update_group_modules(uuid, text[]);

-- 3. Functions that named the moved tables (bodies otherwise unchanged).
CREATE OR REPLACE FUNCTION institution.assign_default_member_group()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
BEGIN
  IF NEW.group_id IS NULL THEN
    IF NEW.is_primary_admin THEN
      SELECT id INTO NEW.group_id FROM institution.system_group WHERE slug = 'institution_admin' LIMIT 1;
    ELSE
      SELECT id INTO NEW.group_id FROM institution.system_group WHERE slug = 'bank_officer' LIMIT 1;
    END IF;
  END IF;
  RETURN NEW;
END;
$function$;

CREATE OR REPLACE FUNCTION institution.current_member_ctx()
 RETURNS TABLE(member_id uuid, institution_id uuid, is_admin boolean, member_role text, modules text[])
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT m.id, m.institution_id,
         (m.is_primary_admin OR COALESCE(pg.slug, '') = 'institution_admin') AS is_admin,
         COALESCE(m.member_role, 'maker') AS member_role,
         COALESCE(cg.module_permissions, pg.module_permissions, '{}'::TEXT[]) AS modules
    FROM institution.member m
    LEFT JOIN institution."group"        cg ON cg.id = m.custom_group_id
    LEFT JOIN institution.system_group  pg ON pg.id = m.group_id
   WHERE m.auth_user_id = auth.uid() AND m.active = true
   LIMIT 1;
$function$;

CREATE OR REPLACE FUNCTION institution.current_member_ctx_v2()
 RETURNS TABLE(member_id uuid, institution_id uuid, is_admin boolean, member_role text, modules text[], products uuid[])
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT m.id, m.institution_id,
         (m.is_primary_admin OR COALESCE(pg.slug, '') = 'institution_admin') AS is_admin,
         COALESCE(m.member_role, 'maker') AS member_role,
         COALESCE(cg.module_permissions, pg.module_permissions, '{}'::TEXT[]) AS modules,
         cg.product_scope AS products   -- NULL = unrestricted (all licensed products)
    FROM institution.member m
    LEFT JOIN institution."group"        cg ON cg.id = m.custom_group_id
    LEFT JOIN institution.system_group  pg ON pg.id = m.group_id
   WHERE m.auth_user_id = auth.uid() AND m.active = true
   LIMIT 1;
$function$;

CREATE OR REPLACE FUNCTION institution.get_my_modules()
 RETURNS text[]
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT COALESCE(
    (SELECT g.module_permissions
       FROM institution.member im
       JOIN institution."group" g ON g.id = im.custom_group_id
      WHERE im.auth_user_id = auth.uid()),
    (SELECT ug.module_permissions
       FROM institution.member im
       JOIN institution.system_group ug ON ug.id = im.group_id
      WHERE im.auth_user_id = auth.uid()),
    '{}'::TEXT[]
  );
$function$;

CREATE OR REPLACE FUNCTION institution.get_my_products()
 RETURNS uuid[]
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT
    (SELECT g.product_scope
       FROM institution.member im
       JOIN institution."group" g ON g.id = im.custom_group_id
      WHERE im.auth_user_id = auth.uid());
$function$;

CREATE OR REPLACE FUNCTION marketplace.advance_pipeline_stage(p_pipeline_id uuid, p_stage_inst_id uuid, p_actor_id uuid, p_notes text DEFAULT NULL::text, p_is_approval boolean DEFAULT false)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'marketplace', 'institution', 'public'
AS $function$
DECLARE
  v_pipeline  record;
  v_stage     record;
  v_def       record;
  v_next_id   uuid;
  v_result    jsonb;
BEGIN
  SELECT * INTO v_pipeline FROM marketplace.loan_pipeline WHERE id = p_pipeline_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'Pipeline % not found', p_pipeline_id; END IF;
  IF v_pipeline.status <> 'active' THEN
    RAISE EXCEPTION 'Pipeline % is not active (status: %)', p_pipeline_id, v_pipeline.status;
  END IF;

  SELECT si.*, sd.requires_maker_checker, sd.stage_key, sd.sla_hours, sd.label
  INTO v_stage
  FROM marketplace.pipeline_stage_instance si
  JOIN institution.pipeline_stage_def       sd ON sd.id = si.stage_def_id
  WHERE si.id = p_stage_inst_id AND si.pipeline_id = p_pipeline_id;

  IF NOT FOUND THEN RAISE EXCEPTION 'Stage instance % not found', p_stage_inst_id; END IF;

  -- ── Maker-checker path ────────────────────────────────────────────────────
  IF v_stage.requires_maker_checker THEN
    IF NOT p_is_approval THEN
      -- Maker submits for approval
      IF v_stage.status NOT IN ('active', 'awaiting_approval') THEN
        RAISE EXCEPTION 'Stage is % — cannot submit', v_stage.status;
      END IF;
      UPDATE marketplace.pipeline_stage_instance
      SET    status       = 'awaiting_approval',
             submitted_by = p_actor_id,
             submitted_at = now(),
             notes        = COALESCE(p_notes, notes),
             updated_at   = now()
      WHERE  id = p_stage_inst_id;

      RETURN jsonb_build_object('status', 'awaiting_approval', 'stage_id', p_stage_inst_id);
    ELSE
      -- Checker approves
      IF v_stage.status <> 'awaiting_approval' THEN
        RAISE EXCEPTION 'Stage must be awaiting_approval to approve (is: %)', v_stage.status;
      END IF;
      IF v_stage.submitted_by = p_actor_id THEN
        RAISE EXCEPTION 'Maker and checker cannot be the same person';
      END IF;
      UPDATE marketplace.pipeline_stage_instance
      SET    status      = 'completed',
             approved_by = p_actor_id,
             approved_at = now(),
             completed_at= now(),
             updated_at  = now()
      WHERE  id = p_stage_inst_id;
    END IF;

  ELSE
    -- ── Standard (no maker-checker) ────────────────────────────────────────
    IF v_stage.status <> 'active' THEN
      RAISE EXCEPTION 'Stage is % — cannot advance', v_stage.status;
    END IF;
    UPDATE marketplace.pipeline_stage_instance
    SET    status        = 'completed',
           submitted_by  = p_actor_id,
           submitted_at  = now(),
           completed_at  = now(),
           notes         = COALESCE(p_notes, notes),
           updated_at    = now()
    WHERE  id = p_stage_inst_id;
  END IF;

  -- ── Activate the next stage (or complete the pipeline) ────────────────────
  SELECT id INTO v_next_id
  FROM marketplace.pipeline_stage_instance
  WHERE pipeline_id = p_pipeline_id
    AND position    = v_stage.position + 1
    AND status      = 'pending';

  IF v_next_id IS NOT NULL THEN
    UPDATE marketplace.pipeline_stage_instance
    SET    status     = 'active',
           started_at = now(),
           updated_at = now()
    WHERE  id = v_next_id;

    UPDATE marketplace.loan_pipeline
    SET    current_stage_id = v_next_id, updated_at = now()
    WHERE  id = p_pipeline_id;

    v_result := jsonb_build_object('status', 'advanced', 'next_stage_id', v_next_id);
  ELSE
    -- All stages done — pipeline complete
    UPDATE marketplace.loan_pipeline
    SET    status       = 'completed',
           completed_at = now(),
           updated_at   = now()
    WHERE  id = p_pipeline_id;

    -- Fire commission event if disbursement stage
    IF v_stage.stage_key = 'disbursement' THEN
      INSERT INTO billing.commission_event (
        pipeline_id, request_id, institution_id, deal_amount
      )
      SELECT p_pipeline_id, v_pipeline.request_id,
             v_pipeline.institution_id, v_pipeline.deal_amount
      FROM marketplace.loan_pipeline WHERE id = p_pipeline_id
      ON CONFLICT (pipeline_id) DO NOTHING;
    END IF;

    v_result := jsonb_build_object('status', 'completed', 'pipeline_id', p_pipeline_id);
  END IF;

  RETURN v_result;
END;
$function$;

CREATE OR REPLACE FUNCTION marketplace.record_loan_booking(p_pipeline_id uuid, p_institution_id uuid, p_core_reference text, p_booked_on date, p_disbursed_amount numeric, p_disbursed_on date, p_notes text, p_source text, p_actor_id uuid, p_api_key_id uuid, p_correction boolean DEFAULT false, p_monthly_amount numeric DEFAULT NULL::numeric, p_term_months integer DEFAULT NULL::integer)
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path TO 'marketplace', 'pg_temp'
AS $function$
declare
    v_deal     marketplace.loan_pipeline%rowtype;
    v_prev     marketplace.loan_booking%rowtype;
    v_row      marketplace.loan_booking%rowtype;
    v_ref      text := btrim(p_core_reference);
    v_today    date := (now() at time zone 'Indian/Mauritius')::date;
    v_comm     text;
    v_product  text;
    v_currency text;
    v_rule     billing.commission_rule;
    v_calc     jsonb;
begin
    select * into v_deal from marketplace.loan_pipeline
     where id = p_pipeline_id and institution_id = p_institution_id
     for update;
    if not found then raise exception 'BOOKING_DEAL_NOT_FOUND'; end if;
    if v_deal.status <> 'completed' then raise exception 'BOOKING_DEAL_NOT_COMPLETE'; end if;

    if v_ref is null or v_ref = '' or char_length(v_ref) > 64 then
        raise exception 'BOOKING_REFERENCE_INVALID';
    end if;
    if p_disbursed_amount is null or p_disbursed_amount <= 0 then
        raise exception 'BOOKING_AMOUNT_INVALID';
    end if;
    if v_deal.deal_amount is not null and p_disbursed_amount > v_deal.deal_amount then
        raise exception 'BOOKING_AMOUNT_EXCEEDS_DEAL';
    end if;
    if p_monthly_amount is not null and (p_monthly_amount < 0 or p_monthly_amount > 1e12) then
        raise exception 'BOOKING_MONTHLY_INVALID';
    end if;
    if p_term_months is not null and p_term_months not between 1 and 600 then
        raise exception 'BOOKING_TERM_INVALID';
    end if;
    if p_booked_on is null or p_booked_on > v_today then
        raise exception 'BOOKING_DATE_INVALID';
    end if;
    if p_booked_on < v_deal.started_at::date then
        raise exception 'BOOKING_DATE_BEFORE_DEAL';
    end if;
    if p_disbursed_on is not null and (p_disbursed_on > v_today or p_disbursed_on < v_deal.started_at::date) then
        raise exception 'BOOKING_DISBURSED_DATE_INVALID';
    end if;
    if p_source not in ('portal', 'api') then raise exception 'BOOKING_SOURCE_INVALID'; end if;

    select * into v_prev from marketplace.loan_booking where pipeline_id = p_pipeline_id for update;
    if found and not p_correction then raise exception 'BOOKING_ALREADY_RECORDED'; end if;
    if not found and p_correction then raise exception 'BOOKING_NOT_FOUND'; end if;
    if found and v_prev.closed_on is not null then raise exception 'BOOKING_CLOSED'; end if;

    begin
        if p_correction then
            update marketplace.loan_booking
               set core_reference   = v_ref,
                   booked_on        = p_booked_on,
                   disbursed_amount = p_disbursed_amount,
                   disbursed_on     = p_disbursed_on,
                   monthly_amount   = p_monthly_amount,
                   term_months      = p_term_months,
                   notes            = p_notes,
                   source           = p_source,
                   recorded_by      = p_actor_id,
                   api_key_id       = p_api_key_id,
                   corrected_count  = corrected_count + 1,
                   updated_at       = now()
             where pipeline_id = p_pipeline_id
            returning * into v_row;
        else
            insert into marketplace.loan_booking
                (pipeline_id, institution_id, core_reference, booked_on, disbursed_amount,
                 disbursed_on, monthly_amount, term_months, notes, source, recorded_by, api_key_id)
            values
                (p_pipeline_id, p_institution_id, v_ref, p_booked_on, p_disbursed_amount,
                 p_disbursed_on, p_monthly_amount, p_term_months, p_notes, p_source, p_actor_id, p_api_key_id)
            returning * into v_row;
        end if;
    exception when unique_violation then
        raise exception 'BOOKING_REFERENCE_IN_USE';
    end;

    -- The rule in force on the booking date for this bank and product, and its model.
    select p.code, coalesce(r.currency, p.currency, 'MUR') into v_product, v_currency
      from marketplace.request r join catalog.product p on p.id = r.product_id
     where r.id = v_deal.request_id;
    v_rule := billing.rule_for(p_institution_id, v_product, p_booked_on);
    if v_rule.id is null then raise exception 'BOOKING_NO_COMMISSION_RULE'; end if;
    if v_currency is distinct from v_rule.currency
       and (v_rule.basis = 'flat' or v_rule.min_fee is not null or v_rule.max_fee is not null) then
        raise exception 'BOOKING_FEE_CURRENCY_MISMATCH';
    end if;
    v_calc := billing.compute_fee(v_rule.basis, v_rule.rate, v_rule.params, v_rule.min_fee, v_rule.max_fee,
                jsonb_build_object('amount', p_disbursed_amount, 'monthly_amount', p_monthly_amount,
                                   'term_months', coalesce(p_term_months, v_deal.deal_term_months)));

    insert into billing.commission_event (pipeline_id, request_id, institution_id, deal_amount,
                                               commission_rate, commission_amt, currency, rule_id,
                                               basis, fee_base, calc, clawback_months, clawback_mode,
                                               clawback_until)
    values (p_pipeline_id, v_deal.request_id, p_institution_id, p_disbursed_amount,
            v_rule.rate, (v_calc->>'fee')::numeric, v_currency, v_rule.id,
            v_rule.basis, (v_calc->>'base')::numeric, v_calc, v_rule.clawback_months, v_rule.clawback_mode,
            case when v_rule.clawback_months > 0
                 then (p_booked_on + make_interval(months => v_rule.clawback_months))::date end)
    on conflict (pipeline_id) do update
        set deal_amount = excluded.deal_amount, commission_rate = excluded.commission_rate,
            commission_amt = excluded.commission_amt, currency = excluded.currency,
            rule_id = excluded.rule_id, basis = excluded.basis, fee_base = excluded.fee_base,
            calc = excluded.calc, clawback_months = excluded.clawback_months,
            clawback_mode = excluded.clawback_mode, clawback_until = excluded.clawback_until,
            updated_at = now()
        where billing.commission_event.status = 'pending';
    select status into v_comm from billing.commission_event where pipeline_id = p_pipeline_id;

    return jsonb_build_object(
        'booking', to_jsonb(v_row),
        'previous', case when p_correction then to_jsonb(v_prev) end,
        'commission_status', v_comm
    );
end;
$function$;

CREATE OR REPLACE FUNCTION marketplace.record_booking_closure(p_pipeline_id uuid, p_institution_id uuid, p_closed_on date, p_reason text, p_source text, p_actor_id uuid, p_api_key_id uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path TO ''
AS $function$
declare
  v_today   date := (now() at time zone 'Indian/Mauritius')::date;
  v_bk      marketplace.loan_booking%rowtype;
  v_ev      billing.commission_event%rowtype;
  v_reason  text := btrim(p_reason);
  v_elapsed integer;
  v_share   numeric;
  v_back    numeric;
  v_already numeric;
  v_adj     billing.commission_adjustment;
begin
  select * into v_bk from marketplace.loan_booking
   where pipeline_id = p_pipeline_id and institution_id = p_institution_id for update;
  if not found then raise exception 'BOOKING_NOT_FOUND'; end if;
  if v_bk.closed_on is not null then raise exception 'BOOKING_ALREADY_CLOSED'; end if;
  if p_closed_on is null or p_closed_on > v_today or p_closed_on < v_bk.booked_on then
    raise exception 'BOOKING_CLOSURE_DATE_INVALID';
  end if;
  if v_reason is null or char_length(v_reason) not between 5 and 500 then
    raise exception 'BOOKING_CLOSURE_REASON_INVALID';
  end if;
  if p_source not in ('portal', 'api') then raise exception 'BOOKING_SOURCE_INVALID'; end if;

  update marketplace.loan_booking
     set closed_on = p_closed_on, closure_reason = v_reason, closed_source = p_source,
         closed_by = p_actor_id, closed_api_key_id = p_api_key_id, updated_at = now()
   where pipeline_id = p_pipeline_id
  returning * into v_bk;

  select * into v_ev from billing.commission_event where pipeline_id = p_pipeline_id for update;
  if found and v_ev.clawback_until is not null and p_closed_on < v_ev.clawback_until
     and v_ev.status <> 'waived' and coalesce(v_ev.commission_amt, 0) > 0 then
    -- whole months the account ran, counted from the booking date
    v_elapsed := (extract(year from age(p_closed_on, v_bk.booked_on)) * 12
                  + extract(month from age(p_closed_on, v_bk.booked_on)))::integer;
    v_share := case v_ev.clawback_mode
                 when 'full' then 1
                 else greatest(v_ev.clawback_months - v_elapsed, 0)::numeric / v_ev.clawback_months end;
    select coalesce(-sum(a.amount), 0) into v_already
      from billing.commission_adjustment a where a.commission_id = v_ev.id;
    v_back := least(round(v_ev.commission_amt * v_share, 2), v_ev.commission_amt - v_already);
    if v_back > 0 then
      insert into billing.commission_adjustment (commission_id, pipeline_id, institution_id, kind, amount,
                                                 currency, effective_on, reason, calc)
      values (v_ev.id, p_pipeline_id, p_institution_id, 'clawback', -v_back, v_ev.currency, p_closed_on,
              v_reason,
              jsonb_build_object('fee', v_ev.commission_amt, 'mode', v_ev.clawback_mode,
                                 'window_months', v_ev.clawback_months, 'months_run', v_elapsed,
                                 'share', round(v_share, 4), 'clawback', v_back,
                                 'booked_on', v_bk.booked_on, 'closed_on', p_closed_on,
                                 'commission_status', v_ev.status))
      returning * into v_adj;
    end if;
  end if;

  return jsonb_build_object(
    'booking', to_jsonb(v_bk),
    'clawback', case when v_adj.id is not null then jsonb_build_object(
                  'amount', v_adj.amount, 'currency', v_adj.currency, 'effective_on', v_adj.effective_on) end);
end
$function$;

-- 4. Transitional read-only views for the running portal-api build (dropped in db/094).
CREATE VIEW portal_admin.user_groups WITH (security_invoker = true) AS
  SELECT * FROM institution.system_group;
CREATE VIEW portal_admin.commission_event WITH (security_invoker = true) AS
  SELECT * FROM billing.commission_event;
COMMENT ON VIEW portal_admin.user_groups IS 'Transitional (db/093): use institution.system_group. Dropped by db/094.';
COMMENT ON VIEW portal_admin.commission_event IS 'Transitional (db/093): use billing.commission_event. Dropped by db/094.';
REVOKE ALL ON portal_admin.user_groups, portal_admin.commission_event FROM PUBLIC;
GRANT SELECT ON portal_admin.user_groups TO authenticated, portal_service, ci_readonly;
GRANT SELECT ON portal_admin.commission_event TO portal_service, ci_readonly;

-- 5. Verify.
DO $$
DECLARE
  v text;
BEGIN
  SELECT string_agg(p.oid::regprocedure::text, ', ') INTO v
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
   WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
     AND (p.prosrc ~ 'portal_admin' OR array_to_string(p.proconfig, ' ') ~ 'portal_admin');
  IF v IS NOT NULL THEN
    RAISE EXCEPTION '093: functions still use portal_admin: %', v;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_class c WHERE c.relnamespace = 'portal_admin'::regnamespace AND c.relkind <> 'v') THEN
    RAISE EXCEPTION '093: portal_admin still holds something other than the two transitional views';
  END IF;
END $$;
