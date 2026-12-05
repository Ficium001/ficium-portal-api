"""Approval / e-sign outbox -> portal notifications (app/core/approval_outbox.py)."""
from __future__ import annotations

import contextlib
from typing import Any

import pytest

from app.core import approval_outbox as ob

DEAL = "11111111-1111-4111-8111-111111111111"
APPROVAL = {"entity_type": "loan_pipeline", "entity_id": DEAL, "status": "in_progress",
            "template": "Credit approval", "stage": "Credit committee",
            "approver": "credit_committee"}
ENVELOPE = {"title": "Facility letter", "entity_type": "loan_pipeline", "entity_id": DEAL}


@pytest.mark.parametrize(("event", "payload", "ctx", "kind", "title", "link"), [
    ("approval.requested", {}, APPROVAL, "approval_needed",
     "Approval needed: Credit approval", "/inbox"),
    ("approval.stage.completed", {"outcome": "approved"}, APPROVAL, "approval_needed",
     "Approval needed: Credit approval", "/inbox"),
    ("approval.sla.breached", {}, APPROVAL, "approval_needed",
     "Overdue: Credit approval", "/inbox"),
    ("approval.escalated", {}, APPROVAL, "approval_needed",
     "Escalated: Credit approval", "/inbox"),
    ("approval.completed", {}, {**APPROVAL, "status": "approved"}, "pipeline_approved",
     "Approved: Credit approval", f"/deals/{DEAL}"),
    ("approval.rejected", {}, APPROVAL, "system", "Rejected: Credit approval", f"/deals/{DEAL}"),
    ("approval.withdrawn", {"reason": "Borrower withdrew"}, APPROVAL, "system",
     "Withdrawn: Credit approval", f"/deals/{DEAL}"),
    ("approval.expired", {}, APPROVAL, "system", "Expired: Credit approval", f"/deals/{DEAL}"),
    ("esign.completed", {}, ENVELOPE, "system", "Signed: Facility letter", f"/deals/{DEAL}"),
    ("esign.declined", {"reason": "Wrong amount"}, ENVELOPE, "approval_needed",
     "Signature declined: Facility letter", f"/deals/{DEAL}"),
    ("esign.expired", {}, ENVELOPE, "approval_needed",
     "Signing expired: Facility letter", f"/deals/{DEAL}"),
])
def test_every_event_has_a_message(event: str, payload: dict, ctx: dict, kind: str,
                                   title: str, link: str) -> None:
    n = ob.render(event, payload, ctx)
    assert n is not None
    assert (n.kind, n.title, n.link) == (kind, title, link)


def test_stage_completed_is_silent_when_the_instance_is_over() -> None:
    # approval.completed / .rejected follow and carry the outcome.
    assert ob.render("approval.stage.completed", {"outcome": "approved"},
                     {**APPROVAL, "status": "approved"}) is None
    assert ob.render("approval.stage.completed", {"outcome": "rejected"}, APPROVAL) is None


def test_stage_and_approver_are_named() -> None:
    n = ob.render("approval.requested", {}, APPROVAL)
    assert n is not None and n.body == "Waiting at Credit committee (credit committee)."


def test_missing_context_still_gives_a_readable_message() -> None:
    n = ob.render("approval.requested", {}, {})
    assert n is not None and n.title == "Approval needed: Item" and n.link == "/inbox"
    n = ob.render("approval.completed", {}, {"entity_type": "doc_template"})
    assert n is not None and n.title == "Approved: Doc template" and n.link is None


def test_unknown_event_raises() -> None:
    with pytest.raises(LookupError):
        ob.render("approval.teleported", {}, APPROVAL)


# ── drain_once ────────────────────────────────────────────────────────────────

class _Result:
    def __init__(self, rows: list[dict] | None = None, one: Any = None) -> None:
        self.rows, self.one = rows or [], one

    def mappings(self) -> _Result:
        return self

    def all(self) -> list[dict]:
        return self.rows

    def first(self) -> Any:
        return self.rows[0] if self.rows else None

    def scalar_one(self) -> Any:
        return self.one


class _Conn:
    def __init__(self, outbox: list[dict]) -> None:
        self.outbox, self.sql, self.committed = outbox, [], False

    def execute(self, stmt: Any, params: dict | None = None) -> _Result:
        q = " ".join(str(stmt).split())
        self.sql.append((q, params or {}))
        if "FROM institution.approval_outbox" in q:
            return _Result(self.outbox)
        if "FROM institution.approval_instance" in q:
            return _Result([APPROVAL])
        if "FROM institution.esign_envelope" in q:
            return _Result([ENVELOPE])
        if "expire_overdue" in q:
            return _Result(one=2)
        return _Result()

    def commit(self) -> None:
        self.committed = True


def _patch(monkeypatch: pytest.MonkeyPatch, conn: _Conn) -> None:
    @contextlib.contextmanager
    def session():  # noqa: ANN202
        yield conn
    monkeypatch.setattr(ob, "service_session", session)


def _row(i: int, event: str, payload: dict) -> dict:
    return {"id": i, "institution_id": "inst-1", "event": event, "payload": payload}


def test_drain_notifies_marks_processed_and_commits_once(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _Conn([_row(1, "approval.requested", {"instance_id": "a"}),
                  _row(2, "approval.stage.completed", {"instance_id": "a", "outcome": "rejected"}),
                  _row(3, "esign.completed", {"envelope_id": "e"})])
    _patch(monkeypatch, conn)
    assert ob.drain_once() == {"processed": 3, "notified": 2, "unknown": 0}
    inserts = [p for q, p in conn.sql if q.startswith("INSERT INTO public.portal_notifications")]
    assert [p["title"] for p in inserts] == ["Approval needed: Credit approval",
                                             "Signed: Facility letter"]
    assert all(p["iid"] == "inst-1" for p in inserts)
    marked = [p["id"] for q, p in conn.sql if q.startswith("UPDATE institution.approval_outbox")]
    assert marked == [1, 2, 3] and conn.committed


def test_drain_locks_so_replicas_never_double_notify(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _Conn([])
    _patch(monkeypatch, conn)
    ob.drain_once()
    select = conn.sql[0][0]
    assert "processed_at IS NULL" in select and "FOR UPDATE SKIP LOCKED" in select
    assert "ORDER BY id" in select


def test_unknown_event_is_marked_and_does_not_block(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _Conn([_row(7, "approval.teleported", {"instance_id": "a"}),
                  _row(8, "approval.requested", {"instance_id": "a"})])
    _patch(monkeypatch, conn)
    assert ob.drain_once() == {"processed": 2, "notified": 1, "unknown": 1}


def test_sweep_runs_both_expiry_functions(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _Conn([])
    _patch(monkeypatch, conn)
    assert ob.sweep_once() == {"approvals_overdue": 2, "envelopes_expired": 2}
    qs = [q for q, _ in conn.sql]
    assert any("approvals_expire_overdue" in q for q in qs)
    assert any("esign_expire_overdue" in q for q in qs) and conn.committed


async def test_a_failing_step_does_not_stop_the_other(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def boom() -> dict:
        calls.append("sweep")
        raise RuntimeError("db down")

    def drain(*_: Any) -> dict:
        calls.append("drain")
        return {"processed": 0}

    monkeypatch.setattr(ob, "sweep_once", boom)
    monkeypatch.setattr(ob, "drain_once", drain)
    await ob.tick()
    assert calls == ["sweep", "drain"]


# ── Webhooks ──────────────────────────────────────────────────────────────────

def test_drain_hands_known_events_to_the_webhooks_after_commit(
        monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _Conn([_row(1, "approval.requested", {"instance_id": "a"}),
                  _row(2, "approval.teleported", {"instance_id": "a"}),
                  _row(3, "approval.stage.completed", {"instance_id": "a", "outcome": "rejected"})])
    _patch(monkeypatch, conn)
    emitted: list = []
    ob.drain_once(emitted=emitted)
    # Silent in the portal (stage.completed) still goes to webhooks; unknown never does.
    assert [(e[0], e[1]) for e in emitted] == [("inst-1", "approval.requested"),
                                               ("inst-1", "approval.stage.completed")]
    assert conn.committed


def test_nothing_is_sent_if_the_drain_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    class Boom(_Conn):
        def commit(self) -> None:
            raise RuntimeError("commit failed")

    _patch(monkeypatch, Boom([_row(1, "approval.requested", {"instance_id": "a"})]))
    emitted: list = []
    with pytest.raises(RuntimeError):
        ob.drain_once(emitted=emitted)
    assert emitted == []


async def test_tick_dispatches_each_event_to_webhooks(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    sent: list = []

    async def dispatch(iid: str, event: str, payload: dict) -> None:
        sent.append((iid, event, payload))

    def drain(_limit: int, emitted: list) -> dict:
        emitted.append(("inst-1", "esign.completed", {"envelope_id": "e"}))
        return {"processed": 1}

    monkeypatch.setattr(ob, "sweep_once", lambda: {"approvals_overdue": 0})
    monkeypatch.setattr(ob, "drain_once", drain)
    monkeypatch.setattr(ob, "dispatch_event", dispatch)
    await ob.tick()
    await asyncio.gather(*list(ob._sending))
    assert sent == [("inst-1", "esign.completed", {"envelope_id": "e"})]
