"""Schema lint: the house rules every table must follow, checked on a real database.

    PORTAL_DB_DSN=... python scripts/schema_lint.py            # check, exit 1 on any error
    PORTAL_DB_DSN=... python scripts/schema_lint.py --warnings # also list warnings

Run by CI on the scratch cell that schema-baseline.yml builds from db/, so a new
migration is checked before it reaches live. Read-only.

Errors (fail the build). Each one has caused or would cause a real defect:
  E1 primary key      every table has one.
  E2 references       every uuid *_id column is a declared FOREIGN KEY, or carries a
                      COMMENT saying what it points at and why it has none (db/077).
  E3 FK index         every foreign key has an index led by its first column
                      (otherwise a parent delete scans the child table).
  E4 RLS enabled      every table has row level security on.
  E5 RLS + GRANT      a table with a policy for `authenticated` also GRANTs that role
                      something. RLS alone grants nothing; this gap caused three
                      production incidents in 2026 (finance 403, doc-templates 500,
                      esign/entitlements/autobid).

Warnings (listed with --warnings; to become errors as later phases clear them):
  W1 FORCE RLS        the table owner is not exempt from its own policies.
  W2 table comment    every table says in one line what it holds.
  W3 deny-all         RLS on, zero policies: correct for service-only tables, but say
                      so in the table comment ("service-only").
"""
from __future__ import annotations

import argparse
import os
import sys

import psycopg2

# Schemas owned by Supabase / Postgres, not by Ficium.
SYSTEM_SCHEMAS = (
    "pg_catalog", "information_schema", "pg_toast", "auth", "storage", "realtime",
    "vault", "extensions", "graphql", "graphql_public", "pgbouncer", "pgsodium",
    "pgsodium_masks", "supabase_functions", "supabase_migrations", "cron", "net",
    "_realtime", "_analytics",
)

TABLES = """
    c.relkind in ('r','p') and not c.relispartition
    and n.nspname <> all(%(sys)s) and n.nspname not like 'pg\\_%%'
"""

ERRORS: dict[str, tuple[str, str]] = {
    "E1": ("no primary key", f"""
        select n.nspname||'.'||c.relname
        from pg_class c join pg_namespace n on n.oid=c.relnamespace
        where {TABLES}
          and not exists (select 1 from pg_index i
                          where i.indrelid=c.oid and i.indisprimary)
    """),
    "E2": ("uuid *_id with no foreign key and no comment saying why", f"""
        select n.nspname||'.'||c.relname||'.'||a.attname
        from pg_attribute a join pg_class c on c.oid=a.attrelid
        join pg_namespace n on n.oid=c.relnamespace
        where {TABLES} and a.attnum>0 and not a.attisdropped
          and a.atttypid='uuid'::regtype and a.attname ~ '_id$'
          and not exists (select 1 from pg_constraint k where k.conrelid=c.oid
                          and k.contype='f' and a.attnum=any(k.conkey))
          and col_description(c.oid, a.attnum) is null
    """),
    "E3": ("foreign key without an index led by its column", f"""
        select n.nspname||'.'||c.relname||' ('||k.conname||')'
        from pg_constraint k join pg_class c on c.oid=k.conrelid
        join pg_namespace n on n.oid=c.relnamespace
        where k.contype='f' and k.conparentid=0 and {TABLES}
          and not exists (select 1 from pg_index i
                          where i.indrelid=k.conrelid and i.indkey[0]=k.conkey[1])
    """),
    "E4": ("row level security is off", f"""
        select n.nspname||'.'||c.relname
        from pg_class c join pg_namespace n on n.oid=c.relnamespace
        where {TABLES} and not c.relrowsecurity
    """),
    "E5": ("policy for authenticated but no GRANT to authenticated", f"""
        select n.nspname||'.'||c.relname
        from pg_class c join pg_namespace n on n.oid=c.relnamespace
        where {TABLES}
          and exists (select 1 from pg_policy p where p.polrelid=c.oid
                      and (p.polroles @> array[0::oid]
                           or p.polroles @> array[(select oid from pg_roles
                                                   where rolname='authenticated')]))
          and exists (select 1 from pg_roles where rolname='authenticated')
          and not has_table_privilege('authenticated', c.oid, 'SELECT,INSERT,UPDATE,DELETE')
          and not has_any_column_privilege('authenticated', c.oid, 'SELECT,INSERT,UPDATE')
    """),
}

WARNINGS: dict[str, tuple[str, str]] = {
    "W1": ("RLS not forced (owner bypasses policies)", f"""
        select n.nspname||'.'||c.relname
        from pg_class c join pg_namespace n on n.oid=c.relnamespace
        where {TABLES} and c.relrowsecurity and not c.relforcerowsecurity
    """),
    "W2": ("no table comment", f"""
        select n.nspname||'.'||c.relname
        from pg_class c join pg_namespace n on n.oid=c.relnamespace
        where {TABLES} and obj_description(c.oid, 'pg_class') is null
    """),
    "W3": ("RLS on with zero policies, not marked service-only", f"""
        select n.nspname||'.'||c.relname
        from pg_class c join pg_namespace n on n.oid=c.relnamespace
        where {TABLES} and c.relrowsecurity
          and not exists (select 1 from pg_policy p where p.polrelid=c.oid)
          and coalesce(obj_description(c.oid, 'pg_class'), '') not ilike '%%service-only%%'
    """),
}


def run(dsn: str, show_warnings: bool) -> int:
    conn = psycopg2.connect(dsn)
    conn.set_session(readonly=True, autocommit=True)
    cur = conn.cursor()
    errors = 0
    for code, (label, sql) in ERRORS.items():
        cur.execute(sql, {"sys": list(SYSTEM_SCHEMAS)})
        rows = sorted(r[0] for r in cur.fetchall())
        errors += len(rows)
        for r in rows:
            print(f"::error title=schema-lint {code}::{label}: {r}")
        print(f"{code} {label}: {len(rows)}")
    for code, (label, sql) in WARNINGS.items():
        cur.execute(sql, {"sys": list(SYSTEM_SCHEMAS)})
        rows = sorted(r[0] for r in cur.fetchall())
        print(f"{code} {label}: {len(rows)} (warning)")
        if show_warnings:
            for r in rows:
                print(f"    {r}")
    conn.close()
    print("schema-lint: " + ("ok" if errors == 0 else f"{errors} error(s)"))
    return 1 if errors else 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--warnings", action="store_true", help="list every warning, not just counts")
    ap.add_argument(
        "--dsn-env", default="PORTAL_DB_DSN", help="environment variable holding the DSN"
    )
    args = ap.parse_args()
    dsn = os.environ.get(args.dsn_env)
    if not dsn:
        print(f"schema-lint: {args.dsn_env} is not set", file=sys.stderr)
        return 2
    return run(dsn, args.warnings)


if __name__ == "__main__":
    sys.exit(main())
