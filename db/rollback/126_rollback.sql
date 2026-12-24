-- Undo 126. Changes already made to workflows stay. Requests still waiting are rejected: nothing
-- could carry them out. The API before 126 writes the tables as portal_service, as it did.
UPDATE governance.action SET status = 'rejected', checker_note = 'Withdrawn: this kind of request is no longer supported.', updated_at = now()
 WHERE category = 'workflow.change' AND status = 'pending';
GRANT INSERT, UPDATE, DELETE ON institution.pipeline_template, institution.pipeline_stage_def TO authenticated;

CREATE OR REPLACE FUNCTION governance.submit(p_category text, p_resource_type text, p_resource_id uuid, p_payload jsonb, p_label text DEFAULT ''::text, p_risk text DEFAULT 'medium'::text)
 RETURNS uuid
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'institution', 'governance', 'admin'
AS $function$
declare
  v_ctx record;
  v_id  uuid;
  v_cat governance.four_eyes_catalog%rowtype;
  v_d   jsonb;
  v_t   text;
  v_ts  text[];
begin
  select * into v_ctx from institution.current_member_ctx();
  if v_ctx.member_id is null then
    raise exception 'Not an active institution member';
  end if;

  if split_part(p_category, '.', 1) in ('api_key', 'webhook') and not v_ctx.is_admin then
    raise exception 'INTEGRATION_REFUSED: Only an administrator can manage API keys and webhooks.';
  end if;

  if split_part(p_category, '.', 1) = 'approval' then
    if not v_ctx.is_admin then
      raise exception 'APPROVAL_REFUSED: Only an administrator can change who approves credit.';
    end if;
    v_t := institution.approval_change_problem(p_category, v_ctx.institution_id, p_payload);
    if v_t is null and exists (select 1 from governance.action a
                                where a.institution_id = v_ctx.institution_id and a.category = p_category
                                  and a.status = 'pending' and a.expires_at > now() and a.payload = p_payload) then
      v_t := 'This is already waiting for another administrator to approve it.';
    end if;
    if v_t is not null then raise exception 'APPROVAL_REFUSED: %', v_t; end if;
  end if;

  if p_category like 'four_eyes.%' then
    if not v_ctx.is_admin then raise exception 'Only institution admins can change controls'; end if;
    v_ts := governance.four_eyes_targets(p_payload);
    if cardinality(v_ts) = 0 or cardinality(v_ts) > 60 then
      raise exception 'Name 1 to 60 controls';
    end if;
    if cardinality(v_ts) <> (select count(distinct x) from unnest(v_ts) x) then
      raise exception 'A control is named twice';
    end if;
    foreach v_t in array v_ts loop
      select * into v_cat from governance.four_eyes_catalog where category = v_t;
      if not found or v_t like 'four_eyes.%' then raise exception 'Unknown control %', v_t; end if;
      if governance.four_eyes_locked(v_ctx.institution_id, v_t) then
        raise exception 'Four-eyes on % is locked by the platform', v_cat.label;
      end if;
    end loop;
  end if;

  select * into v_cat from governance.four_eyes_catalog where category = p_category;
  if not v_ctx.is_admin
     and v_cat.maker_module is not null
     and not (v_cat.maker_module = any (coalesce(v_ctx.modules, '{}'))) then
    raise exception 'You do not have access to %', v_cat.label;
  end if;

  if p_category in ('bid.submit', 'bid.improve') then
    if exists (select 1 from institution.current_member_ctx_v2() c2, marketplace.request rq
                where rq.id = coalesce((p_payload ->> 'request_id')::uuid,
                                       (select b.request_id from marketplace.bid b where b.id = (p_payload ->> 'bid_id')::uuid))
                  and cardinality(c2.products) > 0 and not (rq.product_id = any (c2.products))) then
      raise exception 'BID_REFUSED: Your group does not price this product.';
    end if;
    perform marketplace.require_bid_ok(v_ctx.institution_id, p_category, p_payload);
  end if;

  v_d := governance.describe_change(p_category, v_ctx.institution_id, p_payload);

  insert into governance.action
    (scope, category, label, risk, institution_id, maker_id, maker_role,
     resource_type, resource_id, payload, payload_before, resource_label, change)
  values
    ('institution', p_category, coalesce(p_label, ''), p_risk,
     v_ctx.institution_id, v_ctx.member_id, v_ctx.member_role,
     p_resource_type, p_resource_id, coalesce(p_payload, '{}'),
     nullif(v_d -> 'before', 'null'::jsonb), v_d ->> 'label',
     jsonb_build_object('rows', v_d -> 'rows', 'described', v_d -> 'described'))
  returning id into v_id;

  if governance.four_eyes_required(v_ctx.institution_id, p_category) then
    return v_id;
  end if;

  update governance.action
     set status = 'approved', control = 'single', checked_at = now(), updated_at = now()
   where id = v_id;
  perform governance.execute(v_id);

  insert into audit.event (actor_id, actor_type, actor_role, institution_id, action,
    resource_type, resource_id, outcome, governance_action_id, metadata)
  values (auth.uid(), 'member', v_ctx.member_role, v_ctx.institution_id,
    p_category || '.executed_single_control', p_resource_type, p_resource_id,
    'success', v_id, jsonb_build_object('maker_id', v_ctx.member_id, 'control', 'single'));
  return v_id;
end
$function$
;

CREATE OR REPLACE FUNCTION governance.execute(p_action_id uuid)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
declare
  a governance.action%rowtype;
  v_target governance.four_eyes_catalog%rowtype;
  v_field  text;
  v_n      int;
begin
  select * into a from governance.action where id = p_action_id;
  if not found then raise exception 'Action % not found', p_action_id; end if;

  if a.category = 'four_eyes.disable' then
    foreach v_field in array governance.four_eyes_targets(a.payload) loop
      select * into v_target from governance.four_eyes_catalog where category = v_field;
      if not found then raise exception 'Unknown control %', v_field; end if;
      if governance.four_eyes_locked(a.institution_id, v_field) then
        raise exception 'Four-eyes on % is locked by the platform', v_target.label;
      end if;
      insert into governance.four_eyes_policy (institution_id, category, enabled, changed_by, via_action_id)
      values (a.institution_id, v_field, false, a.checker_id, a.id)
      on conflict (institution_id, category) do update
        set enabled = false, changed_by = excluded.changed_by,
            changed_at = now(), via_action_id = excluded.via_action_id;
    end loop;

  elsif a.category = 'user.update' then
    v_field := a.payload ->> 'field';
    if v_field is null or v_field not in ('full_name', 'email', 'member_role') then
      raise exception 'Invalid field %', v_field;
    end if;
    if v_field = 'member_role'
       and (a.payload ->> 'value') not in ('maker', 'checker', 'viewer', 'analyst') then
      raise exception 'Invalid role %', a.payload ->> 'value';
    end if;
    execute format('update institution.member set %I = $1, updated_at = now()
                     where id = $2 and institution_id = $3', v_field)
      using a.payload ->> 'value', (a.payload ->> 'member_id')::uuid, a.institution_id;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Member not found'; end if;

  elsif a.category in ('user.deactivate', 'user.reactivate') then
    update institution.member
       set active = (a.category = 'user.reactivate'),
           deactivated_at = case when a.category = 'user.deactivate' then now() else null end,
           activated_at   = case when a.category = 'user.reactivate' then now() else activated_at end,
           updated_at = now()
     where id = (a.payload ->> 'member_id')::uuid and institution_id = a.institution_id;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Member not found'; end if;

  elsif a.category = 'user.reset_password' then
    if not exists (select 1 from institution.member m
                    where m.id = (a.payload ->> 'member_id')::uuid
                      and m.institution_id = a.institution_id
                      and m.auth_user_id is not null
                      and not m.is_primary_admin) then
      raise exception 'Member not found, not yet signed up, or primary admin';
    end if;
    return;

  elsif a.category = 'benefit.create' then
    if nullif(a.payload ->> 'cat_id', '') is null then
      raise exception 'A benefit needs a category';
    end if;
    insert into institution.benefit (
      institution_id, product_id, cat_id, title, description, value_display,
      value_amount, value_unit, is_guaranteed, conditions, valid_from, valid_until,
      is_active, created_by)
    values (
      a.institution_id,
      nullif(a.payload ->> 'product_id', '')::uuid,
      (a.payload ->> 'cat_id')::uuid,
      a.payload ->> 'title',
      nullif(a.payload ->> 'description', ''),
      nullif(a.payload ->> 'value_display', ''),
      nullif(a.payload ->> 'value_amount', '')::numeric,
      nullif(a.payload ->> 'value_unit', ''),
      coalesce((a.payload ->> 'is_guaranteed')::boolean, false),
      nullif(a.payload ->> 'conditions', ''),
      nullif(a.payload ->> 'valid_from', '')::date,
      nullif(a.payload ->> 'valid_until', '')::date,
      true,
      a.maker_id);

  elsif a.category = 'benefit.update' then
    update institution.benefit
       set product_id    = nullif(a.payload ->> 'product_id', '')::uuid,
           cat_id        = coalesce(nullif(a.payload ->> 'cat_id', '')::uuid, cat_id),
           title         = coalesce(nullif(a.payload ->> 'title', ''), title),
           description   = nullif(a.payload ->> 'description', ''),
           value_display = nullif(a.payload ->> 'value_display', ''),
           value_amount  = nullif(a.payload ->> 'value_amount', '')::numeric,
           value_unit    = nullif(a.payload ->> 'value_unit', ''),
           is_guaranteed = coalesce((a.payload ->> 'is_guaranteed')::boolean, is_guaranteed),
           conditions    = nullif(a.payload ->> 'conditions', ''),
           valid_from    = nullif(a.payload ->> 'valid_from', '')::date,
           valid_until   = nullif(a.payload ->> 'valid_until', '')::date,
           is_active     = coalesce((a.payload ->> 'is_active')::boolean, is_active),
           updated_at    = now()
     where id = (a.payload ->> 'benefit_id')::uuid and institution_id = a.institution_id;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Benefit not found'; end if;

  elsif a.category = 'product.limits_update' then
    if (a.payload -> 'limits' ->> 'min_rate')::numeric > (a.payload -> 'limits' ->> 'max_rate')::numeric
       or (a.payload -> 'limits' ->> 'min_amount')::numeric > (a.payload -> 'limits' ->> 'max_amount')::numeric
       or (a.payload -> 'limits' ->> 'min_term_months')::int > (a.payload -> 'limits' ->> 'max_term_months')::int then
      raise exception 'A minimum is above its maximum';
    end if;
    update institution.product_config
       set min_rate        = (a.payload -> 'limits' ->> 'min_rate')::numeric,
           max_rate        = (a.payload -> 'limits' ->> 'max_rate')::numeric,
           min_amount      = (a.payload -> 'limits' ->> 'min_amount')::numeric,
           max_amount      = (a.payload -> 'limits' ->> 'max_amount')::numeric,
           min_term_months = (a.payload -> 'limits' ->> 'min_term_months')::int,
           max_term_months = (a.payload -> 'limits' ->> 'max_term_months')::int,
           max_repayment_share = case when a.payload -> 'limits' ? 'max_repayment_share'
                                      then (a.payload -> 'limits' ->> 'max_repayment_share')::numeric
                                      else max_repayment_share end,
           updated_at      = now()
     where institution_id = a.institution_id
       and product_id = (a.payload -> 'limits' ->> 'product_id')::uuid
       and enabled;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Product not licensed for this institution'; end if;

  elsif a.category = 'security.policy_update' then
    if institution.security_policy_problem(a.payload -> 'policy') is not null then
      raise exception 'Security policy refused: %',
        institution.security_policy_problem(a.payload -> 'policy');
    end if;
    update institution.institution
       set security_policy = a.payload -> 'policy', updated_at = now()
     where id = a.institution_id and keycloak_realm is not null;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'This bank does not have its own sign-in yet'; end if;

  elsif a.category = 'product.reference_rate_set' then
    insert into institution.reference_rate
      (institution_id, code, label, rate_pct, is_active, effective_from, via_action_id)
    values (a.institution_id,
            a.payload -> 'reference_rate' ->> 'code',
            a.payload -> 'reference_rate' ->> 'label',
            (a.payload -> 'reference_rate' ->> 'rate_pct')::numeric,
            coalesce((a.payload -> 'reference_rate' ->> 'is_active')::boolean, true),
            now(), a.id)
    on conflict (institution_id, code) do update
       set label          = excluded.label,
           rate_pct       = excluded.rate_pct,
           is_active      = excluded.is_active,
           effective_from = excluded.effective_from,
           via_action_id  = excluded.via_action_id,
           updated_at     = now();
    insert into institution.reference_rate_history
      (institution_id, code, label, rate_pct, is_active, effective_from, via_action_id)
    select r.institution_id, r.code, r.label, r.rate_pct, r.is_active, r.effective_from, a.id
      from institution.reference_rate r
     where r.institution_id = a.institution_id
       and r.code = a.payload -> 'reference_rate' ->> 'code';

  elsif a.category = 'sla.client_contact' then
    if not (a.payload ? 'days') then raise exception 'Say how many business days, or null for none'; end if;
    update institution.institution
       set client_contact_days = (a.payload ->> 'days')::smallint, updated_at = now()
     where id = a.institution_id;

  elsif a.category = 'benefit.delete' then
    update institution.benefit set is_active = false, updated_at = now()
     where id = (a.payload ->> 'benefit_id')::uuid and institution_id = a.institution_id;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Benefit not found'; end if;

  elsif split_part(a.category, '.', 1) = 'approval' then
    perform institution.apply_approval_change(a);

  elsif a.category in ('api_key.create', 'webhook.create', 'webhook.update') then
    perform institution.apply_integration_action(a);

  else
    perform institution._execute_action(p_action_id);
  end if;

  update governance.action
     set execution_status = 'executed', executed_at = now(), updated_at = now()
   where id = p_action_id;
end
$function$
;

CREATE OR REPLACE FUNCTION governance.describe_change(p_category text, p_institution uuid, p_payload jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
declare
  p jsonb := coalesce(p_payload, '{}'::jsonb);
  m institution.member%rowtype;
  g institution."group"%rowtype;
  b institution.benefit%rowtype;
  v_label text;
  v_before jsonb;
  v_rows jsonb := '[]'::jsonb;
  k text; v text; ov text;
  added text; removed text;
  fld_names constant jsonb := '{"full_name":"Name","email":"Email","member_role":"Role"}';
  ben_names constant jsonb := '{"title":"Title","cat_id":"Category","product_id":"Product","description":"Description",
    "value_display":"Value shown","value_amount":"Amount","value_unit":"Unit","is_guaranteed":"Guaranteed",
    "conditions":"Conditions","valid_from":"Valid from","valid_until":"Valid until","is_active":"Active"}';
  ben_keys constant text[] := array['title','cat_id','product_id','description','value_display','value_amount',
    'value_unit','is_guaranteed','conditions','valid_from','valid_until','is_active'];
  n int;
begin
  if p_category in ('user.update','user.assign_group','user.deactivate','user.reactivate','user.reset_password') then
    select * into m from institution.member where id = (p->>'member_id')::uuid and institution_id = p_institution;
    if not found then raise exception 'member not found'; end if;
    v_label := coalesce(nullif(m.full_name, ''), m.email);
  end if;

  case p_category
  when 'user.create' then
    v_label := coalesce(nullif(btrim(concat_ws(' ', p->>'first_name', p->>'last_name')), ''), p->>'email');
    v_rows := jsonb_build_array(
      governance._row('Name', null, btrim(concat_ws(' ', p->>'first_name', p->>'last_name'))),
      governance._row('Email', null, p->>'email'),
      governance._row('Username', null, p->>'username'),
      governance._row('Role', null, p->>'member_role'),
      governance._row('Group', null, governance._group_label(p->>'custom_group_id')));

  when 'user.update' then
    k := p->>'field';
    ov := case k when 'full_name' then m.full_name when 'email' then m.email when 'member_role' then m.member_role end;
    v_before := jsonb_build_object(k, ov);
    v_rows := jsonb_build_array(governance._row(coalesce(fld_names->>k, k), ov, p->>'value'));

  when 'user.assign_group' then
    v_before := jsonb_build_object('custom_group_id', m.custom_group_id, 'member_role', m.member_role);
    v_rows := jsonb_build_array(
      governance._row('Group', governance._group_label(m.custom_group_id::text), governance._group_label(p->>'custom_group_id')),
      governance._row('Role', m.member_role, coalesce(p->>'member_role', m.member_role)));

  when 'user.deactivate', 'user.reactivate' then
    v_before := jsonb_build_object('active', m.active);
    v_rows := jsonb_build_array(governance._row('Access',
      case when m.active then 'Active' else 'Deactivated' end,
      case when p_category = 'user.reactivate' then 'Active' else 'Deactivated: can no longer sign in' end));

  when 'user.reset_password' then
    v_before := jsonb_build_object('active', m.active, 'email', m.email);
    v_rows := jsonb_build_array(
      governance._row('Password', 'Current password', 'New temporary password, shown once to the approver'),
      governance._row('Email', m.email, m.email));

  when 'group.create' then
    v_label := p->>'label';
    v_rows := jsonb_build_array(
      governance._row('Name', null, p->>'label'),
      governance._row('Description', null, nullif(p->>'description', '')),
      governance._row('Access', null, governance._modules(p->'module_permissions')),
      governance._row('Products', null, governance._products(p->'product_scope')));

  when 'group.update_modules', 'group.delete' then
    select * into g from institution."group" where id = (p->>'group_id')::uuid and institution_id = p_institution;
    if not found then raise exception 'group not found'; end if;
    v_label := g.label;
    v_before := jsonb_build_object('module_permissions', (select coalesce(jsonb_agg(x order by x), '[]') from unnest(g.module_permissions) x),
                                 'product_scope', to_jsonb(g.product_scope));
    if p_category = 'group.delete' then
      select count(*) into n from institution.member where custom_group_id = g.id;
      v_rows := jsonb_build_array(
        governance._row('Group', g.label, 'Deleted'),
        governance._row('Members in it', n::text, case when n > 0 then n::text || ' (must be moved first)' else '0' end),
        governance._row('Access it gave', governance._modules(v_before->'module_permissions'), null));
    else
      select string_agg(governance._module_label(x), ', ' order by governance._module_label(x)) into added
        from jsonb_array_elements_text(coalesce(p->'module_permissions', '[]')) x
       where not (x = any (coalesce(g.module_permissions, '{}')));
      select string_agg(governance._module_label(x), ', ' order by governance._module_label(x)) into removed
        from unnest(coalesce(g.module_permissions, '{}')) x
       where not (coalesce(p->'module_permissions', '[]') ? x);
      v_rows := jsonb_build_array(governance._row('Access', governance._modules(v_before->'module_permissions'), governance._modules(p->'module_permissions')));
      if added is not null then v_rows := v_rows || governance._row('Access added', null, added); end if;
      if removed is not null then v_rows := v_rows || governance._row('Access removed', removed, null); end if;
      if p ? 'product_scope' then
        v_rows := v_rows || governance._row('Products', governance._products(to_jsonb(g.product_scope)), governance._products(p->'product_scope'));
      end if;
    end if;

  when 'benefit.create' then
    v_label := p->>'title';
    v_rows := jsonb_build_array(
      governance._row('Title', null, p->>'title'),
      governance._row('Category', null, (select c.label from institution.benefit_cat c where c.id::text = p->>'cat_id')),
      governance._row('Product', null, coalesce((select pr.label from catalog.product pr where pr.id::text = p->>'product_id'), 'All products')),
      governance._row('Value shown', null, nullif(p->>'value_display', '')),
      governance._row('Amount', null, nullif(concat_ws(' ', p->>'value_amount', p->>'value_unit'), '')),
      governance._row('Guaranteed', null, case when (p->>'is_guaranteed')::boolean then 'Yes' else 'No' end),
      governance._row('Valid', null, concat_ws(' to ', coalesce(p->>'valid_from', 'now'), coalesce(p->>'valid_until', 'no end date'))),
      governance._row('Conditions', null, nullif(p->>'conditions', '')),
      governance._row('Description', null, nullif(p->>'description', '')));

  when 'benefit.update', 'benefit.delete' then
    select * into b from institution.benefit where id = (p->>'benefit_id')::uuid and institution_id = p_institution;
    if not found then raise exception 'benefit not found'; end if;
    v_label := b.title;
    v_before := (select jsonb_object_agg(key, value) from jsonb_each(to_jsonb(b)) where key = any (ben_keys));
    if p_category = 'benefit.delete' then
      v_rows := jsonb_build_array(governance._row('Benefit', b.title, 'Removed: no longer offered with new bids'));
    else
      foreach k in array ben_keys loop
        continue when not (p ? k);
        ov := v_before->>k; v := p->>k;
        continue when ov is not distinct from v;
        if k = 'cat_id' then
          ov := (select c.label from institution.benefit_cat c where c.id::text = ov);
          v  := (select c.label from institution.benefit_cat c where c.id::text = v);
        elsif k = 'product_id' then
          ov := coalesce((select pr.label from catalog.product pr where pr.id::text = ov), 'All products');
          v  := coalesce((select pr.label from catalog.product pr where pr.id::text = v), 'All products');
        elsif k in ('is_guaranteed', 'is_active') then
          ov := case when ov::boolean then 'Yes' else 'No' end; v := case when v::boolean then 'Yes' else 'No' end;
        end if;
        v_rows := v_rows || governance._row(ben_names->>k, ov, v);
      end loop;
      if jsonb_array_length(v_rows) = 0 then v_rows := jsonb_build_array(governance._row('Changes', null, 'No field changes')); end if;
    end if;

  when 'bid.submit', 'bid.improve' then
    v_before := governance.describe_bid(p_institution, split_part(p_category, '.', 2), p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'api_key.create', 'webhook.create', 'webhook.update' then
    v_before := governance.describe_integration(p_category, p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'bid.withdraw' then
    select jsonb_build_object('status', bd.status, 'rate', bd.rate, 'amount_offered', bd.amount_offered, 'term_months', bd.term_months)
      into v_before from marketplace.bid bd where bd.id = (p->>'bid_id')::uuid and bd.institution_id = p_institution;
    if v_before is null then raise exception 'bid not found'; end if;
    v_label := 'Offer on request ' || (select left(bd.request_id::text, 8) from marketplace.bid bd where bd.id = (p->>'bid_id')::uuid);
    v_rows := jsonb_build_array(
      governance._row('Offer', format('%s at %s%% for %s months (%s)', (select rq.currency || ' ' || to_char((v_before->>'amount_offered')::numeric, 'FM999,999,999,990.00')
                         from marketplace.bid bd join marketplace.request rq on rq.id = bd.request_id where bd.id = (p->>'bid_id')::uuid),
                       to_char((v_before->>'rate')::numeric * 100, 'FM990.00'), v_before->>'term_months', v_before->>'status'),
                      'Withdrawn: the client no longer sees it'),
      governance._row('Reason', null, p->>'reason'));

  when 'sla.client_contact' then
    v_label := 'Client contact time';
    select jsonb_build_object('days', i.client_contact_days) into v_before
      from institution.institution i where i.id = p_institution;
    v_rows := jsonb_build_array(governance._row('Clients are told',
      institution.contact_time_text((v_before ->> 'days')::int), institution.contact_time_text((p ->> 'days')::int)));

  when 'approval.rule_add', 'approval.member_add', 'approval.member_end', 'approval.cover_add' then
    v_before := governance.describe_approval_change(p_category, p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'four_eyes.disable' then
    n := 0;
    for k in select unnest(governance.four_eyes_targets(p)) loop
      select c.label into v from governance.four_eyes_catalog c where c.category = k;
      v_rows := v_rows || governance._row('Second approval for "' || coalesce(v, k) || '"',
        case when governance.four_eyes_required(p_institution, k) then 'On' else 'Off' end,
        'Off: one person can do it alone');
      v_label := coalesce(v, k);
      n := n + 1;
    end loop;
    v_before := jsonb_build_object('categories', to_jsonb(governance.four_eyes_targets(p)));
    v_label := case when n = 1 then 'Control: ' || v_label
                    else 'Controls: ' || n || ' switched off together' end;

  else
    for k, v in select key, value #>> '{}' from jsonb_each(p) where jsonb_typeof(value) in ('string','number','boolean') loop
      continue when k in ('institution_id', 'submitted_via');
      v_rows := v_rows || governance._row(initcap(replace(k, '_', ' ')), null, v);
    end loop;
  end case;

  select coalesce(jsonb_agg(r), '[]') into v_rows from jsonb_array_elements(v_rows) r
   where coalesce(r->>'before', r->>'after') is not null;
  return jsonb_build_object('label', v_label, 'before', v_before, 'rows', v_rows, 'described', true);
exception when others then
  select coalesce(jsonb_agg(governance._row(initcap(replace(key, '_', ' ')), null, value #>> '{}')), '[]') into v_rows
    from jsonb_each(p) where jsonb_typeof(value) in ('string','number','boolean') and key not in ('institution_id','submitted_via');
  return jsonb_build_object('label', null, 'before', null, 'rows', v_rows, 'described', false, 'error', sqlerrm);
end $function$
;

CREATE OR REPLACE FUNCTION institution.approve_action(p_action_id uuid, p_note text DEFAULT ''::text)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
declare
  v_action  governance.action%rowtype;
  v_inst_id uuid;
  v_role    text;
  v_now     jsonb;
begin
  v_inst_id := institution.get_my_institution_id();

  select * into v_action from governance.action
   where id = p_action_id and institution_id = v_inst_id and scope = 'institution'
   for update;
  if not found then raise exception 'Action not found'; end if;
  if v_action.status <> 'pending' then
    raise exception 'Action is not pending: %', v_action.status;
  end if;
  if v_action.maker_id = institution.get_my_member_id() then
    raise exception 'Maker cannot approve own action (4-eyes control)';
  end if;
  if split_part(v_action.category, '.', 1) in ('four_eyes', 'api_key', 'webhook', 'approval')
     and not coalesce((select ctx.is_admin from institution.current_member_ctx() ctx), false) then
    raise exception 'Only an administrator can approve this';
  end if;
  if v_action.expires_at < now() then
    update governance.action set status = 'expired', updated_at = now() where id = p_action_id;
    raise exception 'Action has expired';
  end if;
  if v_action.payload_before is not null then
    v_now := governance.describe_change(v_action.category, v_inst_id, v_action.payload);
    if (v_now ->> 'described')::boolean and nullif(v_now -> 'before', 'null'::jsonb) is distinct from v_action.payload_before then
      raise exception 'CHANGED_SINCE_REQUEST: this record changed after the request was made, so it is no longer what was asked for. Reject it and ask for the change again.';
    end if;
  end if;

  select role::text into v_role from institution.member
   where auth_user_id = auth.uid() and institution_id = v_inst_id and active = true;

  update governance.action
     set status = 'approved', checker_id = institution.get_my_member_id(),
         checker_role = coalesce(v_role, 'admin'), checker_note = p_note,
         checked_at = now(), updated_at = now()
   where id = p_action_id;

  perform governance.execute(p_action_id);

  insert into audit.event (actor_id, actor_type, actor_role, institution_id, action,
    resource_type, resource_id, resource_label, outcome, outcome_note,
    governance_action_id, metadata)
  values (auth.uid(), 'member', coalesce(v_role, 'admin'), v_inst_id,
    v_action.category || '.approved', v_action.resource_type, v_action.resource_id,
    v_action.resource_label, 'success', p_note, p_action_id,
    jsonb_build_object('maker_id', v_action.maker_id, 'checker_id', institution.get_my_member_id(),
                       'change', v_action.change));
end
$function$
;

DROP FUNCTION institution.apply_workflow_change(governance.action);
DROP FUNCTION governance.describe_workflow_change(uuid, jsonb);
DROP FUNCTION governance._only_in(text[], text[]);
DROP FUNCTION governance._document_facts(jsonb, text);
DROP FUNCTION governance._stage_facts(jsonb);
DROP FUNCTION institution.workflow_change_problem(uuid, jsonb);
DROP FUNCTION institution.workflow_documents(jsonb);
DROP FUNCTION institution.workflow_version(uuid);
DROP FUNCTION institution.workflow_snapshot(uuid);
DELETE FROM governance.four_eyes_policy WHERE category = 'workflow.change';
DELETE FROM governance.four_eyes_bank_lock WHERE category = 'workflow.change';
DELETE FROM governance.four_eyes_catalog WHERE category = 'workflow.change';
