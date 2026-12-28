# ruff: noqa: E501, F811 — SQL reads better on one line; `f` is the shared fixture
"""Emails to bank staff (db/135): who gets one, when, and that it says nothing about the client."""
from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import pytest

from app.api import notifications
from app.core import bank_emails
from app.core.mail import EmailNotSent
from tests.test_bank_answers_db import Accepted
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


def queued(f: Flow) -> list[str]:
    f.w.q("RESET ROLE")
    return f.w.q("SELECT coalesce(array_agg(e.alert || ' ' || m.email ORDER BY e.alert, m.email), '{}') FROM public.portal_email e JOIN institution.member m ON m.id = e.member_id WHERE e.institution_id = %s", f.w.bank)


def send(f: Flow, monkeypatch: pytest.MonkeyPatch, fail: bool = False) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []

    async def fake(to: str, subject: str, html: str) -> None:
        if fail:
            raise EmailNotSent("no")
        out.append((to, subject, html))

    async def here(fn: Any, *args: Any) -> Any:
        return fn(*args)

    @contextlib.contextmanager
    def service() -> Any:
        with f.role("postgres", None) as s:
            yield s

    monkeypatch.setattr(bank_emails, "send_email", fake)
    monkeypatch.setattr(bank_emails, "service_session", service)
    monkeypatch.setattr(bank_emails.asyncio, "to_thread", here)
    asyncio.run(bank_emails.run_once())
    return out


def test_an_accepted_offer_reaches_who_made_it_and_the_main_administrator(f: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    w = f.w
    w.raw("UPDATE institution.member SET is_primary_admin = (id <> %s), full_name = 'Asha Ramgoolam' WHERE institution_id = %s", w.maker, w.bank)
    others = w.q("SELECT count(*) FROM institution.member WHERE institution_id = %s AND id <> %s", w.bank, w.maker)
    a = Accepted(f)
    w.q("""INSERT INTO public.portal_notifications (institution_id, kind, title, metadata) VALUES (%s, 'bid_accepted', 'x', jsonb_build_object('bid_id', %s::text))""", w.bank, a.bid)
    assert len(queued(f)) == 1 + others
    w.raw("UPDATE institution.institution SET portal_slug = 'absa' WHERE id = %s", w.bank)
    got = send(f, monkeypatch)
    assert len(got) == 1 + others
    _, subject, html = got[0]
    assert subject.startswith("A client accepted your offer: answer by ")
    assert f"/bids/{a.bid}" in html and "Hello Asha," in html
    client = w.q("SELECT jsonb_build_array(full_name, email, phone) FROM marketplace.bid_acceptance WHERE bid_id = %s", a.bid)
    assert not any(c and c in html for c in client), "a client's detail left the portal"
    assert not send(f, monkeypatch), "sent twice"


def test_a_failed_email_is_tried_again_and_then_given_up(f: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    a = Accepted(f)
    f.w.q("""INSERT INTO public.portal_notifications (institution_id, kind, title, metadata) VALUES (%s, 'answer_due', 'x', jsonb_build_object('bid_id', %s::text, 'late', true))""", f.w.bank, a.bid)
    for _ in range(6):
        f.w.q("UPDATE public.portal_email SET due_at = now()")
        send(f, monkeypatch, fail=True)
    f.w.q("RESET ROLE")
    assert f.w.q("SELECT array_agg(DISTINCT alert || ' ' || state || ' ' || attempts) FROM public.portal_email") == ["answer_late failed 5"]


def test_new_requests_follow_each_persons_choice(f: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    w = f.w
    monkeypatch.setattr(notifications, "service_session", lambda: f.role("postgres", None))
    assert f.as_(w.maker).http.get("/notifications/emails").json()["new_requests"] == "off"
    assert f.http.put("/notifications/emails", json={"new_requests": "hourly"}).status_code == 422
    assert f.http.put("/notifications/emails", json={"new_requests": "at_once"}).json()["new_requests"] == "at_once"
    w.q("RESET ROLE")
    w.raw("UPDATE marketplace.request SET created_at = now(), bid_window_closes_at = now() + interval '9 days' WHERE id = %s", w.request)
    w.q("SELECT marketplace.queue_request_emails()")
    w.q("SELECT marketplace.queue_request_emails()")
    assert [q.split()[0] for q in queued(f)] == ["new_request"]

    # Once a day, at 8 on a working day, and only when there is something to bid on.
    w.q("DELETE FROM public.portal_email")
    w.raw("UPDATE institution.member SET new_request_emails = 'daily' WHERE id = %s", w.maker)
    day = "(date_trunc('week', now() AT TIME ZONE 'Indian/Mauritius') + interval '7 days' + interval '{}') AT TIME ZONE 'Indian/Mauritius'"
    w.raw(f"UPDATE marketplace.request SET created_at = {day.format('-20 hours')}, bid_window_closes_at = {day.format('5 days')} WHERE id = %s", w.request)
    for hour, n in (("-1 day 8 hours", 0), ("7 hours", 0), ("8 hours", 1), ("9 hours", 1)):  # Sunday, too early, on time, once
        w.q(f"SELECT marketplace.queue_request_emails({day.format(hour)})")
        assert len(queued(f)) == n, hour
    w.raw("UPDATE institution.member SET new_request_emails = 'off' WHERE id = %s", w.maker)   # sending also looks for new ones, at the real time
    [(_, subject, html)] = send(f, monkeypatch)
    assert subject == "1 new request you can bid on"
