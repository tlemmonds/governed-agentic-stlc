"""Underwriting oracle (BRD §4, BR-01..BR-07). Pure, deterministic, Decimal-only.

The decision sequence is implemented exactly as written, including BR-04 and BR-06, which
cannot fire under the published constants (NEG-17, NEG-11). The oracle does not pretend
otherwise: :func:`reachability` returns analytic evidence (``reachable=False`` plus the
argument), and the branches are exercised by engine unit tests under altered constants.
"""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from stlc.config import Rules, Tier, default_rules
from stlc.oracle.money import D

Decision = Literal["Approve", "Decline", "Counter-Offer", "RFAI"]
ReasonCode = Literal[
    "MISSING_INPUT",
    "BANK_UNVERIFIED",
    "INCOME",
    "CREDIT",
    "DTI",
    "NO_TIER",
    "BELOW_COUNTER_FLOOR",
]
REQUIRED_INPUTS = ("annual_income", "credit_score", "monthly_debt", "bank_verified")


class Application(BaseModel):
    """Underwriting inputs. ``None`` means the input is missing (BR-01)."""

    model_config = ConfigDict(frozen=True)

    annual_income: Decimal | None = None
    credit_score: int | None = None
    monthly_debt: Decimal | None = None
    bank_verified: bool | None = None
    requested_amount: Decimal


class UnderwritingResult(BaseModel):
    """Expected decision plus the rule that produced it and a plain-language derivation."""

    model_config = ConfigDict(frozen=True)

    decision: Decision
    rule: str  # BRD rule ID that fired, e.g. "BR-05"
    tier: str | None = None
    apr: Decimal | None = None
    term_months: int | None = None
    approved_amount: Decimal | None = None
    counter_offer_amount: Decimal | None = None
    dti: Decimal | None = None
    reason_codes: tuple[ReasonCode, ...] = ()
    missing: tuple[str, ...] = ()
    trace: tuple[str, ...] = Field(default=(), description="derivation, step by step")


def compute_dti(annual_income: Decimal, monthly_debt: Decimal) -> Decimal:
    """``DTI = monthlyDebt ÷ (annualIncome ÷ 12)``.

    Evaluated as ``monthlyDebt × 12 ÷ annualIncome`` (algebraically identical) so that no
    repeating-decimal intermediate is formed, e.g. 1,000 ÷ (40,000 ÷ 12) is exactly 0.3.
    """
    if annual_income <= 0:
        raise ValueError("annual income must be > 0 to compute DTI")
    with localcontext() as ctx:
        ctx.prec = 50
        return (monthly_debt * 12 / annual_income).normalize()


def select_tier(score: int, dti: Decimal, rules: Rules | None = None) -> Tier | None:
    """First pricing tier (top-down) whose min score and max DTI both fit; None if none."""
    rules = rules or default_rules()
    for tier in rules.underwriting.tiers:
        if score >= tier.min_score and dti <= tier.max_dti:
            return tier
    return None


def max_eligible(annual_income: Decimal, rules: Rules | None = None) -> Decimal:
    """``⌊income × cap⌋``, floored to the whole dollar (BR-05, NEG-10)."""
    rules = rules or default_rules()
    return Decimal(math.floor(annual_income * rules.underwriting.INCOME_MULTIPLE_CAP))


def underwrite(app: Application, rules: Rules | None = None) -> UnderwritingResult:
    """Apply BR-01..BR-07 in order and return the expected result."""
    rules = rules or default_rules()
    uw = rules.underwriting
    trace: list[str] = []

    missing = tuple(f for f in REQUIRED_INPUTS if getattr(app, f) is None)
    if missing:
        trace.append(f"BR-01: required input(s) missing: {', '.join(missing)} -> RFAI")
        return UnderwritingResult(
            decision="RFAI",
            rule="BR-01",
            reason_codes=("MISSING_INPUT",),
            missing=missing,
            trace=tuple(trace),
        )
    if app.bank_verified is not True:
        trace.append("BR-02: bank verification not complete -> RFAI")
        return UnderwritingResult(
            decision="RFAI",
            rule="BR-02",
            reason_codes=("BANK_UNVERIFIED",),
            missing=("bank_verified",),
            trace=tuple(trace),
        )

    income, score, debt = D(app.annual_income), int(app.credit_score), D(app.monthly_debt)
    requested = D(app.requested_amount)
    dti = compute_dti(income, debt)
    trace.append(f"DTI = {debt} x 12 / {income} = {dti}")

    hard_stops: list[ReasonCode] = []
    if income < uw.MIN_ANNUAL_INCOME:
        hard_stops.append("INCOME")
        trace.append(f"BR-03: income {income} < minimum {uw.MIN_ANNUAL_INCOME}")
    if score < uw.CREDIT_FLOOR:
        hard_stops.append("CREDIT")
        trace.append(f"BR-03: score {score} < floor {uw.CREDIT_FLOOR}")
    if dti > uw.DTI_HARD_CEILING:
        hard_stops.append("DTI")
        trace.append(f"BR-03: DTI {dti} > ceiling {uw.DTI_HARD_CEILING}")
    if hard_stops:
        trace.append("BR-03: hard stop -> Decline")
        return UnderwritingResult(
            decision="Decline",
            rule="BR-03",
            dti=dti,
            reason_codes=tuple(hard_stops),
            trace=tuple(trace),
        )

    tier = select_tier(score, dti, rules)
    if tier is None:
        trace.append(f"BR-04: no tier fits score {score} / DTI {dti} -> Decline")
        return UnderwritingResult(
            decision="Decline", rule="BR-04", dti=dti, reason_codes=("NO_TIER",), trace=tuple(trace)
        )
    trace.append(
        f"tier {tier.name}: score {score} >= {tier.min_score}, DTI {dti} <= {tier.max_dti}"
    )

    cap = max_eligible(income, rules)
    trace.append(f"max eligible = floor({income} x {uw.INCOME_MULTIPLE_CAP}) = {cap}")
    if requested > cap:
        if cap < uw.COUNTER_OFFER_FLOOR:
            trace.append(f"BR-06: requested {requested} > {cap} and {cap} < floor -> Decline")
            return UnderwritingResult(
                decision="Decline",
                rule="BR-06",
                tier=tier.name,
                dti=dti,
                reason_codes=("BELOW_COUNTER_FLOOR",),
                trace=tuple(trace),
            )
        trace.append(f"BR-05: requested {requested} > {cap} -> Counter-Offer at {cap}")
        return UnderwritingResult(
            decision="Counter-Offer",
            rule="BR-05",
            tier=tier.name,
            apr=tier.apr,
            term_months=uw.DEFAULT_TERM_MONTHS,
            counter_offer_amount=cap,
            dti=dti,
            trace=tuple(trace),
        )

    trace.append(
        f"BR-07: requested {requested} <= {cap} -> Approve at tier {tier.name} {tier.apr}%"
    )
    return UnderwritingResult(
        decision="Approve",
        rule="BR-07",
        tier=tier.name,
        apr=tier.apr,
        term_months=uw.DEFAULT_TERM_MONTHS,
        approved_amount=requested,
        dti=dti,
        trace=tuple(trace),
    )


class ReachabilityEvidence(BaseModel):
    """Analytic evidence of whether a decision branch can fire under the given constants."""

    model_config = ConfigDict(frozen=True)

    rule: str
    reachable: bool
    argument: str
    covering_requirement: str  # the BRD criterion that records the decision (NEG-11 / NEG-17)


def reachability(rules: Rules | None = None) -> dict[str, ReachabilityEvidence]:
    """Prove (or refute) reachability of BR-04 and BR-06 from the constants alone.

    * BR-06 needs ``⌊income × cap⌋ < floor`` for some income that clears the minimum. That
      value is monotone in income, so the minimum income is the only point to check.
    * BR-04 needs a (score, DTI) pair that clears the hard stops but no tier. Each tier is the
      region score >= m, DTI <= d, so every such pair is covered iff the hardest point
      (score = floor, DTI = ceiling) is covered.
    """
    rules = rules or default_rules()
    uw = rules.underwriting

    lowest_cap = max_eligible(uw.MIN_ANNUAL_INCOME, rules)
    br06 = lowest_cap < uw.COUNTER_OFFER_FLOOR
    br06_arg = (
        f"min max-eligible = floor({uw.MIN_ANNUAL_INCOME} x {uw.INCOME_MULTIPLE_CAP}) = "
        f"{lowest_cap} {'<' if br06 else '>='} counter-offer floor {uw.COUNTER_OFFER_FLOOR}"
    )

    corner = select_tier(uw.CREDIT_FLOOR, uw.DTI_HARD_CEILING, rules)
    br04 = corner is None
    br04_arg = (
        f"hardest post-hard-stop point (score {uw.CREDIT_FLOOR}, DTI {uw.DTI_HARD_CEILING}) "
        + ("fits no tier" if br04 else f"fits tier {corner.name}, so every such point fits a tier")
    )
    return {
        "BR-04": ReachabilityEvidence(
            rule="BR-04", reachable=br04, argument=br04_arg, covering_requirement="NEG-17"
        ),
        "BR-06": ReachabilityEvidence(
            rule="BR-06", reachable=br06, argument=br06_arg, covering_requirement="NEG-11"
        ),
    }
