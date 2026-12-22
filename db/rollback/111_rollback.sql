-- Rollback for 111_bids_flow_quotes_and_markets.sql. Deploy the previous ficium-portal-api first.
-- Loses: bid versions, closed reasons, quotes recorded in fee_structure stay as data, market rules.
-- Rates finer than 4 decimals of a fraction are rounded back.
UPDATE governance.action SET status = 'cancelled' WHERE category = 'bid.improve' AND status = 'pending';
DELETE FROM governance.four_eyes_policy WHERE category = 'bid.improve';
DELETE FROM governance.four_eyes_catalog WHERE category = 'bid.improve';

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

  when 'bid.submit' then
    v_label := 'Offer on request ' || left(p->>'request_id', 8);
    v_rows := jsonb_build_array(
      governance._row('Amount offered', null, governance._money(p->>'amount_offered')),
      governance._row('Interest rate', null, to_char((p->>'rate')::numeric * 100, 'FM990.00') || '% ' || coalesce(p->>'rate_type', 'fixed')),
      governance._row('Term', null, (p->>'term_months') || ' months'),
      governance._row('Conditions', null, nullif(coalesce(p->'conditions'->>'notes', ''), '')));

  when 'bid.withdraw' then
    select jsonb_build_object('status', bd.status, 'rate', bd.rate, 'amount_offered', bd.amount_offered, 'term_months', bd.term_months)
      into v_before from marketplace.bid bd where bd.id = (p->>'bid_id')::uuid and bd.institution_id = p_institution;
    if v_before is null then raise exception 'bid not found'; end if;
    v_label := 'Offer on request ' || (select left(bd.request_id::text, 8) from marketplace.bid bd where bd.id = (p->>'bid_id')::uuid);
    v_rows := jsonb_build_array(
      governance._row('Offer', format('%s at %s%% for %s months (%s)', governance._money(v_before->>'amount_offered'),
                       to_char((v_before->>'rate')::numeric * 100, 'FM990.00'), v_before->>'term_months', v_before->>'status'),
                      'Withdrawn: the client no longer sees it'),
      governance._row('Reason', null, p->>'reason'));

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
      SELECT product_id INTO v_product_id
      FROM marketplace.request
      WHERE id = (a.payload->>'request_id')::UUID;

      INSERT INTO marketplace.bid
        (request_id, institution_id, rate, rate_type, amount_offered,
         term_months, conditions, submitted_via)
      VALUES (
        (a.payload->>'request_id')::UUID, a.institution_id,
        (a.payload->>'rate')::NUMERIC, COALESCE(a.payload->>'rate_type', 'fixed'),
        (a.payload->>'amount_offered')::NUMERIC, (a.payload->>'term_months')::INTEGER,
        COALESCE(a.payload->'conditions', '{}'::jsonb),
        COALESCE(a.payload->>'submitted_via', 'portal')
      ) RETURNING id INTO v_bid_id;
      -- Benefits are snapshotted by trigger trg_snapshot_bid_benefits (db/028).

      -- Structured per-product counter-allocation, for baskets (mixed_portfolio
      -- requests). Only present when the bidding officer specified a line-by-line
      -- split rather than the single blended rate/amount above.
      IF a.payload ? 'allocations' AND jsonb_typeof(a.payload->'allocations') = 'array' THEN
        FOR v_alloc IN SELECT * FROM jsonb_array_elements(a.payload->'allocations')
        LOOP
          INSERT INTO marketplace.bid_allocation (bid_id, product_id, amount_offered, rate, term_months)
          VALUES (
            v_bid_id,
            catalog.product_id_for_app_type(v_alloc ->> 'product_type'),
            (v_alloc ->> 'amount_offered')::NUMERIC,
            NULLIF(v_alloc ->> 'rate', '')::NUMERIC,
            NULLIF(v_alloc ->> 'term_months', '')::INTEGER
          );
        END LOOP;
      END IF;

    WHEN 'bid.withdraw' THEN
      UPDATE marketplace.bid
      SET status = 'withdrawn', withdrawn_at = now(), withdraw_reason = a.payload->>'reason'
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

  select * into v_cat from governance.four_eyes_catalog where category = p_category;
  if not v_ctx.is_admin
     and v_cat.maker_module is not null
     and not (v_cat.maker_module = any (coalesce(v_ctx.modules, '{}'))) then
    raise exception 'You do not have access to %', v_cat.label;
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

CREATE OR REPLACE FUNCTION autobid.queue_bid(p_institution_id uuid, p_maker_member_id uuid, p_request_id uuid, p_payload jsonb, p_label text)
 RETURNS uuid
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
declare
  v_role text;
  v_d    jsonb;
  v_id   uuid;
begin
  select coalesce(m.member_role, 'maker') into v_role
    from institution.member m
   where m.id = p_maker_member_id and m.institution_id = p_institution_id;
  if not found then
    raise exception 'autobid.queue_bid: maker % is not a member of institution %',
      p_maker_member_id, p_institution_id;
  end if;

  v_d := governance.describe_change('bid.submit', p_institution_id, p_payload);

  insert into governance.action
    (scope, category, label, risk, institution_id, maker_id, maker_role,
     resource_type, resource_id, payload, payload_before, resource_label, change)
  values
    ('institution', 'bid.submit', left(coalesce(p_label, 'Auto-bid'), 200), 'medium',
     p_institution_id, p_maker_member_id, 'autobid:' || v_role,
     'request', p_request_id, p_payload || jsonb_build_object('submitted_via', 'autobid'),
     nullif(v_d -> 'before', 'null'::jsonb), v_d ->> 'label',
     jsonb_build_object('rows', v_d -> 'rows', 'described', v_d -> 'described'))
  returning id into v_id;
  return v_id;
end
$function$;

CREATE OR REPLACE FUNCTION marketplace.bid_set_disclosure()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
BEGIN
  IF TG_OP = 'INSERT' THEN
    -- Whatever the caller sent, the bank's current setting decides.
    SELECT i.bid_disclosure INTO NEW.disclosure FROM institution.institution i WHERE i.id = NEW.institution_id;
    NEW.disclosure := coalesce(NEW.disclosure, 'named');
  ELSE
    NEW.disclosure := OLD.disclosure;
  END IF;
  RETURN NEW;
END $function$;

CREATE OR REPLACE FUNCTION marketplace.accept_bid(p_request_id uuid, p_bid_id uuid, p_consumer_id uuid, p_phase2 jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'marketplace', 'institution', 'public'
AS $function$
declare
  v_inst_id     uuid;
  v_inst        record;
  v_bid         record;
  v_req         record;
  v_pipeline_id uuid;
  v_repeat      boolean := false;
begin
  select * into v_req from marketplace.request
   where id = p_request_id and consumer_id = p_consumer_id
   for update;
  if not found then
    raise exception 'Request % not found or not owned by consumer', p_request_id;
  end if;

  select * into v_bid from marketplace.bid
   where id = p_bid_id and request_id = p_request_id;
  if v_bid.id is null then
    raise exception 'Bid % not found on request %', p_bid_id, p_request_id;
  end if;

  if v_req.status = 'accepted' then
    if v_req.winning_bid_id = p_bid_id then
      v_repeat := true;
    else
      raise exception 'Request % has already accepted another offer', p_request_id;
    end if;
  elsif v_req.status <> 'bidding' then
    raise exception 'Request % is not open for acceptance (status %)', p_request_id, v_req.status;
  elsif v_bid.status not in ('submitted', 'under_review') then
    raise exception 'Bid % cannot be accepted (status %)', p_bid_id, v_bid.status;
  end if;

  v_inst_id := v_bid.institution_id;

  if not v_repeat then
    update marketplace.bid set status = 'accepted', updated_at = now() where id = p_bid_id;

    update marketplace.bid
       set status = 'rejected',
           rejection_reason = 'Another offer was accepted by the client',
           rejected_at = now(), updated_at = now()
     where request_id = p_request_id and id <> p_bid_id
       and status not in ('withdrawn', 'rejected');

    update marketplace.request
       set status = 'accepted', winning_bid_id = p_bid_id,
           accepted_at = now(), updated_at = now()
     where id = p_request_id;

    insert into marketplace.bid_acceptance (
      request_id, bid_id, institution_id,
      full_name, email, phone, address, date_of_birth, document_number)
    values (
      p_request_id, p_bid_id, v_inst_id,
      p_phase2 ->> 'full_name',  p_phase2 ->> 'email',
      p_phase2 ->> 'phone',      p_phase2 ->> 'address',
      (p_phase2 ->> 'date_of_birth')::date,
      p_phase2 ->> 'document_number')
    on conflict (request_id) do nothing;
  end if;

  -- Same transaction as the acceptance: if this raises, nothing above commits.
  -- Idempotent, so a repeat returns the existing deal (or heals a lost one).
  v_pipeline_id := marketplace.create_pipeline_from_acceptance(
    p_request_id, p_bid_id, v_inst_id, p_consumer_id);

  select name, legal_name, primary_contact_name,
         primary_contact_email, primary_contact_phone, logo_url
    into v_inst
    from institution.institution where id = v_inst_id;

  return jsonb_build_object(
    'institution_id',   v_inst_id,
    'institution_name', v_inst.name,
    'legal_name',       v_inst.legal_name,
    'contact_person',   v_inst.primary_contact_name,
    'contact_email',    v_inst.primary_contact_email,
    'contact_phone',    v_inst.primary_contact_phone,
    'logo_url',         v_inst.logo_url,
    'pipeline_id',      v_pipeline_id,
    'rate',             v_bid.rate,
    'rate_type',        v_bid.rate_type,
    'amount_offered',   v_bid.amount_offered,
    'term_months',      v_bid.term_months,
    'repeat',           v_repeat);
end;
$function$;

CREATE OR REPLACE FUNCTION marketplace.close_expired_windows()
 RETURNS TABLE(request_id uuid, new_status text, bid_count bigint)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'marketplace', 'governance', 'integration', 'public'
AS $function$
DECLARE v_row record;
BEGIN
  FOR v_row IN
    WITH expired AS (
      SELECT r.id, r.source, COUNT(b.id) FILTER (WHERE b.status NOT IN ('withdrawn','rejected')) AS active_bids
        FROM marketplace.request r
        LEFT JOIN marketplace.bid b ON b.request_id = r.id
       WHERE r.status = 'bidding' AND r.bid_window_closes_at < now()
       GROUP BY r.id, r.source
    ), updated AS (
      UPDATE marketplace.request r
         SET status = CASE WHEN e.active_bids > 0 THEN 'closed' ELSE 'expired' END, updated_at = now()
        FROM expired e WHERE r.id = e.id
      RETURNING r.id, CASE WHEN e.active_bids > 0 THEN 'closed' ELSE 'expired' END AS new_status, e.active_bids, e.source
    )
    SELECT u.id, u.new_status, u.active_bids, u.source FROM updated u
  LOOP
    UPDATE governance.action SET status = 'expired', updated_at = now()
     WHERE category = 'bid.submit' AND status = 'pending' AND payload->>'request_id' = v_row.id::text;
    IF v_row.source = 'app' THEN
      PERFORM integration.enqueue('request.window_closed', v_row.id::text, jsonb_build_object(
        'request_id', v_row.id,
        'outcome', CASE WHEN v_row.active_bids > 0 THEN 'offers' ELSE 'no_offers' END,
        'offer_count', v_row.active_bids, 'closed_at', now()), 'institution');
    END IF;
    request_id := v_row.id; new_status := v_row.new_status; bid_count := v_row.active_bids;
    RETURN NEXT;
  END LOOP;
END;
$function$;

CREATE OR REPLACE FUNCTION marketplace.expire_bids_on_request_end()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog', 'marketplace'
AS $function$
begin
  update marketplace.bid
     set status = 'expired'
   where request_id = new.id
     and status in ('draft', 'submitted', 'under_review');
  return null;
end
$function$;

CREATE OR REPLACE FUNCTION integration.build_bid_payload(p_bid_id uuid)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog', 'integration'
AS $function$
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
$function$;

CREATE OR REPLACE FUNCTION marketplace.ingest_request(p_app_request_id uuid, p_consumer_id uuid, p_app_product_type text, p_amount numeric, p_term_months integer, p_max_rate numeric, p_deadline timestamp with time zone, p_status text, p_created_at timestamp with time zone, p_phase1 jsonb DEFAULT '{}'::jsonb, p_allocation_mode text DEFAULT NULL::text, p_allocations jsonb DEFAULT NULL::jsonb)
 RETURNS uuid
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'marketplace', 'catalog', 'public'
AS $function$
DECLARE
  v_product_id uuid; v_status text; v_close_at timestamptz; v_anon_id uuid; v_alloc jsonb; v_alloc_changed boolean;
BEGIN
  v_product_id := catalog.product_id_for_app_type(p_app_product_type);
  IF v_product_id IS NULL THEN
    RAISE EXCEPTION 'No catalog product for app type: %', p_app_product_type;
  END IF;
  v_anon_id := p_consumer_id;  -- contract id, as given (db/034)
  v_status := CASE p_status
    WHEN 'open'      THEN 'bidding'
    WHEN 'accepted'  THEN 'accepted'
    WHEN 'cancelled' THEN 'cancelled'
    WHEN 'expired'   THEN 'expired'
    -- App 'closed' has no Portal equivalent (request_status_check rejects it). It is terminal and
    -- relistable exactly like 'expired', which is how the Portal already held the one such request.
    WHEN 'closed'    THEN 'expired'
    ELSE 'bidding'
  END;
  -- A bad or early App deadline must never break request_check (closes > opens): clamp.
  v_close_at := GREATEST(COALESCE(p_deadline, p_created_at + interval '72 hours'), p_created_at + interval '1 second');

  INSERT INTO marketplace.request AS r (
    id, consumer_id, consumer_ref, product_id, country, currency, amount, term_months,
    params, status, bid_window_opens_at, bid_window_closes_at,
    idempotency_key, source, metadata, created_at, allocation_mode
  ) VALUES (
    p_app_request_id, v_anon_id, LEFT(v_anon_id::text, 8), v_product_id, 'MU', 'MUR',
    p_amount, COALESCE(p_term_months, 12),
    jsonb_strip_nulls(jsonb_build_object(
      'app_product_type', p_app_product_type, 'max_rate', p_max_rate,
      'loan_purpose', p_phase1 -> 'loan_purpose', 'collateral_type', p_phase1 -> 'collateral_type',
      'collateral_sub', p_phase1 -> 'collateral_sub', 'ltv_pct', p_phase1 -> 'ltv_pct')),
    v_status, p_created_at, v_close_at, p_app_request_id::text, 'app',
    jsonb_strip_nulls(jsonb_build_object(
      'ficium_attested', true, 'kyc_verified', p_phase1 -> 'kyc_verified',
      'employment_status', p_phase1 -> 'employment_status', 'employment_type', p_phase1 -> 'employment_type',
      -- 'employer' deliberately excluded (re-identification risk).
      'years_employed', p_phase1 -> 'years_employed', 'gross_monthly_income', p_phase1 -> 'gross_monthly_income',
      'income_verified', p_phase1 -> 'income_verified', 'dsr_current_pct', p_phase1 -> 'dsr_current_pct',
      'dsr_post_pct', p_phase1 -> 'dsr_post_pct', 'net_worth_band', p_phase1 -> 'net_worth_band',
      'has_existing_loans', p_phase1 -> 'has_existing_loans', 'existing_monthly_repayment', p_phase1 -> 'existing_monthly_repayment',
      'existing_loan_balance', p_phase1 -> 'existing_loan_balance', 'loan_breakdown', p_phase1 -> 'loan_breakdown',
      'health_score', p_phase1 -> 'health_score', 'risk_score', p_phase1 -> 'risk_score',
      'affordability_score', p_phase1 -> 'affordability_score', 'risk_tier', p_phase1 -> 'risk_tier',
      'age', p_phase1 -> 'age', 'risk_appetite', p_phase1 -> 'risk_appetite',
      'investment_horizon', p_phase1 -> 'investment_horizon', 'liquidity_pref', p_phase1 -> 'liquidity_pref',
      'investment_style', p_phase1 -> 'investment_style', 'target_amount', p_phase1 -> 'target_amount',
      'monthly_contribution', p_phase1 -> 'monthly_contribution', 'investment_objective', p_phase1 -> 'investment_objective',
      'investment_product_answers', p_phase1 -> 'investment_product_answers')),
    p_created_at, p_allocation_mode
  )
  -- Match on id (the real identity). The old arbiter, idempotency_key, missed the one row created by the
  -- very first sync version (key 'app_sync_...'), which then collided on the primary key.
  ON CONFLICT (id) DO UPDATE SET
    consumer_id = EXCLUDED.consumer_id, consumer_ref = EXCLUDED.consumer_ref, status = EXCLUDED.status,
    amount = EXCLUDED.amount, term_months = EXCLUDED.term_months, params = EXCLUDED.params, metadata = EXCLUDED.metadata,
    -- Only repair the window start when it would otherwise break closes > opens.
    bid_window_opens_at = CASE WHEN EXCLUDED.bid_window_closes_at <= r.bid_window_opens_at
                               THEN EXCLUDED.bid_window_opens_at ELSE r.bid_window_opens_at END,
    bid_window_closes_at = EXCLUDED.bid_window_closes_at,
    allocation_mode = EXCLUDED.allocation_mode, updated_at = now()
  -- Skip no-op rewrites: before this, every unchanged row was rewritten on every 5-minute sync.
  WHERE (r.consumer_id, r.consumer_ref, r.status, r.amount, r.term_months, r.params, r.metadata, r.bid_window_closes_at, r.allocation_mode)
        IS DISTINCT FROM
        (EXCLUDED.consumer_id, EXCLUDED.consumer_ref, EXCLUDED.status, EXCLUDED.amount, EXCLUDED.term_months, EXCLUDED.params, EXCLUDED.metadata, EXCLUDED.bid_window_closes_at, EXCLUDED.allocation_mode)
     OR r.bid_window_opens_at >= EXCLUDED.bid_window_closes_at;

  IF p_allocations IS NOT NULL THEN
    WITH incoming AS (
      SELECT catalog.product_id_for_app_type(a ->> 'product_type') AS product_id,
             NULLIF(a ->> 'amount', '')::numeric AS amount, COALESCE((a ->> 'sort_order')::int, 0) AS sort_order
        FROM jsonb_array_elements(p_allocations) a),
    existing AS (SELECT product_id, amount, sort_order FROM marketplace.request_allocation WHERE request_id = p_app_request_id)
    SELECT EXISTS (SELECT * FROM incoming EXCEPT SELECT * FROM existing)
        OR EXISTS (SELECT * FROM existing EXCEPT SELECT * FROM incoming)
        OR (SELECT count(*) FROM incoming) <> (SELECT count(*) FROM existing)
      INTO v_alloc_changed;
    IF v_alloc_changed THEN  -- delete + re-insert only when the allocation set actually changed
      DELETE FROM marketplace.request_allocation WHERE request_id = p_app_request_id;
      FOR v_alloc IN SELECT * FROM jsonb_array_elements(p_allocations) LOOP
        INSERT INTO marketplace.request_allocation (request_id, product_id, amount, sort_order)
        VALUES (p_app_request_id, catalog.product_id_for_app_type(v_alloc ->> 'product_type'),
                NULLIF(v_alloc ->> 'amount', '')::numeric, COALESCE((v_alloc ->> 'sort_order')::int, 0));
      END LOOP;
    END IF;
  END IF;
  RETURN p_app_request_id;
END;
$function$;

DROP VIEW marketplace.my_bids;
DROP TRIGGER bid_set_terms ON marketplace.bid;
DROP TRIGGER bid_record_version_insert ON marketplace.bid;
DROP TRIGGER bid_record_version_update ON marketplace.bid;
DROP TRIGGER trg_guard_bid_window_terms ON marketplace.bid;
DROP TRIGGER trg_guard_bid_compliance_terms ON marketplace.bid;
DROP TRIGGER trg_guard_bid_product_limits_terms ON marketplace.bid;
DROP TRIGGER trg_guard_bid_market ON marketplace.bid;
DROP FUNCTION marketplace.submit_for_key(uuid, text, jsonb), marketplace.place_from_action(governance.action),
  marketplace.improve_from_action(governance.action), governance.describe_bid(uuid, text, jsonb),
  marketplace.require_bid_ok(uuid, text, jsonb, uuid), marketplace.bid_problem(uuid, text, jsonb, uuid),
  marketplace.improved_terms(marketplace.bid, jsonb), marketplace.guard_bid_market(), marketplace.bid_market_problem(uuid, uuid),
  marketplace.bid_record_version(), marketplace.bid_set_terms(), marketplace.bid_terms(uuid, uuid, numeric, text, numeric, integer, jsonb),
  marketplace.bid_quote(text, numeric, numeric, integer, jsonb, text), marketplace.expire_lapsed_offers(), marketplace.accept_by(uuid);
DROP POLICY marketplace_request_select ON marketplace.request;
CREATE POLICY marketplace_request_select ON marketplace.request FOR SELECT TO authenticated USING (((status = ANY (ARRAY['open'::text, 'bidding'::text])) AND (EXISTS ( SELECT 1
   FROM institution.current_member_ctx_v2() ctx(member_id, institution_id, is_admin, member_role, modules, products)
  WHERE ((ctx.institution_id IS NOT NULL) AND institution.is_live(ctx.institution_id) AND ((ctx.products IS NULL) OR (array_length(ctx.products, 1) IS NULL) OR (request.product_id = ANY (ctx.products))))))));
COMMENT ON POLICY marketplace_request_select ON marketplace.request IS
  'Open requests in the member''s product scope, for a live bank only (db/086).';
DROP FUNCTION institution.home_market(uuid);
DROP TABLE marketplace.bid_version;
ALTER TABLE marketplace.bid DROP COLUMN version, DROP COLUMN improved_at, DROP COLUMN via_action_id, DROP COLUMN closed_reason;
DROP INDEX marketplace.bid_live_expires_idx;
ALTER TABLE marketplace.bid ALTER COLUMN rate TYPE numeric(8,4);
ALTER TABLE marketplace.loan_pipeline ALTER COLUMN deal_rate TYPE numeric(6,4);
ALTER TABLE catalog.product DROP COLUMN pricing;
DROP TABLE catalog.market_rule;
ALTER TABLE catalog.country DROP COLUMN iso3;
CREATE VIEW marketplace.my_bids WITH (security_invoker = on) AS
SELECT b.id,
    b.request_id,
    b.institution_id,
    b.rate,
    b.rate_type,
    b.amount_offered,
    b.term_months,
    b.conditions,
    b.fee_structure,
    b.status,
    b.submitted_via,
    b.submitted_at,
    b.expires_at,
    b.created_at,
    r.product_id,
    r.amount AS requested_amount,
    r.currency,
    r.term_months AS requested_term_months,
    r.status AS request_status,
    r.bid_window_closes_at,
    r.consumer_ref,
    p.label AS product_label,
    pf.label AS product_family_label
   FROM (((marketplace.bid b
     JOIN marketplace.request r ON ((r.id = b.request_id)))
     JOIN catalog.product p ON ((p.id = r.product_id)))
     JOIN catalog.product_family pf ON ((pf.id = p.family_id)));
REVOKE ALL ON marketplace.my_bids FROM PUBLIC, anon, authenticated;
GRANT SELECT ON marketplace.my_bids TO authenticated, ci_readonly;
GRANT SELECT, INSERT, UPDATE, DELETE ON marketplace.my_bids TO portal_service;
DELETE FROM ops.schema_migration WHERE filename = '111_bids_flow_quotes_and_markets.sql';
