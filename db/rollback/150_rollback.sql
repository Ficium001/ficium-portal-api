-- Undo 150: back to groups, sections and departments as three lists. The groups are still there as they were on the day of 150,
-- so this refuses once people, departments or rules were changed since: put that change in the groups by hand first. Cases keep who
-- has them. Bring the API and the portal back to the version before first.
DO $do$ BEGIN
  IF EXISTS (SELECT 1 FROM institution.work_policy) OR EXISTS (SELECT 1 FROM governance.action WHERE execution_status = 'executed'
       AND (category IN ('departments.change', 'work.policy_set', 'user.departments') OR (category = 'user.create' AND payload ? 'departments'))) THEN
    RAISE EXCEPTION '150 rollback: people, departments or rules were changed since. The groups do not have that.'; END IF;
  IF EXISTS (SELECT 1 FROM institution.approval_stage_def WHERE department_key IS NOT NULL) OR EXISTS (SELECT 1 FROM institution.pipeline_stage_def WHERE department_key = '@offer' OR nullif(department_rules, 'null') IS NOT NULL) THEN
    RAISE EXCEPTION '150 rollback: a credit chain or a workflow names departments. Change it first.'; END IF;
END $do$;
SET LOCAL check_function_bodies = false;
DROP TRIGGER keep_member_role ON institution.department_member;
UPDATE institution.member m SET member_role = b.member_role FROM ops.member_role_before_150 b WHERE b.member_id = m.id;
DROP TABLE ops.member_role_before_150;

DROP FUNCTION governance.access_rows(jsonb), governance.checked_access_change(uuid,boolean,text,jsonb), governance.department_facts(uuid,jsonb), governance.departments_words(uuid,jsonb), governance.describe_departments_change(uuid,jsonb), governance.describe_work_policy(uuid,jsonb), governance.gets_words(uuid,jsonb,text), governance.mine_to_decide(governance.action), institution.access_of(uuid), institution.cannot_do_step(uuid,text,text,boolean), institution.cannot_sign(uuid,uuid), institution.cases_of(uuid), institution.change_departments(uuid,jsonb), institution.check_departments(uuid,text[]), institution.department_doc(uuid,text), institution.department_problems(uuid), institution.department_row(uuid,text), institution.departments_named(institution.pipeline_stage_def), institution.departments_now(uuid), institution.departments_of(uuid), institution.departments_wrong(uuid,jsonb), institution.hand_over(uuid,uuid,text), institution.heads(uuid,uuid), institution.is_bank_admin(uuid), institution.leads_of(uuid,text), institution.may_price(uuid,uuid), institution.move_request(uuid,uuid,text,uuid,text), institution.next_for_request(uuid,text,uuid,uuid), institution.people_in(uuid,text,text[]), institution.role_in(uuid,uuid,text), institution.sees_in(uuid,uuid,text,uuid), institution.set_departments(uuid,uuid,jsonb), institution.set_work_policy(uuid,jsonb,uuid), institution.shares_work(uuid), institution.signer_words(institution.approval_stage_def,uuid,uuid), institution.who_opens(uuid), institution.who_passes_on(uuid,text), institution.work_policy_problem(uuid,jsonb), institution.work_rules(uuid), marketplace.deal_keeper(uuid,text), marketplace.move_step(uuid,text,uuid,text), marketplace.offer_department(uuid), marketplace.step_act(uuid,uuid,text,uuid,text,text), marketplace.step_department(uuid), marketplace.step_keeper(uuid), marketplace.step_targets(uuid), institution.keep_member_role();

CREATE OR REPLACE FUNCTION governance.condition_words(p_fields jsonb, p_when jsonb)
 RETURNS text
 LANGUAGE sql
 STABLE
 SET search_path TO ''
AS $function$
  SELECT string_agg((f ->> 'label') || CASE c ->> 'op'
           WHEN 'gte' THEN ' at least ' || institution.client_tier_number(c ->> 'value', f ->> 'unit')
           WHEN 'lte' THEN ' at most ' || institution.client_tier_number(c ->> 'value', f ->> 'unit')
           WHEN 'between' THEN ' from ' || institution.client_tier_number(c -> 'value' ->> 0, f ->> 'unit') || ' to ' || institution.client_tier_number(c -> 'value' ->> 1, f ->> 'unit')
           WHEN 'eq' THEN CASE WHEN c ->> 'value' = 'true' THEN ': yes' ELSE ': no' END
           ELSE ': ' || (SELECT string_agg(replace(o, '_', ' '), ' or ') FROM jsonb_array_elements_text(c -> 'value') o) END, '; ' ORDER BY n)
    FROM jsonb_array_elements(nullif(p_when, 'null')) WITH ORDINALITY o(c, n) JOIN jsonb_array_elements(p_fields) f ON f ->> 'field' = c ->> 'field'
$function$;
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

  when 'product.client_tiers_set' then
    v_before := governance.describe_client_tiers(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'sections.policy_set' then
    v_before := governance.describe_sections(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'product.net_worth_set' then
    v_before := governance.describe_net_worth(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'departments.policy_set' then
    v_before := governance.describe_departments(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := nullif(v_before -> 'before', 'null');

  when 'deals.client_wait' then
    v_before := governance.describe_client_wait(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := v_before -> 'before';

  when 'bank.work_calendar' then
    v_before := governance.describe_work_calendar(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := v_before -> 'before';

  when 'product.joint_set' then
    v_before := governance.describe_joint_figures(p_institution, p);
    v_label := v_before ->> 'label';
    v_rows := v_before -> 'rows';
    v_before := v_before -> 'before';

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

  when 'workflow.change' then
    v_before := governance.describe_workflow_change(p_institution, p);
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
end $function$;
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

  elsif a.category = 'product.client_tiers_set' then
    perform institution.apply_client_tiers(a);

  elsif a.category = 'sections.policy_set' then
    perform institution.apply_section_policy(a);

  elsif a.category = 'product.net_worth_set' then
    perform institution.apply_net_worth_ranges(a);

  elsif a.category = 'departments.policy_set' then
    perform institution.apply_departments(a);

  elsif a.category = 'deals.client_wait' then
    if institution.client_wait_problem(a.payload) is not null then raise exception 'CLIENT_WAIT_REFUSED: %', institution.client_wait_problem(a.payload); end if;
    update institution.institution set client_wait = a.payload, updated_at = now() where id = a.institution_id;

  elsif a.category = 'bank.work_calendar' then
    perform institution.set_work_hours(a.institution_id, a.payload -> 'calendar');

  elsif a.category = 'product.joint_set' then
    if a.payload - 'figures' <> '{}' or not coalesce(a.payload ->> 'figures' in ('together', 'first'), false) then raise exception 'JOINT_REFUSED: Choose whose figures count.'; end if;
    update institution.institution set joint_figures = a.payload ->> 'figures', updated_at = now() where id = a.institution_id;

  elsif a.category = 'benefit.delete' then
    update institution.benefit set is_active = false, updated_at = now()
     where id = (a.payload ->> 'benefit_id')::uuid and institution_id = a.institution_id;
    get diagnostics v_n = row_count;
    if v_n <> 1 then raise exception 'Benefit not found'; end if;

  elsif a.category = 'workflow.change' then
    perform institution.apply_workflow_change(a);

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
$function$;
CREATE OR REPLACE FUNCTION governance.guard_section_offer()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE v_request uuid; q jsonb; who uuid := CASE WHEN TG_OP = 'INSERT' THEN NEW.maker_id ELSE NEW.checker_id END;
BEGIN
  -- Automatic offers and the bank's own systems are not a person: auth.uid() is empty.
  IF auth.uid() IS NULL OR who IS NULL THEN RETURN NEW; END IF;
  v_request := coalesce((NEW.payload ->> 'request_id')::uuid, (SELECT b.request_id FROM marketplace.bid b WHERE b.id = (NEW.payload ->> 'bid_id')::uuid));
  IF v_request IS NULL THEN RETURN NEW; END IF;
  IF NOT institution.member_sees_request(who, v_request) THEN RAISE EXCEPTION 'BID_REFUSED: This request is with another section of your bank.'; END IF;
  IF TG_OP = 'INSERT' THEN
    q := institution.request_section(NEW.institution_id, who, v_request);
    IF NOT (q ->> 'can_offer')::boolean THEN
      RAISE EXCEPTION 'BID_REFUSED: %', CASE WHEN q ->> 'owner_id' IS NULL THEN 'Take this request first.' ELSE (q ->> 'owner') || ' looks after this request, so the offer is theirs to make.' END;
    END IF;
  END IF;
  RETURN NEW;
END $function$;
CREATE OR REPLACE FUNCTION governance.stage_facts(p_institution uuid, s jsonb)
 RETURNS text[]
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT governance._stage_facts(s) || array_remove(ARRAY[
    'department: ' || (institution.department_of(institution.live_departments(p_institution), s ->> 'department') ->> 'name'),
    CASE WHEN (s ->> 'alongside')::boolean THEN 'at the same time as the step before it' END,
    'only when: ' || governance.condition_words(institution.step_fields(p_institution), s -> 'only_when')], NULL)
$function$;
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

  if p_category = 'workflow.change' then
    if not v_ctx.is_admin then
      raise exception 'WORKFLOW_REFUSED: Only an administrator can change a workflow.';
    end if;
    v_t := institution.workflow_change_problem(v_ctx.institution_id, p_payload);
    if v_t is null and exists (select 1 from governance.action a
                                where a.institution_id = v_ctx.institution_id and a.category = p_category
                                  and a.status = 'pending' and a.expires_at > now()
                                  and case when p_payload ->> 'template_id' is not null
                                           then a.payload ->> 'template_id' = p_payload ->> 'template_id'
                                           else a.payload ->> 'template_id' is null
                                                and a.payload ->> 'product_code' is not distinct from p_payload ->> 'product_code' end) then
      v_t := 'A change to this workflow is already waiting for another administrator.';
    end if;
    if v_t is not null then raise exception 'WORKFLOW_REFUSED: %', v_t; end if;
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
$function$;
CREATE OR REPLACE FUNCTION institution._execute_action(p_action_id uuid)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog', 'public', 'extensions', 'pg_temp'
AS $function$
DECLARE
  a          governance.action%ROWTYPE;
  v_group_id UUID;
  v_members  INT;
  v_bid_id   UUID;
  v_product_id UUID;
  v_product_scope UUID[];
  v_invalid_product UUID;
  v_alloc    jsonb;
BEGIN
  SELECT * INTO a FROM governance.action WHERE id = p_action_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'Action % not found', p_action_id; END IF;

  CASE a.category

    WHEN 'group.create' THEN
      IF (a.payload->>'slug') !~ '^[a-z0-9_]{2,40}$' THEN
        RAISE EXCEPTION 'Invalid group slug';
      END IF;

      v_product_scope := NULL;
      IF a.payload ? 'product_scope' AND jsonb_typeof(a.payload->'product_scope') = 'array' THEN
        v_product_scope := ARRAY(SELECT (jsonb_array_elements_text(a.payload->'product_scope'))::UUID);
        IF array_length(v_product_scope, 1) IS NOT NULL THEN
          SELECT ps INTO v_invalid_product
          FROM unnest(v_product_scope) ps
          WHERE NOT EXISTS (
            SELECT 1 FROM institution.product_config pc
            WHERE pc.institution_id = a.institution_id
              AND pc.product_id = ps
              AND pc.enabled = true
          )
          LIMIT 1;
          IF v_invalid_product IS NOT NULL THEN
            RAISE EXCEPTION 'Product % is not licensed for this institution', v_invalid_product;
          END IF;
        END IF;
      END IF;

      INSERT INTO institution."group"
        (institution_id, slug, label, description, module_permissions, product_scope, created_by)
      VALUES (
        a.institution_id, a.payload->>'slug',
        COALESCE(a.payload->>'label', a.payload->>'slug'),
        COALESCE(a.payload->>'description', ''),
        COALESCE(ARRAY(SELECT jsonb_array_elements_text(a.payload->'module_permissions')), '{}'::TEXT[]),
        v_product_scope,
        a.maker_id
      );

    WHEN 'group.update_modules' THEN
      v_product_scope := NULL;
      IF a.payload ? 'product_scope' AND jsonb_typeof(a.payload->'product_scope') = 'array' THEN
        v_product_scope := ARRAY(SELECT (jsonb_array_elements_text(a.payload->'product_scope'))::UUID);
        IF array_length(v_product_scope, 1) IS NOT NULL THEN
          SELECT ps INTO v_invalid_product
          FROM unnest(v_product_scope) ps
          WHERE NOT EXISTS (
            SELECT 1 FROM institution.product_config pc
            WHERE pc.institution_id = a.institution_id
              AND pc.product_id = ps
              AND pc.enabled = true
          )
          LIMIT 1;
          IF v_invalid_product IS NOT NULL THEN
            RAISE EXCEPTION 'Product % is not licensed for this institution', v_invalid_product;
          END IF;
        END IF;
      END IF;

      UPDATE institution."group"
      SET module_permissions = ARRAY(SELECT jsonb_array_elements_text(a.payload->'module_permissions')),
          product_scope = CASE
            WHEN a.payload ? 'product_scope' THEN v_product_scope
            ELSE product_scope   -- key absent in payload => leave untouched
          END
      WHERE id = (a.payload->>'group_id')::UUID AND institution_id = a.institution_id;
      IF NOT FOUND THEN RAISE EXCEPTION 'Group not found in this institution'; END IF;

    WHEN 'group.delete' THEN
      v_group_id := (a.payload->>'group_id')::UUID;
      SELECT count(*) INTO v_members FROM institution.member WHERE custom_group_id = v_group_id;
      IF v_members > 0 THEN
        RAISE EXCEPTION 'Group has % member(s) — reassign them first', v_members;
      END IF;
      DELETE FROM institution."group" WHERE id = v_group_id AND institution_id = a.institution_id;
      IF NOT FOUND THEN RAISE EXCEPTION 'Group not found in this institution'; END IF;

    WHEN 'user.create' THEN
      IF (a.payload->>'email') IS NULL THEN
        RAISE EXCEPTION 'user.create requires email in payload';
      END IF;
      IF (a.payload->>'custom_group_id') IS NULL THEN
        RAISE EXCEPTION 'user.create requires custom_group_id in payload';
      END IF;
      IF NOT EXISTS (
        SELECT 1 FROM institution."group"
        WHERE id = (a.payload->>'custom_group_id')::UUID AND institution_id = a.institution_id
      ) THEN
        RAISE EXCEPTION 'Group not found in this institution';
      END IF;

    WHEN 'user.assign_group' THEN
      IF NOT EXISTS (
        SELECT 1 FROM institution.member
        WHERE id = (a.payload->>'member_id')::UUID AND institution_id = a.institution_id
      ) THEN
        RAISE EXCEPTION 'Member not found in this institution';
      END IF;
      IF NOT EXISTS (
        SELECT 1 FROM institution."group"
        WHERE id = (a.payload->>'custom_group_id')::UUID AND institution_id = a.institution_id
      ) THEN
        RAISE EXCEPTION 'Group not found in this institution';
      END IF;
      UPDATE institution.member
      SET custom_group_id = (a.payload->>'custom_group_id')::UUID,
          member_role     = COALESCE(a.payload->>'member_role', member_role)
      WHERE id = (a.payload->>'member_id')::UUID AND institution_id = a.institution_id;

    WHEN 'bid.submit' THEN
      PERFORM marketplace.place_from_action(a);

    WHEN 'bid.improve' THEN
      PERFORM marketplace.improve_from_action(a);

    WHEN 'bid.withdraw' THEN
      UPDATE marketplace.bid
      SET status = 'withdrawn', withdrawn_at = now(), withdraw_reason = a.payload->>'reason', closed_reason = 'withdrawn'
      WHERE id = (a.payload->>'bid_id')::UUID AND institution_id = a.institution_id;

    WHEN 'benefit.create' THEN
      IF NULLIF(a.payload->>'cat_id', '') IS NULL THEN
        RAISE EXCEPTION 'benefit.create requires cat_id in payload';
      END IF;
      INSERT INTO institution.benefit (
        institution_id, product_id, cat_id,
        title, description, value_display, value_amount, value_unit,
        is_guaranteed, conditions, valid_from, valid_until,
        is_active, created_by
      ) VALUES (
        a.institution_id,
        NULLIF(a.payload->>'product_id', '')::UUID,
        NULLIF(a.payload->>'cat_id', '')::UUID,
        a.payload->>'title',
        NULLIF(a.payload->>'description', ''),
        NULLIF(a.payload->>'value_display', ''),
        NULLIF(a.payload->>'value_amount', '')::NUMERIC,
        NULLIF(a.payload->>'value_unit', ''),
        true,
        NULLIF(a.payload->>'conditions', ''),
        NULLIF(a.payload->>'valid_from',  '')::DATE,
        NULLIF(a.payload->>'valid_until', '')::DATE,
        true,
        a.maker_id
      );

    WHEN 'benefit.update' THEN
      UPDATE institution.benefit
      SET
        cat_id        = COALESCE(NULLIF(a.payload->>'cat_id',        '')::UUID, cat_id),
        title         = COALESCE(NULLIF(a.payload->>'title',         ''),       title),
        description   = NULLIF(a.payload->>'description',   ''),
        value_display = NULLIF(a.payload->>'value_display',  ''),
        value_amount  = NULLIF(a.payload->>'value_amount', '')::NUMERIC,
        value_unit    = NULLIF(a.payload->>'value_unit', ''),
        conditions    = NULLIF(a.payload->>'conditions',     ''),
        valid_from    = NULLIF(a.payload->>'valid_from',     '')::DATE,
        valid_until   = NULLIF(a.payload->>'valid_until',    '')::DATE,
        updated_at    = now()
      WHERE id = (a.payload->>'benefit_id')::UUID
        AND institution_id = a.institution_id;
      IF NOT FOUND THEN RAISE EXCEPTION 'Benefit not found'; END IF;

    WHEN 'benefit.delete' THEN
      UPDATE institution.benefit
      SET is_active = false, updated_at = now()
      WHERE id = (a.payload->>'benefit_id')::UUID
        AND institution_id = a.institution_id;
      IF NOT FOUND THEN RAISE EXCEPTION 'Benefit not found'; END IF;

    ELSE
      RAISE EXCEPTION 'No executor for category %', a.category;
  END CASE;
END;
$function$;
CREATE OR REPLACE FUNCTION institution.apply_workflow_change(a governance.action)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  p         constant jsonb := a.payload;
  v_id      uuid := (p ->> 'template_id')::uuid;
  v_problem text;
  v_stage   uuid;
  s record; d record;
  v_docs    jsonb := '[]';       -- every document with the id of its stage, new stages included
BEGIN
  PERFORM 1 FROM institution.pipeline_template t WHERE t.id = v_id AND t.institution_id = a.institution_id FOR UPDATE;
  v_problem := institution.workflow_change_problem(a.institution_id, p);
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'WORKFLOW_REFUSED: %', v_problem; END IF;

  IF v_id IS NULL THEN
    IF p ->> 'product_code' IS NULL THEN
      UPDATE institution.pipeline_template SET is_default = false WHERE institution_id = a.institution_id AND is_default;
    END IF;
    INSERT INTO institution.pipeline_template (institution_id, name, description, product_code, is_default, is_active, created_by)
    VALUES (a.institution_id, p ->> 'name', p ->> 'description', p ->> 'product_code', p ->> 'product_code' IS NULL,
            (p ->> 'is_active')::boolean, a.maker_id)
    RETURNING id INTO v_id;
    UPDATE governance.action SET resource_id = v_id WHERE id = a.id;   -- the history finds it
  ELSE
    UPDATE institution.pipeline_template
       SET name = p ->> 'name', description = p ->> 'description', is_active = (p ->> 'is_active')::boolean, updated_at = now()
     WHERE id = v_id;
  END IF;

  -- Out of the checklist first: deals that already collected one keep it (db/027).
  UPDATE institution.doc_requirement r SET is_active = false, updated_at = now()
   WHERE r.template_id = v_id AND r.is_active AND r.credit_decision_id IS NULL
     AND NOT EXISTS (SELECT 1 FROM institution.workflow_documents(p) x WHERE x.id = r.id::text);
  DELETE FROM institution.pipeline_stage_def x
   WHERE x.template_id = v_id
     AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'stages') j WHERE j ->> 'id' = x.id::text);

  -- A position is unique at every moment: make room before giving out the new ones.
  UPDATE institution.pipeline_stage_def SET position = -position WHERE template_id = v_id;
  FOR s IN SELECT value AS j, ordinality AS n FROM jsonb_array_elements(p -> 'stages') WITH ORDINALITY LOOP
    IF s.j ->> 'id' IS NULL THEN
      INSERT INTO institution.pipeline_stage_def (template_id, institution_id, stage_key, label, description, position, sla_hours,
          requires_maker_checker, requires_documents, approval_route, decision_source, borrower_label, borrower_visible, department_key, alongside, only_when)
      VALUES (v_id, a.institution_id, (s.j ->> 'stage_key')::institution.stage_key_enum, s.j ->> 'label', s.j ->> 'description', s.n,
          (s.j ->> 'sla_hours')::int, (s.j ->> 'requires_maker_checker')::boolean, jsonb_array_length(s.j -> 'documents') > 0,
          (s.j ->> 'approval_route')::boolean, s.j ->> 'decision_source', s.j ->> 'borrower_label', (s.j ->> 'borrower_visible')::boolean, s.j ->> 'department', coalesce((s.j ->> 'alongside')::boolean, false), nullif(s.j -> 'only_when', 'null'))
      RETURNING id INTO v_stage;
    ELSE
      v_stage := (s.j ->> 'id')::uuid;
      UPDATE institution.pipeline_stage_def
         SET stage_key = (s.j ->> 'stage_key')::institution.stage_key_enum, label = s.j ->> 'label', description = s.j ->> 'description',
             position = s.n, sla_hours = (s.j ->> 'sla_hours')::int,
             requires_maker_checker = (s.j ->> 'requires_maker_checker')::boolean,
             requires_documents = jsonb_array_length(s.j -> 'documents') > 0,
             approval_route = (s.j ->> 'approval_route')::boolean, decision_source = s.j ->> 'decision_source',
             borrower_label = s.j ->> 'borrower_label', borrower_visible = (s.j ->> 'borrower_visible')::boolean,
             department_key = s.j ->> 'department', alongside = coalesce((s.j ->> 'alongside')::boolean, false), only_when = nullif(s.j -> 'only_when', 'null')
       WHERE id = v_stage AND template_id = v_id;
    END IF;
    SELECT v_docs || coalesce(jsonb_agg(x.value || jsonb_build_object('stage', v_stage, 'n', s.n * 100 + x.ordinality)), '[]')
      INTO v_docs FROM jsonb_array_elements(s.j -> 'documents') WITH ORDINALITY x;
  END LOOP;
  SELECT v_docs || coalesce(jsonb_agg(x.value || jsonb_build_object('stage', NULL, 'n', 100000 + x.ordinality)), '[]')
    INTO v_docs FROM jsonb_array_elements(p -> 'documents') WITH ORDINALITY x;

  FOR d IN SELECT value AS j FROM jsonb_array_elements(v_docs) LOOP
    IF d.j ->> 'id' IS NULL THEN
      INSERT INTO institution.doc_requirement (institution_id, template_id, stage_def_id, name, description, provided_by, mandatory,
                                               position, document_type, max_age_days)
      VALUES (a.institution_id, v_id, (d.j ->> 'stage')::uuid, d.j ->> 'name', d.j ->> 'description', d.j ->> 'provided_by',
              (d.j ->> 'mandatory')::boolean, (d.j ->> 'n')::int, d.j ->> 'document_type', (d.j ->> 'max_age_days')::int);
    ELSE
      -- Only what changed: each update of a document is told to the clients of its open deals.
      UPDATE institution.doc_requirement r
         SET stage_def_id = (d.j ->> 'stage')::uuid, name = d.j ->> 'name', description = d.j ->> 'description',
             provided_by = d.j ->> 'provided_by', mandatory = (d.j ->> 'mandatory')::boolean, position = (d.j ->> 'n')::int,
             document_type = d.j ->> 'document_type', max_age_days = (d.j ->> 'max_age_days')::int, updated_at = now()
       WHERE r.id = (d.j ->> 'id')::uuid AND r.template_id = v_id
         AND (r.stage_def_id, r.name, r.description, r.provided_by, r.mandatory, r.position, r.document_type, r.max_age_days)
             IS DISTINCT FROM ((d.j ->> 'stage')::uuid, d.j ->> 'name', d.j ->> 'description', d.j ->> 'provided_by',
                               (d.j ->> 'mandatory')::boolean, (d.j ->> 'n')::int, d.j ->> 'document_type', (d.j ->> 'max_age_days')::int);
    END IF;
  END LOOP;
END $function$;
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
  if split_part(v_action.category, '.', 1) in ('four_eyes', 'api_key', 'webhook', 'approval', 'workflow')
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
$function$;
CREATE OR REPLACE FUNCTION institution.can_look_after(p_member uuid, p_request uuid)
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT coalesce((SELECT m.active AND m.deactivated_at IS NULL AND coalesce(m.member_role, '') <> 'viewer'
           AND (m.is_primary_admin OR coalesce(sg.slug, '') = 'institution_admin'
                OR coalesce(cg.module_permissions, sg.module_permissions, '{}') && ARRAY['inst:marketplace', '*'])
           AND (cg.product_scope IS NULL OR cardinality(cg.product_scope) = 0 OR r.product_id = ANY (cg.product_scope))
           AND NOT EXISTS (SELECT 1 FROM institution.member_away a JOIN institution.institution i ON i.id = a.institution_id
                            WHERE a.member_id = m.id AND (a.until IS NULL OR a.until >= (now() AT TIME ZONE i.timezone)::date))
      FROM institution.member m CROSS JOIN marketplace.request r
      LEFT JOIN institution."group" cg ON cg.id = m.custom_group_id LEFT JOIN institution.system_group sg ON sg.id = m.group_id
     WHERE m.id = p_member AND r.id = p_request), false)
$function$;
CREATE OR REPLACE FUNCTION institution.can_work_on(p_member uuid, p_pipeline uuid)
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT coalesce((SELECT m.active AND m.deactivated_at IS NULL AND coalesce(m.member_role, '') <> 'viewer'
           AND (m.is_primary_admin OR coalesce(sg.slug, '') = 'institution_admin'
                OR coalesce(cg.module_permissions, sg.module_permissions, '{}') && ARRAY['inst:pipeline', '*'])
           AND (cg.product_scope IS NULL OR cardinality(cg.product_scope) = 0 OR r.product_id = ANY (cg.product_scope))
      FROM institution.member m JOIN marketplace.loan_pipeline l ON l.id = p_pipeline AND l.institution_id = m.institution_id
      JOIN marketplace.request r ON r.id = l.request_id
      LEFT JOIN institution."group" cg ON cg.id = m.custom_group_id LEFT JOIN institution.system_group sg ON sg.id = m.group_id
     WHERE m.id = p_member), false)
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
CREATE OR REPLACE FUNCTION institution.departments_problem(p_institution uuid, p jsonb)
 RETURNS text
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE d jsonb; t text; names text[] := '{}'; keys text[] := '{}'; k text;
BEGIN
  IF p IS NOT NULL AND p <> 'null' THEN
    IF jsonb_typeof(p) <> 'object' OR p - ARRAY['departments', 'reassign', 'see'] <> '{}' OR jsonb_typeof(p -> 'departments') IS DISTINCT FROM 'array' THEN RETURN 'Send the departments.'; END IF;
    IF jsonb_array_length(p -> 'departments') NOT BETWEEN 1 AND 30 THEN RETURN 'Use 1 to 30 departments.'; END IF;
    IF NOT coalesce(p ->> 'reassign' IN ('heads', 'checkers') AND p ->> 'see' IN ('all', 'theirs'), false) THEN RETURN 'Choose who can reassign and who sees a deal.'; END IF;
    FOR d IN SELECT x FROM jsonb_array_elements(p -> 'departments') x LOOP
      IF jsonb_typeof(d) <> 'object' OR d - ARRAY['key', 'name', 'people', 'checkers', 'heads', 'give'] <> '{}' THEN RETURN 'A department has something we don''t know.'; END IF;
      IF NOT coalesce(d ->> 'key' ~ '^[a-z0-9_]{1,30}$', false) OR d ->> 'key' = ANY (keys) THEN RETURN 'Every department needs a key of its own.'; END IF;
      keys := keys || (d ->> 'key');
      t := btrim(coalesce(d ->> 'name', ''));
      IF length(t) NOT BETWEEN 1 AND 40 THEN RETURN 'Give every department a name of up to 40 characters.'; END IF;
      IF lower(t) = ANY (names) THEN RETURN 'Two departments are called ' || t || '.'; END IF;
      names := names || lower(t);
      FOREACH k IN ARRAY ARRAY['people', 'checkers', 'heads'] LOOP
        IF jsonb_typeof(d -> k) IS DISTINCT FROM 'array' OR jsonb_array_length(d -> k) > 500 THEN RETURN t || ': choose its people, checkers and heads.'; END IF;
      END LOOP;
      IF d -> 'heads' = '[]' THEN RETURN t || ': add a head. They give out the work and hear when it is late.'; END IF;
      IF EXISTS (SELECT 1 FROM jsonb_array_elements_text((d -> 'people') || (d -> 'checkers') || (d -> 'heads')) x
                  WHERE NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id::text = x AND m.institution_id = p_institution)) THEN RETURN t || ': someone in it is not in your bank.'; END IF;
      IF NOT coalesce(d ->> 'give' IN ('head', 'open', 'turn', 'least'), false) THEN RETURN t || ': choose how its work is shared.'; END IF;
      IF d ->> 'give' IN ('turn', 'least') THEN
        IF d -> 'people' = '[]' THEN RETURN t || ': add the people who share the work.'; END IF;
      END IF;
    END LOOP;
  END IF;
  -- What the workflows count on. An open step of a department that is gone is then anyone's, as before.
  SELECT string_agg(DISTINCT '"' || s.label || '"', ', ') INTO t FROM institution.pipeline_stage_def s
   WHERE s.institution_id = p_institution AND s.department_key IS NOT NULL AND NOT s.department_key = ANY (keys);
  IF t IS NOT NULL THEN RETURN 'Still used by these steps: ' || t || '. Give them another department first, in Deal workflows.'; END IF;
  SELECT x.said INTO t FROM institution.pipeline_stage_def s CROSS JOIN LATERAL (SELECT institution.department_too_small(p, s.department_key, s.label) AS said) x
   WHERE s.institution_id = p_institution AND s.requires_maker_checker AND NOT s.approval_route AND x.said IS NOT NULL ORDER BY s.label LIMIT 1;
  RETURN t;
END $function$;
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
CREATE OR REPLACE FUNCTION institution.live_departments(p_institution uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT policy FROM institution.department_policy WHERE institution_id = p_institution AND is_live
$function$;
CREATE OR REPLACE FUNCTION institution.live_section_policy(p_institution uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT policy FROM institution.section_policy WHERE institution_id = p_institution AND is_live
$function$;
CREATE OR REPLACE FUNCTION institution.member_sees_request(p_member uuid, p_request uuid)
 RETURNS boolean
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE m record; pol jsonb; at_ marketplace.request_section%rowtype; s jsonb; v_key text; deal uuid; v_theirs boolean;
BEGIN
  IF p_request IS NULL THEN RETURN NULL; END IF;
  SELECT x.institution_id, x.auth_user_id, (x.is_primary_admin OR coalesce(g.slug, '') = 'institution_admin') AS is_admin INTO m
    FROM institution.member x LEFT JOIN institution.system_group g ON g.id = x.group_id WHERE x.id = p_member;
  IF NOT FOUND OR integration.kept_from(m.institution_id, p_request) THEN RETURN false; END IF;
  pol := institution.live_section_policy(m.institution_id);
  v_theirs := institution.deals_are_theirs(m.institution_id);
  IF (pol IS NULL AND (NOT v_theirs OR m.is_admin)) OR (m.is_admin AND (pol ->> 'admins')::boolean) THEN RETURN true; END IF;
  SELECT l.id INTO deal FROM marketplace.loan_pipeline l WHERE l.request_id = p_request AND l.institution_id = m.institution_id LIMIT 1;
  IF pol IS NULL THEN  -- departments without sections: before it is a deal everyone shares it
    RETURN deal IS NULL OR institution.works_on_deal(p_member, deal)
        OR EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = p_request AND b.institution_id = m.institution_id AND b.submitted_by IN (p_member, m.auth_user_id));
  END IF;
  SELECT * INTO at_ FROM marketplace.request_section x WHERE x.institution_id = m.institution_id AND x.request_id = p_request;
  -- Not sorted: from before, or in the second before it is. Without the add-on nothing is sorted, so the list is shared.
  IF NOT FOUND AND NOT institution.sections_on(m.institution_id) AND NOT (v_theirs AND deal IS NOT NULL) THEN RETURN true; END IF;
  v_key := coalesce(at_.section_key, pol ->> 'default');
  s := institution.section_of(pol, v_key);
  IF at_.owner_id = p_member THEN RETURN true; END IF;
  IF institution.in_section(s, p_member) AND (s ->> 'see' = 'section' OR (s -> 'heads') ? p_member::text OR at_.owner_id IS NULL) THEN RETURN true; END IF;
  IF pol ->> 'others' = 'all' OR (pol ->> 'others' = 'default' AND v_key = pol ->> 'default') THEN
    IF NOT EXISTS (SELECT 1 FROM jsonb_array_elements(pol -> 'sections') x WHERE institution.in_section(x, p_member)) THEN RETURN true; END IF;
  END IF;
  IF deal IS NULL THEN RETURN false; END IF;
  -- Whoever must act on a deal sees it: a step of theirs, something they were asked, or its credit.
  RETURN (pol ->> 'deals' = 'all' AND NOT v_theirs) OR institution.works_on_deal(p_member, deal);
END $function$;
CREATE OR REPLACE FUNCTION institution.my_other_requests()
 RETURNS SETOF uuid
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE me record; pol jsonb; v_theirs boolean; v_mine text[];
BEGIN
  SELECT * INTO me FROM institution.current_member_ctx_v2();
  pol := institution.live_section_policy(me.institution_id);
  v_theirs := institution.deals_are_theirs(me.institution_id);
  -- Not sorted yet, or from before.
  IF NOT institution.sections_on(me.institution_id) OR pol ->> 'default' = ANY (institution.my_sections(false)) THEN
    RETURN QUERY SELECT r.id FROM marketplace.request r
      WHERE (r.status IN ('open', 'bidding') OR EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = r.id AND b.institution_id = me.institution_id))
        AND NOT EXISTS (SELECT 1 FROM marketplace.request_section q WHERE q.request_id = r.id AND q.institution_id = me.institution_id)
        AND NOT (v_theirs AND EXISTS (SELECT 1 FROM marketplace.loan_pipeline l WHERE l.request_id = r.id AND l.institution_id = me.institution_id));
  END IF;
  -- Without sections, whoever made the offer keeps seeing it.
  IF pol IS NULL THEN
    RETURN QUERY SELECT b.request_id FROM marketplace.bid b WHERE b.institution_id = me.institution_id AND b.submitted_by IN (me.member_id, auth.uid());
  END IF;
  -- Deals: everyone's, or those I work on.
  IF coalesce(pol ->> 'deals', 'all') = 'all' AND NOT v_theirs THEN
    RETURN QUERY SELECT l.request_id FROM marketplace.loan_pipeline l WHERE l.institution_id = me.institution_id;
  ELSE
    SELECT coalesce(array_agg(d ->> 'key'), '{}') INTO v_mine FROM jsonb_array_elements(institution.live_departments(me.institution_id) -> 'departments') d WHERE institution.in_department(d, me.member_id);
    RETURN QUERY SELECT l.request_id FROM marketplace.loan_pipeline l JOIN marketplace.pipeline_stage_instance s ON s.pipeline_id = l.id
                  WHERE l.institution_id = me.institution_id AND s.started_at IS NOT NULL AND (s.owner_id = me.member_id OR s.department_key = ANY (v_mine));
    RETURN QUERY SELECT l.request_id FROM marketplace.deal_task k JOIN marketplace.loan_pipeline l ON l.id = k.pipeline_id
                  WHERE l.institution_id = me.institution_id AND me.member_id IN (k.assignee_id, k.asked_by);
    RETURN QUERY SELECT l.request_id FROM institution.approval_instance i JOIN marketplace.loan_pipeline l ON l.id = i.entity_id AND l.institution_id = i.institution_id
                  WHERE i.institution_id = me.institution_id AND institution.decides_on(i.id, me.member_id);
  END IF;
END $function$;
CREATE OR REPLACE FUNCTION institution.my_sections(p_whole boolean)
 RETURNS text[]
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  WITH me AS (SELECT c.member_id, p.policy AS pol FROM institution.current_member_ctx_v2() c JOIN institution.section_policy p ON p.institution_id = c.institution_id AND p.is_live AND p.policy IS NOT NULL),
  s AS (SELECT me.member_id, me.pol, x AS s FROM me, jsonb_array_elements(me.pol -> 'sections') x),
  inside AS (SELECT coalesce(bool_or(institution.in_section(s.s, s.member_id)), false) AS yes FROM s)
  SELECT coalesce(array_agg(s.s ->> 'key'), '{}') FROM s, inside
   WHERE (institution.in_section(s.s, s.member_id) AND (NOT p_whole OR s.s ->> 'see' = 'section' OR (s.s -> 'heads') ? s.member_id::text))
      OR (NOT inside.yes AND (s.pol ->> 'others' = 'all' OR (s.pol ->> 'others' = 'default' AND s.s ->> 'key' = s.pol ->> 'default')))
$function$;
CREATE OR REPLACE FUNCTION institution.net_worth_used(p_institution uuid)
 RETURNS TABLE(name text, amount numeric)
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT 'Client tiers', v FROM institution.client_tiers t, institution.net_worth_named(t.policy) v WHERE t.institution_id = p_institution AND t.is_live AND v <> 0
  UNION SELECT 'Sections', v FROM institution.section_policy s, institution.net_worth_named(s.policy) v WHERE s.institution_id = p_institution AND s.is_live AND v <> 0
  UNION SELECT 'Automatic offers, ' || r.name, v FROM autobid.rule r JOIN autobid.rule_version x ON x.id IN (r.live_version_id, r.current_version_id), institution.net_worth_named(x.predicate) v
   WHERE r.institution_id = p_institution AND r.status <> 'retired' AND v <> 0
$function$;
CREATE OR REPLACE FUNCTION institution.no_section_walls()
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT coalesce((SELECT CASE WHEN p.policy IS NULL THEN c.is_admin OR NOT institution.deals_are_theirs(c.institution_id) ELSE c.is_admin AND (p.policy ->> 'admins')::boolean END
                     FROM institution.current_member_ctx_v2() c LEFT JOIN institution.section_policy p ON p.institution_id = c.institution_id AND p.is_live), true)
$function$;
CREATE OR REPLACE FUNCTION institution.place_request(p_institution uuid, p_request uuid, p_quiet boolean DEFAULT false)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE pol jsonb := institution.live_section_policy(p_institution); w jsonb; v_name text;
BEGIN
  IF pol IS NULL THEN RETURN false; END IF;
  w := institution.route_request(pol, institution.routing_facts(p_institution, p_request));
  v_name := institution.section_of(pol, w ->> 'section') ->> 'name';
  INSERT INTO marketplace.request_section (institution_id, request_id, section_key, section_name, why, offered_at, offered_by, owner_id)
  SELECT p_institution, p_request, w ->> 'section', v_name, w, b.at, b.who, b.who FROM (SELECT 1) one LEFT JOIN LATERAL (
    -- From before sections: whoever made the offer has it.
    SELECT b.created_at AS at, m.id AS who FROM marketplace.bid b LEFT JOIN institution.member m ON m.institution_id = b.institution_id AND b.submitted_by IN (m.id, m.auth_user_id)
     WHERE b.request_id = p_request AND b.institution_id = p_institution ORDER BY b.created_at LIMIT 1) b ON true
  ON CONFLICT DO NOTHING;
  IF NOT FOUND THEN RETURN false; END IF;
  INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name) VALUES (p_institution, p_request, 'placed', v_name);
  IF EXISTS (SELECT 1 FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id
              WHERE q.institution_id = p_institution AND q.request_id = p_request AND q.offered_at IS NULL AND r.status IN ('open', 'bidding')) THEN
    PERFORM institution.settle_request(p_institution, p_request, p_quiet);
  END IF;
  RETURN true;
END $function$;
CREATE OR REPLACE FUNCTION institution.request_section(p_institution uuid, p_member uuid, p_request uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT jsonb_build_object('key', q.section_key, 'name', q.section_name, 'owner_id', q.owner_id, 'owner', coalesce(o.full_name, o.email), 'mine', q.owner_id IS NOT DISTINCT FROM p_member AND p_member IS NOT NULL,
           'due_at', CASE WHEN q.offered_at IS NULL AND q.declined_at IS NULL THEN q.due_at END, 'late', q.offered_at IS NULL AND q.declined_at IS NULL AND coalesce(q.due_at < now(), false),
           'auto', coalesce((x.s ->> 'auto')::boolean, true), 'rule', q.why -> 'rule', 'met', q.why -> 'met',
           'can_take', x.acts AND q.owner_id IS NULL AND institution.in_section(x.s, p_member),
           'can_give', x.acts AND x.lead, 'can_move', x.acts AND (x.lead OR (x.pol ->> 'pass_on' = 'anyone' AND institution.in_section(x.s, p_member))) AND jsonb_array_length(x.pol -> 'sections') > 1,
           'can_put_back', x.acts AND q.owner_id IS NOT NULL AND (x.lead OR q.owner_id = p_member),
           'can_offer', x.s ->> 'offer' IS DISTINCT FROM 'owner' OR x.lead OR coalesce(q.owner_id = p_member, false))
    FROM marketplace.request_section q
    LEFT JOIN institution.member o ON o.id = q.owner_id
    CROSS JOIN LATERAL (SELECT institution.live_section_policy(p_institution) AS pol) p0
    CROSS JOIN LATERAL (SELECT p0.pol, institution.section_of(p0.pol, q.section_key) AS s) p1
    CROSS JOIN LATERAL (SELECT p1.pol, p1.s, coalesce((p1.s -> 'heads') ? p_member::text, false) OR EXISTS (
        SELECT 1 FROM institution.member m LEFT JOIN institution.system_group g ON g.id = m.group_id
         WHERE m.id = p_member AND (m.is_primary_admin OR g.slug = 'institution_admin') AND (p1.pol ->> 'admins')::boolean) AS lead,
        NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id = p_member AND m.member_role = 'viewer') AND p_member IS NOT NULL AS acts) x
   WHERE q.institution_id = p_institution AND q.request_id = p_request AND x.pol IS NOT NULL
$function$;
CREATE OR REPLACE FUNCTION institution.reshare(p_institution uuid, p_request uuid, p_not uuid)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE s jsonb; who uuid; v_name text;
BEGIN
  SELECT institution.section_of(institution.live_section_policy(p_institution), section_key), section_name INTO s, v_name FROM marketplace.request_section WHERE institution_id = p_institution AND request_id = p_request;
  who := institution.next_in_section(p_institution, s, p_request, p_not);
  UPDATE marketplace.request_section SET owner_id = who, owned_at = CASE WHEN who IS NOT NULL THEN clock_timestamp() END WHERE institution_id = p_institution AND request_id = p_request;
  IF who IS NOT NULL THEN
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id) VALUES (p_institution, p_request, 'given', v_name, who);
    PERFORM institution.tell_section(p_institution, jsonb_build_array(who), 'request_given', 'A request for you', p_request);
  ELSIF s IS NOT NULL THEN
    PERFORM institution.tell_section(p_institution, (s -> 'heads') - p_not::text, 'request_given', 'Nobody has this request in ' || v_name, p_request);
  END IF;
END $function$;
CREATE OR REPLACE FUNCTION institution.route_request(p_policy jsonb, p_facts jsonb)
 RETURNS jsonb
 LANGUAGE sql
 IMMUTABLE
 SET search_path TO 'pg_catalog'
AS $function$
  SELECT coalesce(
    (SELECT jsonb_build_object('section', r ->> 'section', 'rule', i, 'met',
              (SELECT jsonb_agg(c || jsonb_build_object('actual', coalesce(p_facts -> ((c ->> 'field') || '_band'), p_facts -> (c ->> 'field'))) ORDER BY n) FROM jsonb_array_elements(r -> 'when') WITH ORDINALITY o(c, n)))
       FROM jsonb_array_elements(p_policy -> 'rules') WITH ORDINALITY o(r, i)
      WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(r -> 'when') c WHERE institution.client_tier_condition(p_facts, c) IS NOT TRUE)
      ORDER BY i LIMIT 1),
    jsonb_build_object('section', p_policy ->> 'default', 'rule', NULL, 'met', '[]'::jsonb))
$function$;
CREATE OR REPLACE FUNCTION institution.run_sections()
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE b record; r record; placed int := 0; shared int := 0; told int := 0; moved int := 0;
BEGIN
  IF NOT pg_try_advisory_xact_lock(hashtextextended('run_sections', 0)) THEN RETURN NULL; END IF;
  FOR b IN SELECT p.institution_id AS id, p.policy FROM institution.section_policy p WHERE p.is_live AND p.policy IS NOT NULL AND institution.sections_on(p.institution_id) LOOP
    FOR r IN SELECT x.id FROM marketplace.request x WHERE x.status IN ('open', 'bidding') AND x.bid_window_closes_at > now() AND x.country = institution.home_market(b.id)
              AND (x.test_for IS NULL OR x.test_for = b.id) AND NOT integration.kept_from(b.id, x.id) AND NOT EXISTS (SELECT 1 FROM marketplace.request_section q WHERE q.institution_id = b.id AND q.request_id = x.id)
              ORDER BY x.created_at LIMIT 500 LOOP
      IF institution.place_request(b.id, r.id) THEN placed := placed + 1; END IF;
    END LOOP;
    PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || b.id, 0));
    FOR r IN SELECT q.*, institution.section_of(b.policy, q.section_key) AS s, x.bid_window_closes_at FROM marketplace.request_section q JOIN marketplace.request x ON x.id = q.request_id
              WHERE q.institution_id = b.id AND q.offered_at IS NULL AND q.declined_at IS NULL AND x.status = 'bidding' AND x.bid_window_closes_at > now() ORDER BY q.placed_at LOOP
      IF r.move_at < now() AND institution.section_of(b.policy, r.move_to) IS NOT NULL THEN
        UPDATE marketplace.request_section SET section_key = r.move_to, why = '{"moved": true}' WHERE institution_id = b.id AND request_id = r.request_id;
        INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, reason) VALUES (b.id, r.request_id, 'moved', institution.section_of(b.policy, r.move_to) ->> 'name', 'No answer in time');
        PERFORM institution.settle_request(b.id, r.request_id, false);
        moved := moved + 1; CONTINUE;
      END IF;
      IF r.due_at < now() AND r.late_told_at IS NULL THEN
        UPDATE marketplace.request_section SET late_told_at = now() WHERE institution_id = b.id AND request_id = r.request_id;
        INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id) VALUES (b.id, r.request_id, 'late', r.section_name, r.owner_id);
        PERFORM institution.tell_section(b.id, (r.s -> 'heads') || coalesce(to_jsonb(r.owner_id), '[]'), 'request_late', 'No answer yet in ' || r.section_name, r.request_id);
        told := told + 1;
      END IF;
      -- Left the bank or the section; or nobody could take it when it came. Being away alone does not take a request from anyone.
      IF (r.owner_id IS NOT NULL AND (NOT institution.in_section(r.s, r.owner_id) OR NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id = r.owner_id AND m.active AND m.deactivated_at IS NULL)))
         OR (r.owner_id IS NULL AND institution.next_in_section(b.id, r.s, r.request_id) IS NOT NULL) THEN
        PERFORM institution.reshare(b.id, r.request_id, r.owner_id);
        shared := shared + 1;
      END IF;
    END LOOP;
  END LOOP;
  RETURN jsonb_build_object('placed', placed, 'shared', shared, 'late', told, 'moved', moved);
END $function$;
CREATE OR REPLACE FUNCTION institution.section_act(p_request uuid, p_what text, p_to_member uuid DEFAULT NULL::uuid, p_to_section text DEFAULT NULL::text, p_reason text DEFAULT NULL::text)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE me record; now_ jsonb; pol jsonb; s jsonb; v_reason text := nullif(btrim(p_reason), '');
BEGIN
  SELECT * INTO me FROM institution.current_member_ctx_v2();
  IF NOT FOUND THEN RAISE EXCEPTION 'SECTION_REFUSED: Not an active member of the bank.'; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || me.institution_id, 0));
  IF NOT institution.sees_request(p_request) THEN RAISE EXCEPTION 'SECTION_NOT_FOUND'; END IF;
  now_ := institution.request_section(me.institution_id, me.member_id, p_request);
  IF now_ IS NULL THEN RAISE EXCEPTION 'SECTION_NOT_FOUND'; END IF;
  IF length(v_reason) > 300 THEN RAISE EXCEPTION 'SECTION_REFUSED: Keep the reason under 300 characters.'; END IF;
  pol := institution.live_section_policy(me.institution_id);
  s := institution.section_of(pol, now_ ->> 'key');

  IF p_what = 'take' THEN
    IF now_ ->> 'owner_id' IS NOT NULL THEN RAISE EXCEPTION 'SECTION_REFUSED: % already has it.', CASE WHEN (now_ ->> 'mine')::boolean THEN 'You' ELSE now_ ->> 'owner' END; END IF;
    IF NOT (now_ ->> 'can_take')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: Only people in % can take it.', now_ ->> 'name'; END IF;
    UPDATE marketplace.request_section SET owner_id = me.member_id, owned_at = clock_timestamp() WHERE institution_id = me.institution_id AND request_id = p_request;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id, by_member) VALUES (me.institution_id, p_request, 'taken', now_ ->> 'name', me.member_id, me.member_id);
  ELSIF p_what = 'give' THEN
    IF NOT (now_ ->> 'can_give')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: Only a head of % can give it to someone.', now_ ->> 'name'; END IF;
    IF p_to_member IS NULL OR NOT institution.in_section(s, p_to_member) THEN RAISE EXCEPTION 'SECTION_REFUSED: Choose someone in %.', now_ ->> 'name'; END IF;
    IF NOT institution.can_look_after(p_to_member, p_request) THEN RAISE EXCEPTION 'SECTION_REFUSED: They are away, or can''t price this product.'; END IF;
    IF now_ ->> 'owner_id' = p_to_member::text THEN RAISE EXCEPTION 'SECTION_REFUSED: They already have it.'; END IF;
    UPDATE marketplace.request_section SET owner_id = p_to_member, owned_at = clock_timestamp() WHERE institution_id = me.institution_id AND request_id = p_request;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id, by_member, reason) VALUES (me.institution_id, p_request, 'given', now_ ->> 'name', p_to_member, me.member_id, v_reason);
    IF p_to_member <> me.member_id THEN PERFORM institution.tell_section(me.institution_id, jsonb_build_array(p_to_member), 'request_given', 'A request for you', p_request); END IF;
  ELSIF p_what = 'put_back' THEN
    IF NOT (now_ ->> 'can_put_back')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: Only the person who has it, or a head of section, can put it back.'; END IF;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member, reason) VALUES (me.institution_id, p_request, 'put_back', now_ ->> 'name', me.member_id, v_reason);
    PERFORM institution.reshare(me.institution_id, p_request, (now_ ->> 'owner_id')::uuid);
  ELSIF p_what = 'move' THEN
    IF NOT (now_ ->> 'can_move')::boolean THEN RAISE EXCEPTION 'SECTION_REFUSED: Only a head of % can move it.', now_ ->> 'name'; END IF;
    s := institution.section_of(pol, p_to_section);
    IF s IS NULL OR p_to_section = now_ ->> 'key' THEN RAISE EXCEPTION 'SECTION_REFUSED: Choose another section.'; END IF;
    IF v_reason IS NULL THEN RAISE EXCEPTION 'SECTION_REFUSED: Say why it moves. The other section reads it.'; END IF;
    UPDATE marketplace.request_section SET section_key = p_to_section, why = jsonb_build_object('moved', true) WHERE institution_id = me.institution_id AND request_id = p_request;
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member, reason) VALUES (me.institution_id, p_request, 'moved', s ->> 'name', me.member_id, v_reason);
    PERFORM institution.settle_request(me.institution_id, p_request, false);
  ELSE RAISE EXCEPTION 'SECTION_REFUSED: Unknown step.';
  END IF;
END $function$;
CREATE OR REPLACE FUNCTION institution.section_banks_for(p_request uuid)
 RETURNS SETOF uuid
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT p.institution_id FROM institution.section_policy p JOIN marketplace.request r ON r.id = p_request
   WHERE p.is_live AND p.policy IS NOT NULL AND (r.test_for IS NULL OR r.test_for = p.institution_id) AND NOT integration.kept_from(p.institution_id, r.id)
     AND r.country = institution.home_market(p.institution_id) AND institution.sections_on(p.institution_id)
$function$;
CREATE OR REPLACE FUNCTION institution.section_policy_problem(p_institution uuid, p jsonb)
 RETURNS text
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE s jsonb; r jsonb; c jsonb; t text; l jsonb; keys text[]; names text[] := '{}'; at_ text; fields jsonb; i int := 0; d text;
BEGIN
  IF p IS NULL OR p = 'null' THEN RETURN NULL; END IF;
  IF jsonb_typeof(p) <> 'object' OR p - ARRAY['sections', 'rules', 'default', 'others', 'admins', 'pass_on', 'deals', 'hours'] <> '{}'
     OR jsonb_typeof(p -> 'sections') IS DISTINCT FROM 'array' OR jsonb_typeof(p -> 'rules') IS DISTINCT FROM 'array' THEN RETURN 'Send the sections and the rules.'; END IF;
  IF jsonb_array_length(p -> 'sections') NOT BETWEEN 1 AND 20 THEN RETURN 'Use 1 to 20 sections.'; END IF;
  SELECT array_agg(x ->> 'key') INTO keys FROM jsonb_array_elements(p -> 'sections') x;
  IF cardinality(keys) <> (SELECT count(DISTINCT k) FROM unnest(keys) k WHERE k ~ '^[a-z0-9_]{1,30}$') THEN RETURN 'Every section needs a key of its own.'; END IF;
  FOR s IN SELECT x FROM jsonb_array_elements(p -> 'sections') x LOOP
    IF jsonb_typeof(s) <> 'object' OR s - ARRAY['key', 'name', 'people', 'heads', 'give', 'see', 'offer', 'auto', 'tell', 'late'] <> '{}' THEN RETURN 'A section has something we don''t know.'; END IF;
    t := btrim(coalesce(s ->> 'name', ''));
    IF length(t) NOT BETWEEN 1 AND 40 THEN RETURN 'Give every section a name of up to 40 characters.'; END IF;
    IF lower(t) = ANY (names) THEN RETURN 'Two sections are called ' || t || '.'; END IF;
    names := names || lower(t);
    IF NOT coalesce(s ->> 'give' IN ('turn', 'least', 'open', 'head') AND s ->> 'see' IN ('section', 'own') AND s ->> 'offer' IN ('anyone', 'owner')
                    AND s ->> 'tell' IN ('owner', 'everyone', 'heads') AND jsonb_typeof(s -> 'auto') = 'boolean', false) THEN RETURN t || ': choose every option.'; END IF;
    IF jsonb_typeof(s -> 'people') IS DISTINCT FROM 'array' OR jsonb_typeof(s -> 'heads') IS DISTINCT FROM 'array' OR jsonb_array_length(s -> 'people') > 500
       OR jsonb_array_length(s -> 'heads') > 20 THEN RETURN t || ': choose the people and the heads.'; END IF;
    IF jsonb_array_length((s -> 'people') || (s -> 'heads')) = 0 THEN RETURN t || ': add at least one person.'; END IF;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements_text((s -> 'people') || (s -> 'heads')) x
                WHERE NOT EXISTS (SELECT 1 FROM institution.member m WHERE m.id::text = x AND m.institution_id = p_institution)) THEN RETURN t || ': someone in it is not in your bank.'; END IF;
    IF s ->> 'give' IN ('turn', 'least') AND s -> 'people' = '[]' THEN RETURN t || ': add the people who share the requests.'; END IF;
    IF (s ->> 'give' = 'head' OR s ->> 'tell' = 'heads') AND s -> 'heads' = '[]' THEN RETURN t || ': add a head of section.'; END IF;
    l := nullif(s -> 'late', 'null');
    IF l IS NOT NULL THEN
      IF jsonb_typeof(l) <> 'object' OR l - 'hours' - 'then' <> '{}' OR jsonb_typeof(l -> 'hours') IS DISTINCT FROM 'number' THEN RETURN t || ': say after how many hours a request is late.'; END IF;
      IF (l ->> 'hours')::numeric NOT BETWEEN 1 AND 240 THEN RETURN t || ': a request is late after 1 to 240 hours.'; END IF;
      IF s -> 'heads' = '[]' THEN RETURN t || ': add a head of section to tell when a request is late.'; END IF;
      IF nullif(l -> 'then', 'null') IS NOT NULL THEN
        IF jsonb_typeof(l -> 'then') <> 'object' OR (l -> 'then') - 'hours' - 'to' <> '{}' OR jsonb_typeof(l -> 'then' -> 'hours') IS DISTINCT FROM 'number' THEN RETURN t || ': say when a late request moves, and where.'; END IF;
        IF (l -> 'then' ->> 'hours')::numeric NOT BETWEEN 1 AND 240 THEN RETURN t || ': a late request moves after 1 to 240 more hours.'; END IF;
        IF NOT coalesce(l -> 'then' ->> 'to' = ANY (keys), false) OR l -> 'then' ->> 'to' = s ->> 'key' THEN RETURN t || ': choose another section for late requests.'; END IF;
      END IF;
    END IF;
  END LOOP;

  IF NOT coalesce(p ->> 'default' = ANY (keys), false) THEN RETURN 'Choose the section that takes everything no rule fits.'; END IF;
  IF NOT coalesce(p ->> 'others' IN ('all', 'default', 'none') AND jsonb_typeof(p -> 'admins') = 'boolean' AND p ->> 'pass_on' IN ('heads', 'anyone')
                  AND p ->> 'deals' IN ('all', 'section'), false) THEN RETURN 'Choose who sees what.'; END IF;
  IF jsonb_array_length(p -> 'rules') > 60 THEN RETURN 'Use up to 60 rules.'; END IF;
  fields := institution.routing_fields(p_institution);
  FOR r IN SELECT x FROM jsonb_array_elements(p -> 'rules') x LOOP
    i := i + 1; at_ := 'Rule ' || i || ': ';
    IF jsonb_typeof(r) <> 'object' OR r - 'section' - 'when' <> '{}' OR jsonb_typeof(r -> 'when') IS DISTINCT FROM 'array' THEN RETURN at_ || 'a rule is a section and its conditions.'; END IF;
    IF NOT coalesce(r ->> 'section' = ANY (keys), false) THEN RETURN at_ || 'choose a section.'; END IF;
    IF jsonb_array_length(r -> 'when') NOT BETWEEN 1 AND 12 THEN RETURN at_ || 'add 1 to 12 conditions.'; END IF;
    FOR c IN SELECT x FROM jsonb_array_elements(r -> 'when') x LOOP
      t := institution.condition_problem(fields, c);
      IF t IS NOT NULL THEN RETURN at_ || t; END IF;
    END LOOP;
  END LOOP;

  IF nullif(p -> 'hours', 'null') <> 'true' THEN RETURN 'Working hours are set for the whole bank now, in Setup › Working hours. Reload the page.'; END IF;
  RETURN institution.unknown_net_worth(p_institution, p);
END $function$;
CREATE OR REPLACE FUNCTION institution.sections_on(p_institution uuid)
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT institution.live_section_policy(p_institution) IS NOT NULL AND 'inst:sections' = ANY (institution.licensed_modules(p_institution))
$function$;
CREATE OR REPLACE FUNCTION institution.set_member_away(p_member uuid, p_away boolean, p_until date DEFAULT NULL::date, p_pass_on boolean DEFAULT false)
 RETURNS integer
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE me record; v_all jsonb; r record; n integer := 0;
BEGIN
  SELECT * INTO me FROM institution.current_member_ctx_v2();
  v_all := coalesce(institution.live_section_policy(me.institution_id) -> 'sections', '[]') || coalesce(institution.live_departments(me.institution_id) -> 'departments', '[]');
  IF me.member_id IS NULL OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(v_all) s WHERE institution.in_section(s, p_member) OR institution.in_department(s, p_member)) THEN RAISE EXCEPTION 'SECTION_NOT_FOUND'; END IF;
  IF p_member <> me.member_id AND NOT me.is_admin AND NOT EXISTS (
       SELECT 1 FROM jsonb_array_elements(v_all) s WHERE (s -> 'heads') ? me.member_id::text AND (institution.in_section(s, p_member) OR institution.in_department(s, p_member))) THEN
    RAISE EXCEPTION 'SECTION_REFUSED: Only they, their head or an administrator can say so.'; END IF;
  IF NOT p_away THEN DELETE FROM institution.member_away WHERE member_id = p_member; RETURN 0; END IF;
  IF p_until < current_date THEN RAISE EXCEPTION 'SECTION_REFUSED: Choose a day from today on.'; END IF;
  INSERT INTO institution.member_away (member_id, institution_id, until, set_by) VALUES (p_member, me.institution_id, p_until, me.member_id)
  ON CONFLICT (member_id) DO UPDATE SET until = excluded.until, set_by = excluded.set_by, created_at = now();
  IF p_pass_on THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || me.institution_id, 0));
    FOR r IN SELECT q.request_id, q.section_name FROM marketplace.request_section q JOIN marketplace.request x ON x.id = q.request_id
              WHERE q.institution_id = me.institution_id AND q.owner_id = p_member AND q.offered_at IS NULL AND q.declined_at IS NULL
                AND x.status = 'bidding' AND x.bid_window_closes_at > now() ORDER BY x.bid_window_closes_at LOOP
      INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member, reason) VALUES (me.institution_id, r.request_id, 'put_back', r.section_name, me.member_id, 'Away');
      PERFORM institution.reshare(me.institution_id, r.request_id, p_member);
      n := n + 1;
    END LOOP;
    -- What they sent for checking stays theirs: there is nothing left to do on it.
    FOR r IN SELECT s.id FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active'
              WHERE l.institution_id = me.institution_id AND s.owner_id = p_member AND s.status = 'active' AND s.department_key IS NOT NULL ORDER BY s.sla_due_at LOOP
      PERFORM marketplace.step_note(r.id, 'put_back', NULL, me.member_id, 'Away');
      PERFORM marketplace.settle_step(r.id, p_member);
      n := n + 1;
    END LOOP;
  END IF;
  RETURN n;
END $function$;
CREATE OR REPLACE FUNCTION institution.settle_request(p_institution uuid, p_request uuid, p_quiet boolean, p_not uuid DEFAULT NULL::uuid)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE pol jsonb := institution.live_section_policy(p_institution); s jsonb; q marketplace.request_section%rowtype; who uuid; zone text; due timestamptz; l jsonb; cal jsonb;
BEGIN
  -- One at a time per bank, so that turns are fair.
  PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || p_institution, 0));
  SELECT * INTO q FROM marketplace.request_section WHERE institution_id = p_institution AND request_id = p_request FOR UPDATE;
  s := institution.section_of(pol, q.section_key);
  IF s IS NULL THEN RETURN; END IF;
  who := institution.next_in_section(p_institution, s, p_request, p_not);
  SELECT timezone, CASE WHEN pol -> 'hours' = 'true' THEN work_calendar END INTO zone, cal FROM institution.institution WHERE id = p_institution;
  l := nullif(s -> 'late', 'null');
  IF l IS NOT NULL THEN due := institution.after_work_hours(now(), (l ->> 'hours')::numeric, cal, zone); END IF;
  UPDATE marketplace.request_section SET section_name = s ->> 'name', owner_id = who, owned_at = CASE WHEN who IS NOT NULL THEN clock_timestamp() END,
         due_at = due, late_told_at = NULL, move_to = l -> 'then' ->> 'to',
         move_at = CASE WHEN nullif(l -> 'then', 'null') IS NOT NULL THEN institution.after_work_hours(due, (l -> 'then' ->> 'hours')::numeric, cal, zone) END
   WHERE institution_id = p_institution AND request_id = p_request;
  IF who IS NOT NULL THEN
    INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, owner_id) VALUES (p_institution, p_request, 'given', s ->> 'name', who);
  END IF;
  IF p_quiet THEN RETURN; END IF;
  IF who IS NOT NULL THEN PERFORM institution.tell_section(p_institution, jsonb_build_array(who), 'request_given', 'A new request for you', p_request); END IF;
  PERFORM institution.tell_section(p_institution, x.people - coalesce(who::text, ''), 'request_given', 'New request for ' || (s ->> 'name'), p_request)
     FROM (SELECT CASE WHEN s ->> 'tell' = 'everyone' THEN (s -> 'people') || (s -> 'heads') WHEN s ->> 'tell' = 'heads' OR (who IS NULL AND s ->> 'give' <> 'open') THEN s -> 'heads'
                       WHEN who IS NULL THEN (s -> 'people') || (s -> 'heads') ELSE '[]' END AS people) x;
END $function$;
CREATE OR REPLACE FUNCTION institution.step_fields(p_institution uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT institution.routing_fields(p_institution) || '[{"field": "secured", "kind": "bool", "label": "Has security"}]'::jsonb
      || coalesce((SELECT jsonb_build_array(jsonb_build_object('field', 'section', 'kind', 'str', 'label', 'Section', 'options', jsonb_agg(s ->> 'key')))
                     FROM jsonb_array_elements(institution.live_section_policy(p_institution) -> 'sections') s HAVING count(*) > 0), '[]')
$function$;
CREATE OR REPLACE FUNCTION institution.steps_problem(p_institution uuid, p_stages jsonb)
 RETURNS text
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE s record; c jsonb; t text; pol jsonb := institution.live_departments(p_institution); fields jsonb := institution.step_fields(p_institution);
BEGIN
  FOR s IN SELECT x AS j, i, x ->> 'label' AS label, nullif(x -> 'only_when', 'null') AS conditions FROM jsonb_array_elements(p_stages) WITH ORDINALITY o(x, i) LOOP
    IF s.j ->> 'department' IS NOT NULL THEN
      IF institution.department_of(pol, s.j ->> 'department') IS NULL THEN RETURN format('"%s": choose one of your departments.', s.label); END IF;
      IF (s.j ->> 'requires_maker_checker')::boolean AND NOT (s.j ->> 'approval_route')::boolean THEN
        t := institution.department_too_small(pol, s.j ->> 'department', s.label);
        IF t IS NOT NULL THEN RETURN t; END IF;
      END IF;
    END IF;
    IF s.i = 1 AND (s.j ->> 'alongside')::boolean THEN RETURN format('"%s" is the first step, so there is no step before it to run with.', s.label); END IF;
    IF s.conditions IS NOT NULL THEN
      IF (s.j ->> 'approval_route')::boolean THEN RETURN format('"%s": credit is always decided. Who decides, by amount or risk, is set in Credit approval.', s.label); END IF;
      IF jsonb_typeof(s.conditions) <> 'array' OR jsonb_array_length(s.conditions) NOT BETWEEN 1 AND 12 THEN RETURN format('"%s": add 1 to 12 conditions.', s.label); END IF;
      FOR c IN SELECT x FROM jsonb_array_elements(s.conditions) x LOOP
        t := institution.condition_problem(fields, c);
        IF t IS NOT NULL THEN RETURN format('"%s", %s', s.label, t); END IF;
      END LOOP;
    END IF;
  END LOOP;
  IF jsonb_array_length(p_stages) > 0 AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(p_stages) x WHERE nullif(x -> 'only_when', 'null') IS NULL) THEN
    RETURN 'At least one step must always be needed.'; END IF;
  RETURN institution.unknown_net_worth(p_institution, p_stages);
END $function$;
CREATE OR REPLACE FUNCTION institution.workflow_snapshot(p_template uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  WITH doc AS (
    SELECT r.stage_def_id, jsonb_agg(jsonb_build_object(
             'id', r.id, 'name', r.name, 'description', r.description, 'provided_by', r.provided_by,
             'mandatory', r.mandatory, 'document_type', r.document_type, 'max_age_days', r.max_age_days)
             ORDER BY r.position, r.name, r.id) AS docs
      FROM institution.doc_requirement r
     WHERE r.template_id = p_template AND r.is_active AND r.credit_decision_id IS NULL
     GROUP BY r.stage_def_id)
  SELECT jsonb_build_object(
    'name', t.name, 'description', t.description, 'is_active', t.is_active,
    'documents', coalesce((SELECT d.docs FROM doc d WHERE d.stage_def_id IS NULL), '[]'::jsonb),
    'stages', coalesce((
      SELECT jsonb_agg(jsonb_build_object(
               'id', s.id, 'stage_key', s.stage_key, 'label', s.label, 'description', s.description,
               'sla_hours', s.sla_hours, 'requires_maker_checker', s.requires_maker_checker,
               'approval_route', s.approval_route, 'decision_source', s.decision_source,
               'borrower_label', s.borrower_label, 'borrower_visible', s.borrower_visible, 'department', s.department_key, 'alongside', s.alongside, 'only_when', s.only_when,
               'documents', coalesce((SELECT d.docs FROM doc d WHERE d.stage_def_id = s.id), '[]'::jsonb))
               ORDER BY s.position)
        FROM institution.pipeline_stage_def s WHERE s.template_id = t.id), '[]'::jsonb))
    FROM institution.pipeline_template t WHERE t.id = p_template
$function$;
CREATE OR REPLACE FUNCTION institution.works_on_deal(p_member uuid, p_pipeline uuid)
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT EXISTS (SELECT 1 FROM marketplace.deal_task k WHERE k.pipeline_id = p_pipeline AND p_member IN (k.assignee_id, k.asked_by))
      OR EXISTS (SELECT 1 FROM institution.approval_instance i WHERE i.entity_id = p_pipeline AND institution.decides_on(i.id, p_member))
      OR EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id
                  WHERE s.pipeline_id = p_pipeline AND s.started_at IS NOT NULL
                    AND (s.owner_id = p_member OR institution.in_department(institution.department_of(institution.live_departments(l.institution_id), s.department_key), p_member)))
$function$;
CREATE OR REPLACE FUNCTION marketplace.deal_facts(p_pipeline uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT institution.routing_facts(l.institution_id, r.id) || jsonb_strip_nulls(jsonb_build_object(
           'amount', l.deal_amount * coalesce(r.home_rate, 1), 'term_months', l.deal_term_months,
           'section', (SELECT q.section_key FROM marketplace.request_section q WHERE q.request_id = r.id AND q.institution_id = l.institution_id),
           -- Not said is not the same as none.
           'secured', CASE WHEN p.code IN ('home_loan', 'vehicle_loan') OR r.params ->> 'collateral_type' IN ('residential_property', 'land', 'vehicle') THEN true
                           WHEN r.params ->> 'collateral_type' = 'none' THEN false END))
    FROM marketplace.loan_pipeline l JOIN marketplace.request r ON r.id = l.request_id JOIN catalog.product p ON p.id = r.product_id
   WHERE l.id = p_pipeline
$function$;
CREATE OR REPLACE FUNCTION marketplace.move_on(p_pipeline uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE s record; v_started uuid[] := '{}'; v_why jsonb; v_skipped boolean := false;
BEGIN
  LOOP
    -- A step waits for every step before its group; steps of one group run together.
    SELECT g.* INTO s FROM (
        SELECT i.id, i.pipeline_id, i.position, i.status, i.started_at, d.department_key, d.only_when,
               count(*) FILTER (WHERE NOT d.alongside) OVER (ORDER BY i.position) AS grp
          FROM marketplace.pipeline_stage_instance i JOIN institution.pipeline_stage_def d ON d.id = i.stage_def_id WHERE i.pipeline_id = p_pipeline) g
     WHERE g.status = 'pending' AND NOT EXISTS (
        SELECT 1 FROM (SELECT i.status, count(*) FILTER (WHERE NOT d.alongside) OVER (ORDER BY i.position) AS grp
                         FROM marketplace.pipeline_stage_instance i JOIN institution.pipeline_stage_def d ON d.id = i.stage_def_id WHERE i.pipeline_id = p_pipeline) b
         WHERE b.grp < g.grp AND b.status NOT IN ('completed', 'skipped'))
     ORDER BY g.position LIMIT 1;
    EXIT WHEN NOT FOUND;
    v_why := marketplace.left_out(s.id);
    IF v_why IS NOT NULL THEN
      v_skipped := true;
      UPDATE marketplace.pipeline_stage_instance SET status = 'skipped', skipped_because = v_why, department_key = s.department_key, updated_at = now() WHERE id = s.id;
      CONTINUE;
    END IF;
    UPDATE marketplace.pipeline_stage_instance
       SET status = 'active', started_at = now(), late_told_at = NULL, skipped_because = NULL,
           department_key = s.department_key, updated_at = now() WHERE id = s.id;
    IF s.started_at IS NULL THEN PERFORM marketplace.settle_step(s.id);
    ELSE PERFORM marketplace.settle_step(s.id, NULL, 'Back with you'); END IF;
    v_started := v_started || s.id;
  END LOOP;
  -- The client is not asked for the papers of a step that was skipped.
  IF v_skipped THEN PERFORM integration.publish_deal_documents(p_pipeline); END IF;
  UPDATE marketplace.loan_pipeline l SET current_stage_id = x.id, updated_at = now()
    FROM (SELECT i.id FROM marketplace.pipeline_stage_instance i WHERE i.pipeline_id = p_pipeline AND i.status IN ('active', 'awaiting_approval') ORDER BY i.position LIMIT 1) x
   WHERE l.id = p_pipeline AND l.current_stage_id IS DISTINCT FROM x.id;
  RETURN jsonb_build_object('next', to_jsonb(v_started), 'done', NOT EXISTS (
    SELECT 1 FROM marketplace.pipeline_stage_instance i WHERE i.pipeline_id = p_pipeline AND i.status NOT IN ('completed', 'skipped')));
END $function$;
CREATE OR REPLACE FUNCTION marketplace.next_for_step(p_stage uuid, p_not uuid DEFAULT NULL::uuid)
 RETURNS uuid
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  WITH s AS (SELECT x.*, l.institution_id, l.request_id, l.bid_id, institution.department_of(institution.live_departments(l.institution_id), x.department_key) AS dept
               FROM marketplace.pipeline_stage_instance x JOIN marketplace.loan_pipeline l ON l.id = x.pipeline_id WHERE x.id = p_stage),
  who AS (
    SELECT 1 AS rank, s.owner_id AS id, NULL::bigint AS waiting, NULL::timestamptz AS last_at, 0::bigint AS n FROM s
    UNION ALL SELECT 2, o.owner_id, NULL, NULL, -extract(epoch FROM o.owned_at)::bigint FROM s JOIN marketplace.pipeline_stage_instance o
        ON o.pipeline_id = s.pipeline_id AND o.id <> s.id AND o.department_key = s.department_key
    UNION ALL SELECT 3, q.owner_id, NULL, NULL, 0 FROM s JOIN marketplace.request_section q ON q.request_id = s.request_id AND q.institution_id = s.institution_id
        WHERE NOT EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance o WHERE o.pipeline_id = s.pipeline_id AND o.id <> s.id AND o.started_at IS NOT NULL)
    UNION ALL SELECT 3, m.id, NULL, NULL, 1 FROM s JOIN marketplace.bid b ON b.id = s.bid_id JOIN institution.member m ON m.institution_id = s.institution_id AND b.submitted_by IN (m.id, m.auth_user_id)
        WHERE NOT EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance o WHERE o.pipeline_id = s.pipeline_id AND o.id <> s.id AND o.started_at IS NOT NULL)
    UNION ALL SELECT 4, w.id, CASE WHEN s.dept ->> 'give' = 'least' THEN h.waiting END, h.last_at, w.i
        FROM s CROSS JOIN LATERAL (SELECT x::uuid AS id, i FROM jsonb_array_elements_text(s.dept -> 'people') WITH ORDINALITY o(x, i)) w
        CROSS JOIN LATERAL (SELECT max(o.owned_at) AS last_at, count(*) FILTER (WHERE o.status IN ('active', 'awaiting_approval')) AS waiting
                              FROM marketplace.pipeline_stage_instance o WHERE o.owner_id = w.id) h
       WHERE s.dept ->> 'give' IN ('turn', 'least') AND 'inst:departments' = ANY (institution.licensed_modules(s.institution_id)))
  SELECT who.id FROM who, s
   WHERE s.dept IS NOT NULL AND who.id IS NOT NULL AND who.id IS DISTINCT FROM p_not AND institution.in_department(s.dept, who.id)
     AND institution.can_work_on(who.id, s.pipeline_id) AND NOT institution.is_away(who.id)
   ORDER BY who.rank, who.waiting, who.last_at NULLS FIRST, who.n LIMIT 1
$function$;
CREATE OR REPLACE FUNCTION marketplace.run_steps()
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE r record; told int := 0; shared int := 0;
BEGIN
  IF NOT pg_try_advisory_xact_lock(hashtextextended('run_steps', 0)) THEN RETURN NULL; END IF;
  FOR r IN SELECT s.id, s.owner_id, s.department_key, marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused, l.institution_id) < now() AND s.late_told_at IS NULL AS late, l.id AS deal, l.institution_id,
                  institution.department_of(institution.live_departments(l.institution_id), s.department_key) AS dept
             FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active'
            WHERE s.status IN ('active', 'awaiting_approval') ORDER BY s.sla_due_at LIMIT 5000 FOR UPDATE OF s SKIP LOCKED LOOP
    IF r.dept IS NOT NULL AND ((r.owner_id IS NOT NULL AND (NOT institution.in_department(r.dept, r.owner_id) OR NOT institution.can_work_on(r.owner_id, r.deal)))
         OR (r.owner_id IS NULL AND marketplace.next_for_step(r.id) IS NOT NULL)) THEN
      PERFORM marketplace.settle_step(r.id, r.owner_id);
      shared := shared + 1;
      SELECT s.owner_id INTO r.owner_id FROM marketplace.pipeline_stage_instance s WHERE s.id = r.id;
    END IF;
    IF r.late THEN
      UPDATE marketplace.pipeline_stage_instance SET late_told_at = now() WHERE id = r.id;
      PERFORM marketplace.step_note(r.id, 'late', r.owner_id, NULL, NULL);
      IF r.dept IS NOT NULL OR r.owner_id IS NOT NULL THEN
        PERFORM marketplace.tell_step(r.id, coalesce(r.dept -> 'heads', '[]') || coalesce(to_jsonb(r.owner_id), '[]'), 'step_late', 'A deal step is late');
      ELSE
        INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
        VALUES (r.institution_id, 'step_late', 'A deal step is late', 'Nobody has it.', '/deals/' || r.deal, jsonb_build_object('pipeline_id', r.deal, 'stage_id', r.id));
      END IF;
      told := told + 1;
    END IF;
  END LOOP;
  RETURN jsonb_build_object('late', told, 'shared', shared);
END $function$;
CREATE OR REPLACE FUNCTION marketplace.section_answered(p_institution uuid, p_request uuid, p_member uuid)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE pol jsonb := institution.live_section_policy(p_institution); q marketplace.request_section%rowtype;
BEGIN
  UPDATE marketplace.request_section SET offered_at = now(), offered_by = p_member WHERE institution_id = p_institution AND request_id = p_request AND offered_at IS NULL RETURNING * INTO q;
  IF NOT FOUND THEN RETURN; END IF;
  IF q.owner_id IS NULL AND p_member IS NOT NULL AND institution.in_section(institution.section_of(pol, q.section_key), p_member) THEN
    UPDATE marketplace.request_section SET owner_id = p_member, owned_at = clock_timestamp() WHERE institution_id = p_institution AND request_id = p_request;
  END IF;
  INSERT INTO marketplace.request_section_event (institution_id, request_id, what, section_name, by_member) VALUES (p_institution, p_request, 'offered', q.section_name, p_member);
END $function$;
CREATE OR REPLACE FUNCTION marketplace.send_back(p_member uuid, p_stage uuid, p_to uuid, p_reason text, p_redo_all boolean DEFAULT false)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE s record; t record; w jsonb; v_reason text := nullif(btrim(p_reason), ''); v_from integer; v_again uuid[]; v_name text; v_owner uuid;
BEGIN
  SELECT i.*, l.institution_id, l.status AS deal_status INTO s FROM marketplace.pipeline_stage_instance i JOIN marketplace.loan_pipeline l ON l.id = i.pipeline_id WHERE i.id = p_stage FOR UPDATE OF l, i;
  IF NOT FOUND THEN RAISE EXCEPTION 'STEP_NOT_FOUND'; END IF;
  IF s.deal_status <> 'active' THEN RAISE EXCEPTION 'STEP_REFUSED: This deal is closed.'; END IF;
  w := marketplace.step_work(p_member, p_stage);
  IF NOT (w ->> 'can_send_back')::boolean THEN RAISE EXCEPTION 'STEP_REFUSED: %', CASE WHEN s.status = 'awaiting_approval' AND NOT (w ->> 'checker')::boolean
      THEN 'It is with its checkers. Withdraw a credit approval before sending the deal back.' ELSE 'Only the people who have this step can send it back.' END; END IF;
  IF v_reason IS NULL OR length(v_reason) NOT BETWEEN 3 AND 500 THEN RAISE EXCEPTION 'STEP_REFUSED: Say why, in 3 to 500 characters. They read it.'; END IF;

  IF p_to IS NULL OR p_to = p_stage THEN
    IF s.status <> 'awaiting_approval' THEN RAISE EXCEPTION 'STEP_REFUSED: Choose an earlier step.'; END IF;
    v_owner := s.owner_id;
    UPDATE marketplace.pipeline_stage_instance SET status = 'active', submitted_by = NULL, submitted_at = NULL, rejection_reason = v_reason, updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.step_note(p_stage, 'refused', v_owner, p_member, v_reason);
    IF v_owner IS NOT NULL THEN PERFORM marketplace.tell_step(p_stage, jsonb_build_array(v_owner), 'step_back', 'Sent back to you', v_reason); END IF;
    RETURN jsonb_build_object('stage_id', p_stage, 'again', '[]'::jsonb);
  END IF;

  CREATE TEMP TABLE IF NOT EXISTS pg_temp.send_back_steps (id uuid, position smallint, status text, credit boolean, grp bigint) ON COMMIT DROP;
  TRUNCATE pg_temp.send_back_steps;
  INSERT INTO pg_temp.send_back_steps SELECT i.id, i.position, i.status::text, d.approval_route, count(*) FILTER (WHERE NOT d.alongside) OVER (ORDER BY i.position)
    FROM marketplace.pipeline_stage_instance i JOIN institution.pipeline_stage_def d ON d.id = i.stage_def_id WHERE i.pipeline_id = s.pipeline_id;
  SELECT x.*, d.label INTO t FROM pg_temp.send_back_steps x JOIN marketplace.pipeline_stage_instance i ON i.id = x.id JOIN institution.pipeline_stage_def d ON d.id = i.stage_def_id WHERE x.id = p_to;
  IF NOT FOUND OR t.status <> 'completed' OR t.grp >= (SELECT x.grp FROM pg_temp.send_back_steps x WHERE x.id = p_stage) THEN
    RAISE EXCEPTION 'STEP_REFUSED: Choose an earlier step that is finished.'; END IF;

  IF EXISTS (SELECT 1 FROM pg_temp.send_back_steps x WHERE x.credit AND x.status = 'awaiting_approval' AND x.grp > t.grp) THEN
    RAISE EXCEPTION 'STEP_REFUSED: Credit approval is going on. Withdraw it before sending the deal back.'; END IF;

  -- From where everything is done again: the step after, if asked; at the latest from the credit decision.
  SELECT CASE WHEN p_redo_all THEN t.grp + 1 ELSE min(x.grp) END INTO v_from FROM pg_temp.send_back_steps x WHERE x.credit AND x.status = 'completed' AND x.grp >= t.grp;
  IF EXISTS (SELECT 1 FROM pg_temp.send_back_steps x WHERE x.credit AND x.status = 'completed' AND x.grp >= t.grp) THEN
    IF EXISTS (SELECT 1 FROM institution.esign_envelope e WHERE e.entity_id = s.pipeline_id AND e.entity_type IN ('offer_letter', 'investment_mandate') AND e.status IN ('sent', 'partially_signed', 'completed')) THEN
      RAISE EXCEPTION 'STEP_REFUSED: The client already has a letter to sign, so credit can''t be decided again. Cancel the letter first, or close the deal.'; END IF;
    UPDATE marketplace.credit_decision c SET superseded_at = now() FROM pg_temp.send_back_steps x
     WHERE c.pipeline_id = s.pipeline_id AND c.superseded_at IS NULL AND x.id = c.stage_instance_id AND x.grp >= t.grp;
    -- Its conditions go with it: the next decision sets its own.
    UPDATE marketplace.deal_document dd SET status = 'waived', review_note = 'Credit decides again.', reviewed_at = now() FROM institution.doc_requirement r
     WHERE r.id = dd.requirement_id AND dd.pipeline_id = s.pipeline_id AND r.credit_decision_id IN (SELECT c.id FROM marketplace.credit_decision c WHERE c.superseded_at IS NOT NULL) AND dd.status NOT IN ('verified', 'waived');
  END IF;
  SELECT coalesce(array_agg(x.id ORDER BY x.position), '{}') INTO v_again FROM pg_temp.send_back_steps x WHERE x.status IN ('completed', 'skipped') AND x.grp >= v_from AND x.id <> p_to;

  UPDATE marketplace.pipeline_stage_instance i SET status = 'pending', submitted_by = NULL, submitted_at = NULL, approved_by = NULL, approved_at = NULL, completed_at = NULL,
         approval_instance_id = NULL, rejection_reason = NULL, skipped_because = NULL, updated_at = now()
    FROM pg_temp.send_back_steps x WHERE x.id = i.id AND (i.id = ANY (v_again) OR (x.grp > t.grp AND x.status IN ('active', 'awaiting_approval')));
  PERFORM marketplace.step_note(p_stage, 'sent_back', NULL, p_member, t.label || ': ' || v_reason);
  UPDATE marketplace.pipeline_stage_instance i SET status = 'active', started_at = now(), completed_at = NULL, submitted_by = NULL, submitted_at = NULL, approved_by = NULL, approved_at = NULL,
         approval_instance_id = NULL, rejection_reason = v_reason, late_told_at = NULL, sla_due_at = institution.work_due(s.institution_id, now(), d.sla_hours), updated_at = now()
    FROM institution.pipeline_stage_def d WHERE i.id = p_to AND d.id = i.stage_def_id;
  PERFORM marketplace.step_note(p_to, 'reopened', NULL, p_member, v_reason);
  PERFORM marketplace.settle_step(p_to, NULL, 'Sent back to you', 'step_back', v_reason);
  UPDATE marketplace.loan_pipeline SET current_stage_id = p_to, updated_at = now() WHERE id = s.pipeline_id;
  RETURN jsonb_build_object('stage_id', p_to, 'again', to_jsonb(v_again));
END $function$;
CREATE OR REPLACE FUNCTION marketplace.settle_step(p_stage uuid, p_not uuid DEFAULT NULL::uuid, p_title text DEFAULT 'A deal step for you'::text, p_kind text DEFAULT 'step_given'::text, p_more text DEFAULT NULL::text)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE dept jsonb; who uuid; v_inst uuid;
BEGIN
  SELECT l.institution_id, institution.department_of(institution.live_departments(l.institution_id), s.department_key) INTO v_inst, dept
    FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id WHERE s.id = p_stage;
  IF dept IS NULL THEN RETURN; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('departments:' || v_inst, 0));   -- one at a time per bank, so that turns are fair
  who := marketplace.next_for_step(p_stage, p_not);
  UPDATE marketplace.pipeline_stage_instance SET owner_id = who, owned_at = CASE WHEN who IS NOT NULL THEN clock_timestamp() END WHERE id = p_stage;
  IF who IS NOT NULL THEN
    PERFORM marketplace.step_note(p_stage, 'given', who, NULL, NULL);
    PERFORM marketplace.tell_step(p_stage, jsonb_build_array(who), p_kind, p_title, p_more);
  ELSE
    PERFORM marketplace.tell_step(p_stage, CASE WHEN dept ->> 'give' = 'open' THEN (dept -> 'people') || (dept -> 'heads') ELSE dept -> 'heads' END - coalesce(p_not::text, ''),
      p_kind, 'Nobody has this yet in ' || (dept ->> 'name'), p_more);
  END IF;
END $function$;
CREATE OR REPLACE FUNCTION marketplace.step_contacts(p_stage uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT coalesce(
      (SELECT jsonb_build_array(m.id) FROM institution.member m WHERE m.id = s.owner_id AND m.active),
      CASE WHEN s.status IN ('active', 'awaiting_approval') THEN institution.department_of(institution.live_departments(l.institution_id), s.department_key) -> 'heads' END,
      (SELECT jsonb_build_array(q.owner_id) FROM marketplace.request_section q JOIN institution.member m ON m.id = q.owner_id AND m.active WHERE q.request_id = l.request_id AND q.institution_id = l.institution_id),
      (SELECT jsonb_build_array(m.id) FROM marketplace.bid b JOIN institution.member m ON m.institution_id = l.institution_id AND b.submitted_by IN (m.id, m.auth_user_id) AND m.active WHERE b.id = l.bid_id LIMIT 1))
    FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id WHERE s.id = p_stage
$function$;
CREATE OR REPLACE FUNCTION marketplace.step_history()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE v_inst uuid; dept jsonb; v_by uuid; v_credit boolean;
BEGIN
  SELECT l.institution_id INTO v_inst FROM marketplace.loan_pipeline l WHERE l.id = NEW.pipeline_id;
  SELECT m.id INTO v_by FROM institution.member m WHERE m.institution_id = v_inst
     AND CASE WHEN NEW.status = 'completed' THEN coalesce(NEW.approved_by, NEW.submitted_by) ELSE NEW.submitted_by END IN (m.auth_user_id, m.id) LIMIT 1;
  IF NEW.status = 'skipped' THEN
    IF NEW.skipped_because IS NOT NULL THEN PERFORM marketplace.step_note(NEW.id, 'skipped', NULL, NULL, NULL); END IF;
  ELSIF NEW.status = 'completed' THEN PERFORM marketplace.step_note(NEW.id, 'done', NEW.owner_id, v_by, NULL);
  ELSIF NEW.status = 'active' AND OLD.status = 'pending' THEN PERFORM marketplace.step_note(NEW.id, 'started', NULL, NULL, NULL);
  ELSIF NEW.status = 'awaiting_approval' THEN
    PERFORM marketplace.step_note(NEW.id, 'submitted', NEW.owner_id, v_by, NULL);
    SELECT d.approval_route INTO v_credit FROM institution.pipeline_stage_def d WHERE d.id = NEW.stage_def_id;
    dept := institution.department_of(institution.live_departments(v_inst), NEW.department_key);
    IF dept IS NOT NULL AND NOT v_credit THEN
      PERFORM marketplace.tell_step(NEW.id, ((dept -> 'checkers') || (dept -> 'heads')) - coalesce(NEW.owner_id::text, '') - coalesce(v_by::text, ''), 'step_to_check', 'A step to check in ' || (dept ->> 'name'));
    END IF;
  END IF;
  RETURN NULL;
END $function$;
CREATE OR REPLACE FUNCTION marketplace.step_work(p_member uuid, p_stage uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT jsonb_build_object('department_key', x.key, 'department', x.dept ->> 'name', 'owner_id', x.owner_id, 'owner', coalesce(nullif(btrim(o.full_name), ''), o.email),
           'mine', x.owner_id IS NOT NULL AND x.owner_id = p_member, 'reason', x.rejection_reason,
           'can_take', x.able AND x.status = 'active' AND x.owner_id IS NULL AND (x.dept IS NULL OR x.inside),
           'can_give', x.able AND x.status = 'active' AND x.lead,
           'can_put_back', x.able AND x.status = 'active' AND x.owner_id IS NOT NULL AND (x.lead OR x.owner_id = p_member),
           'can_do', x.able AND x.status = 'active' AND (x.dept IS NULL OR x.owner_id = p_member OR (x.owner_id IS NULL AND x.inside)),
           'checker', x.able AND x.status = 'awaiting_approval' AND NOT x.approval_route AND (x.dept IS NULL OR x.checks),
           'worked', x.worked,
           'can_send_back', x.able AND (x.status = 'active' OR (x.status = 'awaiting_approval' AND NOT x.approval_route))
              AND (x.dept IS NULL OR x.checks OR x.owner_id = p_member OR (x.owner_id IS NULL AND x.inside)))
    FROM (SELECT s.*, d.approval_route, y.dept, y.dept ->> 'key' AS key,
                 institution.in_department(y.dept, p_member) AS inside, institution.can_work_on(p_member, l.id) AND l.status = 'active' AS able,
                 coalesce((y.dept -> 'checkers') ? p_member::text OR (y.dept -> 'heads') ? p_member::text, false) AS checks,
                 (y.dept IS NULL OR coalesce((y.dept -> 'heads') ? p_member::text, false) OR me.admin
                   OR (y.pol ->> 'reassign' = 'checkers' AND coalesce((y.dept -> 'checkers') ? p_member::text, false))) AS lead,
                 coalesce(s.submitted_by IN (me.auth_user_id, me.id) OR (y.dept IS NOT NULL AND s.owner_id = p_member)
                   OR EXISTS (SELECT 1 FROM marketplace.step_event e WHERE e.stage_id = s.id AND e.what = 'submitted' AND e.by_member = p_member), false) AS worked
            FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id JOIN institution.pipeline_stage_def d ON d.id = s.stage_def_id
            LEFT JOIN LATERAL (SELECT m.id, m.auth_user_id, m.is_primary_admin OR coalesce(g.slug, '') = 'institution_admin' AS admin
                                 FROM institution.member m LEFT JOIN institution.system_group g ON g.id = m.group_id WHERE m.id = p_member) me ON true
            CROSS JOIN LATERAL (SELECT pol, institution.department_of(pol, s.department_key) AS dept FROM (SELECT institution.live_departments(l.institution_id) AS pol) z) y
           WHERE s.id = p_stage) x
    LEFT JOIN institution.member o ON o.id = x.owner_id
$function$;
CREATE OR REPLACE FUNCTION private.approvals_is_eligible(p_stage_instance uuid, p_actor uuid)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'institution', 'public'
AS $function$
DECLARE v record;
BEGIN
  SELECT si.id, sd.stage_type, sd.committee_id, sd.approver_role, i.institution_id
    INTO v
  FROM approval_stage_instance si
  JOIN approval_stage_def sd ON sd.id = si.stage_def_id
  JOIN approval_instance i ON i.id = si.instance_id
  WHERE si.id = p_stage_instance;
  IF NOT FOUND THEN RETURN false; END IF;

  IF v.stage_type = 'committee' THEN
    RETURN EXISTS (
      SELECT 1 FROM committee_member cm
      WHERE cm.committee_id = v.committee_id AND cm.member_id = p_actor
        AND cm.is_voting AND cm.valid_from <= current_date
        AND (cm.valid_to IS NULL OR cm.valid_to >= current_date));
  ELSIF v.stage_type IN ('single','dual','checklist','external_hold') THEN
    -- Was institution.user_role (never existed). Approvers are identified by
    -- auth uid, as everywhere else in the engine.
    RETURN EXISTS (
      SELECT 1 FROM institution.member m
      WHERE m.auth_user_id = p_actor AND m.institution_id = v.institution_id AND m.active
        AND (v.approver_role IS NULL OR m.member_role = v.approver_role));
  END IF;
  RETURN false;
END $function$;
CREATE OR REPLACE FUNCTION private.approvals_route(p_institution_id uuid, p_entity_type text, p_entity_id uuid, p_entity_maker uuid, p_snapshot jsonb, p_template_id uuid, p_doa_rule_id uuid)
 RETURNS uuid
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'institution', 'public'
AS $function$
DECLARE v_instance uuid; v_version int; v_stage record; v_first_due timestamptz;
        v_step record; v_voters int; v_needed int; v_available int; c record;
BEGIN
  PERFORM 1 FROM approval_template
   WHERE id = p_template_id AND institution_id = p_institution_id AND status = 'active';
  IF NOT FOUND THEN RAISE EXCEPTION 'APPROVALS_TEMPLATE_NOT_ACTIVE'; END IF;

  SELECT version INTO v_version FROM approval_template WHERE id = p_template_id;

  INSERT INTO approval_instance
    (institution_id, template_id, template_version, doa_rule_id,
     entity_type, entity_id, entity_maker_id, entity_snapshot)
  VALUES (p_institution_id, p_template_id, v_version, p_doa_rule_id,
          p_entity_type, p_entity_id, p_entity_maker, p_snapshot)
  RETURNING id INTO v_instance;

  FOR v_stage IN
    SELECT * FROM approval_stage_def WHERE template_id = p_template_id ORDER BY seq
  LOOP
    INSERT INTO approval_stage_instance (instance_id, seq, stage_def_id, status, started_at, due_at)
    VALUES (v_instance, v_stage.seq, v_stage.id,
            CASE WHEN v_stage.seq = 1 THEN 'active' ELSE 'pending' END,
            CASE WHEN v_stage.seq = 1 THEN now() END,
            CASE WHEN v_stage.seq = 1 AND v_stage.sla_hours IS NOT NULL
                 THEN institution.work_due(p_institution_id, now(), v_stage.sla_hours) END);
  END LOOP;

  -- 065: every step must be approvable by someone other than the maker.
  FOR v_step IN
    SELECT si.id, si.seq, sd.name, sd.stage_type, sd.committee_id, sd.approver_role
      FROM approval_stage_instance si
      JOIN approval_stage_def sd ON sd.id = si.stage_def_id
     WHERE si.instance_id = v_instance
     ORDER BY si.seq
  LOOP
    SELECT count(*) INTO v_available
      FROM member m
     WHERE m.institution_id = p_institution_id AND m.active
       AND m.auth_user_id IS DISTINCT FROM p_entity_maker
       AND institution.approvals_is_eligible(v_step.id, m.auth_user_id);

    IF v_step.stage_type = 'dual' THEN
      v_needed := 2;
    ELSIF v_step.stage_type = 'committee' THEN
      SELECT * INTO c FROM approval_committee WHERE id = v_step.committee_id;
      SELECT count(*) INTO v_voters FROM committee_member cm
       WHERE cm.committee_id = v_step.committee_id AND cm.is_voting
         AND cm.valid_from <= current_date
         AND (cm.valid_to IS NULL OR cm.valid_to >= current_date);
      v_needed := CASE c.quorum_type
        WHEN 'count'     THEN c.quorum_value::int
        WHEN 'fraction'  THEN GREATEST(1, ceil(v_voters * c.quorum_value)::int)
        WHEN 'unanimous' THEN v_voters END;
      v_needed := GREATEST(COALESCE(v_needed, 1), 1);
    ELSE
      v_needed := 1;
    END IF;

    IF v_available < v_needed THEN
      RAISE EXCEPTION 'APPROVALS_NO_APPROVER'
        USING DETAIL = format(
          'Step %s "%s" needs %s approver(s) other than the submitter%s; %s can act.',
          v_step.seq, v_step.name, v_needed,
          CASE WHEN v_step.stage_type = 'committee' THEN ' on its committee'
               WHEN v_step.approver_role IS NOT NULL
               THEN format(' with the %s role', v_step.approver_role)
               ELSE '' END,
          v_available);
    END IF;
  END LOOP;

  INSERT INTO approval_outbox (institution_id, event, payload)
  VALUES (p_institution_id, 'approval.requested',
          jsonb_build_object('instance_id', v_instance, 'entity_type', p_entity_type,
                             'entity_id', p_entity_id));
  RETURN v_instance;
END $function$;
CREATE OR REPLACE FUNCTION governance._group_label(p_id text)
 RETURNS text
 LANGUAGE sql
 STABLE
 SET search_path TO 'pg_catalog'
AS $function$
  select coalesce((select g.label from institution."group" g where g.id::text = p_id), case when p_id is null then 'none' else 'unknown group' end)
$function$;
CREATE OR REPLACE FUNCTION governance.department_words(d jsonb)
 RETURNS text
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT concat_ws('. ', d ->> 'name', (SELECT string_agg(g.label || ': ' || g.who, '. ' ORDER BY g.n) FROM (
      SELECT k.n, k.label, string_agg(coalesce(m.full_name, m.email), ', ' ORDER BY coalesce(m.full_name, m.email)) AS who
        FROM (VALUES (1, 'heads', 'Heads'), (2, 'people', 'People'), (3, 'checkers', 'Checkers')) k(n, k, label), jsonb_array_elements_text(d -> k.k) x JOIN institution.member m ON m.id::text = x
       GROUP BY k.n, k.label) g),
    CASE d ->> 'give' WHEN 'turn' THEN 'Given in turn' WHEN 'least' THEN 'Given to who has fewest' WHEN 'open' THEN 'Whoever takes it' WHEN 'head' THEN 'The head gives it' END) WHERE d IS NOT NULL
$function$;
CREATE OR REPLACE FUNCTION governance.describe_departments(p_institution uuid, p jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
DECLARE old jsonb := institution.live_departments(p_institution); new jsonb := nullif(p -> 'policy', 'null'); rows jsonb := '[]'; k text; a text; b text;
BEGIN
  IF new IS NULL THEN rows := jsonb_build_array(governance._row('Departments', 'Your departments', 'None: anyone who works on deals can do any step'));
  ELSE
    FOR k IN SELECT s ->> 'key' FROM jsonb_array_elements((new -> 'departments') || coalesce(old -> 'departments', '[]')) WITH ORDINALITY o(s, i) GROUP BY 1 ORDER BY min(i) LOOP
      a := governance.department_words(institution.department_of(old, k)); b := governance.department_words(institution.department_of(new, k));
      IF a IS DISTINCT FROM b THEN rows := rows || governance._row(coalesce(institution.department_of(new, k), institution.department_of(old, k)) ->> 'name', a, coalesce(b, 'Removed')); END IF;
    END LOOP;
    IF old ->> 'reassign' IS DISTINCT FROM new ->> 'reassign' THEN rows := rows || governance._row('Who can reassign a step',
      CASE old ->> 'reassign' WHEN 'heads' THEN 'Heads' WHEN 'checkers' THEN 'Heads and checkers' END, CASE new ->> 'reassign' WHEN 'heads' THEN 'Heads' ELSE 'Heads and checkers' END); END IF;
    IF old ->> 'see' IS DISTINCT FROM new ->> 'see' THEN rows := rows || governance._row('Who sees a deal',
      CASE old ->> 'see' WHEN 'all' THEN 'Everyone who works on deals' WHEN 'theirs' THEN 'Only departments it has reached, and who made the offer' END,
      CASE new ->> 'see' WHEN 'all' THEN 'Everyone who works on deals' ELSE 'Only departments it has reached, and who made the offer' END); END IF;
  END IF;
  IF p ->> 'reason' IS NOT NULL THEN rows := rows || governance._row('Reason', NULL, p ->> 'reason'); END IF;
  RETURN jsonb_build_object('label', 'Departments', 'before', jsonb_build_object('policy', old), 'rows', rows);
END $function$;
CREATE OR REPLACE FUNCTION governance.describe_sections(p_institution uuid, p jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
DECLARE old jsonb := institution.live_section_policy(p_institution); new jsonb := nullif(p -> 'policy', 'null'); rows jsonb := '[]'; k text; a text; b text; x record;
BEGIN
  IF new IS NULL THEN rows := jsonb_build_array(governance._row('Sections', 'Your sections', 'One shared list: everyone sees every request'));
  ELSE
    IF old IS NULL THEN rows := jsonb_build_array(governance._row('Sections', 'One shared list', 'Each request goes to a section')); END IF;
    FOR k IN SELECT s ->> 'key' FROM jsonb_array_elements((new -> 'sections') || coalesce(old -> 'sections', '[]')) WITH ORDINALITY o(s, i) GROUP BY 1 ORDER BY min(i) LOOP
      a := governance.section_words(p_institution, old, k); b := governance.section_words(p_institution, new, k);
      IF a IS DISTINCT FROM b THEN rows := rows || governance._row(coalesce(institution.section_of(new, k), institution.section_of(old, k)) ->> 'name', a, coalesce(b, 'Removed')); END IF;
    END LOOP;
    FOR x IN SELECT * FROM (VALUES
      ('Order of the rules', (SELECT string_agg(institution.section_of(old, r ->> 'section') ->> 'name', ', ' ORDER BY i) FROM jsonb_array_elements(old -> 'rules') WITH ORDINALITY o(r, i)),
                             (SELECT string_agg(institution.section_of(new, r ->> 'section') ->> 'name', ', ' ORDER BY i) FROM jsonb_array_elements(new -> 'rules') WITH ORDINALITY o(r, i))),
      ('People in no section', CASE old ->> 'others' WHEN 'all' THEN 'See every request' WHEN 'default' THEN 'See the default section' WHEN 'none' THEN 'See no request' END,
                               CASE new ->> 'others' WHEN 'all' THEN 'See every request' WHEN 'default' THEN 'See the default section' ELSE 'See no request' END),
      ('Administrators', CASE old ->> 'admins' WHEN 'true' THEN 'See every section' WHEN 'false' THEN 'Like everyone else' END, CASE new ->> 'admins' WHEN 'true' THEN 'See every section' ELSE 'Like everyone else' END),
      ('Moving a request', CASE old ->> 'pass_on' WHEN 'heads' THEN 'Heads of section' WHEN 'anyone' THEN 'Anyone in the section' END, CASE new ->> 'pass_on' WHEN 'heads' THEN 'Heads of section' ELSE 'Anyone in the section' END),
      ('Once it is a deal', CASE old ->> 'deals' WHEN 'all' THEN 'Everyone who works on deals sees it' WHEN 'section' THEN 'Only the section, and whoever must act on it' END,
                            CASE new ->> 'deals' WHEN 'all' THEN 'Everyone who works on deals sees it' ELSE 'Only the section, and whoever must act on it' END),
      ('Working hours', governance.work_hours_words(old), governance.work_hours_words(new))) v(f, a, b) LOOP
      IF x.a IS DISTINCT FROM x.b THEN rows := rows || governance._row(x.f, x.a, x.b); END IF;
    END LOOP;
  END IF;
  IF p ->> 'effect' IS NOT NULL THEN rows := rows || governance._row('What it does', NULL, p ->> 'effect'); END IF;
  IF p ->> 'reason' IS NOT NULL THEN rows := rows || governance._row('Reason', NULL, p ->> 'reason'); END IF;
  RETURN jsonb_build_object('label', 'Sections', 'before', jsonb_build_object('policy', old), 'rows', rows);
END $function$;
CREATE OR REPLACE FUNCTION governance.section_words(p_institution uuid, pol jsonb, p_key text)
 RETURNS text
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  WITH s AS (SELECT institution.section_of(pol, p_key) AS s), f AS (SELECT x FROM jsonb_array_elements(institution.routing_fields(p_institution)) x),
  names AS (SELECT k, string_agg(coalesce(m.full_name, m.email), ', ' ORDER BY coalesce(m.full_name, m.email)) AS who
              FROM s, unnest(ARRAY['heads', 'people']) k, jsonb_array_elements_text(s.s -> k) x JOIN institution.member m ON m.id::text = x GROUP BY k)
  SELECT concat_ws('. ', s.s ->> 'name',
    'Gets: ' || concat_ws(' | ', (SELECT string_agg((SELECT string_agg((f.x ->> 'label') || CASE c ->> 'op'
                 WHEN 'gte' THEN ' at least ' || institution.client_tier_number(c ->> 'value', f.x ->> 'unit') WHEN 'lte' THEN ' at most ' || institution.client_tier_number(c ->> 'value', f.x ->> 'unit')
                 WHEN 'between' THEN ' from ' || institution.client_tier_number(c -> 'value' ->> 0, f.x ->> 'unit') || ' to ' || institution.client_tier_number(c -> 'value' ->> 1, f.x ->> 'unit')
                 WHEN 'eq' THEN CASE WHEN c ->> 'value' = 'true' THEN ': yes' ELSE ': no' END
                 ELSE ': ' || (SELECT string_agg(CASE o WHEN 'mortgage' THEN 'home loan' WHEN 'leasing' THEN 'vehicle loan' ELSE replace(o, '_', ' ') END, ' or ') FROM jsonb_array_elements_text(c -> 'value') o) END, '; ' ORDER BY n)
               FROM jsonb_array_elements(r -> 'when') WITH ORDINALITY o(c, n) JOIN f ON f.x ->> 'field' = c ->> 'field'), ' | ' ORDER BY i)
             FROM jsonb_array_elements(pol -> 'rules') WITH ORDINALITY o(r, i) WHERE r ->> 'section' = p_key),
             CASE WHEN pol ->> 'default' = p_key THEN 'everything no rule fits' END),
    'Heads: ' || (SELECT who FROM names WHERE k = 'heads'), 'People: ' || (SELECT who FROM names WHERE k = 'people'),
    CASE s.s ->> 'give' WHEN 'turn' THEN 'Given in turn' WHEN 'least' THEN 'Given to who has fewest' WHEN 'open' THEN 'Whoever takes it' ELSE 'The head gives it' END,
    CASE s.s ->> 'see' WHEN 'own' THEN 'People see their own and what is free' ELSE 'Everyone in it sees all of it' END,
    CASE s.s ->> 'offer' WHEN 'owner' THEN 'Only the person who has it makes the offer' ELSE 'Anyone in it makes the offer' END,
    CASE WHEN (s.s ->> 'auto')::boolean THEN 'Automatic offers on' ELSE 'No automatic offers' END,
    CASE s.s ->> 'tell' WHEN 'everyone' THEN 'Everyone hears of a new one' WHEN 'heads' THEN 'The heads hear of a new one' ELSE 'The person who gets it hears of it' END,
    CASE WHEN nullif(s.s -> 'late', 'null') IS NOT NULL THEN 'Late after ' || (s.s -> 'late' ->> 'hours') || ' hours: the head is told'
      || coalesce(', and ' || (s.s -> 'late' -> 'then' ->> 'hours') || ' hours later it moves to ' || (institution.section_of(pol, s.s -> 'late' -> 'then' ->> 'to') ->> 'name'), '') END)
    FROM s WHERE s.s IS NOT NULL
$function$;
CREATE OR REPLACE FUNCTION governance.work_hours_words(pol jsonb)
 RETURNS text
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT CASE WHEN pol IS NULL THEN NULL WHEN nullif(pol -> 'hours', 'null') IS NULL THEN 'Day and night' ELSE 'In the bank''s working hours' END
$function$;
CREATE OR REPLACE FUNCTION institution.apply_departments(a governance.action)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE pol jsonb := nullif(a.payload -> 'policy', 'null'); v_problem text; v_last integer;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtextextended('departments:' || a.institution_id, 0));
  IF pol IS NOT NULL AND NOT 'inst:departments' = ANY (institution.licensed_modules(a.institution_id)) THEN
    RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Departments are not part of your package. Ask Ficium to add them.'; END IF;
  v_problem := institution.departments_problem(a.institution_id, pol);
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: %', v_problem; END IF;
  SELECT max(version_no) INTO v_last FROM institution.department_policy WHERE institution_id = a.institution_id;
  IF coalesce(v_last, 0) <> coalesce((a.payload ->> 'based_on')::int, 0) THEN RAISE EXCEPTION 'DEPARTMENTS_REFUSED: Your departments changed since this was sent. Refuse it and send it again.'; END IF;
  UPDATE institution.department_policy SET is_live = false, live_until = now() WHERE institution_id = a.institution_id AND is_live;
  INSERT INTO institution.department_policy (institution_id, version_no, policy, via_action_id) VALUES (a.institution_id, coalesce(v_last, 0) + 1, pol, a.id);
END $function$;
CREATE OR REPLACE FUNCTION institution.apply_section_policy(a governance.action)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE pol jsonb := nullif(a.payload -> 'policy', 'null'); v_problem text := institution.section_policy_problem(a.institution_id, pol); v_last integer; r record;
BEGIN
  IF v_problem IS NOT NULL THEN RAISE EXCEPTION 'SECTIONS_REFUSED: %', v_problem; END IF;
  IF pol IS NOT NULL AND NOT 'inst:sections' = ANY (institution.licensed_modules(a.institution_id)) THEN
    RAISE EXCEPTION 'SECTIONS_REFUSED: Sections are not part of your package. Ask Ficium to add them.'; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('sections:' || a.institution_id, 0));
  SELECT max(x.version_no) INTO v_last FROM institution.section_policy x WHERE x.institution_id = a.institution_id;
  IF coalesce(v_last, 0) <> coalesce((a.payload ->> 'based_on')::int, 0) THEN RAISE EXCEPTION 'SECTIONS_REFUSED: Your sections changed since this was sent. Refuse it and send it again.'; END IF;
  UPDATE institution.section_policy SET is_live = false, live_until = now() WHERE institution_id = a.institution_id AND is_live;
  INSERT INTO institution.section_policy (institution_id, version_no, policy, via_action_id) VALUES (a.institution_id, coalesce(v_last, 0) + 1, pol, a.id);
  IF pol IS NULL THEN RETURN; END IF;
  -- Sorted again by the new rules: what nobody has started on, and what was in a section that is gone. The rest stays with its people.
  DELETE FROM marketplace.request_section q USING marketplace.request x
   WHERE q.institution_id = a.institution_id AND x.id = q.request_id
     AND (institution.section_of(pol, q.section_key) IS NULL
          OR (q.owner_id IS NULL AND q.offered_at IS NULL AND q.declined_at IS NULL AND NOT coalesce((q.why ->> 'moved')::boolean, false) AND x.status IN ('open', 'bidding')));
  UPDATE marketplace.request_section q SET section_name = institution.section_of(pol, q.section_key) ->> 'name' WHERE q.institution_id = a.institution_id;
  FOR r IN SELECT x.id FROM marketplace.request x WHERE NOT EXISTS (SELECT 1 FROM marketplace.request_section q WHERE q.institution_id = a.institution_id AND q.request_id = x.id)
              AND (EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = x.id AND b.institution_id = a.institution_id)
                   OR (x.status IN ('open', 'bidding') AND x.bid_window_closes_at > now() AND x.country = institution.home_market(a.institution_id) AND (x.test_for IS NULL OR x.test_for = a.institution_id) AND NOT integration.kept_from(a.institution_id, x.id)))
            ORDER BY x.created_at LOOP
    PERFORM institution.place_request(a.institution_id, r.id, true);
  END LOOP;
END $function$;
CREATE OR REPLACE FUNCTION institution.deals_are_theirs(p_institution uuid)
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT coalesce(institution.live_departments(p_institution) ->> 'see' = 'theirs', false)
$function$;
CREATE OR REPLACE FUNCTION institution.department_people(d jsonb)
 RETURNS SETOF uuid
 LANGUAGE sql
 IMMUTABLE
 SET search_path TO 'pg_catalog'
AS $function$
  SELECT DISTINCT x::uuid FROM jsonb_array_elements_text((d -> 'people') || (d -> 'checkers') || (d -> 'heads')) x
$function$;
CREATE OR REPLACE FUNCTION institution.department_too_small(p_policy jsonb, p_key text, p_label text)
 RETURNS text
 LANGUAGE sql
 STABLE
 SET search_path TO ''
AS $function$
  SELECT format('%s has one person, and "%s" needs two: one does it, another checks it.', d ->> 'name', p_label)
    FROM (SELECT institution.department_of(p_policy, p_key) AS d) x WHERE d IS NOT NULL AND (SELECT count(*) FROM institution.department_people(d)) < 2
$function$;
CREATE OR REPLACE FUNCTION institution.next_in_section(p_institution uuid, s jsonb, p_request uuid, p_not uuid DEFAULT NULL::uuid)
 RETURNS uuid
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT w.id FROM (SELECT x::uuid AS id, i FROM jsonb_array_elements_text(s -> 'people') WITH ORDINALITY o(x, i)) w
    CROSS JOIN LATERAL (SELECT max(q.owned_at) AS last_at,
             count(*) FILTER (WHERE q.offered_at IS NULL AND q.declined_at IS NULL AND r.status = 'bidding' AND r.bid_window_closes_at > now()) AS waiting
        FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id
       WHERE q.owner_id = w.id AND q.institution_id = p_institution) h
   WHERE s ->> 'give' IN ('turn', 'least') AND w.id IS DISTINCT FROM p_not AND institution.can_look_after(w.id, p_request)
   ORDER BY CASE WHEN s ->> 'give' = 'least' THEN h.waiting END, h.last_at NULLS FIRST, w.i LIMIT 1
$function$;
CREATE OR REPLACE FUNCTION marketplace.step_act(p_member uuid, p_stage uuid, p_what text, p_to uuid DEFAULT NULL::uuid, p_reason text DEFAULT NULL::text)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE w jsonb; s record; dept jsonb; v_reason text := nullif(btrim(p_reason), '');
BEGIN
  SELECT i.*, l.institution_id INTO s FROM marketplace.pipeline_stage_instance i JOIN marketplace.loan_pipeline l ON l.id = i.pipeline_id
   WHERE i.id = p_stage FOR UPDATE OF l, i;
  IF NOT FOUND THEN RAISE EXCEPTION 'STEP_NOT_FOUND'; END IF;
  w := marketplace.step_work(p_member, p_stage);
  dept := institution.department_of(institution.live_departments(s.institution_id), s.department_key);
  IF s.status <> 'active' THEN RAISE EXCEPTION 'STEP_REFUSED: %', CASE s.status WHEN 'awaiting_approval' THEN 'It waits to be checked. Send it back first.' ELSE 'This step is not open.' END; END IF;
  IF length(v_reason) > 300 THEN RAISE EXCEPTION 'STEP_REFUSED: Keep the reason under 300 characters.'; END IF;
  IF p_what = 'take' THEN
    IF NOT (w ->> 'can_take')::boolean THEN RAISE EXCEPTION 'STEP_REFUSED: %', CASE WHEN s.owner_id = p_member THEN 'You already have it.' WHEN s.owner_id IS NOT NULL THEN (w ->> 'owner') || ' already has it.'
        ELSE coalesce('Only people in ' || (dept ->> 'name') || ' can take it.', 'You can''t work on this deal.') END; END IF;
    UPDATE marketplace.pipeline_stage_instance SET owner_id = p_member, owned_at = clock_timestamp(), updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.step_note(p_stage, 'taken', p_member, p_member, NULL);
  ELSIF p_what = 'give' THEN
    IF NOT (w ->> 'can_give')::boolean THEN RAISE EXCEPTION 'STEP_REFUSED: Only a head of % can give it to someone else.', dept ->> 'name'; END IF;
    IF p_to IS NULL OR (dept IS NOT NULL AND NOT institution.in_department(dept, p_to)) THEN RAISE EXCEPTION 'STEP_REFUSED: Choose someone in %.', coalesce(dept ->> 'name', 'your bank'); END IF;
    IF NOT institution.can_work_on(p_to, s.pipeline_id) OR institution.is_away(p_to) THEN RAISE EXCEPTION 'STEP_REFUSED: They are away, or can''t work on this deal.'; END IF;
    IF s.owner_id = p_to THEN RAISE EXCEPTION 'STEP_REFUSED: They already have it.'; END IF;
    UPDATE marketplace.pipeline_stage_instance SET owner_id = p_to, owned_at = clock_timestamp(), updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.step_note(p_stage, 'given', p_to, p_member, v_reason);
    IF p_to <> p_member THEN PERFORM marketplace.tell_step(p_stage, jsonb_build_array(p_to), 'step_given', 'A deal step for you', v_reason); END IF;
  ELSIF p_what = 'put_back' THEN
    IF NOT (w ->> 'can_put_back')::boolean THEN RAISE EXCEPTION 'STEP_REFUSED: Only the person who has it, or the head, can put it back.'; END IF;
    PERFORM marketplace.step_note(p_stage, 'put_back', NULL, p_member, v_reason);
    UPDATE marketplace.pipeline_stage_instance SET owner_id = NULL, owned_at = NULL, updated_at = now() WHERE id = p_stage;
    PERFORM marketplace.settle_step(p_stage, s.owner_id);
  ELSE RAISE EXCEPTION 'STEP_REFUSED: Unknown action.';
  END IF;
END $function$;

REVOKE ALL ON FUNCTION governance._group_label(text) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION governance._group_label(text) TO portal_service;
REVOKE ALL ON FUNCTION governance.department_words(jsonb) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION governance.department_words(jsonb) TO portal_service;
REVOKE ALL ON FUNCTION governance.describe_departments(uuid,jsonb) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION governance.describe_departments(uuid,jsonb) TO portal_service;
REVOKE ALL ON FUNCTION governance.describe_sections(uuid,jsonb) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION governance.describe_sections(uuid,jsonb) TO portal_service;
REVOKE ALL ON FUNCTION governance.section_words(uuid,jsonb,text) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION governance.section_words(uuid,jsonb,text) TO portal_service;
REVOKE ALL ON FUNCTION governance.work_hours_words(jsonb) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION governance.work_hours_words(jsonb) TO portal_service;
REVOKE ALL ON FUNCTION institution.apply_departments(governance.action) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION institution.apply_departments(governance.action) TO portal_service;
REVOKE ALL ON FUNCTION institution.apply_section_policy(governance.action) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION institution.apply_section_policy(governance.action) TO portal_service;
REVOKE ALL ON FUNCTION institution.deals_are_theirs(uuid) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION institution.deals_are_theirs(uuid) TO portal_service;
REVOKE ALL ON FUNCTION institution.department_people(jsonb) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION institution.department_people(jsonb) TO portal_service;
REVOKE ALL ON FUNCTION institution.department_too_small(jsonb,text,text) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION institution.department_too_small(jsonb,text,text) TO portal_service;
REVOKE ALL ON FUNCTION institution.next_in_section(uuid,jsonb,uuid,uuid) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION institution.next_in_section(uuid,jsonb,uuid,uuid) TO portal_service;
REVOKE ALL ON FUNCTION marketplace.step_act(uuid,uuid,text,uuid,text) FROM PUBLIC, anon, authenticated; GRANT EXECUTE ON FUNCTION marketplace.step_act(uuid,uuid,text,uuid,text) TO portal_service;

DROP TABLE institution.department_member, institution.department, institution.work_policy;
ALTER TABLE institution.member DROP CONSTRAINT member_of_bank;
ALTER TABLE institution.pipeline_stage_def DROP COLUMN department_rules;
COMMENT ON COLUMN institution.pipeline_stage_def.department_key IS NULL;
ALTER TABLE institution.approval_stage_def DROP CONSTRAINT approval_stage_def_who, DROP COLUMN department_key, DROP COLUMN department_role,
  ADD CONSTRAINT approval_stage_def_check1 CHECK (stage_type NOT IN ('single', 'dual') OR approver_role IS NOT NULL);
COMMENT ON COLUMN institution.approval_stage_def.approver_role IS NULL;
-- The words these two did not know: a hand-over was a case given to somebody.
UPDATE marketplace.step_event SET what = 'given' WHERE what IN ('moved', 'handed_over');
UPDATE marketplace.request_section_event SET what = 'given' WHERE what = 'handed_over';
DELETE FROM public.portal_notifications WHERE kind = 'handed_over';
ALTER TABLE marketplace.step_event DROP CONSTRAINT step_event_what_check, ADD CONSTRAINT step_event_what_check CHECK ((what = ANY (ARRAY['started'::text, 'given'::text, 'taken'::text, 'put_back'::text, 'submitted'::text, 'refused'::text, 'done'::text, 'sent_back'::text, 'reopened'::text, 'skipped'::text, 'late'::text, 'with_client'::text, 'from_client'::text, 'reminded'::text])));
ALTER TABLE marketplace.request_section_event DROP CONSTRAINT request_section_event_what_check, ADD CONSTRAINT request_section_event_what_check CHECK ((what = ANY (ARRAY['placed'::text, 'given'::text, 'taken'::text, 'put_back'::text, 'moved'::text, 'late'::text, 'offered'::text])));
ALTER TABLE public.portal_notifications DROP CONSTRAINT portal_notifications_kind_check, ADD CONSTRAINT portal_notifications_kind_check CHECK ((kind = ANY (ARRAY['bid_accepted'::text, 'bid_rejected'::text, 'bid_expired'::text, 'request_closed'::text, 'pipeline_advanced'::text, 'pipeline_approved'::text, 'approval_needed'::text, 'compliance_expiring'::text, 'system'::text, 'deal_booked'::text, 'deal_closed'::text, 'booking_closed'::text, 'client_message'::text, 'task_assigned'::text, 'task_done'::text, 'task_late'::text, 'answer_due'::text, 'client_update'::text, 'request_given'::text, 'request_late'::text, 'step_given'::text, 'step_to_check'::text, 'step_back'::text, 'step_late'::text, 'client_paper'::text, 'client_done'::text, 'client_slow'::text, 'task_reply'::text])));
GRANT INSERT, UPDATE, DELETE ON institution."group" TO authenticated;
COMMENT ON TABLE institution."group" IS NULL;
COMMENT ON TABLE institution.section_policy IS 'How a bank shares requests between its sections, one row per approved version (db/141).';
COMMENT ON TABLE institution.department_policy IS 'The departments that work on a bank''s deals, one row per approved version (db/143). policy null: none.';
COMMENT ON TABLE marketplace.request_section IS 'Which section of the bank has a request, who looks after it and when an answer is due (db/141).';

DELETE FROM governance.four_eyes_policy WHERE category IN ('user.departments', 'departments.change', 'work.policy_set');
DELETE FROM governance.four_eyes_bank_lock WHERE category IN ('user.departments', 'departments.change', 'work.policy_set');
UPDATE governance.action SET status = 'cancelled', updated_at = now() WHERE status = 'pending' AND (category IN ('user.departments', 'departments.change', 'work.policy_set') OR (category = 'user.create' AND payload ? 'departments'));
DELETE FROM governance.four_eyes_catalog WHERE category IN ('user.departments', 'departments.change', 'work.policy_set');
UPDATE governance.four_eyes_catalog SET screen = 'Setup › Users' WHERE screen = 'Setup › People and departments';
UPDATE governance.four_eyes_catalog SET screen = 'Setup › Deal workflows' WHERE category = 'deals.client_wait';
INSERT INTO governance.four_eyes_catalog (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order) VALUES
  ('group.update_modules', 'Change a group''s access', 'Setup › Users', true, true, 'Groups grant access; changes always need a second person.', 'inst:team', 51),
  ('user.assign_group', 'Change a user''s group', 'Setup › Users', true, true, 'Changing someone''s access always needs a second person.', 'inst:team', 41),
  ('departments.policy_set', 'Change departments', 'Setup › Departments', true, true, 'It decides who works on a deal and who checks it, so it always needs a second person.', 'inst:departments', 47),
  ('sections.policy_set', 'Change sections and routing', 'Setup › Sections', true, true, 'It decides who sees which client, so it always needs a second person.', 'inst:sections', 46),
  ('group.create', 'Create a group', 'Setup › Users', true, true, 'Groups grant access; changes always need a second person.', 'inst:team', 50),
  ('group.delete', 'Delete a group', 'Setup › Users', true, true, 'Groups grant access; changes always need a second person.', 'inst:team', 52) ON CONFLICT DO NOTHING;
UPDATE institution.system_group SET module_permissions = array_append(module_permissions, 'inst:sections') WHERE slug = 'institution_admin' AND NOT 'inst:sections' = ANY (module_permissions);
UPDATE entitlements.module SET name = 'Departments', description = 'Gives each step of a deal to a department and a person, with checkers, sharing of work and results.' WHERE module_code = 'DEPARTMENTS';
UPDATE entitlements.module SET status = 'active', portal_module = 'inst:sections', description = 'Sends each request to the right section and relationship manager, by the bank''s own rules.' WHERE module_code = 'SECTIONS';
