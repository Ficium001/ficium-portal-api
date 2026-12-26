# The Portal DB

This service owns it. Every change is a numbered file in `db/`, applied by `scripts/migrate.py` and recorded in the
database itself (`ops.schema_migration`). `db/README.md` has the rules and the commands; `ficium-docs` describes every
table and column.

- **A new, empty database:** `PORTAL_DB_DSN=... python scripts/migrate.py --apply --fresh`. Any Postgres 17 will do.
  CI does it on every pull request.
- **One bank, one database** (ficium-infra ADR 0001): the same files build a bank's own.
- **Who sees what** is decided by the database. For a person, `tenant_session()` (`app/core/db.py`) states who they are
  and gives up its own rights, and row rules do the rest. A bank system's calls name the bank in each query. See
  `SECURITY.md`.
