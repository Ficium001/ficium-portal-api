"""What an offer says about its price besides the rate: fees, the reference rate, late payment.

One shape everywhere (marketplace.bid.fee_structure, db/111): a person's offer, the bank API,
Autobid rules and a bank's own decision engine. The database checks it again and works out the
APR from it, so a fee that is left out here is an APR that is too low on the client's screen.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

MAX_FEES = 12
MAX_LATE_CHARGES = 500


class Fee(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=60)
    type: Literal["fixed", "percent"]
    value: float = Field(gt=0, allow_inf_nan=False)
    when: Literal["upfront", "monthly"] = "upfront"


class Reference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=40)
    margin_pct: float = Field(ge=-100, le=100)


class FeeStructure(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fees: list[Fee] = Field(default_factory=list, max_length=MAX_FEES)
    reference: Reference | None = None
    late_charges: str | None = Field(default=None, max_length=MAX_LATE_CHARGES)


_FEES = TypeAdapter(list[Fee])


def read_fees(value: Any) -> list[dict[str, Any]]:
    """The fees as an offer carries them, or ValueError in words. The same rules as
    marketplace.bid_terms, so a rule or an engine hears about it before there is an offer."""
    try:
        fees = _FEES.validate_python(value)
    except ValidationError:
        raise ValueError(
            "fees must be a list; each needs a label (up to 60 characters), a type (fixed or "
            "percent), a value above 0 and when it is paid (upfront or monthly)") from None
    if len(fees) > MAX_FEES:
        raise ValueError(f"fees must be a list of at most {MAX_FEES}")
    for f in fees:
        if not f.label.strip():
            raise ValueError("every fee needs a label")
        if f.type == "percent" and (f.value > 100 or f.when == "monthly"):
            raise ValueError(
                f"the fee {f.label!r}: a percentage is at most 100 and taken once, upfront")
    return [f.model_dump() for f in fees]


def read_reference(value: Any) -> dict[str, Any]:
    try:
        return Reference.model_validate(value).model_dump()
    except ValidationError:
        raise ValueError(
            "a reference rate needs its code and margin_pct (percentage points)") from None


def read_late_charges(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= MAX_LATE_CHARGES:
        raise ValueError(f"late_charges must be text of at most {MAX_LATE_CHARGES} characters")
    return value.strip()


def monthly_total(fees: list[dict[str, Any]] | None) -> float:
    return sum(float(f["value"]) for f in fees or [] if f.get("when") == "monthly")


def upfront_total(fees: list[dict[str, Any]] | None, amount: float) -> float:
    return sum(float(f["value"]) * (amount / 100 if f["type"] == "percent" else 1)
               for f in fees or [] if f.get("when", "upfront") == "upfront")
