"""Money math oracle (BRD §8, FR-S5..S9). Pure functions: no network, no LLM, Decimal only.

Rules applied exactly as the BRD states them:

* Monthly rate ``r = APR / 100 / 12`` carried at full precision (never truncated; §12c).
* Every figure is rounded once, half-up, at the cent.
* Payment ``= P·r / (1 − (1+r)^−n)``; the final period retires the exact remaining balance.
* Cash advance: ``fee = round(requested × fee_pct)``, ``draw = requested + fee``; the ceiling
  applies to the draw against ``available = limit − balance`` (FR-S6 as amended); min $10.
  Only where the rules turn them on (EVER-30): whole dollars, and one advance per calendar day.
* Payment: one period of interest accrues first, the remainder reduces principal; a payment
  that does not cover the interest, or exceeds balance + interest, is rejected.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Literal

from pydantic import BaseModel, ConfigDict

from stlc.config import Rules, default_rules

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
_PREC = 50  # working precision for intermediate values


def D(value: Decimal | int | str) -> Decimal:
    """Coerce to Decimal. Floats are refused: they would smuggle binary error into the oracle."""
    if isinstance(value, float):
        raise TypeError("money values must be Decimal/int/str, never float")
    return value if isinstance(value, Decimal) else Decimal(value)


def to_cents(value: Decimal) -> Decimal:
    """Round once, half-up, to the cent."""
    return D(value).quantize(CENT, rounding=ROUND_HALF_UP)


def monthly_rate(apr_pct: Decimal | str) -> Decimal:
    """``APR / 100 / 12`` at full working precision (no truncation)."""
    with localcontext() as ctx:
        ctx.prec = _PREC
        return D(apr_pct) / Decimal(100) / Decimal(12)


def period_interest(balance: Decimal | str, apr_pct: Decimal | str) -> Decimal:
    """One period of interest on ``balance``, rounded half-up at the cent."""
    with localcontext() as ctx:
        ctx.prec = _PREC
        return to_cents(D(balance) * monthly_rate(apr_pct))


def period_interest_raw(balance: Decimal | str, apr_pct: Decimal | str) -> Decimal:
    """Unrounded interest at full precision, for showing the derivation in reports."""
    with localcontext() as ctx:
        ctx.prec = _PREC
        return D(balance) * monthly_rate(apr_pct)


class ScheduleRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    period: int
    payment: Decimal
    principal: Decimal
    interest: Decimal
    balance: Decimal


class Schedule(BaseModel):
    model_config = ConfigDict(frozen=True)

    opening_balance: Decimal
    apr: Decimal
    term_months: int
    monthly_payment: Decimal
    total_interest: Decimal
    total_paid: Decimal
    rows: tuple[ScheduleRow, ...]

    @property
    def first_payment(self) -> Decimal:
        """Payment due in period 1 (0.00 for an empty schedule)."""
        return self.rows[0].payment if self.rows else ZERO

    @property
    def first_interest(self) -> Decimal:
        """Interest in period 1 (0.00 for an empty schedule)."""
        return self.rows[0].interest if self.rows else ZERO


def level_payment(opening: Decimal, apr_pct: Decimal, term_months: int) -> Decimal:
    """Level monthly payment ``P·r / (1 − (1+r)^−n)``, rounded half-up at the cent."""
    if term_months <= 0:
        raise ValueError("term_months must be > 0")
    with localcontext() as ctx:
        ctx.prec = _PREC
        r = monthly_rate(apr_pct)
        if r == 0:
            return to_cents(opening / term_months)
        return to_cents(opening * r / (1 - (1 + r) ** -term_months))


def amortize(
    principal: Decimal | str,
    apr_pct: Decimal | str,
    term_months: int,
    starting_balance: Decimal | str = ZERO,
) -> Schedule:
    """Fully amortizing schedule over ``principal + starting_balance``."""
    principal, apr_pct, starting_balance = D(principal), D(apr_pct), D(starting_balance)
    if principal < 0 or starting_balance < 0:
        raise ValueError("balances must be >= 0")
    opening = to_cents(principal + starting_balance)
    payment = level_payment(opening, apr_pct, term_months)

    rows: list[ScheduleRow] = []
    balance = opening
    total_interest = ZERO
    for period in range(1, term_months + 1):
        interest = period_interest(balance, apr_pct)
        principal_part = payment - interest
        this_payment = payment
        # Final period (or an early payoff) retires the exact remaining balance.
        if period == term_months or principal_part >= balance:
            principal_part = balance
            this_payment = balance + interest
        balance -= principal_part
        total_interest += interest
        rows.append(
            ScheduleRow(
                period=period,
                payment=this_payment,
                principal=principal_part,
                interest=interest,
                balance=balance,
            )
        )
        if balance <= 0:
            break

    return Schedule(
        opening_balance=opening,
        apr=apr_pct,
        term_months=term_months,
        monthly_payment=payment,
        total_interest=total_interest,
        total_paid=opening + total_interest,
        rows=tuple(rows),
    )


class LoanState(BaseModel):
    """The servicing facts the oracle needs about a loan (credit limit = original principal)."""

    model_config = ConfigDict(frozen=True)

    loan_id: str
    current_balance: Decimal
    credit_limit: Decimal
    apr: Decimal
    term_months: int

    @property
    def available_credit(self) -> Decimal:
        """``limit − balance``, floored at zero."""
        return max(self.credit_limit - self.current_balance, ZERO)

    def schedule(self) -> Schedule:
        """Schedule derived from the current balance over the remaining term."""
        return amortize(self.current_balance, self.apr, self.term_months)


AdvanceRejection = Literal[
    "NON_POSITIVE",
    "NOT_WHOLE_DOLLARS",
    "BELOW_MINIMUM",
    "DAILY_LIMIT",
    "EXCEEDS_AVAILABLE_CREDIT",
]


class AdvanceOutcome(BaseModel):
    """Expected result of a cash-advance quote/confirm (FR-S5..S7)."""

    model_config = ConfigDict(frozen=True)

    status: Literal["accepted", "rejected"]
    rejection: AdvanceRejection | None = None
    requested: Decimal
    fee: Decimal
    draw: Decimal
    cash_delivered: Decimal
    prior_balance: Decimal
    new_balance: Decimal  # == prior_balance when rejected (balance unchanged)
    available_before: Decimal
    available_after: Decimal
    schedule: Schedule | None = None

    @property
    def first_payment(self) -> Decimal | None:
        """First payment on the recomputed schedule (None when rejected)."""
        return self.schedule.first_payment if self.schedule else None


def cash_advance_fee(requested: Decimal | str, rules: Rules | None = None) -> Decimal:
    """``round_half_up(requested × fee_pct)`` (FR-S5, NEG-30)."""
    rules = rules or default_rules()
    return to_cents(D(requested) * rules.servicing.CASH_ADVANCE_FEE_PCT)


def cash_advance(
    loan: LoanState,
    requested: Decimal | str,
    rules: Rules | None = None,
    advanced_today: bool = False,
) -> AdvanceOutcome:
    """Expected outcome of requesting a cash advance of ``requested`` on ``loan``.

    ``advanced_today``: the loan already took an advance this calendar day. It matters only
    where the rules limit advances to one a day."""
    rules = rules or default_rules()
    requested = D(requested)
    fee = cash_advance_fee(requested, rules) if requested > 0 else ZERO
    draw = to_cents(requested + fee)
    available = loan.available_credit

    rejection: AdvanceRejection | None = None
    if requested <= 0:
        rejection = "NON_POSITIVE"
    elif rules.servicing.WHOLE_DOLLAR_ADVANCES and requested % 1 != 0:
        rejection = "NOT_WHOLE_DOLLARS"
    elif requested < rules.servicing.MIN_ADVANCE:
        rejection = "BELOW_MINIMUM"
    elif rules.servicing.ONE_ADVANCE_PER_DAY and advanced_today:
        rejection = "DAILY_LIMIT"
    elif draw > available:  # FR-S6 as amended by NEG-26: ceiling on the draw
        rejection = "EXCEEDS_AVAILABLE_CREDIT"

    if rejection:
        return AdvanceOutcome(
            status="rejected",
            rejection=rejection,
            requested=requested,
            fee=fee,
            draw=draw,
            cash_delivered=ZERO,
            prior_balance=loan.current_balance,
            new_balance=loan.current_balance,
            available_before=available,
            available_after=available,
        )

    schedule = amortize(draw, loan.apr, loan.term_months, starting_balance=loan.current_balance)
    return AdvanceOutcome(
        status="accepted",
        requested=requested,
        fee=fee,
        draw=draw,
        cash_delivered=to_cents(requested),
        prior_balance=loan.current_balance,
        new_balance=schedule.opening_balance,
        available_before=available,
        available_after=max(loan.credit_limit - schedule.opening_balance, ZERO),
        schedule=schedule,
    )


PaymentRejection = Literal["NON_POSITIVE", "LOAN_RETIRED", "SUB_INTEREST", "OVERPAYMENT"]


class PaymentOutcome(BaseModel):
    """Expected result of a payment (FR-S8, FR-S9).

    ``undetermined`` means the spec does not decide this input (see
    ``PAYMENT_EQUAL_TO_INTEREST``): no expected value is produced and the case must go to a human.
    """

    model_config = ConfigDict(frozen=True)

    status: Literal["accepted", "rejected", "undetermined"]
    rejection: PaymentRejection | None = None
    open_question: str | None = None
    payment: Decimal
    prior_balance: Decimal
    interest: Decimal
    principal: Decimal
    payoff: Decimal
    new_balance: Decimal
    remaining_term: int
    schedule: Schedule | None = None


def apply_payment(
    loan: LoanState, amount: Decimal | str, rules: Rules | None = None
) -> PaymentOutcome:
    """Expected outcome of paying ``amount`` on ``loan``."""
    rules = rules or default_rules()
    amount = D(amount)
    balance = loan.current_balance
    interest = period_interest(balance, loan.apr) if balance > 0 else ZERO
    payoff = balance + interest
    principal = amount - interest
    next_term = max(loan.term_months - 1, 1)

    def reject(code: PaymentRejection) -> PaymentOutcome:
        return PaymentOutcome(
            status="rejected",
            rejection=code,
            payment=amount,
            prior_balance=balance,
            interest=interest,
            principal=ZERO,
            payoff=payoff,
            new_balance=balance,
            remaining_term=loan.term_months,
        )

    if amount <= 0:
        return reject("NON_POSITIVE")
    if balance <= 0:
        return reject("LOAN_RETIRED")  # NEG-35: no further payment accepted
    if principal < 0:
        return reject("SUB_INTEREST")
    if principal == 0:
        policy = rules.servicing.PAYMENT_EQUAL_TO_INTEREST
        if policy == "reject":
            return reject("SUB_INTEREST")
        if policy == "unresolved":
            return PaymentOutcome(
                status="undetermined",
                open_question=(
                    "FR-S8: is a payment exactly equal to accrued interest "
                    f"(${interest}, principal reduction $0.00) accepted or rejected?"
                ),
                payment=amount,
                prior_balance=balance,
                interest=interest,
                principal=ZERO,
                payoff=payoff,
                new_balance=balance,
                remaining_term=loan.term_months,
            )
    if amount > payoff:
        return reject("OVERPAYMENT")  # NEG-36

    new_balance = balance - principal
    schedule = (
        amortize(new_balance, loan.apr, next_term)
        if new_balance > 0
        else Schedule(
            opening_balance=ZERO,
            apr=loan.apr,
            term_months=next_term,
            monthly_payment=ZERO,
            total_interest=ZERO,
            total_paid=ZERO,
            rows=(),
        )
    )
    return PaymentOutcome(
        status="accepted",
        payment=amount,
        prior_balance=balance,
        interest=interest,
        principal=principal,
        payoff=payoff,
        new_balance=new_balance,
        remaining_term=next_term,
        schedule=schedule,
    )
