# =============================================================================
# ficium-portal-api — Auto-Bid rule language: validation + evaluation (inst:autobid)
#
# Rules are declarative JSON condition trees over a CLOSED vocabulary of the
# anonymous request facts Ficium already shares with banks (app/core/
# autobid_facts.py builds them; the same object goes to a bank's own decision
# engine and to GET /v1/requests). Never user-supplied code. This module is the
# single authority for:
#
#   validate_predicate / validate_action / validate_guardrails
#       Structural + vocabulary validation at write time (422 on violation).
#   matches(predicate, facts)
#       Pure evaluator, the SAME function the engine runs, so approval-time
#       validation and run-time evaluation can never drift.
#   price(action, facts)
#       The bid a matching rule makes for a request (rate, amount, term).
#   select_winning_rule(candidates, facts)
#       One rule fires per (bank, request): lowest priority number wins, ties by
#       oldest approval, then rule id.
#
# Fail closed, three-valued: a condition on a fact the request does not carry is
# UNKNOWN, not false. UNKNOWN never matches, and stays UNKNOWN under `not`, so
# {"not": {"field": "age", ...}} cannot match a request with no age. A rule only
# fires on facts that are actually there.
# =============================================================================

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Any, TypeGuard

from .counter_offer import REASONS, BankLimits, eligible, repayment_share
from .fees import monthly_total, read_fees, read_late_charges, upfront_total

# ---------------------------------------------------------------------------
# Closed vocabulary: field -> (python types of the value, kind)
#   kind "num"  : eq, in, between, lte, gte
#   kind "str"  : eq, in
#   kind "bool" : eq
#   kind "tier" : eq, in, lte, gte  (A best ... D weakest; "lte B" = A or B)
# ---------------------------------------------------------------------------

PRODUCT_TYPES = (
    "sme_loan",
    "personal_loan",
    "mortgage",
    "fixed_deposit",
    "savings_account",
    "credit_card",
    "business_account",
    "investment_account",
    "leasing",
    "overdraft",
    "business_loan",
    "equities",
    "unit_trust",
    "savings_plan",
    "government_bonds",
    "offshore_investment",
    "mixed_portfolio",
)
RISK_TIERS = ("A", "B", "C", "D")
"""Ficium's own tiers: what a bank reads until it sets its own (db/140, core/client_tiers.py)."""
TIER_LETTERS = ("A", "B", "C", "D", "E", "F")
"""Every letter a tier can have. That the bank has the tier is checked where a rule is saved."""

INTEREST_PAYMENTS = ("quarterly", "half_yearly", "yearly", "at_maturity")
INTEREST_PRODUCTS = frozenset({"fixed_deposit"})
"""The products whose clients are asked when they want their interest."""

FIELDS: dict[str, str] = {
    # the request
    "product": "str",
    # The department of the bank it went to (db/150). Left out when requests go to one shared list.
    "department": "str",
    "amount": "num",
    "term_months": "num",
    "currency": "str",
    # Ficium's assessment
    "risk_tier": "tier",
    "ficium_score": "num",
    # verification
    "kyc_verified": "bool",
    "income_verified": "bool",
    "income_basis": "str",
    # employment and income
    "employment_status": "str",
    "employment_type": "str",
    "years_employed": "num",
    "gross_monthly_income": "num",
    "income_currency": "str",
    # affordability and existing debt
    "dsr_current_pct": "num",
    "dsr_post_pct": "num",
    "has_existing_loans": "bool",
    "existing_monthly_repayment": "num",
    # A stand-in just inside the client's range: exact on the bank's own limits only (db/142).
    "net_worth": "num",
    "affordability_score": "num",
    # borrower
    "age": "num",
    # Somebody asks with them (db/148). Income and debts are then whatever the bank chose to read.
    "joint": "bool",
    # security
    "collateral_type": "str",
    "ltv_pct": "num",
    # saving and investing
    "risk_appetite": "str",
    "investment_horizon": "str",
    "liquidity_pref": "str",
    # When a deposit's interest is paid: one of INTEREST_PAYMENTS.
    "interest_payment": "str",
    "target_amount": "num",
    "monthly_contribution": "num",
}

RANGE_OPS = frozenset({"between", "lte", "gte"})
OPS_BY_KIND: dict[str, frozenset[str]] = {
    "num": frozenset({"eq", "in", "between", "lte", "gte"}),
    "str": frozenset({"eq", "in"}),
    "bool": frozenset({"eq"}),
    "tier": frozenset({"eq", "in", "lte", "gte"}),
}
LOGICAL_KEYS = frozenset({"all", "any", "not"})

MAX_TREE_DEPTH = 6
MAX_CONDITIONS = 40
MAX_IN_ITEMS = 50
MAX_STR_LEN = 80


class RuleValidationError(ValueError):
    """Predicate/action/guardrails failed closed-vocabulary validation."""


def _is_num(v: Any) -> TypeGuard[float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check_value(kind: str, field: str, v: Any, path: str) -> None:
    if kind == "num":
        if not _is_num(v):
            raise RuleValidationError(f"{path}: {field} needs a number")
    elif kind == "bool":
        if not isinstance(v, bool):
            raise RuleValidationError(f"{path}: {field} needs true or false")
    elif kind == "tier":
        if v not in TIER_LETTERS:
            raise RuleValidationError(f"{path}: tier must be one of {', '.join(TIER_LETTERS)}")
    else:
        if not isinstance(v, str) or not v.strip() or len(v) > MAX_STR_LEN:
            raise RuleValidationError(f"{path}: {field} needs text of 1-{MAX_STR_LEN} characters")
        if field == "product" and v not in PRODUCT_TYPES:
            raise RuleValidationError(f"{path}: unknown product {v!r}")
        if field == "interest_payment" and v not in INTEREST_PAYMENTS:
            raise RuleValidationError(f"{path}: interest is paid {', '.join(INTEREST_PAYMENTS)}")


# ---------------------------------------------------------------------------
# Predicate validation
# ---------------------------------------------------------------------------


def ops_for(field: str) -> frozenset[str]:
    return RANGE_OPS if field == "net_worth" else OPS_BY_KIND[FIELDS[field]]


def _validate_leaf(node: dict[str, Any], path: str) -> None:
    if set(node.keys()) - {"field", "op", "value"}:
        raise RuleValidationError(f"{path}: unexpected keys in condition")
    field, op, value = node.get("field"), node.get("op"), node.get("value")
    if field not in FIELDS:
        raise RuleValidationError(f"{path}: unknown field {field!r}")
    kind = FIELDS[field]
    if op not in ops_for(field):
        raise RuleValidationError(f"{path}: operator {op!r} is not valid for {field}")

    if op == "in":
        if not isinstance(value, list) or not value or len(value) > MAX_IN_ITEMS:
            raise RuleValidationError(f"{path}: 'in' needs a list of 1-{MAX_IN_ITEMS} values")
        for i, v in enumerate(value):
            _check_value(kind, field, v, f"{path}.value[{i}]")
    elif op == "between":
        if not isinstance(value, list) or len(value) != 2 or not all(_is_num(v) for v in value):
            raise RuleValidationError(f"{path}: 'between' needs [low, high]")
        if value[0] > value[1]:
            raise RuleValidationError(f"{path}: 'between' needs low <= high")
    else:
        _check_value(kind, field, value, f"{path}.value")


def _walk(node: Any, path: str, depth: int, counter: list[int]) -> None:
    if depth > MAX_TREE_DEPTH:
        raise RuleValidationError(f"{path}: conditions nested deeper than {MAX_TREE_DEPTH}")
    if not isinstance(node, dict):
        raise RuleValidationError(f"{path}: each condition must be an object")
    logical = set(node.keys()) & LOGICAL_KEYS
    if logical:
        if len(node.keys()) != 1:
            raise RuleValidationError(f"{path}: a group has exactly one of all / any / not")
        key = logical.pop()
        child = node[key]
        if key == "not":
            _walk(child, f"{path}.not", depth + 1, counter)
            return
        if not isinstance(child, list) or not child:
            raise RuleValidationError(f"{path}.{key}: needs a non-empty list")
        for i, sub in enumerate(child):
            _walk(sub, f"{path}.{key}[{i}]", depth + 1, counter)
        return
    counter[0] += 1
    if counter[0] > MAX_CONDITIONS:
        raise RuleValidationError(f"more than {MAX_CONDITIONS} conditions")
    _validate_leaf(node, path)


def validate_predicate(predicate: Any) -> None:
    """Raise RuleValidationError unless the predicate is a valid condition tree."""
    _walk(predicate, "$", 0, [0])
    if not _mentions(predicate, "product"):
        # A rule with no product condition would bid on savings and loans alike.
        raise RuleValidationError("a rule must say which product(s) it bids on")


def rule_products(node: dict[str, Any]) -> set[str]:
    """Every product a valid rule can bid on (the values of its product eq / in conditions)."""
    if "all" in node or "any" in node:
        out: set[str] = set()
        for s in node.get("all") or node.get("any") or []:
            out |= rule_products(s)
        return out
    if "not" in node or node.get("field") != "product":
        return set()
    v = node.get("value")
    return {str(x) for x in v} if isinstance(v, list) else {str(v)}


def action_values_pct(action: dict[str, Any]) -> list[float]:
    """Every rate value the action holds, as written: % a year, or the margin in
    percentage points when the action prices from a reference rate."""
    out: list[float] = []
    if action.get("rate_pct") is not None:
        out.append(float(action["rate_pct"]))
    out += [float(v) for v in (action.get("rate_by_tier") or {}).values()]
    grid = action.get("grid")
    if grid:
        for rows in grid["rates"].values():
            out += [float(v) for row in rows for v in row if v is not None]
    if moves := action.get("interest_adjust"):
        out = [round(v + float(m), 4) for v in out for m in moves.values()]
    return out


def action_rates_pct(
    action: dict[str, Any], reference_rates: Mapping[str, float] | None = None
) -> list[float]:
    """Every rate the action can bid at today, in % a year. For a reference-priced
    action that is reference + each margin, so it needs the bank's current rates;
    an unknown reference gives an empty list (nothing can be priced)."""
    values = action_values_pct(action)
    ref = action.get("reference")
    if not ref:
        return values
    base = (reference_rates or {}).get(ref["code"])
    if base is None:
        return []
    return [round(base + v, 4) for v in values]


def action_reference_code(action: dict[str, Any]) -> str | None:
    ref = action.get("reference")
    return str(ref["code"]) if ref else None


def conditions_in(node: dict[str, Any]) -> list[dict[str, Any]]:
    """Every single condition of a predicate, whatever group it is in."""
    if "not" in node:
        return conditions_in(node["not"])
    for key in ("all", "any"):
        if key in node:
            return [c for sub in node[key] for c in conditions_in(sub)]
    return [node]


def _mentions(node: dict[str, Any], field: str) -> bool:
    if "all" in node:
        return any(_mentions(s, field) for s in node["all"])
    if "any" in node:
        return all(_mentions(s, field) for s in node["any"])
    if "not" in node:
        return False
    return bool(node.get("field") == field and node.get("op") in ("eq", "in"))


# ---------------------------------------------------------------------------
# Action: the bid a matching rule makes
#   {
#     "rate_pct": 11.9,                       # base rate, % a year (optional with a grid)
#     "rate_by_tier": {"A": 9.9, "B": 11.9},  # optional; overrides rate_pct per tier
#     "grid": {                               # optional rate card; replaces both above
#       "amount_bands": [0, 500000, 2000000], # lower bounds of each amount band, MUR
#       "term_bands":   [0, 60, 120],         # lower bounds of each term band, months
#       "rates": {"A": [[9.5, 9.9, 10.4],     # tier -> one row per amount band,
#                       [9.2, 9.6, 10.1],     #   one value per term band;
#                       [8.9, 9.3, null]],    #   null = don't bid in that cell
#                 "B": [...]}                 # a tier not listed = don't bid;
#                                             #   {"ANY": [...]} alone ignores the tier
#     },
#     "reference": {"code": "KEY_RATE"},      # optional: every value above is then a
#                                             #   MARGIN (percentage points, may be
#                                             #   negative) over the bank's current
#                                             #   reference rate (db/108)
#     "interest_adjust": {"quarterly": -0.4,  # optional, deposits only: points added to the
#                         "at_maturity": 0},  #   rate for when interest is paid. One left out =
#                                             #   don't bid
#     "rate_type": "fixed" | "variable",
#     "amount": {"mode": "requested" | "fixed" | "pct_of_requested" | "qualified",
#                "value": n},                 # qualified: the most the client qualifies
#                                             #   for under the bank's limits, at most the
#                                             #   amount asked (db/123, counter_offer.py)
#     "term":   {"mode": "requested" | "fixed", "value": n},
#     "rate_valid_days": 1-90,
#     "conditions": "text shown to the borrower" (optional, <= 1000)
#     "fees": [{"label", "type": "fixed" | "percent", "value", "when": "upfront" | "monthly"}],
#                                             # what the bank charges besides the rate; the
#                                             #   client sees them and they count in the APR
#     "late_charges": "what late payment costs" (optional; some markets require it)
#   }
# ---------------------------------------------------------------------------

_ACTION_KEYS = {
    "rate_pct",
    "rate_by_tier",
    "grid",
    "reference",
    "interest_adjust",
    "rate_type",
    "amount",
    "term",
    "rate_valid_days",
    "conditions",
    "fees",
    "late_charges",
}


def _rate_ok(v: Any) -> bool:
    return _is_num(v) and 0 < v <= 100


def _margin_ok(v: Any) -> bool:
    return _is_num(v) and -50 <= v <= 50


REFERENCE_CODE = re.compile(r"[A-Z][A-Z0-9_]{1,23}")
MAX_BANDS = 8
# A grid keyed by ANY prices on amount and term only (deposits, investments): the
# request's risk tier is not used, and a request without one can still be priced.
ANY_TIER = "ANY"


def _bands(v: Any, name: str, top: float) -> None:
    if (not isinstance(v, list) or not 1 <= len(v) <= MAX_BANDS
            or not all(_is_num(x) for x in v)):
        raise RuleValidationError(f"grid.{name} must be 1 to {MAX_BANDS} numbers")
    if v[0] != 0:
        raise RuleValidationError(f"grid.{name} must start at 0, so every request falls in a band")
    if any(b <= a for a, b in zip(v, v[1:], strict=False)) or v[-1] > top:
        raise RuleValidationError(f"grid.{name} must rise strictly and stay at most {top:,.0f}")


def _validate_grid(grid: Any, ok: Any, what: str) -> None:
    if not isinstance(grid, dict) or set(grid) != {"amount_bands", "term_bands", "rates"}:
        raise RuleValidationError("grid needs exactly amount_bands, term_bands and rates")
    _bands(grid["amount_bands"], "amount_bands", 1e12)
    _bands(grid["term_bands"], "term_bands", 480)
    rates = grid["rates"]
    if not isinstance(rates, dict) or not rates:
        raise RuleValidationError("grid.rates must have at least one row set")
    if ANY_TIER in rates:
        if len(rates) != 1:
            raise RuleValidationError(f"grid.rates uses either {ANY_TIER} or tiers, not both")
    elif set(rates) - set(TIER_LETTERS):
        raise RuleValidationError(
            f"grid.rates keys must be tiers {', '.join(TIER_LETTERS)} (or {ANY_TIER} alone)")
    n_a, n_t = len(grid["amount_bands"]), len(grid["term_bands"])
    priced = 0
    for tier, rows in rates.items():
        if (not isinstance(rows, list) or len(rows) != n_a
                or not all(isinstance(r, list) and len(r) == n_t for r in rows)):
            raise RuleValidationError(
                f"grid.rates.{tier} must have {n_a} row(s) of {n_t} value(s), one per band")
        for row in rows:
            for v in row:
                if v is None:
                    continue
                if not ok(v):
                    raise RuleValidationError(f"every grid value must be {what}, or empty")
                priced += 1
    if priced == 0:
        raise RuleValidationError("the grid has no rate in any cell, so it would never bid")


def band_index(bands: list[float], value: float) -> int:
    """Index of the band whose lower bound is the highest one <= value."""
    i = 0
    for n, lower in enumerate(bands):
        if value >= lower:
            i = n
    return i


def validate_action(action: Any) -> None:
    if not isinstance(action, dict):
        raise RuleValidationError("action must be an object")
    extra = set(action) - _ACTION_KEYS
    if extra:
        raise RuleValidationError(f"action has unexpected keys: {sorted(extra)}")
    grid = action.get("grid")
    required = ("rate_type", "amount", "term", "rate_valid_days")
    for k in required if grid is not None else ("rate_pct", *required):
        if k not in action:
            raise RuleValidationError(f"action needs {k}")
    ref = action.get("reference")
    if ref is not None:
        if (not isinstance(ref, dict) or set(ref) != {"code"}
                or not isinstance(ref["code"], str) or not REFERENCE_CODE.fullmatch(ref["code"])):
            raise RuleValidationError(
                "reference must be {\"code\": ...}: capitals, digits and _, 2 to 24 characters")
    ok = _margin_ok if ref is not None else _rate_ok
    what = ("a margin from -50 to +50 percentage points" if ref is not None
            else "a number above 0 and at most 100")
    if grid is not None:
        if action.get("rate_by_tier") is not None:
            raise RuleValidationError("use either a rate grid or rate_by_tier, not both")
        _validate_grid(grid, ok, what)
    if action.get("rate_pct") is not None or grid is None:
        if not ok(action.get("rate_pct")):
            raise RuleValidationError(f"rate_pct must be {what}")
    tiers = action.get("rate_by_tier")
    if tiers is not None:
        if not isinstance(tiers, dict) or not tiers or set(tiers) - set(TIER_LETTERS):
            raise RuleValidationError(f"rate_by_tier keys must be {', '.join(TIER_LETTERS)}")
        if not all(ok(v) for v in tiers.values()):
            raise RuleValidationError(f"every rate_by_tier value must be {what}")
    moves = action.get("interest_adjust")
    if moves is not None:
        if not isinstance(moves, dict) or not moves or set(moves) - set(INTEREST_PAYMENTS):
            raise RuleValidationError(
                f"interest_adjust keys must be {', '.join(INTEREST_PAYMENTS)}")
        if not all(_margin_ok(v) for v in moves.values()):
            raise RuleValidationError("every interest_adjust value must be from -50 to +50 points")
        # Over a reference rate the sum is checked when it is priced, as any margin.
        if ref is None and not all(_rate_ok(v) for v in action_values_pct(action)):
            raise RuleValidationError(
                "a rate with its interest_adjust must stay above 0 and at most 100")
    if action["rate_type"] not in ("fixed", "variable"):
        raise RuleValidationError("rate_type must be fixed or variable")

    amount = action["amount"]
    if not isinstance(amount, dict) or amount.get("mode") not in (
        "requested",
        "fixed",
        "pct_of_requested",
        "qualified",
    ):
        raise RuleValidationError(
            "amount.mode must be requested, fixed, pct_of_requested or qualified"
        )
    if amount["mode"] == "fixed" and not (_is_num(amount.get("value")) and amount["value"] > 0):
        raise RuleValidationError("amount.value must be above 0")
    if amount["mode"] == "pct_of_requested" and not (
        _is_num(amount.get("value")) and 0 < amount["value"] <= 100
    ):
        raise RuleValidationError("amount.value must be a percentage above 0 and at most 100")

    term = action["term"]
    if not isinstance(term, dict) or term.get("mode") not in ("requested", "fixed"):
        raise RuleValidationError("term.mode must be requested or fixed")
    if term["mode"] == "fixed" and not (
        isinstance(term.get("value"), int)
        and not isinstance(term["value"], bool)
        and 1 <= term["value"] <= 480
    ):
        raise RuleValidationError("term.value must be whole months from 1 to 480")

    days = action["rate_valid_days"]
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 90:
        raise RuleValidationError("rate_valid_days must be whole days from 1 to 90")
    cond = action.get("conditions")
    if cond is not None and (not isinstance(cond, str) or len(cond) > 1000):
        raise RuleValidationError("conditions must be text of at most 1000 characters")
    try:
        read_fees(action.get("fees") or [])
        if action.get("late_charges") is not None:
            read_late_charges(action["late_charges"])
    except ValueError as e:
        raise RuleValidationError(str(e)) from e


def validate_rule(predicate: Any, action: Any) -> None:
    """Both parts, and that they fit together."""
    validate_predicate(predicate)
    validate_action(action)
    if action.get("interest_adjust") and rule_products(predicate) - INTEREST_PRODUCTS:
        raise RuleValidationError(
            "rates by when interest is paid only work on a rule for deposits alone: "
            "other clients aren't asked")


# ---------------------------------------------------------------------------
# Guardrails (per rule; the bank-wide daily caps live in institution_config)
#   {"max_bids_per_day": int, "max_amount_per_day": number, "expires_at": "ISO date"?}
# ---------------------------------------------------------------------------


def validate_guardrails(guardrails: Any) -> None:
    if not isinstance(guardrails, dict):
        raise RuleValidationError("guardrails must be an object")
    extra = set(guardrails) - {"max_bids_per_day", "max_amount_per_day", "expires_at"}
    if extra:
        raise RuleValidationError(f"guardrails has unexpected keys: {sorted(extra)}")
    mbd = guardrails.get("max_bids_per_day")
    if not isinstance(mbd, int) or isinstance(mbd, bool) or not 1 <= mbd <= 10000:
        raise RuleValidationError("max_bids_per_day must be a whole number from 1 to 10000")
    mad = guardrails.get("max_amount_per_day")
    if not _is_num(mad) or mad <= 0:
        raise RuleValidationError("max_amount_per_day must be above 0")
    exp = guardrails.get("expires_at")
    if exp is not None:
        try:
            datetime.fromisoformat(str(exp))
        except ValueError as e:
            raise RuleValidationError("expires_at must be an ISO date or date-time") from e


# ---------------------------------------------------------------------------
# Evaluation (pure, three-valued: True / False / None = unknown)
# ---------------------------------------------------------------------------


def _tier_rank(t: Any) -> int | None:
    return TIER_LETTERS.index(t) if t in TIER_LETTERS else None


def _eval_leaf(node: dict[str, Any], facts: dict[str, Any]) -> bool | None:
    field, op, value = node["field"], node["op"], node["value"]
    actual = facts.get(field)
    if actual is None:
        return None
    kind = FIELDS[field]
    if kind == "tier":
        rank = _tier_rank(actual)
        if rank is None:
            return None
        if op == "eq":
            return actual == value
        if op == "in":
            return actual in value
        target = _tier_rank(value)
        assert target is not None
        return rank <= target if op == "lte" else rank >= target
    if kind == "num":
        if not _is_num(actual):
            return None
        if op == "eq":
            return bool(actual == value)
        if op == "in":
            return actual in value
        if op == "between":
            return bool(value[0] <= actual <= value[1])
        if op == "lte":
            return bool(actual <= value)
        return bool(actual >= value)
    if kind == "bool":
        return actual is value if isinstance(actual, bool) else None
    if not isinstance(actual, str):
        return None
    return actual == value if op == "eq" else actual in value


def evaluate(predicate: dict[str, Any], facts: dict[str, Any]) -> bool | None:
    """Kleene logic: unknown stays unknown unless the group is already decided."""
    if "all" in predicate:
        out: bool | None = True
        for sub in predicate["all"]:
            r = evaluate(sub, facts)
            if r is False:
                return False
            if r is None:
                out = None
        return out
    if "any" in predicate:
        any_out: bool | None = False
        for sub in predicate["any"]:
            r = evaluate(sub, facts)
            if r is True:
                return True
            if r is None:
                any_out = None
        return any_out
    if "not" in predicate:
        r = evaluate(predicate["not"], facts)
        return None if r is None else not r
    return _eval_leaf(predicate, facts)


def matches(predicate: dict[str, Any], facts: dict[str, Any]) -> bool:
    """True only when the rule definitely matches the facts that are there."""
    return evaluate(predicate, facts) is True


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PricedBid:
    rate_pct: float
    rate_type: str
    amount: float
    term_months: int
    rate_valid_days: int
    conditions: str | None
    # Why the amount is below what was asked. The client reads it.
    counter_reason: str | None = None
    fees: list[dict[str, Any]] = field(default_factory=list)
    late_charges: str | None = None
    # {"code", "margin_pct"} when the rate is one of the bank's reference rates plus a margin.
    reference_rate: dict[str, Any] | None = None

    def suggested(self) -> dict[str, Any]:
        """The bid as a bank's own decision engine receives it (docs/AUTOBID_DECISION_API.md)."""
        return {k: v for k, v in self.__dict__.items() if k != "counter_reason"}

    def fee_structure(self) -> dict[str, Any]:
        """As an offer carries it (core/fees.py)."""
        out: dict[str, Any] = {"fees": self.fees}
        if self.reference_rate:
            out["reference"] = self.reference_rate
        if self.late_charges:
            out["late_charges"] = self.late_charges
        return out


@dataclass(frozen=True)
class Pricing:
    """What pricing decided, and why. bid is None when no bid is made:
    declined=True means the rule's own grid says "don't bid" here (a choice the
    bank made); declined=False means the rule could not price the request."""

    bid: PricedBid | None
    reason: str | None = None
    declined: bool = False
    trace: dict[str, Any] = field(default_factory=dict)


def _offer(action: dict[str, Any], facts: dict[str, Any]) -> tuple[float, int] | str:
    raw_req = facts.get("amount")
    requested: float | None = float(raw_req) if _is_num(raw_req) else None
    a = action["amount"]
    if a["mode"] == "fixed":
        amount = float(a["value"])
    else:
        if requested is None or requested <= 0:
            return "the request has no amount"
        amount = requested * (
            float(a["value"]) / 100 if a["mode"] == "pct_of_requested" else 1.0
        )
    if requested is not None and requested > 0:
        amount = min(amount, requested)  # never offer more than was asked
    amount = round(amount, 2)
    if amount <= 0:
        return "the amount works out at zero"
    t = action["term"]
    if t["mode"] == "fixed":
        return amount, int(t["value"])
    req_term = facts.get("term_months")
    if not isinstance(req_term, int) or isinstance(req_term, bool) or req_term < 1:
        return "the request has no term"
    return amount, req_term


def _fmt_band(bands: list[float], i: int, unit: str) -> str:
    lo = bands[i]
    if i + 1 < len(bands):
        return f"{lo:,.0f}-{bands[i + 1]:,.0f} {unit}".strip()
    return f"{lo:,.0f}+ {unit}".strip()


def price_explained(
    action: dict[str, Any],
    facts: dict[str, Any],
    reference_rates: Mapping[str, float] | None = None,
    limits: BankLimits | None = None,
) -> Pricing:
    """The bid this action makes for these facts, with the reason for the rate."""
    offer = _offer(action, facts)
    if isinstance(offer, str):
        return Pricing(None, offer)
    if action["amount"]["mode"] == "qualified":
        return _price_qualified(action, facts, reference_rates, limits or BankLimits(), *offer)
    return _price_at(action, facts, reference_rates, *offer)


def _price_qualified(
    action: dict[str, Any],
    facts: dict[str, Any],
    reference_rates: Mapping[str, float] | None,
    limits: BankLimits,
    asked: float,
    term: int,
) -> Pricing:
    """The most the client qualifies for. With nothing to judge them by there is no bid,
    never the full amount."""
    if not limits.instalments:
        return Pricing(None, "only a loan repaid in instalments can be matched to income",
                       declined=True)
    if not limits.max_share:
        return Pricing(None, "your bank has no repayment limit for this product", declined=True)
    if not facts.get("gross_monthly_income"):
        return Pricing(None, "the client's income isn't known", declined=True)
    amount, by = asked, "product"
    if limits.max_amount is not None:
        amount = min(amount, limits.max_amount)
    # The rate can change with the amount (rate grid), and the amount with the rate. The amount
    # only goes down, and the last one is checked at its own rate.
    while True:
        priced = _price_at(action, facts, reference_rates, amount, term)
        if priced.bid is None:
            return priced
        found = eligible(asked=amount, rate=priced.bid.rate_pct / 100, term=term,
                         monthly_fees=monthly_total(action.get("fees")), facts=facts,
                         **asdict(limits))
        if found is None:
            break
        if found.amount is None:
            return Pricing(None, "no amount fits your limits for this client", declined=True,
                           trace=priced.trace)
        amount, by = found.amount, found.limited_by
    if amount >= asked:
        return priced
    return Pricing(replace(priced.bid, counter_reason=REASONS[by]),
                   trace={**priced.trace, "asked": asked, "limited_by": by})


def facts_at_price(
    action: dict[str, Any],
    facts: dict[str, Any],
    reference_rates: Mapping[str, float] | None = None,
    limits: BankLimits | None = None,
) -> dict[str, Any]:
    """The facts a rule is matched on. The debt ratio after the loan is the one this rule's own
    offer gives, interest included: the figure that comes with the request is worked out before
    anyone has named a rate, so it leaves the interest out and reads too low."""
    if not (limits and limits.instalments):
        return facts
    bid = price_explained(action, facts, reference_rates, limits).bid
    if bid is None:
        return facts
    share = repayment_share(amount=bid.amount, rate=bid.rate_pct / 100, term=bid.term_months,
                            monthly_fees=monthly_total(bid.fees), facts=facts)
    return facts if share is None else {**facts, "dsr_post_pct": round(share * 100, 1)}


def _price_at(
    action: dict[str, Any],
    facts: dict[str, Any],
    reference_rates: Mapping[str, float] | None,
    amount: float,
    term: int,
) -> Pricing:
    tier = facts.get("risk_tier")
    trace: dict[str, Any] = {}

    grid = action.get("grid")
    if grid:
        row_key = ANY_TIER if ANY_TIER in grid["rates"] else tier
        if row_key not in grid["rates"]:
            why = ("the client is in no tier" if tier is None
                   else f"the grid has no row for tier {tier}")
            return Pricing(None, why, declined=tier is not None)
        ai = band_index(grid["amount_bands"], amount)
        ti = band_index(grid["term_bands"], term)
        trace = {
            "source": "grid", "tier": row_key,
            "amount_band": _fmt_band(grid["amount_bands"], ai, "MUR"),
            "term_band": _fmt_band(grid["term_bands"], ti, "months"),
        }
        cell = grid["rates"][row_key][ai][ti]
        if cell is None:
            return Pricing(None, "the grid says don't bid for this tier, amount and term",
                           declined=True, trace=trace)
        value = float(cell)
    else:
        tiers = action.get("rate_by_tier") or {}
        if tier in tiers:
            value, trace = float(tiers[tier]), {"source": "tier", "tier": tier}
        else:
            value, trace = float(action["rate_pct"]), {"source": "base"}

    if moves := action.get("interest_adjust"):
        paid = facts.get("interest_payment")
        if paid is None:
            return Pricing(None, "the request doesn't say when interest is paid", trace=trace)
        trace = {**trace, "interest_payment": paid}
        if paid not in moves:
            how = paid.replace("_", " ")
            return Pricing(None, f"the rule doesn't bid when interest is paid {how}",
                           declined=True, trace=trace)
        value = round(value + float(moves[paid]), 4)
        trace["interest_adjust_pct"] = float(moves[paid])

    rate = value
    ref = action.get("reference")
    if ref:
        base = (reference_rates or {}).get(ref["code"])
        if base is None:
            return Pricing(None, f"reference rate {ref['code']} is not set", trace=trace)
        rate = round(base + value, 4)
        trace = {**trace, "reference_code": ref["code"], "reference_rate_pct": base,
                 "margin_pct": value}
        if not 0 < rate <= 100:
            return Pricing(None, f"{ref['code']} {base} + margin {value} gives {rate} %",
                           trace=trace)
    trace["rate_pct"] = rate
    fees = read_fees(action.get("fees") or [])
    if upfront_total(fees, amount) >= amount:
        return Pricing(None, "the upfront fees are as large as the amount", trace=trace)
    return Pricing(
        PricedBid(rate, action["rate_type"], amount, term,
                  int(action["rate_valid_days"]), action.get("conditions"),
                  fees=fees, late_charges=action.get("late_charges"),
                  reference_rate={"code": ref["code"], "margin_pct": value} if ref else None),
        trace=trace,
    )


def price(
    action: dict[str, Any],
    facts: dict[str, Any],
    reference_rates: Mapping[str, float] | None = None,
) -> PricedBid | None:
    """The bid this action makes for these facts, or None when it makes none."""
    return price_explained(action, facts, reference_rates).bid


# ---------------------------------------------------------------------------
# Deterministic winner selection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CandidateRule:
    rule_id: str
    rule_version_id: str
    priority: int
    approved_at: datetime
    predicate: dict[str, Any]
    # This rule's own facts (facts_at_price); None: the request's.
    facts: dict[str, Any] | None = None


def select_winning_rule(
    candidates: list[CandidateRule], facts: dict[str, Any]
) -> CandidateRule | None:
    """Among matching candidates, lowest priority number wins; ties by oldest
    approved_at, then rule_id for a total order."""
    matching = [
        c for c in candidates if matches(c.predicate, facts if c.facts is None else c.facts)
    ]
    if not matching:
        return None
    return min(matching, key=lambda c: (c.priority, c.approved_at, c.rule_id))


def vocabulary(
    tiers: Sequence[str] = RISK_TIERS, tier_names: Mapping[str, str] | None = None,
    departments: Mapping[str, str] | None = None, net_worth_limits: Sequence[int] = (),
) -> dict[str, Any]:
    """What the portal's rule builder offers: fields, operators, enums, and the bank's tiers."""
    return {
        "fields": [
            {"field": f, "kind": k, "ops": sorted(ops_for(f))} for f, k in FIELDS.items()
            if f != "department" or departments
        ],
        "products": list(PRODUCT_TYPES),
        "risk_tiers": list(tiers),
        "tier_names": dict(tier_names or {}),
        "departments": dict(departments or {}),
        "net_worth_limits": list(net_worth_limits),
        "grid": {"max_bands": MAX_BANDS, "max_term_months": 480},
        "margin_pct": {"min": -50, "max": 50},
        "interest_payments": list(INTEREST_PAYMENTS),
        "interest_products": sorted(INTEREST_PRODUCTS),
    }
