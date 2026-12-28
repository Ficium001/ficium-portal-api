# ruff: noqa: E501  (SQL and sentences)
"""The proposal report: where a deal stands, in words, and everything decided on it so far.

read() takes the deal from the live record and build() turns it into the report. The deal page
shows its first part (Standing) and core/deal_report_pdf.py prints all of it, so the two cannot
disagree and nobody writes or updates a report by hand. Every sentence is a fixed rule on the
deal's own data: nothing is estimated and nothing is advice.

Left out on purpose: the client's contact details, date of birth and document numbers, and how
each person voted while a decision is open. Dates are in the bank's own time zone.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from . import deal_tasks
from .counter_offer import number, repayment_share

Row = dict[str, Any]
SETTLED = ("verified", "waived")
MOST_NAMED = 8   # papers named one by one before "and 3 more"


# ── What is read ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Record:
    """One deal as the database has it. Times are already the bank's local time."""

    deal: Row
    stages: list[Row]
    documents: list[Row]
    decisions: list[Row] = field(default_factory=list)
    approver: str | None = None
    """Who the running credit approval is waiting for: a committee, or a role."""
    envelopes: list[Row] = field(default_factory=list)
    tasks: list[Row] = field(default_factory=list)


_DEAL = text("""
    SELECT lp.id, lp.status::text AS status, lp.deal_amount, lp.deal_rate, lp.deal_term_months, lp.current_stage_id,
           lp.closed_reason, UPPER(LEFT(lp.consumer_id::text, 8)) AS reference,
           timezone(i.timezone, lp.started_at) AS started_at, timezone(i.timezone, lp.completed_at) AS completed_at,
           timezone(i.timezone, lp.closed_at) AS closed_at, timezone(i.timezone, now()) AS now,
           i.name AS bank, i.timezone,
           cp.label AS product, cp.pricing, marketplace.client_names(ba.full_name, ba.co_applicants) AS client,
           q.currency::text AS currency, q.home_rate,
           (SELECT c.currency::text FROM catalog.country c WHERE c.code = q.country) AS home_currency, q.amount AS asked_amount, q.term_months AS asked_term, q.params, q.metadata || institution.joint_facts(lp.institution_id, q.id) AS facts, q.metadata -> 'joint' AS joint,
           COALESCE(bt.code, CASE WHEN bt.bid_id IS NULL THEN COALESCE(q.metadata ->> 'risk_tier', q.ficium_risk_tier) END) AS risk_tier,
           rs.section_name, coalesce(rm.full_name, rm.email) AS looked_after_by,
           bt.source AS tier_source, bt.name AS tier_name, bt.version_no AS tier_version, bt.detail AS tier_detail,
           COALESCE(q.metadata ->> 'risk_score', q.ficium_score::text) AS risk_score,
           b.rate_type, b.fee_structure -> 'quote' AS quote,
           CASE WHEN jsonb_typeof(b.conditions) = 'object' THEN b.conditions ->> 'counter_reason' END AS counter_reason,
           bk.booked_on, bk.core_reference, bk.disbursed_amount, bk.disbursed_on, bk.closed_on
      FROM marketplace.loan_pipeline lp
      JOIN institution.institution i ON i.id = lp.institution_id
      JOIN marketplace.request q ON q.id = lp.request_id
      JOIN marketplace.bid b ON b.id = lp.bid_id
      LEFT JOIN marketplace.bid_tier bt ON bt.bid_id = b.id
      LEFT JOIN marketplace.request_section rs ON rs.request_id = lp.request_id AND rs.institution_id = lp.institution_id
      LEFT JOIN institution.member rm ON rm.id = rs.owner_id
      LEFT JOIN catalog.product cp ON cp.id = q.product_id
      LEFT JOIN marketplace.bid_acceptance ba ON ba.request_id = lp.request_id AND ba.institution_id = lp.institution_id
      LEFT JOIN marketplace.loan_booking bk ON bk.pipeline_id = lp.id
     WHERE lp.id = :pid AND lp.institution_id = CAST(:iid AS uuid)
""")
_STAGES = text("""
    SELECT psi.id, psi.stage_def_id, psi.position, psi.status::text AS status, psi.notes, psi.rejection_reason,
           d.label, d.approval_route, d.decision_source, d.sla_hours,
           timezone(i.timezone, psi.started_at) AS started_at, timezone(i.timezone, psi.submitted_at) AS submitted_at,
           timezone(i.timezone, psi.completed_at) AS completed_at, timezone(i.timezone, marketplace.due_now(psi.sla_due_at, psi.client_since, psi.client_paused, i.id)) AS due_at,
           psi.client_since IS NOT NULL AND psi.client_paused AS clock_stopped,
           psi.approval_instance_id, coalesce(nullif(btrim(o.full_name), ''), o.email) AS owner, marketplace.left_out(psi.id) IS NOT NULL AS left_out,
           institution.department_of(institution.live_departments(i.id), coalesce(psi.department_key, d.department_key)) ->> 'name' AS department,
           institution.user_display_name(i.id, psi.submitted_by) AS submitted_by,
           institution.user_display_name(i.id, psi.approved_by) AS approved_by
      FROM marketplace.pipeline_stage_instance psi
      JOIN institution.pipeline_stage_def d ON d.id = psi.stage_def_id
      JOIN institution.institution i ON i.id = CAST(:iid AS uuid)
      LEFT JOIN institution.member o ON o.id = psi.owner_id
     WHERE psi.pipeline_id = :pid
     ORDER BY psi.position
""")
_DOCUMENTS = text("""
    SELECT dd.id, r.name, r.provided_by, r.mandatory, r.stage_def_id, r.position, r.credit_decision_id, dd.status, dd.review_note,
           dd.uploaded_via, timezone(i.timezone, dd.uploaded_at) AS uploaded_at, timezone(i.timezone, dd.reviewed_at) AS reviewed_at,
           institution.user_display_name(i.id, dd.reviewed_by) AS reviewed_by
      FROM marketplace.deal_document dd
      JOIN institution.doc_requirement r ON r.id = dd.requirement_id
      JOIN institution.institution i ON i.id = dd.institution_id
      LEFT JOIN institution.pipeline_stage_def d ON d.id = r.stage_def_id
     WHERE dd.pipeline_id = :pid AND dd.institution_id = CAST(:iid AS uuid)
       AND (r.is_active OR r.mandatory OR dd.status <> 'required')   -- as on the Documents tab
     ORDER BY d.position NULLS LAST, r.position, r.name
""")
_DECISIONS = text("""
    SELECT c.id, c.outcome, c.conditions, c.reason, c.external_reference, c.source, timezone(i.timezone, c.decided_at) AS decided_at,
           institution.user_display_name(i.id, c.recorded_by) AS recorded_by, c.superseded_at IS NOT NULL AS superseded
      FROM marketplace.credit_decision c JOIN institution.institution i ON i.id = c.institution_id
     WHERE c.pipeline_id = :pid AND c.institution_id = CAST(:iid AS uuid)
     ORDER BY c.created_at DESC
""")
_APPROVER = text("""
    SELECT CASE WHEN c.name IS NOT NULL THEN 'the ' || c.name || CASE WHEN c.name ILIKE '%committee%' THEN '' ELSE ' committee' END
                WHEN sd.approver_role IS NOT NULL THEN 'an approver with the ' || replace(sd.approver_role, '_', ' ') || ' role'
                ELSE 'an approver' END
      FROM institution.approval_stage_instance si
      JOIN institution.approval_instance ai ON ai.id = si.instance_id
      JOIN institution.approval_stage_def sd ON sd.id = si.stage_def_id
      LEFT JOIN institution.approval_committee c ON c.id = sd.committee_id
     WHERE ai.id = :instance AND ai.institution_id = CAST(:iid AS uuid) AND ai.status = 'in_progress' AND si.status = 'active'
     ORDER BY si.seq LIMIT 1
""")
_ENVELOPES = text("""
    SELECT e.title, e.status, timezone(i.timezone, e.created_at) AS sent_at, timezone(i.timezone, e.completed_at) AS completed_at,
           ARRAY(SELECT s.display_name FROM institution.esign_signer s
                  WHERE s.envelope_id = e.id AND s.status NOT IN ('signed', 'declined') ORDER BY s.sign_order) AS waiting_for
      FROM institution.esign_envelope e JOIN institution.institution i ON i.id = e.institution_id
     WHERE e.entity_id = :pid AND e.institution_id = CAST(:iid AS uuid) AND e.status <> 'draft'
     ORDER BY e.created_at
""")


def read(conn: Session, institution_id: str, pipeline_id: Any) -> Record:
    """The deal as it is now, for its own bank."""
    of = {"iid": institution_id, "pid": pipeline_id}

    def rows(sql: Any) -> list[Row]:
        return [dict(r) for r in conn.execute(sql, of).mappings()]

    stages = rows(_STAGES)
    running = next((s["approval_instance_id"] for s in stages if s["status"] == "awaiting_approval"), None)
    return Record(
        deal=dict(conn.execute(_DEAL, of).mappings().one()), stages=stages, documents=rows(_DOCUMENTS), decisions=rows(_DECISIONS), envelopes=rows(_ENVELOPES),
        approver=conn.execute(_APPROVER, {"instance": running, "iid": institution_id}).scalar() if running else None,
        tasks=deal_tasks.find(conn, institution_id, "t.pipeline_id = :pid", pid=pipeline_id))


# ── How things are written ───────────────────────────────────────────────────

def day(d: date | datetime | None, this_year: int | None = None) -> str:
    """21 Dec 2026, or 21 Dec when that is in `this_year`."""
    if d is None:
        return ""
    return f"{d.day} {d:%b}" + ("" if d.year == this_year else f" {d.year}")


def money(amount: Any, currency: str) -> str:
    v = round(float(amount), 2)
    return f"{currency} {v:,.0f}" if v == int(v) else f"{currency} {v:,.2f}"


def percent(fraction: Any, places: int = 3) -> str:
    return f"{float(fraction) * 100:.{places}f}".rstrip("0").rstrip(".") + "%"


def term(months: Any) -> str:
    n = int(months)
    return f"{n // 12} years" if n >= 24 and n % 12 == 0 else f"{n} month{'' if n == 1 else 's'}"


def listed(names: list[str]) -> str:
    """Ann, Ben and Cy."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}" if names else ""


def _sentence(words: str) -> str:
    return words if words.endswith((".", "!", "?")) else f"{words}."


# ── Where it stands ──────────────────────────────────────────────────────────

Tone = Literal["going", "waiting", "late", "done", "stopped"]


@dataclass(frozen=True)
class Standing:
    headline: str
    tone: Tone
    stage: str | None
    """The stage it has reached."""
    number: int
    of: int
    since: date | None
    due: date | None
    waiting_for: str | None
    """Who has to move next. None while the stage is under way and nobody in particular has it."""
    holding: list[str]
    """What still keeps the stage from being finished."""
    then: str | None
    """The stage after this one."""


def _open_documents(r: Record, stage: Row) -> list[Row]:
    """What the database's own gate counts for a stage (marketplace.stage_documents_outstanding)."""
    return [d for d in r.documents
            if d["mandatory"] and d["stage_def_id"] == stage["stage_def_id"] and d["status"] not in SETTLED]


def _document_state(d: Row) -> str:
    return {"required": "not received yet", "received": "received, a second person has to check it",
            "rejected": "rejected, a new one is needed"}[d["status"]]


def _holding(r: Record, stage: Row, year: int) -> list[str]:
    out = []
    if stage["status"] == "active" and stage["approval_route"] and stage["rejection_reason"]:
        out.append(_sentence(f"Referred back by credit: {stage['rejection_reason']}"))
    papers = _open_documents(r, stage)
    out += [f"{d['name']}: {_document_state(d)}." for d in papers[:MOST_NAMED]]
    if (more := len(papers) - MOST_NAMED) > 0:
        out.append(f"And {more} more document{'s' if more > 1 else ''}.")
    out += [f"{e['title']}: sent for signature on {day(e['sent_at'], year)}, waiting for {listed(e['waiting_for'])}."
            for e in r.envelopes if e["status"] in ("sent", "partially_signed") and e["waiting_for"]]
    return out


def _with(r: Record, about: Callable[[Row], bool]) -> str | None:
    """Who has an open task about it."""
    return listed(sorted({t["assignee_name"] for t in r.tasks if t["status"] == "open" and t.get("turn") != "asker" and about(t)})) or None


def _who(r: Record, stage: Row) -> str | None:
    if stage["status"] == "awaiting_approval":
        if stage["approval_instance_id"]:
            return r.approver or "the credit approvers"
        if given := _with(r, lambda t: t["stage_id"] == stage["id"] and t["assignee_name"] != stage["submitted_by"]):
            return given
        if stage["department"]:
            return f"a checker in {stage['department']}"
        return f"a second person{f' (not {stage["submitted_by"]})' if stage['submitted_by'] else ''}"
    its_own = {d["id"] for d in r.documents if d["stage_def_id"] == stage["stage_def_id"]}
    given = _with(r, lambda t: t["stage_id"] == stage["id"] or t["document_id"] in its_own)
    papers = _open_documents(r, stage)
    for giver, name in (("borrower", "the client"), ("third_party", "a third party")):
        if papers and all(d["provided_by"] == giver and d["status"] in ("required", "rejected") for d in papers):
            return f"{name}, and {given}" if given else name
    if given:
        return given
    return stage["owner"] or (f"someone in {stage['department']}" if stage["department"] else None)


def _needed(r: Record) -> list[Row]:
    """The stages of this deal, without those its workflow leaves out."""
    return [s for s in r.stages if not s["left_out"]]


def standing(r: Record) -> Standing:
    d, today = r.deal, r.deal["now"].date()
    year = today.year
    needed = _needed(r)
    at = next((n for n, s in enumerate(needed) if s["id"] == d["current_stage_id"]), len(needed) - 1)
    stage = needed[at] if needed else None
    reached: dict[str, Any] = {"stage": stage["label"] if stage else None, "number": at + 1, "of": len(needed)}
    ended: dict[str, Any] = {**reached, "due": None, "waiting_for": None, "holding": [], "then": None}

    if d["status"] in ("declined", "withdrawn"):
        did = "Declined" if d["status"] == "declined" else "Withdrawn by the client"
        why = f" Reason: {_sentence(d['closed_reason'])}" if d["closed_reason"] else ""
        on = f" on {day(d['closed_at'], year)}" if d["closed_at"] else ""
        return Standing(headline=f"{did}{on}, at {reached['stage']}.{why}",
                        tone="stopped", since=d["closed_at"].date() if d["closed_at"] else None, **ended)
    if d["booked_on"]:
        over = f" The account was closed on {day(d['closed_on'], year)}." if d["closed_on"] else ""
        return Standing(headline=f"Booked on {day(d['booked_on'], year)}, reference {d['core_reference']}.{over}",
                        tone="done", since=d["booked_on"], **ended)
    if d["status"] == "completed" or stage is None:
        since = d["completed_at"].date() if d["completed_at"] else None
        return Standing(headline=f"Every stage was done{f' by {day(since, year)}' if since else ''}. "
                                 "The booking still has to be recorded.",
                        tone="waiting", since=since, **{**ended, "waiting_for": _with(r, lambda t: True)})

    waits = stage["status"] == "awaiting_approval"
    since = (stage["submitted_at"] if waits else None) or stage["started_at"] or d["started_at"]
    holding, who = _holding(r, stage, year), _who(r, stage)
    late = stage["due_at"] is not None and stage["due_at"] < d["now"]
    asked = [x for x in r.documents if x["mandatory"] and x["stage_def_id"] == stage["stage_def_id"]]
    still = len(_open_documents(r, stage))
    begun = day(since, year)
    if waits:
        said = f"waiting for {who} since {begun}."
    elif still:
        said = f"under way since {begun}, {len(asked) - still} of {len(asked)} document{'' if len(asked) == 1 else 's'} checked."
    elif stage["approval_route"] and stage["decision_source"] == "external":
        said = f"waiting since {begun} for the decision of your credit system."
    elif stage["approval_route"]:
        said = f"under way since {begun}. It can be sent for credit approval now."
    else:
        said = f"under way since {begun}. Nothing is missing, so it can be finished now."
    when = "" if stage["due_at"] is None else " The deadline has stopped until the client answers." if stage["clock_stopped"] and not late else (
        f" It was due on {day(stage['due_at'], year)}." if late else f" Due on {day(stage['due_at'], year)}.")
    holding += [f"{s['label']} runs at the same time{f', with {w}' if (w := _who(r, s)) else ''}{', and is late' if s['due_at'] and s['due_at'] < d['now'] else ''}."
                for s in needed[at + 1:] if s["status"] in ("active", "awaiting_approval")]
    following = next((s["label"] for s in needed[at + 1:] if s["status"] == "pending"), None)
    return Standing(
        headline=f"{stage['label']}: {said}{when}", tone="late" if late else "waiting" if waits else "going", since=since.date(),
        due=stage["due_at"].date() if stage["due_at"] and (late or not stage["clock_stopped"]) else None, waiting_for=who, holding=holding, then=following, **reached)


# ── The whole report ─────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Table:
    heads: list[str]
    rows: list[list[str | list[str]]]
    """A cell is its words, with quieter notes on the lines below, or a list."""
    widths: list[float]
    """Shares of the page's width."""


@dataclass(frozen=True)
class Section:
    title: str
    note: str | None = None
    facts: list[tuple[str, str]] = field(default_factory=list)
    table: Table | None = None


@dataclass(frozen=True)
class Report:
    bank: str
    client: str
    subtitle: str
    standing: Standing
    done: list[bool | None]
    """The stages in order: finished, not started, or None for the one it is at."""
    sections: list[Section]
    footer: str
    file_name: str


OUTCOMES = {"approved": "Approved", "approved_with_conditions": "Approved with conditions",
            "referred_back": "Referred back", "declined": "Declined"}
STAGE_STATES = {"pending": "Not started", "active": "Under way", "awaiting_approval": "Waiting for approval",
                "completed": "Done", "skipped": "Skipped", "blocked": "Stopped"}
FROM = {"borrower": "Client", "bank": "Bank", "third_party": "Third party"}


def _words(code: Any) -> str:
    """self_employed -> Self employed."""
    return str(code).replace("_", " ").strip().capitalize()


Cells = list[list[str | list[str]]]


def _terms(d: Row) -> Section:
    ccy, q = d["currency"], d["quote"] or {}
    top = number((d["params"] or {}).get("max_rate")) or 0
    pays = d["pricing"] == "pays_customer"
    rows: Cells = [
        ["Amount", money(d["asked_amount"], ccy), money(d["deal_amount"], ccy)],
        ["Term", term(d["asked_term"]), term(d["deal_term_months"])],
        ["Rate" if not pays else "Rate paid to the client",
         f"At most {percent(top / 100 if top > 1 else top)}" if top and not pays else "",
         f"{percent(d['deal_rate'])} {d['rate_type']}"],
    ]
    if q.get("monthly_repayment"):
        rows.append(["Monthly repayment", "", money(q["monthly_repayment"], ccy)])
    fees = [f"{f.get('label') or 'Fee'} {money(f['amount'], ccy)}{' a month' if f.get('when') == 'monthly' else ''}"
            for f in q.get("fees") or [] if f.get("amount")]
    if fees:
        rows.append(["Fees", "", fees])
    if q.get("apr"):
        rows.append(["Yearly cost (APR)", "", percent(q["apr"], 2)])
    note = None
    if float(d["deal_amount"]) < float(d["asked_amount"]):
        note = "Less than the client asked for. " + (
            f"The client was told: \u201c{_sentence(d['counter_reason'])}\u201d" if d["counter_reason"] else "The client was given no reason.")
    return Section("What was asked and what was offered", note,
                   table=Table(["", "Asked", "Offered"], rows, [0.3, 0.3, 0.4]))


def _tier(d: Row) -> tuple[str, str | None]:
    """The tier the offer was made under, frozen then (db/140)."""
    if d.get("tier_source") != "bank":
        return "Risk tier", d["risk_tier"]
    if not (d.get("tier_detail") or {}).get("covered"):
        return "Client tier", None
    if not d["risk_tier"]:
        return "Client tier", f"In none of your tiers (version {d['tier_version']})"
    return "Client tier", f"{d['tier_name']} ({d['risk_tier']}, version {d['tier_version']})"


def _client(d: Row) -> Section:
    f, p = d["facts"] or {}, d["params"] or {}
    # What the client earns and repays is in the market's own currency, whatever the deal is in.
    ccy, rate = d["home_currency"] or d["currency"], float(d["home_rate"] or 1)
    out: list[tuple[str, str]] = []

    def add(label: str, value: Any, write: Callable[[Any], str] = str) -> None:
        if value in (None, "", 0, "0"):
            return
        try:
            out.append((label, write(value)))
        except (TypeError, ValueError):   # not the figure we expect: shown as the client's file has it
            out.append((label, str(value)))

    add("Purpose", p.get("loan_purpose"), _words)
    add(*_tier(d))
    add("Section", d.get("section_name"))
    add("Looked after by", d.get("looked_after_by"))
    add("Risk score", d["risk_score"], lambda v: f"{float(v):g} out of 100")
    add("Work", f.get("employment_status"), lambda v: _words(v) + (
        f", {years:g} years" if (years := number(f.get("years_employed"))) else ""))
    others = [c.get("profile") or {} for c in f.get("co_applicants") or []]
    together = bool(others) and bool(d.get("joint")) and f.get("gross_monthly_income") == d["joint"].get("gross_monthly_income")
    add("Monthly income" + (", together" if together else ""), f.get("gross_monthly_income"), lambda v: money(v, ccy))
    for n, c in enumerate(others, 2):
        said = [_words(c.get("employment_status") or "")]
        if c.get("gross_monthly_income"):
            said.append(f"{money(c['gross_monthly_income'], ccy)} a month")
        if c.get("existing_monthly_repayment"):
            said.append(f"repays {money(c['existing_monthly_repayment'], ccy)}")
        add(f"Person {n} on this request", ", ".join(filter(None, said)))
    paid_in = f.get("income_currency")
    if paid_in and paid_in != d["currency"]:
        add("Paid in", paid_in, lambda v: f"{v}, not the {d['currency']} of this deal: repayments move with the exchange rate")
    elif paid_in and paid_in != ccy:
        add("Paid in", paid_in, lambda v: f"{v}, as this deal")
    add("Repayments today", f.get("existing_monthly_repayment"), lambda v: f"{money(v, ccy)} a month")
    q = d["quote"] or {}
    if q.get("pricing") == "instalment_loan":
        add("All repayments with this loan", repayment_share(
            amount=float(d["deal_amount"]) * rate, rate=float(d["deal_rate"]), term=int(d["deal_term_months"]),
            monthly_fees=float(q.get("monthly_fees") or 0) * rate, facts=f), lambda v: f"{percent(v, 0)} of income")
    add("Security", p.get("collateral_type") if p.get("collateral_type") != "none" else None, _words)
    add("Loan to value", p.get("ltv_pct"), lambda v: f"{float(v):g}%")
    if "kyc_verified" in f:
        out.append(("Identity checked by Ficium", "Yes" if f["kyc_verified"] else "No"))
    return Section("The client", "Declared by the client or worked out by Ficium. The bank checks these itself." if out else
                   "No figures were shared for this request.", facts=out)


def _credit(r: Record, year: int) -> Section:
    if not r.decisions:
        return Section("Credit decision", "No decision yet.")
    # A condition is a document of the deal at the same place in the list (marketplace.hold_for_conditions).
    states = {(x["credit_decision_id"], x["position"]): x["status"] for x in r.documents if x["credit_decision_id"]}
    rows: Cells = []
    for c in r.decisions:
        said = [_sentence(c["reason"])] if c["reason"] else []
        for n, words in enumerate(c["conditions"] or [], 1):
            state = states.get((c["id"], n))
            said.append(f"{words.strip()}{'' if state is None else ' (settled)' if state in SETTLED else ' (still open)'}")
        by = c["recorded_by"] or ("Credit approval in Ficium" if c["source"] == "engine" else "The bank's credit system")
        rows.append([day(c["decided_at"], year), f"{OUTCOMES[c['outcome']]}{'\nReplaced: the deal went back' if c['superseded'] else ''}", said,
                     f"{by}{f'\nReference {c["external_reference"]}' if c['external_reference'] else ''}"])
    return Section("Credit decision", table=Table(["Date", "Decision", "Reason or conditions", "By"], rows, [0.14, 0.2, 0.4, 0.26]))


def _took(s: Row, now: datetime) -> str:
    """How long the stage took, or has taken, and whether that is over the time allowed."""
    if s["started_at"] is None or s["status"] in ("pending", "skipped"):
        return ""
    end = s["completed_at"] or now
    hours = max((end - s["started_at"]).total_seconds() / 3600, 0)
    n = round(hours / 24) if hours >= 24 else round(hours)
    unit = "day" if hours >= 24 else "hour"
    spent = "< 1 hour" if n == 0 else f"{n} {unit}{'' if n == 1 else 's'}"
    return f"{spent}{', late' if s['due_at'] and end > s['due_at'] else ''}"


def _stages(r: Record, year: int) -> Section:
    rows: Cells = []
    for s in r.stages:
        alone = s["status"] == "completed" and not s["approved_by"]
        people = [f"{'Done' if alone else 'Sent'} by {s['submitted_by']}"] if s["submitted_by"] else []
        if s["approved_by"]:
            people.append(f"approved by {s['approved_by']}")
        elif s["owner"] and s["status"] in ("active", "awaiting_approval"):
            people = people or [f"With {s['owner']}"]
        said = "".join(f"\n{x}" for x in (s["department"], (s["notes"] or "").strip()) if x)
        rows.append([f"{s['label']}{said}",
                     "Not needed" if s["left_out"] else STAGE_STATES[s["status"]], day(s["started_at"], year) if s["status"] != "pending" else "",
                     day(s["completed_at"], year), _took(s, r.deal["now"]), ", ".join(people)])
    return Section("Stages", table=Table(["Stage", "State", "Started", "Finished", "Took", "Who"], rows, [0.29, 0.14, 0.12, 0.12, 0.12, 0.21]))


def _documents(r: Record, year: int) -> Section:
    if not r.documents:
        return Section("Documents", "This deal's workflow asks for none.")
    rows: Cells = []
    for x in r.documents:
        by = f" by {x['reviewed_by']}" if x["reviewed_by"] else ""
        state = {
            "required": "Not received", "received": f"Received {day(x['uploaded_at'], year)}, not checked yet",
            "verified": f"Checked {day(x['reviewed_at'], year)}{by}", "rejected": f"Rejected {day(x['reviewed_at'], year)}{by}",
            "waived": f"Waived{by}"}[x["status"]]
        note = f"\n{x['review_note'].strip()}" if (x["review_note"] or "").strip() else ""
        kind = "Condition of the approval" if x["credit_decision_id"] else FROM.get(x["provided_by"], "")
        rows.append([f"{x['name']}{'' if x['mandatory'] else ' (optional)'}", kind, f"{state}{note}"])
    return Section("Documents and conditions", table=Table(["Document", "From", "State"], rows, [0.38, 0.22, 0.4]))


def _tasks(r: Record, year: int) -> list[Section]:
    if not r.tasks:
        return []
    rows: Cells = []
    for t in r.tasks:
        state = {"open": "Late" if t["late"] else "Open", "done": "Done", "cancelled": "Cancelled", "closed": "Closed"}[t["status"]]
        about = f"\nAbout: {t['about_label']}" if t["about_label"] else ""
        answer = f"\nAnswer: {t['answer']}" if t["answer"] else ""
        rows.append([f"{t['what']}{about}{answer}", t["assignee_name"], t["asked_by_name"], day(t["due_on"], year), state])
    return [Section("Tasks", table=Table(["What", "With", "Asked by", "Due", "State"], rows, [0.42, 0.17, 0.17, 0.12, 0.12]))]


def _signing_and_booking(r: Record, year: int) -> list[Section]:
    out, d = [], r.deal
    if r.envelopes:
        rows: Cells = []
        for e in r.envelopes:
            state = (f"Signed by everyone on {day(e['completed_at'], year)}" if e["status"] == "completed" else
                     f"Waiting for {listed(e['waiting_for'])}" if e["status"] in ("sent", "partially_signed") and e["waiting_for"] else
                     _words(e["status"]))
            rows.append([e["title"], day(e["sent_at"], year), state])
        out.append(Section("Signatures", table=Table(["Document", "Sent", "State"], rows, [0.4, 0.2, 0.4])))
    if d["booked_on"]:
        facts = [("Booked on", day(d["booked_on"], year)), ("Reference", d["core_reference"]),
                 ("Paid out", money(d["disbursed_amount"], d["currency"]) + (f" on {day(d['disbursed_on'], year)}" if d["disbursed_on"] else ""))]
        if d["closed_on"]:
            facts.append(("Account closed on", day(d["closed_on"], year)))
        out.append(Section("Booking", facts=facts))
    return out


def build(r: Record, made_by: str) -> Report:
    d, s, year = r.deal, standing(r), r.deal["now"].year
    lends = d["pricing"] != "pays_customer"
    return Report(
        bank=d["bank"], client=d["client"] or "Client",
        subtitle=f"{d['product'] or 'Deal'}, ref {d['reference']}, started {day(d['started_at'])}",
        standing=s, done=[None if x["id"] == d["current_stage_id"] and d["status"] == "active" else x["status"] == "completed" for x in _needed(r)],
        sections=[_terms(d), *([_client(d), _credit(r, year)] if lends else []), _stages(r, year), _documents(r, year),
                  *_tasks(r, year), *_signing_and_booking(r, year)],
        footer=f"For staff of {d['bank']} only. Made from the live record on {day(d['now'])} at {d['now']:%H:%M} "
               f"({d['timezone'].split('/')[-1].replace('_', ' ')} time) for {made_by}.",
        file_name=f"Proposal {d['reference']} {d['now']:%Y-%m-%d}.pdf")
