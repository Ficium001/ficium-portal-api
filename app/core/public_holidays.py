# ruff: noqa: E501  (sentences and SQL read better on one line)
"""Public holidays, loaded online (db/145): Calendarific, once a day, for the country of every bank, this year and next.

The database decides what happens with them (catalog.public_holidays_online): a year nobody at Ficium has checked follows the
source; a checked one is left alone and the difference is shown in the admin site. OFF without HOLIDAYS_API_KEY.

urllib and not httpx: the source takes its key in the address, and httpx writes every address to the log."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from typing import Any

import structlog
from sqlalchemy import text

from .config import settings
from .db import service_session

log = structlog.get_logger()
URL = "https://calendarific.com/api/v2/holidays"
MAX_BYTES = 2_000_000


class SourceError(Exception):
    """Said without the address: it holds the key."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The key goes to the source and nowhere else."""
    def redirect_request(self, *_: Any, **__: Any) -> None:
        return None


def read(answer: Any) -> dict[str, str]:
    """The national holidays that hold in the whole country: {"2027-03-12": "National Day"}."""
    days: dict[str, str] = {}
    try:
        for h in answer["response"]["holidays"]:
            kinds = h["type"] if isinstance(h["type"], list) else [h["type"]]
            if not any(str(k).lower() == "national holiday" for k in kinds) or h.get("locations", "All") != "All":
                continue
            day, name = str(h["date"]["iso"])[:10], str(h["name"]).strip()
            date.fromisoformat(day)
            days[day] = f"{days[day]}, {name}"[:100] if day in days else name[:100]
    except (KeyError, TypeError, ValueError) as e:
        raise SourceError("the answer has another shape") from e
    return days


def fetch(country: str, year: int, key: str) -> dict[str, str]:
    ask = urllib.parse.urlencode({"api_key": key, "country": country, "year": year, "type": "national"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(f"{URL}?{ask}", timeout=15) as r:
            body = r.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise SourceError(f"it answered {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise SourceError(f"it could not be reached ({type(e).__name__})") from None
    if len(body) > MAX_BYTES:
        raise SourceError("the answer is too long")
    try:
        return read(json.loads(body))
    except ValueError as e:
        raise SourceError("the answer is not JSON") from e


def load(today: date | None = None) -> dict[str, int]:
    """Asks for what was not asked in the last 20 hours. One country that fails doesn't stop the others."""
    done = {"new": 0, "updated": 0, "differs": 0, "same": 0, "failed": 0}
    if not settings.holidays_api_key:
        return done
    year = (today or date.today()).year
    with service_session() as conn:
        due = conn.execute(text("""
            SELECT c.country, y.year FROM (SELECT DISTINCT institution.home_market(i.id)::text AS country FROM institution.institution i) c
             CROSS JOIN (VALUES (CAST(:y AS int)), (CAST(:y AS int) + 1)) y(year)
             WHERE c.country IS NOT NULL AND NOT EXISTS (SELECT 1 FROM catalog.public_holiday_year h
                    WHERE h.country = c.country AND h.year = y.year AND h.online_at > now() - interval '20 hours')
             ORDER BY 1, 2"""), {"y": year}).all()
    for country, y in due:
        try:
            days = fetch(country, y, settings.holidays_api_key)
            with service_session() as conn:
                said = conn.execute(text("SELECT catalog.public_holidays_online(:c, :y, CAST(:d AS jsonb))"),
                                    {"c": country, "y": y, "d": json.dumps(days)}).scalar_one()
            done[said] += 1
        except Exception as e:  # noqa: BLE001 - the list we have stays; tried again tomorrow
            done["failed"] += 1
            log.warning("public_holidays_not_loaded", country=country, year=y,
                        why=str(e) if isinstance(e, SourceError) else type(e).__name__)
    return done
