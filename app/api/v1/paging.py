"""Reading a long list, page by page, without missing or repeating anything.

Each page ends with `next_cursor`: where the next one starts. It names the last row read, not a
number of rows to skip, so rows that come or go meanwhile move nothing. Newest first, or with
`updated_since` the oldest change first: what changes while a bank reads comes again at the end.
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Query
from fastapi.exceptions import RequestValidationError
from pydantic import AwareDatetime


@dataclass(frozen=True)
class Page:
    limit: int
    since: dt.datetime | None
    after: tuple[dt.datetime, uuid.UUID] | None

    def sql(self, newest: str, changed: str, row_id: str) -> str:
        """The rows of this page and one more, which tells whether there is a next page. The
        arguments are column names written in the code, never something a caller sent."""
        at, way, op = (changed, "ASC", ">") if self.since else (newest, "DESC", "<")
        after = f" AND ({at}, {row_id}) {op} (:after_at, CAST(:after_id AS uuid))" if self.after else ""
        return f"{after} ORDER BY {at} {way}, {row_id} {way} LIMIT :lim"

    @property
    def params(self) -> dict[str, Any]:
        at, row_id = self.after or (None, None)
        return {"lim": self.limit + 1, "since": self.since,
                **({"after_at": at, "after_id": str(row_id)} if self.after else {})}

    def cut(self, rows: Sequence[Any], newest: str, row_id: str) -> tuple[Sequence[Any], str | None]:
        """The page itself, and the cursor of the next one."""
        if len(rows) <= self.limit:
            return rows, None
        last = rows[self.limit - 1]
        at = last["updated_at" if self.since else newest].astimezone(dt.UTC)
        word = f"{'c' if self.since else 'n'}|{at.isoformat()}|{last[row_id]}"
        return rows[: self.limit], base64.urlsafe_b64encode(word.encode()).decode().rstrip("=")


def _read(cursor: str, changes: bool) -> tuple[dt.datetime, uuid.UUID] | None:
    try:
        kind, at, row_id = base64.b64decode(cursor + "=" * (-len(cursor) % 4), b"-_", validate=True).decode().split("|")
        moment = dt.datetime.fromisoformat(at)
        return (moment, uuid.UUID(row_id)) if kind == ("c" if changes else "n") and moment.tzinfo else None
    except (binascii.Error, ValueError):
        return None


def page(
    limit: int = Query(default=20, ge=1, le=100, description="How many to return.", examples=[20]),
    cursor: str | None = Query(
        default=None, max_length=200, examples=[None],
        description="`next_cursor` of the page before, with the same filters. Leave it out for the first page."),
    updated_since: AwareDatetime | None = Query(
        default=None, examples=[None],
        description="Only what is new or changed since this time, oldest change first. For example `2027-01-05T00:00:00Z`."),
) -> Page:
    after = _read(cursor, updated_since is not None) if cursor else None
    if cursor and after is None:
        raise RequestValidationError([{
            "type": "value_error", "loc": ("query", "cursor"), "input": cursor,
            "msg": "This is not the `next_cursor` of a page with the same filters. Start again without it."}])
    return Page(limit, updated_since, after)


Paged = Annotated[Page, Depends(page)]
