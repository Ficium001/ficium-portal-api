"""One bank per copy of this API (ficium-infra ADR 0001): its own deployment, its own database.

CELL_BANK names the bank this copy serves, by its address part (institution.portal_slug). Whatever
a request then says, it reaches nothing of another bank:

  database   belongs to this bank (db/132): it refuses a second one, and the API does not start on
             the database of somebody else.
  people     only this bank's own sign-in counts, whichever address the request came from (deps.py).
  systems    an API key is a row of that database, so another bank's key is unknown here.
  Ficium     no other bank can be set up here (api/internal_admin.py), and applications from banks
             are not taken: they are not this bank's to hold.

The borrower side delivers to each copy with that copy's own keys, and tells it what happens at
other banks when it must know (a request is settled, db/137). How: ficium-infra ADR 0012. Tried with
every process real: tests/test_two_banks.py.

Empty, as until now: the banks share this copy, kept apart by row level security.
"""

from __future__ import annotations

import structlog
from fastapi import HTTPException
from sqlalchemy import text

from .config import settings
from .db import service_session
from .realms import realm_for_slug

log = structlog.get_logger()


def realm() -> str | None:
    """The only realm whose sign-ins count here. None: every bank's own."""
    return realm_for_slug(settings.cell_bank) if settings.cell_bank else None


def serves(slug: str) -> bool:
    return settings.cell_bank in ("", slug)


def shared_only() -> None:
    """Dependency for routes that belong to no bank."""
    if settings.cell_bank:
        raise HTTPException(status_code=404, detail="Not found.")


def claim_database() -> None:
    """At start. An empty database becomes this bank's; anybody else's stops the start."""
    bank = settings.cell_bank
    if not bank:
        return
    with service_session() as s:
        # Nobody adds a bank between looking and claiming.
        s.execute(text("LOCK TABLE institution.institution IN SHARE ROW EXCLUSIVE MODE"))
        s.execute(text("""
            INSERT INTO ops.cell (bank)
            SELECT :b WHERE NOT EXISTS (SELECT 1 FROM institution.institution
                                         WHERE portal_slug IS DISTINCT FROM :b)
            ON CONFLICT (one) DO NOTHING
        """), {"b": bank})
        owner = s.execute(text("SELECT bank FROM ops.cell")).scalar()
    if owner != bank:
        whose = f"belongs to {owner}" if owner else "holds other banks"
        raise RuntimeError(f"This API serves {bank} (CELL_BANK), but its database {whose}.")
    log.info("cell_ready", bank=bank)
