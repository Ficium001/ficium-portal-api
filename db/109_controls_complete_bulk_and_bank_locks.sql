-- =============================================================================
-- 109 — Setup › Controls covers every four-eyes check, switches several at once,
--       and Ficium can lock a control on for one bank.
--
-- WHY
--   Seven maker-checker checks were hard-wired in their own modules and never
--   appeared on Setup › Controls, so a bank's control register was incomplete
--   and those checks could not be set per bank. Switching several controls off
--   took one approval each. And a control was either locked for every bank or
--   for none: Ficium could not hold one bank to a stricter standard.
--
-- WHAT
--   1. Seven catalogue entries for the hard-wired checks (on by default, as they
--      always were). API keys are locked: they grant system access, like users.
--        autobid.rule_approve        Autobid            approve a rule version
--        autobid.settings_change     Autobid            approve a settings change
--        doc_template.publish        Setup › Document templates
--        api_key.create              Setup › Institution (locked)
--        deal.stage_approve          Deals              approve a deal stage
--        deal.document_verify        Deals              verify a deal document
--        approval.template_activate  Setup › Credit approval
--      With a control off, the maker may take the second step themselves; the
--      app enforces that through governance.four_eyes_required (app/core/
--      four_eyes.py), and the database does too: deal_document_act below, and
--      autobid's two fixed "maker <> checker" CHECKs become triggers that read
--      the switch (a maker may still REJECT their own settings change).
--   2. bid.submit is no longer locked for every bank (on by default still): a
--      bank may let officers price within their delegated authority. Ficium can
--      lock it per bank (3).
--   3. governance.four_eyes_bank_lock: Ficium staff lock a control ON for one
--      bank, through the portal admin site's four-eyes channel
--      (internal_admin four_eyes.lock / four_eyes.unlock). A locked control
--      counts as required whatever the bank's switch says.
--      governance.four_eyes_locked() = platform lock OR bank lock; every check
--      that used catalog.locked now uses it.
--   4. four_eyes.disable takes {"categories": [...]} (one approval for several
--      controls) as well as {"category": ...}. governance.submit, describe_change,
--      execute and enable_four_eyes read both through four_eyes_targets().
--      Switching one control back on withdraws any pending request that names it.
--
-- Additive for behaviour: every new control is on, and only bid.submit changes
-- its lock. No bank's current behaviour changes until an admin switches
-- something off.
-- =============================================================================

-- 1 + 2. Catalogue --------------------------------------------------------------
INSERT INTO governance.four_eyes_catalog
  (category, label, screen, default_on, locked, locked_reason, maker_module, sort_order)
VALUES
  ('autobid.rule_approve', 'Approve an autobid rule', 'Autobid', true, false, NULL,
   'inst:autobid', 40),
  ('autobid.settings_change', 'Change autobid settings', 'Autobid', true, false, NULL,
   'inst:autobid', 41),
  ('deal.stage_approve', 'Approve a deal stage', 'Deals', true, false, NULL,
   'inst:pipeline', 50),
  ('deal.document_verify', 'Verify a deal document', 'Deals', true, false, NULL,
   'inst:pipeline', 51),
  ('doc_template.publish', 'Publish a document template', 'Setup › Document templates', true,
   false, NULL, 'inst:doctemplates', 60),
  ('approval.template_activate', 'Activate an approval chain', 'Setup › Credit approval', true,
   false, NULL, 'inst:approvals', 61),
  ('api_key.create', 'Issue an API key', 'Setup › Institution', true, true,
   'An API key gives a system access to the bank''s data; a second person always approves.',
   'inst:settings', 70)
ON CONFLICT (category) DO NOTHING;

UPDATE governance.four_eyes_catalog
   SET locked = false, locked_reason = NULL
 WHERE category = 'bid.submit';

-- 3. Per-bank locks ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS governance.four_eyes_bank_lock (
  institution_id  uuid NOT NULL REFERENCES institution.institution(id) ON DELETE CASCADE,
  category        text NOT NULL REFERENCES governance.four_eyes_catalog(category),
  reason          text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 3 AND 500),
  locked_at       timestamptz NOT NULL DEFAULT now(),
  maker_sub       uuid NOT NULL,
  checker_sub     uuid NOT NULL,
  command_id      uuid NOT NULL,
  CONSTRAINT four_eyes_bank_lock_pkey PRIMARY KEY (institution_id, category),
  CONSTRAINT four_eyes_bank_lock_two_people CHECK (maker_sub <> checker_sub)
);

CREATE INDEX IF NOT EXISTS idx_four_eyes_bank_lock_category
  ON governance.four_eyes_bank_lock (category);

COMMENT ON TABLE governance.four_eyes_bank_lock IS
  'Ficium staff lock a four-eyes control ON for one bank (db/109). Written only by the admin command channel (portal_service); banks read their own.';

ALTER TABLE governance.four_eyes_bank_lock ENABLE ROW LEVEL SECURITY;
ALTER TABLE governance.four_eyes_bank_lock FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS four_eyes_bank_lock_select_own ON governance.four_eyes_bank_lock;
CREATE POLICY four_eyes_bank_lock_select_own ON governance.four_eyes_bank_lock
  FOR SELECT TO authenticated
  USING (institution_id = institution.current_institution_id());

GRANT SELECT ON governance.four_eyes_bank_lock TO authenticated;
GRANT SELECT ON governance.four_eyes_bank_lock TO ci_readonly;
GRANT SELECT, INSERT, UPDATE, DELETE ON governance.four_eyes_bank_lock TO portal_service;

CREATE OR REPLACE FUNCTION governance.four_eyes_locked(p_institution uuid, p_category text)
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  select coalesce((select c.locked from governance.four_eyes_catalog c where c.category = p_category), false)
      or exists (select 1 from governance.four_eyes_bank_lock l
                  where l.institution_id = p_institution and l.category = p_category)
$function$;

CREATE OR REPLACE FUNCTION governance.four_eyes_lock_reason(p_institution uuid, p_category text)
 RETURNS text
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  select coalesce(
    (select c.locked_reason from governance.four_eyes_catalog c
      where c.category = p_category and c.locked),
    (select 'Locked on for your bank by Ficium: ' || l.reason from governance.four_eyes_bank_lock l
      where l.institution_id = p_institution and l.category = p_category))
$function$;

CREATE OR REPLACE FUNCTION governance.four_eyes_required(p_institution uuid, p_category text)
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  select coalesce(
    (select case when governance.four_eyes_locked(p_institution, c.category) then true
                 else coalesce(p.enabled, c.default_on) end
       from governance.four_eyes_catalog c
       left join governance.four_eyes_policy p
         on p.institution_id = p_institution and p.category = c.category
      where c.category = p_category),
    true)
$function$;

-- 4. Several controls in one request --------------------------------------------------
CREATE OR REPLACE FUNCTION governance.four_eyes_targets(p jsonb)
 RETURNS text[]
 LANGUAGE sql
 IMMUTABLE
 SET search_path TO ''
AS $function$
  select case
    when jsonb_typeof(p -> 'categories') = 'array'
      then array(select jsonb_array_elements_text(p -> 'categories'))
    when p ? 'category' then array[p ->> 'category']
    else '{}'::text[] end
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

CREATE OR REPLACE FUNCTION governance.enable_four_eyes(p_category text)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
declare v_ctx record;
begin
  select * into v_ctx from institution.current_member_ctx();
  if v_ctx.member_id is null or not v_ctx.is_admin then
    raise exception 'Only institution admins can change controls';
  end if;
  if not exists (select 1 from governance.four_eyes_catalog where category = p_category) then
    raise exception 'Unknown control %', p_category;
  end if;
  insert into governance.four_eyes_policy (institution_id, category, enabled, changed_by)
  values (v_ctx.institution_id, p_category, true, v_ctx.member_id)
  on conflict (institution_id, category) do update
    set enabled = true, changed_by = excluded.changed_by, changed_at = now(), via_action_id = null;
  -- A pending switch-off that names this control is withdrawn (all of it: the checker
  -- approves a request as a whole, never part of one).
  update governance.action set status = 'cancelled', updated_at = now()
   where institution_id = v_ctx.institution_id and category = 'four_eyes.disable'
     and status = 'pending' and p_category = any (governance.four_eyes_targets(payload));
  insert into audit.event (actor_id, actor_type, actor_role, institution_id, action,
    resource_type, outcome, metadata)
  values (auth.uid(), 'member', v_ctx.member_role, v_ctx.institution_id,
    'four_eyes.enabled', 'four_eyes_policy', 'success', jsonb_build_object('category', p_category));
end
$function$;

-- governance.execute: the four_eyes.disable branch loops over its targets.
DO $migration$
DECLARE
  def   text := pg_get_functiondef('governance.execute(uuid)'::regprocedure);
  head  text := E'  if a.category = ''four_eyes.disable'' then\n';
  tail  text := E'  elsif a.category = ''user.update'' then\n';
  s int; e int;
  branch text := $branch$  if a.category = 'four_eyes.disable' then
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

$branch$;
BEGIN
  IF position('four_eyes_targets(a.payload)' IN def) > 0 THEN RETURN; END IF;
  s := position(head IN def);
  e := position(tail IN def);
  IF s = 0 OR e = 0 OR e < s THEN
    RAISE EXCEPTION '109: four_eyes.disable branch not found in governance.execute';
  END IF;
  IF position('a.payload ->> ''category''' IN substr(def, s, e - s)) = 0 THEN
    RAISE EXCEPTION '109: four_eyes.disable branch is not the expected shape';
  END IF;
  EXECUTE substr(def, 1, s - 1) || branch || substr(def, e);
END
$migration$;

-- governance.describe_change: the checker sees one line per control.
DO $migration$
DECLARE
  def   text := pg_get_functiondef('governance.describe_change(text,uuid,jsonb)'::regprocedure);
  head  text := E'  when ''four_eyes.disable'' then\n';
  tail  text := E'  else\n    for k, v in select key';
  s int; e int;
  branch text := $branch$  when 'four_eyes.disable' then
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

$branch$;
BEGIN
  IF position('four_eyes_targets(p)' IN def) > 0 THEN RETURN; END IF;
  s := position(head IN def);
  e := position(tail IN def);
  IF s = 0 OR e = 0 OR e < s THEN
    RAISE EXCEPTION '109: four_eyes.disable branch not found in governance.describe_change';
  END IF;
  EXECUTE substr(def, 1, s - 1) || branch || substr(def, e);
END
$migration$;

-- Deal documents: verifying your own upload is allowed only with the control off.
DO $migration$
DECLARE
  def text := pg_get_functiondef(
    'marketplace.deal_document_act(uuid,uuid,text,uuid,text,text,text,text,bigint)'::regprocedure);
  old text := 'IF d.uploaded_by = p_actor THEN RAISE EXCEPTION ''DOC_FOUR_EYES''; END IF;';
  new text := 'IF d.uploaded_by = p_actor AND governance.four_eyes_required(d.institution_id, ''deal.document_verify'') THEN RAISE EXCEPTION ''DOC_FOUR_EYES''; END IF;';
BEGIN
  IF position(new IN def) > 0 THEN RETURN; END IF;
  IF position(old IN def) = 0 THEN
    RAISE EXCEPTION '109: four-eyes check not found in marketplace.deal_document_act';
  END IF;
  EXECUTE replace(def, old, new);
END
$migration$;

-- Autobid: the two "maker is not the checker" CHECK constraints become triggers that
-- read the bank's switch, so the rule stays in the database and follows the control.
CREATE OR REPLACE FUNCTION autobid.guard_four_eyes()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path TO ''
AS $function$
BEGIN
  IF TG_TABLE_NAME = 'rule_version' THEN
    IF NEW.approved_by IS NOT NULL AND NEW.approved_by = NEW.submitted_by
       AND governance.four_eyes_required(NEW.institution_id, 'autobid.rule_approve') THEN
      RAISE EXCEPTION 'Four eyes: someone else must approve this rule version'
        USING ERRCODE = 'check_violation';
    END IF;
  ELSIF NEW.decided_by IS NOT NULL AND NEW.decided_by = NEW.proposed_by
        AND NEW.status = 'approved'
        AND governance.four_eyes_required(NEW.institution_id, 'autobid.settings_change') THEN
    RAISE EXCEPTION 'Four eyes: someone else must approve this settings change'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$function$;

ALTER TABLE autobid.rule_version DROP CONSTRAINT IF EXISTS rule_version_check;
DROP TRIGGER IF EXISTS trg_rule_version_four_eyes ON autobid.rule_version;
CREATE TRIGGER trg_rule_version_four_eyes BEFORE INSERT OR UPDATE OF approved_by
  ON autobid.rule_version FOR EACH ROW EXECUTE FUNCTION autobid.guard_four_eyes();

ALTER TABLE autobid.config_change DROP CONSTRAINT IF EXISTS config_change_check;
DROP TRIGGER IF EXISTS trg_config_change_four_eyes ON autobid.config_change;
CREATE TRIGGER trg_config_change_four_eyes BEFORE INSERT OR UPDATE OF decided_by, status
  ON autobid.config_change FOR EACH ROW EXECUTE FUNCTION autobid.guard_four_eyes();

-- Self-test ---------------------------------------------------------------------
DO $$
BEGIN
  IF (SELECT count(*) FROM governance.four_eyes_catalog WHERE category IN (
        'autobid.rule_approve', 'autobid.settings_change', 'deal.stage_approve',
        'deal.document_verify', 'doc_template.publish', 'approval.template_activate',
        'api_key.create')) <> 7 THEN
    RAISE EXCEPTION '109 self-test: catalogue entries missing';
  END IF;
  IF (SELECT locked FROM governance.four_eyes_catalog WHERE category = 'bid.submit') THEN
    RAISE EXCEPTION '109 self-test: bid.submit still locked for every bank';
  END IF;
  IF governance.four_eyes_targets('{"categories":["a.b","c.d"]}') <> ARRAY['a.b','c.d']
     OR governance.four_eyes_targets('{"category":"a.b"}') <> ARRAY['a.b'] THEN
    RAISE EXCEPTION '109 self-test: four_eyes_targets';
  END IF;
  IF position('four_eyes_targets(a.payload)' IN pg_get_functiondef('governance.execute(uuid)'::regprocedure)) = 0
     OR position('four_eyes_targets(p)' IN pg_get_functiondef('governance.describe_change(text,uuid,jsonb)'::regprocedure)) = 0
     OR position('deal.document_verify' IN pg_get_functiondef(
          'marketplace.deal_document_act(uuid,uuid,text,uuid,text,text,text,text,bigint)'::regprocedure)) = 0 THEN
    RAISE EXCEPTION '109 self-test: a patched function is unchanged';
  END IF;
END $$;
