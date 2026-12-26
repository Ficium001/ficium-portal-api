"""Two banks with their own copy of this API and database, one bank on the shared one, one client.

Nothing is faked between them: every process runs as deployed (tests/two_banks.py) and they reach each other over
HTTP with the signed contract. It needs what CI builds in integration-tests.yml:

    BID_RULES_DSN            an empty bank database built from db/ (scripts/migrate.py --apply --fresh)
    TWO_BANKS_APP_DSN        an App DB built from Ficium001/ficium's supabase/
    TWO_BANKS_SERVER         that repository's dist-server/index.js (npm run build:api)
    TWO_BANKS_POSTGREST      the postgrest program
    and in /etc/hosts        127.0.0.2 harbour.railway.internal and 127.0.0.3 reef.railway.internal
"""
# ruff: noqa: E501
from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from tests import two_banks
from tests.two_banks import Everybody, send_event, until

pytestmark = pytest.mark.skipif(not two_banks.READY, reason="the borrower's server, PostgREST or a database is not set up")


@pytest.fixture(scope="module")
def all_() -> Iterator[Everybody]:
    with two_banks.world() as w:
        yield w


def test_from_one_shared_api_to_a_copy_for_each_bank(all_: Everybody) -> None:
    client, shared, harbour, reef = all_.borrower, all_.shared, all_.harbour, all_.reef

    # As today: one API for all. The copies run, and hear nothing.
    first = client.post()
    client.dispatch()
    assert (shared.has(first), harbour.has(first), reef.has(first)) == ("bidding", None, None)

    # Harbour and Reef get their own: a setting. What is open reaches them, once.
    client.stop()
    client.start(own="harbour,reef")
    client.dispatch()
    assert (harbour.has(first), reef.has(first)) == ("bidding", "bidding")
    second = client.post()
    client.dispatch()
    assert [b.has(second) for b in all_.banks.values()] == ["bidding"] * 3
    assert client.name not in "".join(b.everything() for b in all_.banks.values()), "nobody knows who asks"

    # All three offer; the client sees three offers.
    bids = {n: b.bid(second, r) for (n, b), r in zip(all_.banks.items(), (0.08, 0.07, 0.075), strict=True)}
    until("three offers", lambda: client.offers(second) == {"Old Bank": 0.08, "Harbour Bank": 0.07, "Reef Bank": 0.075})
    assert harbour.db.q("SELECT count(*) FROM marketplace.bid") == 1, "a copy holds its own bank's offers only"

    # The client takes Harbour's. Only Harbour's database ever learns who the client is.
    r = client.call("POST", "accept-bid", json={"requestId": second, "bidId": bids["harbour"]})
    assert r.status_code == 200, r.text
    assert json.dumps(r.json()).count("Harbour Bank") and "Reef" not in r.text
    client.dispatch()
    assert client.name in harbour.everything()
    assert client.name not in reef.everything() and client.name not in shared.everything()
    waiting = lambda b: b.db.q("SELECT status || coalesce('/' || closed_reason, '') FROM marketplace.bid WHERE id = %s", bids[b.name])  # noqa: E731
    assert (waiting(harbour), waiting(reef), waiting(shared)) == ("accepted", "submitted", "submitted"), "the others wait for the bank's answer"

    # Harbour says yes: it is over for the two others, each in its own database.
    harbour.call("POST", f"/bids/{bids['harbour']}/answer", json={"answer": "confirmed"})
    until("the client hears it", lambda: client.told(second, "bank_answer") == ["Harbour Bank said yes"])
    client.dispatch()
    assert (waiting(harbour), waiting(reef), waiting(shared)) == ("accepted", "rejected/another_offer", "rejected/another_offer")
    until("and their offers are gone", lambda: client.offers(second) == {})


def test_a_no_brings_the_other_banks_back(all_: Everybody) -> None:
    client, harbour, reef = all_.borrower, all_.harbour, all_.reef
    rid = client.post()
    client.dispatch()
    a, b = harbour.bid(rid, 0.07), reef.bid(rid, 0.075)
    until("two offers", lambda: len(client.offers(rid)) == 2)
    assert client.call("POST", "accept-bid", json={"requestId": rid, "bidId": a}).status_code == 200
    client.dispatch()
    harbour.call("POST", f"/bids/{a}/answer", json={"answer": "declined", "reason": "repayments_too_high"})
    until("the client hears it", lambda: client.told(rid, "bank_answer") == ["Harbour Bank can't go ahead"])
    client.dispatch()
    assert client.name not in json.dumps(harbour.db.rows("SELECT to_jsonb(a)::text FROM marketplace.bid_acceptance a WHERE request_id = %s", rid)), "its details are gone from Harbour again"
    # Reef's offer still stands and can be taken, from Reef's own copy.
    assert reef.has(rid) == "bidding"
    r = client.call("POST", "accept-bid", json={"requestId": rid, "bidId": b})
    assert r.status_code == 200 and "Reef Bank" in r.text, r.text


def test_a_bank_that_is_down_delays_nobody_and_misses_nothing(all_: Everybody) -> None:
    client, harbour, reef = all_.borrower, all_.harbour, all_.reef
    reef.stop()
    one, two = client.post(), client.post()
    client.dispatch()
    assert harbour.has(one) == harbour.has(two) == "bidding"
    assert reef.has(one) is None
    assert client.call("POST", "accept-bid", json={"requestId": one, "bidId": str(uuid.uuid4())}).status_code >= 400
    reef.start()
    client.dispatch()
    assert reef.has(one) == reef.has(two) == "bidding"


def _event(kind: str, about: str, data: dict[str, Any]) -> dict[str, Any]:
    return {"id": f"evt_{uuid.uuid4().hex}", "type": kind, "version": 1, "source": "institution", "occurred_at": "2026-12-26T10:00:00Z",
            "aggregate_id": about, "sequence": 90, "data": data}


def test_one_bank_cannot_speak_for_another(all_: Everybody) -> None:
    client, harbour = all_.borrower, all_.harbour
    rid = client.post()
    client.dispatch()
    bid = harbour.bid(rid, 0.07)
    until("the offer", lambda: client.offers(rid) == {"Harbour Bank": 0.07})
    gone = _event("bid.withdrawn", bid, {"bid_id": bid, "request_id": rid, "reason": "withdrawn", "at": "2026-12-26T10:00:00Z"})
    assert send_event("reef", "harbour", gone).status_code == 401, "Reef's key does not open Harbour's door"
    assert send_event("shared", "harbour", gone).status_code == 401, "nor does the shared one"
    assert send_event("reef", "reef", gone).status_code == 403, "and as itself, Reef has no say over Harbour's offer"
    assert send_event("reef", "shared", gone).status_code == 401
    assert send_event("reef", "nobody", gone).status_code == 503, "a bank that is not in the settings"
    assert client.offers(rid) == {"Harbour Bank": 0.07}
    assert send_event("harbour", "harbour", gone).status_code == 200


def test_bidding_closed_is_said_once_with_the_total(all_: Everybody) -> None:
    client = all_.borrower
    rid = client.post()
    client.dispatch()
    all_.harbour.bid(rid, 0.07)
    all_.reef.bid(rid, 0.075)
    until("two offers", lambda: len(client.offers(rid)) == 2)
    for b in all_.banks.values():       # time passes, and each copy closes its own window
        b.db.q("UPDATE marketplace.request SET bid_window_closes_at = now() - interval '1 second', bid_window_opens_at = now() - interval '2 days' WHERE id = %s", rid)
        b.db.q("SELECT count(*) FROM marketplace.close_expired_windows()")
    said = until("told", lambda: client.told(rid, "bidding_closed"))
    assert said == ["Bidding closed: 2 offers to compare"]
    assert client.told(rid, "bid_expired") == [], "Old Bank had no offer: that is not 'no offers'"
