# ruff: noqa: E501  (sentences read better on one line)
"""What the bank API answers: one model per answer.

They are the contract. FastAPI builds each answer from its model, so a field that is not here never
leaves this service, and /v1/docs is made from the same models, so the reference cannot say anything
else. Every field has a sentence and an example; put together, the examples are the sample answers in
the reference (reference.py). tests/test_reference.py checks both.

Amounts and rates are numbers, times are UTC. A field with nothing to say is null, never left out,
except in `facts`. Allowed values are listed for the reader and not enforced on the way out: a new
state in the database must not turn a good answer into a 500.
"""
from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

# One story runs through all the examples: this request, bid, deal and stage.
REQUEST = "3f8a1b2c-5d4e-4f60-9a71-0b2c3d4e5f60"
BID = "9c1d7e2a-8b3f-4c5d-a6e7-1f2a3b4c5d6e"
DEAL = "77aa4c10-2b9d-4e8f-b1c3-5d6e7f809a1b"
STAGE = "e763c843-e64f-4d09-af02-74058f99455c"
NEXT_STAGE = "515b96d5-e035-4d42-87bb-75070733b87b"

QUOTE = {"apr": 0.0918, "apr_label": "APR", "apr_note": "The yearly cost of the loan, with every fee counted.",
         "apr_method": "nominal", "pricing": "instalment_loan", "monthly_repayment": 5159.31, "monthly_fees": 0,
         "monthly_total": 5159.31, "upfront_fees": 2500, "total_repaid": 312058.6, "cost_of_credit": 62058.6,
         "fees": [{"label": "Processing fee", "when": "upfront", "amount": 2500}]}
FEES = {"fees": [{"label": "Processing fee", "type": "percent", "value": 1, "when": "upfront"}]}


# Always UTC, whatever time zone the database session is in.
Time = Annotated[dt.datetime, AfterValidator(lambda at: at.astimezone(dt.UTC))]


def f(description: str, example: Any, default: Any = None, *, values: str = "") -> Any:
    """One field: what it means, an example, and the values it can have."""
    extra: Any = {"enum": values.split()} if values else None
    return Field(default, description=description, examples=[example], json_schema_extra=extra)


class Answer(BaseModel):
    # Every field is always there, so the reference calls none of them optional.
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class _Page(Answer):
    total: int = f("How many there are in all.", 1, 0)
    limit: int = f("How many this answer can hold.", 20, 20)
    next_cursor: str | None = f("Send it as `cursor` for the next page. Null: this is the last.", None)


# ── Requests ─────────────────────────────────────────────────────────────────

class Facts(BaseModel):
    """What the client told us, and what Ficium worked out. Only what is known is listed."""
    product: str | None = f("Product type.", "personal_loan")
    amount: float | None = f("Amount asked for.", 250000)
    term_months: int | None = f("Term asked for.", 60)
    currency: str | None = f("Currency of the amount asked for. Income and repayments are in your market's own.", "MUR")
    department: str | None = f("Key of the department of your bank it went to, if you send requests to departments.", "private")
    risk_tier: str | None = f("The client's tier, A is best: yours if your bank set its own under Setup › Client tiers, "
                              "otherwise Ficium's. Left out if the client fits none.", "B")
    ficium_score: float | None = f("Ficium's score.", 712)
    kyc_verified: bool | None = f("Ficium checked who the client is.", True)
    income_verified: bool | None = f("Somebody checked the income. Not the identity: that is `kyc_verified`.", False)
    income_basis: str | None = f("Who vouches for the income: `told` by the client, `payslip_provided` "
                                 "(nobody has checked it), or `checked`.", "told")
    employment_status: str | None = f("Employed, self-employed and so on.", "employed")
    employment_type: str | None = f("Permanent, contract and so on.", "permanent")
    years_employed: float | None = f("Years in the present job.", 6)
    gross_monthly_income: float | None = f("Income a month before tax.", 85000)
    income_currency: str | None = f("Currency the client is paid in. If it isn't the loan's, repayments move "
                                    "with the exchange rate.", "MUR")
    dsr_current_pct: float | None = f("Share of income that goes to debt today, in percent.", 12)
    dsr_post_pct: float | None = f("The same with this loan added, interest included at an example rate.", 18)
    has_existing_loans: bool | None = f("The client has other loans.", True)
    existing_monthly_repayment: float | None = f("What those cost a month.", 10200)
    net_worth_band: str | None = f("Net worth, as one of your own ranges (Setup › Client tiers).", "10M-25M")
    affordability_score: float | None = f("Ficium's affordability score.", 74)
    age: float | None = f("Age in years.", 38)
    joint: bool | None = f("Several people ask together. Income, repayments and net worth here are then everyone's, or the first "
                           "person's if your bank chose so under Setup › Client tiers. Each person's own are in `people`.", False)
    collateral_type: str | None = f("What secures the loan.", "vehicle")
    ltv_pct: float | None = f("Loan as a share of what secures it, in percent.", 80)
    risk_appetite: str | None = f("Savings and investments: how much risk the client accepts.", "moderate")
    investment_horizon: str | None = f("Savings and investments: for how long.", "5_10_years")
    liquidity_pref: str | None = f("Savings and investments: how soon the money may be needed.", "within_a_year")
    interest_payment: str | None = f("Deposits: when the client wants the interest: `quarterly`, `half_yearly`, `yearly` "
                                     "or `at_maturity`.", "at_maturity")
    target_amount: float | None = f("Savings and investments: the amount aimed for.", 1000000)
    monthly_contribution: float | None = f("Savings and investments: what goes in a month.", 5000)


_FACTS: dict[str, Any] = {"product": "personal_loan", "amount": 250000, "term_months": 60, "currency": "MUR",
                          "risk_tier": "B", "ficium_score": 712, "gross_monthly_income": 85000}


class Person(BaseModel):
    role: str = f("`first`: the one who asked. The others joined them.", "co_applicant", ..., values="first co_applicant guarantor")
    kyc_verified: bool | None = f("Ficium checked who they are.", True)
    age: float | None = f("Age in years.", 34)
    employment_status: str | None = f("Employed, self-employed and so on.", "employed")
    employment_type: str | None = f("Permanent, contract and so on.", "permanent")
    years_employed: float | None = f("Years in the present job.", 6)
    gross_monthly_income: float | None = f("Income a month before tax.", 65000)
    income_currency: str | None = f("Currency they are paid in.", "MUR")
    income_amount: float | None = f("The income in that currency, if it isn't your market's.", None)
    income_basis: str | None = f("Who vouches for the income, as in `facts`.", "told")
    has_existing_loans: bool | None = f("They have other loans.", False)
    existing_monthly_repayment: float | None = f("What those cost a month.", 0)
    existing_loan_balance: float | None = f("What is left to pay on them.", None)
    risk_tier: str | None = f("Ficium's tier for them alone, A is best.", "A")


PEOPLE: Any = Field(default_factory=list, description="Everyone on a joint request with their own figures, the one who asked first. Empty when one person asks. "
               "A loan two of them declared is counted twice in the totals.",
               examples=[[{"role": "first", "gross_monthly_income": 85000}, {"role": "co_applicant", "gross_monthly_income": 65000}]])


TIER: dict[str, Any] = {"source": "bank", "code": "B", "name": "Strong"}


class ClientTier(BaseModel):
    source: str = f("Who sorted the client: `bank` if your bank set its own tiers, otherwise `ficium`.", "bank", ..., values="bank ficium")
    code: str | None = f("The tier's letter, A is best. Null: the client fits none of your tiers.", "B")
    name: str | None = f("Your name for it.", "Strong")


DEPARTMENT: dict[str, Any] = {"key": "private", "name": "Private banking", "owner": "Anjali Doe"}


class RequestDepartment(BaseModel):
    key: str = f("The department's key. It never changes, even if the name does.", "private", ...)
    name: str = f("Its name.", "Private banking", ...)
    owner: str | None = f("Who looks after the request. Null: nobody yet.", "Anjali Doe")


class OpenRequest(Answer):
    request_id: uuid.UUID = f("The request. You send it back with your bid.", REQUEST, ...)
    product_type: str | None = f("Product type.", "personal_loan")
    status: str | None = f("Always `open` in this list.", "open")
    bid_window_closes_at: Time | None = f("Last moment to bid.", "2027-01-08T14:00:00Z")
    created_at: Time | None = f("When the client asked.", "2027-01-05T09:12:44Z")
    updated_at: Time | None = f("When it last changed.", "2027-01-05T09:12:44Z")
    test: bool = f("Your bank made it to test with. No client did.", False, False)
    allocation_mode: str | None = f("Who splits a mixed portfolio, if it is one.", None, values="client_specified institution_decides")
    client_tier: ClientTier | None = f("The client's tier for your bank.", TIER)
    department: RequestDepartment | None = f("Where it went inside your bank, if you send requests to departments.", DEPARTMENT)
    section: RequestDepartment | None = f("The same as `department`, under its older name.", DEPARTMENT)
    facts: Facts = Field(..., description="The client's figures. A fact we do not have is left out.", examples=[_FACTS])
    people: list[Person] = PEOPLE
    already_bid: bool = f("Your bank has a bid on it.", False, False)


class RequestList(_Page):
    requests: list[OpenRequest] = f("The requests, newest first.", None, [])


# ── Bids ─────────────────────────────────────────────────────────────────────

class Bid(Answer):
    id: uuid.UUID = f("The bid.", BID, ...)
    request_id: uuid.UUID = f("The request it is for.", REQUEST, ...)
    status: str = f("Where it stands.", "submitted", ..., values="submitted under_review accepted rejected expired withdrawn")
    closed_reason: str | None = f("Why it ended without a deal.", None, values="another_offer withdrawn lapsed client_cancelled no_decision bank_declined client_withdrew")
    product_type: str | None = f("Product type.", "personal_loan")
    currency: str | None = f("Currency of every amount.", "MUR")
    amount_requested: float | None = f("What the client asked for.", 250000)
    amount_offered: float = f("What you offered.", 250000, ...)
    rate: float = f("Yearly rate as a fraction: 0.0875 is 8.75 %.", 0.0875, ...)
    rate_type: str = f("Fixed or variable.", "fixed", ..., values="fixed variable")
    term_months: int = f("Term in months.", 60, ...)
    rate_valid_days: int | None = f("How many days the offer stands.", 30)
    conditions: str | None = f("Your conditions, as the client reads them.", "Subject to income verification.")
    counter_reason: str | None = f("Why you offered less than was asked, if you did.", None)
    fee_structure: dict[str, Any] | None = f("Your fees, with `quote`: the instalment, total cost and APR Ficium worked out from them.", {**FEES, "quote": QUOTE})
    ficium_risk_tier: str | None = f("Ficium's risk tier for the request.", "B")
    client_tier: ClientTier | None = f("The client's tier when you made the bid.", TIER)
    submitted_at: Time = f("When it was placed.", "2027-01-05T10:02:11Z", ...)
    updated_at: Time | None = f("When it last changed.", "2027-01-05T10:02:11Z")
    expires_at: Time | None = f("When the offer lapses.", "2027-02-04T10:02:11Z")
    accept_by: Time | None = f("Last moment the client can accept it.", "2027-01-15T14:00:00Z")
    version: int = f("Goes up by one with each improvement.", 1, 1)


class BidList(_Page):
    bids: list[Bid] = f("Your bids, newest first.", None, [])


class BidSent(Answer):
    id: uuid.UUID | None = f("The bid. Null while a colleague still has to approve it.", BID)
    action_id: uuid.UUID | None = f("The entry in your approvals and audit log.", "16ea80be-ae2d-462f-8189-90938924c159")
    status: str = f("`submitted`: the client has it. `pending_approval`: a colleague approves it first.", "submitted", ..., values="submitted pending_approval")


class BidAnswer(Answer):
    accepted_at: Time = f("When the client accepted.", "2027-01-04T06:12:00Z", ...)
    due_at: Time | None = f("When your answer was due. The client saw this date.", "2027-01-11T19:59:59Z")
    answer: str | None = f("Your answer. `withdrawn`: the client left first.", "confirmed", values="confirmed declined withdrawn")
    reason: str | None = f("Why you declined.", None, values="repayments_too_high information_unconfirmed repayment_history client_unreachable other")
    reason_text: str | None = f("The reason as the client reads it.", None)
    answered_at: Time | None = f("When you answered.", "2027-01-08T11:20:00Z")
    money: str | None = f("Whether the money arrived, as the client says.", None, values="arrived not_yet different")
    money_amount: float | None = f("What the client received, if it was a different amount.", None)
    money_at: Time | None = f("When the client said so.", None)


# ── Clients ──────────────────────────────────────────────────────────────────

class CoApplicant(BaseModel):
    role: str = f("Borrows with the client, or stands surety.", "co_applicant", ..., values="co_applicant guarantor")
    full_name: str | None = f("Name.", "Dev Ramdin")
    email: str | None = f("Email.", "dev@example.com")
    phone: str | None = f("Phone.", "+230 5555 0102")
    address: str | None = f("Address.", "1 Royal Road, Curepipe")
    date_of_birth: dt.date | None = f("Date of birth.", "1992-03-04")
    document_number: str | None = f("ID number.", "R0403921234567")


class Client(Answer):
    bid_id: uuid.UUID = f("Your accepted bid.", BID, ...)
    request_id: uuid.UUID = f("The client's request.", REQUEST, ...)
    loan_id: uuid.UUID | None = f("The deal that opened when the client accepted.", DEAL)
    revealed_at: Time | None = f("When the client accepted.", "2027-01-06T09:30:00Z")
    full_name: str | None = f("Name.", "Asha Ramdin")
    email: str | None = f("Email.", "asha@example.com")
    phone: str | None = f("Phone.", "+230 5555 0101")
    address: str | None = f("Address.", "1 Royal Road, Curepipe")
    date_of_birth: dt.date | None = f("Date of birth.", "1988-04-12")
    document_label: str | None = f("What the ID number is.", "NIC")
    document_number: str | None = f("ID number.", "R1204881234567")
    facts: Facts = Field(default_factory=Facts, description="The figures given with the request, named as in `GET /v1/requests`.", examples=[_FACTS])
    co_applicants: list[CoApplicant] = Field(default_factory=list, description="Who else is on the deal. Empty when one person asked.",
                                             examples=[[{"role": "co_applicant", "full_name": "Dev Ramdin", "email": "dev@example.com"}]])
    people: list[Person] = PEOPLE


# ── Deals ────────────────────────────────────────────────────────────────────

class _DealBase(Answer):
    loan_id: uuid.UUID = f("The deal.", DEAL, ...)
    bid_id: uuid.UUID = f("The bid that won it.", BID, ...)
    request_id: uuid.UUID = f("The client's request.", REQUEST, ...)
    status: str = f("Where the deal stands.", "active", ..., values="active completed declined withdrawn")
    test: bool = f("It came from a test request.", False, False)
    product_type: str | None = f("Product type.", "personal_loan")
    currency: str | None = f("Currency of every amount.", "MUR")
    deal_amount: float = f("Amount agreed.", 250000, ...)
    deal_rate: float = f("Yearly rate agreed, as a fraction.", 0.085, ...)
    deal_term_months: int = f("Term agreed.", 60, ...)
    started_at: Time = f("When the client accepted.", "2027-01-06T09:30:00Z", ...)
    updated_at: Time | None = f("When anything about it last changed: a stage, a document, the booking.", "2027-01-06T09:30:00Z")
    completed_at: Time | None = f("When the last stage was done.", None)
    closed_at: Time | None = f("When it ended without a booking.", None)
    closed_reason: str | None = f("Why it ended.", None)
    stage_id: uuid.UUID | None = f("The stage it is at. Send it to complete the stage.", STAGE)
    stage_key: str | None = f("What kind of stage that is.", "credit_docs", values="credit_docs offer_letter legal_review board_approval disbursement custom")
    stage_label: str | None = f("Its name in your workflow.", "Client documents")


class DealSummary(_DealBase):
    core_reference: str | None = f("Your core banking reference, once booked.", None)


class DealList(_Page):
    deals: list[DealSummary] = f("Your deals, newest first.", None, [])


class Stage(Answer):
    stage_id: uuid.UUID = f("The stage.", STAGE, ...)
    stage_key: str | None = f("What kind of stage it is.", "credit_docs")
    label: str | None = f("Its name in your workflow.", "Client documents")
    position: int = f("Its place, from 1.", 1, ...)
    status: str = f("Where it stands.", "active", ..., values="pending active awaiting_approval completed skipped blocked")
    requires_maker_checker: bool = f("A second person approves it in the portal.", False, False)
    department: str | None = f("The department of your bank that does it.", "Documentation")
    credit_decision: bool = f("The credit decision stage: it ends with `POST .../credit-decision`.", False, False)
    started_at: Time | None = f("When it began.", "2027-01-06T09:30:00Z")
    due_at: Time | None = f("When it should be done.", "2027-01-11T09:30:00Z")
    completed_at: Time | None = f("When it was done.", None)


class Document(Answer):
    document_id: uuid.UUID = f("The document.", "2cb1f907-5c0e-43be-b3f8-0185ba716c74", ...)
    name: str = f("What is asked for.", "Last 3 payslips", ...)
    document_type: str | None = f("Its type.", "payslip")
    provided_by: str | None = f("Who brings it.", "borrower", values="borrower bank third_party")
    mandatory: bool = f("The stage cannot be completed without it.", True, True)
    status: str = f("Where it stands.", "received", ..., values="required received verified rejected waived")
    stage_id: uuid.UUID | None = f("The stage that needs it.", STAGE)
    credit_condition: bool = f("It comes from a condition of the credit decision.", False, False)
    uploaded_at: Time | None = f("When it was uploaded.", "2027-01-07T08:15:00Z")
    reviewed_at: Time | None = f("When your staff reviewed it.", None)


class _Decision(Answer):
    outcome: str = f("The decision.", "approved_with_conditions", ..., values="approved approved_with_conditions referred_back declined")
    conditions: list[str] = f("Conditions, if any. Each is a required document at payout.", ["Proof of income"], [])
    reason: str | None = f("Why it was referred back or declined.", None)
    external_reference: str | None = f("The reference in your credit system.", "CR-2027-0042")
    decided_at: Time | None = f("When it was decided.", "2027-01-12T15:20:00Z")


class Decision(_Decision):
    source: str | None = f("Where it was decided or recorded.", "api", values="engine portal api")
    superseded_at: Time | None = f("When the deal was sent back before it. Credit then decides again, and this one no longer counts.", None)


class _Booked(Answer):
    core_reference: str = f("The account in your core banking system.", "LN-000817", ...)
    booked_on: dt.date = f("Booking date.", "2027-01-20", ...)
    disbursed_amount: float = f("Amount paid out.", 250000, ...)
    disbursed_on: dt.date | None = f("Date paid out.", "2027-01-20")
    monthly_amount: float | None = f("Regular contribution, for savings and investment plans.", None)
    term_months: int | None = f("Term booked, when it differs from the deal.", None)
    closed_on: dt.date | None = f("When the account ended.", None)
    closure_reason: str | None = f("Why it ended.", None)


class DealBooking(_Booked):
    pass


class Deal(_DealBase):
    rate_type: str = f("Fixed or variable.", "fixed", ..., values="fixed variable")
    fee_structure: dict[str, Any] | None = f("The fees accepted, with `quote`.", {**FEES, "quote": QUOTE})
    conditions: str | None = f("The conditions accepted.", "Subject to income verification.")
    counter_reason: str | None = f("Why you offered less than was asked, if you did.", None)
    stages: list[Stage] = f("Every stage, in order.", None, [])
    documents: list[Document] = f("Every document asked for.", None, [])
    credit_decisions: list[Decision] = f("Every credit decision, newest first.", None, [])
    booking: DealBooking | None = Field(None, description="The booking, once recorded.")


class StageMoved(Answer):
    loan_id: uuid.UUID = f("The deal.", DEAL, ...)
    stage_id: uuid.UUID = f("The stage you completed.", STAGE, ...)
    stage_key: str | None = f("What kind of stage it is.", "credit_docs")
    status: str = f("`completed`, or `awaiting_approval` when a colleague approves it in the portal first.", "completed", ..., values="completed awaiting_approval")
    pipeline_completed: bool = f("That was the last stage: the deal can be booked.", False, False)
    next_stage_id: uuid.UUID | None = f("The stage that is active now.", NEXT_STAGE)


class DecisionRecorded(_Decision):
    loan_id: uuid.UUID = f("The deal.", DEAL, ...)
    stage_id: uuid.UUID | None = f("The credit decision stage.", STAGE)
    deal_status: str | None = f("Where the deal stands now.", "active", values="active completed declined withdrawn")
    next_stage_id: uuid.UUID | None = f("The stage that is active now.", NEXT_STAGE)


class _Needs(Answer):
    monthly_amount: bool = f("Send `monthly_amount` with the booking.", False, False)
    term_months: bool = f("Send `term_months` with the booking.", False, False)


class BookingNeeds(Answer):
    loan_id: uuid.UUID = f("The deal.", DEAL, ...)
    requires: _Needs = Field(..., description="Which optional fields this deal needs.")


class Booking(_Booked):
    loan_id: uuid.UUID = f("The deal.", DEAL, ...)
    notes: str | None = f("Your note.", None)
    corrected_count: int = f("How often it was corrected.", 0, 0)
    created_at: Time | None = f("When it was recorded.", "2027-01-20T11:05:31Z")
    updated_at: Time | None = f("When it last changed.", "2027-01-20T11:05:31Z")


# ── Figures ──────────────────────────────────────────────────────────────────

class BidFigures(Answer):
    total_bids: int = f("Bids placed.", 48, 0)
    accepted_bids: int = f("Accepted by a client.", 11, 0)
    rejected_bids: int = f("The client chose another bank.", 21, 0)
    pending_bids: int = f("Still with the client.", 9, 0)
    expired_bids: int = f("Lapsed.", 5, 0)
    withdrawn_bids: int = f("Taken back by you.", 2, 0)
    avg_rate: float | None = f("Average rate offered, as a fraction.", 0.0912)
    avg_amount: float | None = f("Average amount offered.", 312500)
    total_accepted_value: float | None = f("Amount of the accepted bids together.", 3150000)
    acceptance_rate_pct: float = f("Accepted, in percent of all.", 22.9, 0.0)


class DealFigures(Answer):
    total_pipelines: int = f("Deals started.", 11, 0)
    completed_pipelines: int = f("Every stage done.", 6, 0)
    active_pipelines: int = f("Still running.", 4, 0)
    avg_deal_amount: float | None = f("Average amount.", 286363.64)
    avg_deal_rate: float | None = f("Average rate, as a fraction.", 0.0894)
    avg_completion_days: float | None = f("Average days from accepted to done.", 12.5)


class Figures(Answer):
    period_days: int = f("How many days this covers.", 30, 30)
    bids: BidFigures = Field(..., description="Your bids.")
    pipelines: DealFigures = Field(..., description="Your deals.")


# ── Testing ──────────────────────────────────────────────────────────────────

class TestAnswered(Answer):
    __test__ = False
    request_id: uuid.UUID = f("The test request.", REQUEST, ...)
    answer: str = f("What its client did.", "accept", ..., values="accept reject cancel")
    bid_id: uuid.UUID | None = f("Your bid on it.", BID)
    loan_id: uuid.UUID | None = f("The deal that started. Null without one.", DEAL)
