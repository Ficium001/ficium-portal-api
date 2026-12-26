# db/ — Portal DB migrations

These SQL files are applied to the **Portal (Institution) DB** (`egwobcajdlragubtkpqp`).

---

## ⚠️ Aug 3 2026 incident — read this first

Three of these files had been sitting in the repo, fully coded against by
both the backend and the frontend, **without ever being applied to the live
database**: `008_esign.sql`, `009_entitlements.sql`, `010_autobid.sql`. This
README's table below didn't list any of them, which is almost certainly why —
there was no checklist to catch the gap. Every endpoint in `esign.py`,
`entitlements.py`, and `autobid.py` (22 endpoints total) was failing with
"relation/schema does not exist" — a raw DB error with no `HTTPException`,
which (before the global exception handler was added) the browser showed only
as a CORS failure, hiding the real cause completely.

Found via a production screenshot of `/esign` failing, which prompted checking
every recently-added `db/*.sql` file against what's actually live. All three
are now applied, along with the `GRANT` statements each one omitted (RLS
policies alone don't grant access — see the doc-templates incident below).

**A new file is applied by merging it.** The delivery pipeline runs it on UAT just
before the code that needs it. Do not apply it by hand first: the runner stops when a
database holds a migration that `main` does not have.

## How migrations run now (Oct 19 2026)

`ops.schema_migration` (039) records every file in this folder with its
SHA-256. Use the runner, on Supabase or any plain Postgres:

```
PORTAL_DB_DSN=... python scripts/migrate.py --check   # what CI runs
PORTAL_DB_DSN=... python scripts/migrate.py --apply   # apply pending, in order
```

Rules: a file is immutable once applied (an edit fails `--check`; fix forward
with a new number). Each file and its ledger row run in one implicit
transaction, so a failed file leaves nothing behind. Never apply SQL to a live
database without a file here: several 2026 hotfixes exist only in Supabase's
own history (e.g. `fix_portal_notification_deal_links`,
`enable_rls_marketplace_sync_state`) and would be missing from a rebuild.
The table below is history; the ledger is the source of truth.

## One database per bank (Nov 20 2026)

The target architecture gives every bank its own cell: its own API
deployment and its own database (see `ficium-infra/docs/architecture/`).
The same runner migrates the whole fleet:

```
python scripts/migrate.py --cells cells.json --status --json   # where every cell is
python scripts/migrate.py --cells cells.json --check           # CI / daily: any drift fails
python scripts/migrate.py --cells cells.json --apply           # roll out, cell by cell
python scripts/migrate.py --cells cells.json --cell newbank --apply --fresh   # new, empty cell
```

`cells.json` lists cells in rollout order and names the environment variable
holding each DSN (from Doppler); a connection string in the file is rejected.
Put the internal test cell first so it takes every release before a bank
does. See `cells.example.json`.

A database belongs to its bank from the first time that bank's API starts on it (`CELL_BANK`, `ops.cell`, 132):
it then refuses to store any other. To hand one over, its owner deletes the `ops.cell` row by hand.

What `--apply` guarantees:

- **Every cell is checked before any is changed.** An unreachable cell, a file
  edited after it was applied, or a ledger row with no file stops the whole
  run with nothing changed anywhere.
- **One cell at a time, first failure stops the rollout.** The failed file is
  rolled back on that cell (file and ledger row are one transaction); later
  cells are not started. Fix forward with a new file and run again.
- **One runner per database.** Each cell is migrated under an advisory lock;
  a second runner stops instead of racing. Use a session-mode connection
  (direct, or Supabase session pooler on 5432), not the transaction pooler.
- **No accidental first runs.** A database without a ledger is migrated only
  with `--cell NAME --fresh`, and only if it holds no Ficium schema. A live
  database without a ledger must be baselined first (`--baseline`, one cell).
- `--baseline` runs on exactly one cell.

Tests: `tests/test_migrate.py`, against real Postgres 17 in CI
(`MIGRATE_TEST_PG`); in CI a missing variable fails the job rather than
skipping.

### Building a new cell: `db/baseline/`

Replaying history cannot build a new database: tried on Nov 20 2026, 23 of 34
files in `ficium-portal/supabase/migrations` fail on an empty Postgres
(`institution` is used before any file creates it: it was created outside
these files), and most of `db/` fails behind them. So new cells start from a
**schema-only snapshot of the live Portal DB** instead:

| File | What |
|---|---|
| `baseline/schema.sql` | `pg_dump --schema-only --no-owner` of the Ficium schemas (`admin`, `audit`, `auth_portal`, `autobid`, `billing`, `catalog`, `entitlements`, `governance`, `identity`, `institution`, `integration`, `marketplace`, `ops`, `portal_admin`, `public`). No rows from any table, so no bank or borrower data. Generated, never edited |
| `baseline/roles.txt` | Roles the snapshot grants to; created `NOLOGIN` on a new cell |
| `baseline/BASELINE` | `through` (last file the snapshot includes), when it was taken, and the snapshot's SHA-256 (a hand edit is refused) |

`migrate.py --fresh` builds a cell from it in **one transaction**: the roles,
a small compatibility layer for plain Postgres (`extensions` schema with
`pgcrypto`/`uuid-ossp`, the `auth.uid()`/`jwt()`/`role()` helpers from
`000_auth_shim.sql`, an `auth.users` stub for the legacy `identity` keys), the
snapshot, the ledger, and a `baseline` ledger row for every file up to
`through`. Later files then apply normally.

**Proof, every day and on every PR touching `db/`** (`.github/workflows/schema-baseline.yml`):
dump live; build a scratch cell on Postgres 17 from the snapshot plus `db/`
files up to the live ledger point; dump it; the two dumps must be identical.
A change made on live without a `db/` file fails this. Then the files live has
not run yet are applied to the scratch cell, so a file that cannot build a new
cell fails before it ships.

First snapshot: taken Nov 20 2026 through `063_four_eyes_show_the_change.sql`
(14,821 lines; no `INSERT`/`COPY`, no e-mail addresses, URLs or real ids).
A cell built from it matched live line for line, and `064_api_traffic.sql`
(merged Nov 17, **not yet applied on live**) then applied cleanly.

**To regenerate** (after a hand fix on live, or to move `through` forward):
push any change on a branch named `schema-baseline/...` and open a PR. The
workflow takes the snapshot from live, verifies it as above, and commits it to
the branch.

Normalised out of the dump: `\restrict` lines and version comments (change
every run) and Supabase's `ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin`
platform defaults (meaningless in a cell, and only a superuser may set them).

Still Supabase-shaped inside the snapshot, to retire over time:
- `identity.*` (legacy) keys reference `auth.users`; the compat stub keeps them valid.
- One `pg_cron` job (`governance-expire-stale-actions`, every 5 min) lives in
  `cron.job`, outside the snapshot: a cell needs a worker for it.
- `institution._call_provision_user` calls `extensions.http_post`, but the
  `http` extension is not installed on live, so the function cannot run.
  It is dead code; `045` only looked for `pg_net` calls.

## References (Dec 2026, db/077)

Every reference between two rows is one of two kinds, and you can tell which
by looking at the schema alone:

| Points at | How it is stored | Example |
|---|---|---|
| A row in **this** database | Declared `FOREIGN KEY`, `ON DELETE` written out, an index led by the column (`<table>_<col>_fk_idx`) | `loan_booking.institution_id -> institution.institution` |
| Something **outside** this database | Plain `uuid`, no foreign key, and a `COMMENT ON COLUMN` saying what it is and why | identity subjects (`actor_id`, `committee_member.member_id`), borrower ids (`consumer_id`), `integration.*` contract ids |

Delete rules: `institution_id` is always `RESTRICT` (a bank is offboarded by
deleting its cell, never row by row); provenance and evidence (API key on a
booking, rule version on an autobid decision, e-sign envelope) are
`RESTRICT`; a row that only exists for its parent (an autobid claim) is
`CASCADE`. Append-only ledgers and audit logs keep their subject as a plain
uuid so they outlive it.

A new `*_id uuid` column needs one of the two in the same migration. To list
any that slipped through:

```sql
select n.nspname, c.relname, a.attname
from pg_attribute a join pg_class c on c.oid = a.attrelid
join pg_namespace n on n.oid = c.relnamespace
where c.relkind in ('r','p') and not c.relispartition and a.attnum > 0
  and not a.attisdropped and a.atttypid = 'uuid'::regtype and a.attname ~ '_id$'
  and n.nspname not in ('pg_catalog','information_schema','auth','storage')
  and not exists (select 1 from pg_constraint k where k.conrelid = c.oid
                  and k.contype = 'f' and a.attnum = any(k.conkey))
  and col_description(c.oid, a.attnum) is null;
```

## Adding a table (Dec 2026)

1. Copy `db/templates/new_table.sql` to the next free `NNN_<what>.sql` and fill it in.
   It already has the house rules: uuid primary key, `institution_id` with
   `ON DELETE RESTRICT`, an index per foreign key, RLS enabled **and forced**, a
   tenant policy, the matching `GRANT`, a table comment, and the shared
   `public.set_updated_at()` trigger.
2. A reference to a row in this database is a foreign key; anything else is a
   plain uuid with a `COMMENT ON COLUMN` (see "References" above).
3. Run it on a local cell: `migrate.py --cell local --apply --fresh`, then
   `PORTAL_DB_DSN=... python scripts/schema_lint.py --warnings`.
4. CI (`schema-baseline.yml`) builds a cell from every file in `db/` and runs the
   same lint. Errors fail the PR: no primary key (E1), undeclared reference (E2),
   unindexed foreign key (E3), RLS off (E4), policy without a GRANT (E5).
5. Apply to live with `migrate.py --apply`, in the same change (see the incident
   at the top of this file).

## Files

| File | Purpose | Must run on Supabase? | Live as of Aug 3 2026? |
|---|---|---|---|
| `000_auth_shim.sql` | Recreates `auth.uid()`, `auth.jwt()`, `auth.role()` and the `authenticated`/`anon` roles for non-Supabase Postgres | No — skip on Supabase | n/a |
| `001_workflow.sql` | Workflow/maker-checker helper definitions | Yes | ✅ |
| `003_expiry_notify.sql` | Updates `marketplace.close_expired_windows()` to fire `request-expired` pg_net call on expiry | Yes | ✅ |
| `004_accept_bid_reveal.sql` | Updates `marketplace.accept_bid()` to include `rate`, `rate_type`, `amount_offered`, `term_months` in return payload | Yes | ✅ |
| `005_api_keys_risk_tier.sql` | API key risk tier column + helper | Yes | ✅ |
| `005_execute_action_benefit.sql` | `_execute_action()` benefit-category handling | Yes | ✅ |
| `006_pipeline_rls.sql` | RLS + FORCE on pipeline template/stage/instance tables | Yes | ✅ |
| `007_approval_engine.sql` | Approval chains: committees, templates, DoA rules, instances, delegation | Yes | ✅ |
| `008_esign.sql` | E-signature: envelopes, signers, hash-chained event log | Yes | ✅ (applied Aug 3 2026 — was missing) |
| `009_doc_templates.sql` | Document template designer: templates, versions, generations | Yes | ✅ (tables existed; the `authenticated` GRANTs were missing — fixed separately Aug 3 2026) |
| `009_entitlements.sql` | Module entitlement & metered-usage layer (`entitlements` schema) | Yes | ✅ (applied Aug 3 2026 — was missing) |
| `010_autobid.sql` | Auto-bid rules engine (`autobid` schema) | Yes | ✅ (applied Aug 3 2026 — was missing) |
| `011_integration.sql` | Integration contract v1: `integration` schema — outbox, inbox, delivery state. No client-role access; portal-api (as `postgres`) only | Yes | ✅ (applied Oct 1 2026 with smoke test; anon/authenticated/service_role verified to have no access) |
| `012_security_lockdown_exposed_functions.sql` | Revokes anonymous (and unneeded signed-in) EXECUTE on 53 SECURITY DEFINER functions in the exposed schemas; aborts unless exact counts match | Yes | ✅ (applied Oct 2 2026; 93/93 tables still readable; get_admin_metrics 200 → 401 over HTTPS) |
| `013_member_login_sync_and_anon_table_lockdown.sql` | Trigger: member.active → auth_users.is_active (deactivation really blocks login); removes all `anon` grants on `auth_portal` tables + 2 public tables | Yes | ✅ (applied Oct 2 2026; real-path trigger test passed; 92/92 tables still readable; anon probes 200 → 401) |
| `014_member_login_sync_email.sql` | Trigger also mirrors member.email → auth_users.email (unique-violation → HTTP 409); lets portal-api stop writing auth_portal from tenant sessions | Yes | ✅ (applied Oct 2 2026; real-path trigger test + provisioning SQL verified on live schema, rolled back) |
| `015_auth_portal_authenticated_least_privilege.sql` | `authenticated` loses all write grants on `auth_portal`; keeps only `auth_users(id, is_active)` for the member-list join | Yes | ✅ (applied Oct 2 2026 after the portal-api fix deployed; denials + join verified) |
| `016_drop_employer_from_marketplace_request.sql` | Scrubs `metadata.employer` (12 rows) and adds a guard trigger so it can never be stored again | Yes | ✅ (applied Oct 2 2026; history fingerprint unchanged) |
| `017_integration_request_shadow_and_ordered_claim.sql` | Ordered per-aggregate delivery fix; `integration.request_shadow` + parity views (step 3, shadow mode, nothing live reads it) | Yes | ✅ (applied Oct 2 2026; replayed the 13 live requests: 12 match, 1 real drift found) |
| `018_integration_bid_publisher.sql` | Step 4 stage A: bid payload builder (== today's readback), catalog -> borrower product mapping, coalescing publisher, backfill. No trigger attached | Yes | ✅ (applied Oct 3 2026; payload == readback 2/2; contract-valid) |
| `019_integration_bid_publisher_triggers.sql` | Step 4 stage B: deferred triggers on bid / bid_benefit / bid_allocation + backfill (bid events start, shadow mode) | Yes | ✅ (applied Oct 3 2026 after both sides deployed; 2/2 delivered and identical on the borrower side) |
| `020_integration_acceptance_log.sql` | Step 5: idempotency log for the acceptance call (endpoint OFF by default) | Yes | ✅ (applied Oct 3 2026) |
| `021_ingest_app_request_drop_employer_allowlist.sql` | Removes the dead `employer` entry from `ingest_app_request()`'s Phase 1 allowlist (016's trigger already strips it) | Yes | ✅ (applied Oct 5 2026) |
| `022_schema_cleanup_step1.sql` | Retires `workflow` + `bid_notify` (renamed `_retired_*_20261006`, hard-drop ≥ 2026-11-06), folds `app` into `institution`. Rollback: `rollback/022_rollback.sql` | Yes | ✅ (applied Oct 6 2026) |
| `023_sync_loop_fix_ingest_app_request.sql` | Fixes the request-sync write loop: `closed`→`expired`, upsert on `id`, window-repair, skip no-op rewrites, allocations only when changed. Rollback: `rollback/023_rollback.sql` | Yes | ✅ (applied Oct 6 2026) |
| `024_admin_consolidation_phase1.sql` | Phase 1 of retiring `admin`/`identity`: portal_admin self-contained, policies + institution functions repointed, `commission_event` moved, staff group back-fill. Self-verifying. Rollback: `rollback/024_rollback.sql` | Yes | ✅ (applied Oct 6 2026) |
| `025_deal_booking.sql` | Booking hand-off: `marketplace.loan_booking` (tenant read-only via RLS + GRANT SELECT), `record_loan_booking()` (all rules + commission event; not executable by anon/authenticated), `deal_booked` notification kind, `inst:booking` granted to every group holding `inst:pipeline`. Dry-run verified in a rolled-back transaction (11 rule checks) | Yes | ✅ (applied Oct 16 2026) |
| `026_facility_approval.sql` | Credit approval of facilities: `facility` approval entity, `pipeline_stage_def.approval_route`, stage→approval link, trigger driving the deal from the engine outcome (approve→next stage, reject→declined, escalate→re-route, expire/withdraw→resubmit), `close_deal()` (decline/withdraw with reason), fixes `approvals_is_eligible()` (read non-existent `institution.user_role`), default "Credit approval" template + catch-all facility DoA rule per institution with a `board_approval` stage. Dry-run verified in a rolled-back transaction (approve, maker recusal, reject w/o comment, reject→declined, withdraw→active, close during approval, re-close, cross-institution) | Yes | ✅ (applied Oct 17 2026) |
| `027_document_checklist.sql` | Document checklist: `institution.doc_requirement` (per workflow, per stage, provided by, mandatory), `marketplace.deal_document` + `deal_document_event` (status required→received→verified / rejected / waived, full history), `ensure_deal_documents()`, `deal_document_act()` (four eyes on verify, notes on reject/waive, closed deals frozen, verified files not replaceable), `stage_documents_outstanding()` (stage gate). Starter checklist on `credit_docs` / lending `legal_review` stages. Tenant read-only + GRANT SELECT; functions not executable by anon/authenticated. Dry-run verified (13 checks) | Yes | ✅ (applied Oct 17 2026) |
| `028_structured_benefits.sql` | Benefits get a priced value (`value_amount` + `value_unit` pct_pa/pct/mur; CHECK uses IS NOT NULL so a NULL unit can't slip through), copied into `bid_benefit` snapshots; `_execute_action` edited in place (asserted regex edits): duplicate `bid_benefit` insert in `bid.submit` removed (trigger is the single snapshot path), `benefit.create/update` carry the value; validity-order and title-length CHECKs (NOT VALID). Dry-run verified | Yes | ✅ (applied Oct 17 2026) |
| `038_registration_and_admin_lockdown.sql` | **Critical security fix.** Self-registered users could insert themselves as active platform super_admin, as admin member of any institution, or create a pre-approved institution; also WORM audit-log forging and cross-tenant doc/notification updates. Locks registration to an unapproved institution + its first primary admin, removes client writes to `portal_admin.admin_users`/`admin_audit_log`, revokes stray `anon` grants. Self-verifying (replays every attack + the real registration path) | Yes | ✅ (applied Oct 19 2026; attacks re-run independently afterwards, all blocked) |
| `039_migration_ledger.sql` | `ops.schema_migration` ledger + `scripts/migrate.py` runner; CI `--check` gate. Portable (Supabase roles handled conditionally; RLS not forced so a non-BYPASSRLS owner can migrate). 000 recorded as skipped, 001–038 as baseline | Yes | ✅ (applied Oct 19 2026; live ledger verified against all 41 repo hashes) |
| `040_four_eyes_switch.sql` | Four-eyes switch per action per institution (Setup › Controls): `governance.four_eyes_catalog` (locked/default), `four_eyes_policy`, `governance.submit` choke point (off → executes as `control='single'`, audited, maker module checked), switch-off is a locked four-eyes action, switch-on immediate. Executor for `user.update/deactivate/reactivate` (previously unapprovable). Closes direct bid inserts and forged `governance.action` inserts/approvals. Self-verifying (12 checks on live MCB users, rolled back) | Yes | ✅ (applied Oct 19 2026) |
| `041_member_changes_only_through_four_eyes.sql` | Primary admin cannot be edited/deactivated (trigger on `governance.action`); bank users lose direct UPDATE/DELETE on `institution.member`. Self-verifying | Yes | ✅ (applied Oct 19 2026) |
| `042_benefits_through_four_eyes.sql` | Every benefit change goes through `governance.submit` (ordinary benefits and deactivations were direct writes); executor handles benefits itself (legacy one forced `is_guaranteed = true`); direct INSERT/UPDATE on `institution.benefit` revoked. Self-verifying | Yes | ✅ (applied Oct 19 2026) |
| `043_password_reset_four_eyes.sql` | `user.reset_password` is a locked four-eyes action (was one admin, who saw the password). Temp passwords (reset and new user) are released once, only to the approving checker: `governance.action.credential_released_at` claimed in the same transaction as the hash write. Primary admin excluded. Self-verifying | Yes | ✅ (applied Oct 19 2026) |
| `044_controls_approved_by_admins_only.sql` | Approving a `four_eyes.*` action requires an institution admin (040 allowed any non-maker). Verification SKIPPED at apply: every active MCB member is an admin, so the non-admin path is untested on live data until a non-admin test user exists | Yes | ✅ (applied Oct 19 2026, verification skipped) |
| `045_drop_retired_bid_notify.sql` | Drops `_retired_bid_notify_20261006` (pre-contract notifier, incl. an outbound HTTP function; no dependents). Verifies no Portal DB function makes outbound HTTP calls. `_retired_workflow_20261006` deliberately left: has tables, external deps and a trigger | Yes | ✅ (applied Oct 19 2026) |
| `046_accept_bid_guarded.sql` | **Data-protection fix found by the suite's first real run.** `accept_bid` did not lock or check the request: a second acceptance naming a different bid flipped the winner while the borrower's PII stayed with the first bank. Now: row lock, same-bid repeat is idempotent, different bid refused, only `bidding` requests and live bids accepted. Self-verifying | Yes | ✅ (applied Oct 21 2026) |
| `047_actor_refs_to_ficium_auth.sql` | Repoints `bid_event.actor_id`, `institution.suspended_by/compliance_reviewed_by`, `kyb_document.reviewed_by` from `auth.users` to `auth_portal.auth_users` (one identity system). All empty when written | Yes | ✅ (applied Oct 23 2026) |
| `048_z4_lockdown.sql` | Z4 lock-down: drops browser self-registration policies/helpers (038) and removes every `anon` grant on Ficium schemas; plus dashboard steps (disable sign-up, expose `auth_portal` only, network restrictions, delete retired edge function) | Yes | ✅ (applied Oct 23 2026, after Z4 shipped) |
| `049_revoke_unneeded_table_privileges.sql` | Revokes TRUNCATE / TRIGGER / REFERENCES / MAINTAIN from `anon` and `authenticated` on every `public` object (Supabase defaults; TRUNCATE bypasses RLS) and from the default privileges for new tables. Mirrors the App DB migration | Yes | ✅ (applied Nov 12 2026) |
| `049_onboarding_and_compliance_rule.sql` | Creates the never-existing onboarding prefs table (`institution.onboarding_pref`); one rule for required documents (`institution.required_doc_types`) used by the compliance view (which ignored `applies_to`, so nobody could ever be compliant); `applies_to` in the `institution_type` vocabulary. Regulator mapping confirmed by KJ | Yes | ✅ (applied Oct 23 2026) |
| `050_no_compliance_no_bids.sql` | Bank-grade gate: one BEFORE INSERT guard on `marketplace.bid` refuses bids unless `institution.compliance.can_bid` (covers four-eyes, autobid, API and any future path) | Yes | ✅ (applied Oct 23 2026) |
| `051_compliance_waiver.sql` | Per-institution, time-limited (max 180 days) waiver of the document gate; Ficium admins only, reason required, audited by the API. `can_bid` = approved and (documents complete or active waiver); approval/suspension never waivable | Yes | ✅ (applied Oct 23 2026) |
| `052_leasing_maps_to_vehicle_loan.sql` | Borrower-app Vehicle Loan is app type `leasing`, which fell through to `personal_loan` in `catalog.product_id_for_app_type()`. Adds `leasing → vehicle_loan`; self-verifying (aborts if any of 19 other mappings moves). Existing mis-filed request left as is | Yes | ✅ (applied Oct 24 2026) |
| `053_revoke_anon_definer_functions.sql` | Security audit: removes anon/PUBLIC EXECUTE from all 16 SECURITY DEFINER functions anon could call (accept_bid, advance_pipeline_stage, relist_request, ...); authenticated/service_role unchanged (self-verified). Guarded by test_no_definer_function_executable_by_anon | Yes | ✅ (applied Oct 24 2026) |
| `054_expire_stale_approvals.sql` | Expired approvals: sweep writes audit rows, partial index, pg_cron every 5 min (pg_cron installed on Portal DB), backfills rows stuck `pending` past `expires_at`. Reads also derive the expired state in SQL, so they never depend on the sweep | Yes | ✅ (applied Oct 27 2026) |
| `055_admin_command_channel.sql` | Admin site -> portal-api over HTTPS only: append-only `integration.admin_command_log` (idempotency by command_id, maker/checker), `institution.doc.reviewed_by_staff` (reviewer as ficium-auth user). No new DB login for the admin site | Yes | ✅ (applied Oct 27 2026) |
| `056_deal_always_created.sql` | An accepted bid always has a deal: accept_bid() no longer swallows deal-creation errors (the acceptance rolls back instead), one template resolver (`deal_template_for`, empty templates don't count), first ACTIVE stage activated, BEFORE INSERT guard on `marketplace.bid` refuses bids a licensed bank couldn't turn into a deal, repeat acceptance returns the existing deal id | Yes | ✅ (applied Oct 31 2026) |
| `057_revoke_deal_guard_execute.sql` | Revoke EXECUTE on 056's `guard_bid_deal_template()` from public/anon/authenticated (053 rule, caught by CI) | Yes | ✅ (applied Oct 31 2026) |
| `058_commission_schedule.sql` | Configurable commission: `billing.commission_rule` (scope bank/product/both/default, rate, effective date, never edited, a new rule closes the open one), `commission_for()` resolver (most specific wins), set/end functions used only by the admin channel (four-eyes), default seeded at the old 0.5%, `record_loan_booking()` charges the rule in force on the booking date and stores `rule_id` | Yes | ✅ (applied Nov 1 2026) |
| `059_expire_bids_on_request_end.sql` | Reconcile R7: when a request ends without acceptance (expired/cancelled/withdrawn, from either the portal sweep or the App sync), its unresolved bids expire, which sends `bid.withdrawn` through the contract. `closed` stays live (borrower still choosing). Backfills the 2 stranded bids; self-verifies; EXECUTE revoked (053 rule) | Yes | ✅ (applied Nov 5 2026) |
| `060_institution_access_request.sql` | `institution.access_request`: an institution APPLIES (record only, email-confirmed); staff review on the admin site; two admins provision it after the contract (`institution.provision`). No API-role privileges | Yes | ✅ (applied Nov 13 2026) |
| `061_bid_withdraw_guard.sql` | A bid can only be withdrawn while unresolved (draft/submitted/under_review): table trigger, so an approval of `bid.withdraw` fails cleanly if the borrower accepted meanwhile. Reason capped at 500 chars. Reached by `POST /marketplace/bids/{id}/withdraw` (governance, four-eyes switchable). | Yes |
| `062_security_advisor_hardening.sql` | Fixed `search_path` on the 32 functions the Supabase advisor flagged (incl. definer functions `institution._execute_action`, `submit_for_approval`, `audit.log`, the dual-control functions); `bid_benefit` insert policy limited to the owner role. | Yes |
| `063_four_eyes_show_the_change.sql` | Four-eyes requests carry a readable before → after table frozen at submission (`governance.describe_change`, column `change`, plus `payload_before`/`resource_label`); `approve_action` refuses when the record changed since the request (`CHANGED_SINCE_REQUEST`). Pending requests backfilled. | Yes |
| `064_api_traffic.sql` | API traffic for the admin site: `integration.api_channel_policy` (pause state per channel, versioned, written only by the admin command channel), `api_traffic_hour` (per channel per hour: outcome counts + 8 latency buckets, 35-day retention), `api_channel_status` (last ok / last scrubbed error). RLS on, nothing granted to API roles. Plus `integration.defer()` (a peer that answers 503 `channel_paused` is held, not failed, so a long pause cannot dead-letter events). Written by `app/core/api_traffic.py` | Yes |
| `065_approvals_route_requires_an_approver.sql` | `approvals_route` refuses (`APPROVALS_NO_APPROVER`, 409 with the step, role and numbers) to start an approval when any step has fewer eligible approvers other than the submitter than the step needs (single/checklist/external hold 1, dual 2, committee by its quorum). Before, such a step sat active forever with nobody able to act. Same transaction, nothing created. Exercised on live Nov 20 2026 in a rolled-back transaction (8 cases) | Yes |
| `066_least_privilege_cleanup.sql` | From the Nov 24 2026 database audit: RLS enabled on `integration.admin_command_log` (was off; only postgres had grants); dead `authenticated` grants on `_retired_workflow_20261006` revoked; `authenticated` USAGE on `auth_portal` revoked (no table grants, tenant sessions never read it). No behaviour change for any API path | Yes |
| `067_drop_cleared_backup_schema.sql` | Drops `_cleared_20261112`, the pre-reset copy of test data from Nov 12 2026 (20 tables incl. password hashes in an `auth_portal.auth_users` copy). Nothing referenced it; not part of the baseline. Approved by KJ, Nov 24 2026 | Yes |
| `068_drop_retired_schemas.sql` | Drops `_retired_workflow_20261006` (old workflow, superseded by `institution.pipeline_*`) and `_rollback` (snapshot used by `rollback/022`–`024`, which can no longer run). Nothing referenced either; neither is in the baseline. Approved by KJ, Nov 24 2026 | Yes |
| `069_fk_indexes_and_policy_initplan.sql` | Index for every foreign key that had none (74) and policies call `auth.uid()`/`jwt()`/`role()` through `(select …)` (19), evaluated once per query. Self-checking block: fails and rolls back if anything is left; no-op on an already-fixed cell. Dry-run on live (rolled back), then applied Nov 24 2026 | Yes |
| `070_policy_roles_and_claims_initplan.sql` | Drops duplicate `institution.group` policy `group_select`; 5 policies read the JWT claims through `(select current_setting(...))`; 47 tenant-scoped `public`-role policies now `TO authenticated`. No change in access. Dry-run on live, then applied Nov 24 2026 | Yes |
| `071_institution_docs_bucket_limits.sql` | `institution-docs` bucket: 20 MB limit (same as `deal_documents.MAX_BYTES`) and only PDF, JPEG, PNG, HEIC, WebP, .docx, .xlsx (same as `ALLOWED_MIME`). Applied Nov 24 2026 | Yes |
| `072_fee_models.sql` | Commission becomes a fee model per rule: `basis` booked_amount / annualised (first amount + monthly x months, for regular plans) / amount_x_term (per year of term, for deposits) / tiered (marginal or whole bands) / flat, with floor, cap and clawback (0-36 months, full or pro rata). One calculation, `billing.compute_fee()`, used by the booking and the admin preview; the working is stored on `commission_event.calc` (`commission_amt` is now the stored fee, not a generated column). Bookings take `monthly_amount` / `term_months`; `booking_fee_inputs()` says which a deal needs (no rates). `record_booking_closure()` records the account ending and writes an append-only clawback credit (`billing.commission_adjustment`) inside the window. Every rule checked by `rule_shape_error()` (also a table CHECK). Backwards compatible: new arguments have defaults; the live 0.5% default is unchanged. Self-verifying | Yes | |
| `073_retire_supabase_auth_identity_admin.sql` | Drops the `on_auth_user_created` trigger, the `identity` and `admin` schemas (earlier admin identity models, unused), and deletes the 3 Supabase Auth test users from Jun 2026. `portal_admin` stays the bank-side model; logins are ficium-auth. Approved by KJ, applied Nov 25 2026 | Yes |
| `074_compliance_view_own_institution.sql` | `institution.compliance` filters itself: a bank session sees only the row for the `institution_id` in its claims (was: every bank). `postgres`/service sessions (bid guard, admin endpoints) still see all. `security_barrier`; write grants removed. Audit 2026-11-24; applied Nov 25 2026 | Yes |
| `075_partitions_and_duplicate_indexes.sql` | Monthly partitions of `entitlements.usage_event` and `autobid.execution` can never be missing: DEFAULT partition on each, current + 2 months created now and daily by pg_cron (`ensure-monthly-partitions`, 00:10 UTC). RLS forced on every partition; the four `ensure_*` helpers are service_role only. 11 duplicate indexes dropped (auth_portal's 4 in ficium-auth 003). Date-named partitions are left out of the baseline dumps. Audit 2026-11-26; applied Nov 26 2026 | Yes |
| `076_autobid_engine.sql` | Autobid engine: per-bank `autobid.institution_config` (decision mode rules / external / rules_then_external, approval mode queue_for_approval / pre_approved, engine address + signing secret, daily caps, products), four-eyes `autobid.config_change`, `autobid.claim` (one evaluation per bank and request), execution outcomes extended and rule columns nullable, `bid.submitted_via` accepts `autobid`, `autobid.queue_bid()` (service_role only), `inst:autobid` for institution_admin. Additive | Yes |

The `005_*` pair and the `009_*` pair share a numeric prefix because they
landed independently rather than by strict sequence — treat the prefix as a
rough chronological hint, not a strict order dependency, and check each
file's own header comment for what it actually requires.

---

## Load order (non-Supabase / on-prem)

One command, on an empty Postgres 17+:

```
PORTAL_DB_DSN=... python scripts/migrate.py --apply --fresh
```

It builds from `db/baseline/` (see above), then applies every later file.
The previous instructions (`000_auth_shim.sql`, then
`ficium-portal/supabase/migrations/`, then this folder) do not work: those
files cannot rebuild the schema (tested Nov 20 2026).

---

## The recurring gap: RLS without a GRANT

Every one of the three files fixed on Aug 3 2026 enabled RLS and wrote
policies, but **none of them included a `GRANT` statement** for the
`authenticated` role. RLS policies only get evaluated after the base
table-level privilege check passes — `ENABLE ROW LEVEL SECURITY` with no
`GRANT` is not "more secure," it's just broken for every legitimate caller
too. This has now caused three separate incidents (`finance` schema, 
`institution.doc_template`, and all three files above). **Every new migration
that adds a table needs an explicit `GRANT` line for whichever role actually
queries it (`authenticated` via `tenant_conn()`, or none at all if every
access goes through a `SECURITY DEFINER` function) — do not assume RLS alone
is sufficient.**

---

## How tenant isolation works at runtime

Per request, `app/core/db.py` `tenant_session()` runs:

```sql
SELECT set_config('request.jwt.claims', '<verified JWT claims JSON>', true);
```

Every subsequent query in that transaction resolves `auth.uid()` from the GUC — the same mechanism PostgREST uses. RLS policies are the enforcement point; the API holds no tenant-filtering logic of its own.

