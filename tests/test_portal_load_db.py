"""Many calls at once, on a real database. Until December 2026 one slow query stopped the whole
API for every bank, and a morning's worth of open portals used up the connections: each request
held one and waited for a second."""
from __future__ import annotations

import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg2

SCREENS = ("/portal/badges", "/approvals/queue/counts", "/webhooks", "/session",
           "/institutions/me", "/controls/four-eyes")


def test_one_banks_slow_query_holds_up_nobody_else(bank: Any, api: Any) -> None:
    other = psycopg2.connect(bank.admin_dsn)
    other.cursor().execute("LOCK TABLE public.portal_notifications IN ACCESS EXCLUSIVE MODE")
    answers: list[int] = []
    stuck = threading.Thread(target=lambda: answers.append(
        api("ann").get("/notifications/unread-count").status_code))
    stuck.start()
    try:
        time.sleep(0.3)
        started = time.monotonic()
        assert api("zoe").get("/health").status_code == 200
        assert api("zoe").get("/members").status_code == 200
        assert time.monotonic() - started < 2 and answers == [], "answered while ann still waits"
    finally:
        other.rollback()
        other.close()
        stuck.join(timeout=10)
    assert answers == [200]


def test_sixty_people_at_once_all_get_an_answer(bank: Any, api: Any) -> None:
    def open_screen(n: int) -> int:
        return api(("ann", "bob", "zoe")[n % 3]).get(SCREENS[n % len(SCREENS)]).status_code

    with ThreadPoolExecutor(60) as people:
        assert Counter(people.map(open_screen, range(240))) == {200: 240}
