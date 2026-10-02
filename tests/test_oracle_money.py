"""Money-math oracle: BRD §8 test vectors, asserted exactly."""

from __future__ import annotations

from decimal import Decimal

import pytest

from stlc.oracle import amortize, apply_payment, cash_advance, period_interest, to_cents
from stlc.oracle.money import D, monthly_rate, period_interest_raw

M = Decimal


# --- AC-02: the headline cash advance -------------------------------------------------------


def test_ac02_cash_advance_500(l2001):
    out = cash_advance(l2001, "500.00")
    assert out.status == "accepted"
    assert out.fee == M("50.00")
    assert out.draw == M("550.00")
    assert out.cash_delivered == M("500.00")
    assert out.new_balance == M("10050.00")
    assert out.available_before == M("2500.00")
    assert out.available_after == M("1950.00")
    assert out.first_payment == M("921.34")


def test_pre_advance_first_payment_is_870_91(l2001):
    # The value a stale receipt would show (the pre-advance schedule).
    assert l2001.schedule().first_payment == M("870.91")


# --- NEG-38: interest rounding at full precision ----------------------------------------------


def test_neg38_interest_on_odd_balance():
    raw = period_interest_raw("9499.99", "17.99")
    assert str(raw).startswith("142.420683")
    assert period_interest("9499.99", "17.99") == M("142.42")


def test_neg38_interest_on_seed_balance():
    assert period_interest("9500.00", "17.99") == M("142.42")


def test_truncated_rate_reproduces_the_wrong_values():
    """Truncating r to 6 dp gives the figures the uncorrected spec/defect would show."""
    r6 = M(int(monthly_rate("17.99") * 10**6)) / 10**6
    assert r6 == M("0.014991")
    assert to_cents(M("9499.99") * r6) == M("142.41")
    payment = to_cents(M("10050") * r6 / (1 - (1 + r6) ** -12))
    assert payment == M("921.33")


def test_monthly_rate_is_not_truncated():
    assert monthly_rate("17.99") != M("0.014991")
    assert str(monthly_rate("17.99")).startswith("0.0149916666666")


# --- NEG-30: fee rounding half-up -------------------------------------------------------------


def test_neg30_fee_rounds_half_up(l2001):
    out = cash_advance(l2001, "10.05")
    assert out.status == "accepted"
    assert out.fee == M("1.01")
    assert out.draw == M("11.06")


# --- NEG-26 / FR-S6 amended: ceiling applies to the draw --------------------------------------


def test_neg26_draw_exactly_available_is_accepted(l2001):
    out = cash_advance(l2001, "2272.73")
    assert out.status == "accepted"
    assert out.draw == M("2500.00")
    assert out.new_balance == M("12000.00")
    assert out.available_after == M("0.00")


@pytest.mark.parametrize(("amount", "draw"), [("2272.74", "2500.01"), ("2500.00", "2750.00")])
def test_neg26_draw_over_available_is_rejected(l2001, amount, draw):
    out = cash_advance(l2001, amount)
    assert out.status == "rejected"
    assert out.rejection == "EXCEEDS_AVAILABLE_CREDIT"
    assert out.draw == M(draw)
    assert out.new_balance == M("9500.00")  # balance unchanged


def test_neg27_available_plus_one_cent_rejected(l2001):
    out = cash_advance(l2001, "2500.01")
    assert out.status == "rejected" and out.new_balance == M("9500.00")


def test_neg28_no_available_credit_rejects_any_amount(l2001):
    maxed = l2001.model_copy(update={"current_balance": M("12000.00")})
    assert maxed.available_credit == M("0.00")
    assert cash_advance(maxed, "10.00").rejection == "EXCEEDS_AVAILABLE_CREDIT"


@pytest.mark.parametrize(("amount", "status"), [("10.00", "accepted"), ("9.99", "rejected")])
def test_minimum_advance_boundary(l2001, amount, status):
    out = cash_advance(l2001, amount)
    assert out.status == status
    if status == "rejected":
        assert out.rejection == "BELOW_MINIMUM"


@pytest.mark.parametrize("amount", ["0", "-5.00"])
def test_neg29_non_positive_advance_rejected(l2001, amount):
    assert cash_advance(l2001, amount).rejection == "NON_POSITIVE"


# --- Payments: NEG-34/35/36, FR-S8 -----------------------------------------------------------


def test_neg34_one_cent_of_principal(l2001):
    out = apply_payment(l2001, "142.43")
    assert out.status == "accepted"
    assert out.interest == M("142.42")
    assert out.principal == M("0.01")
    assert out.new_balance == M("9499.99")


def test_neg35_payoff_retires_loan(l2001):
    out = apply_payment(l2001, "9642.42")
    assert out.status == "accepted"
    assert out.new_balance == M("0.00")
    assert out.schedule is not None and out.schedule.rows == ()


def test_neg35_retired_loan_accepts_no_further_payment(l2001):
    retired = l2001.model_copy(update={"current_balance": M("0.00")})
    assert apply_payment(retired, "10.00").rejection == "LOAN_RETIRED"


def test_neg36_overpayment_rejected(l2001):
    out = apply_payment(l2001, "9642.43")
    assert out.status == "rejected"
    assert out.rejection == "OVERPAYMENT"
    assert out.new_balance == M("9500.00")


def test_sub_interest_payment_rejected(l2001):
    out = apply_payment(l2001, "142.41")
    assert out.rejection == "SUB_INTEREST"
    assert out.new_balance == M("9500.00")


def test_payment_1000_reconciles(l2001):
    """FR-S9 / AC-04 vector: pay 1,000.00 on L2001."""
    out = apply_payment(l2001, "1000.00")
    assert out.interest == M("142.42")
    assert out.principal == M("857.58")
    assert out.new_balance == M("8642.42")
    assert out.remaining_term == 11


def test_payment_equal_to_interest_is_undetermined_while_spec_is_silent(l2001):
    out = apply_payment(l2001, "142.42")
    assert out.status == "undetermined"
    assert "FR-S8" in out.open_question


@pytest.mark.parametrize(("policy", "status"), [("accept", "accepted"), ("reject", "rejected")])
def test_payment_equal_to_interest_follows_resolved_policy(l2001, rules, policy, status):
    resolved = rules.with_overrides({"PAYMENT_EQUAL_TO_INTEREST": policy})
    out = apply_payment(l2001, "142.42", resolved)
    assert out.status == status
    if status == "accepted":
        assert out.new_balance == M("9500.00")


@pytest.mark.parametrize("amount", ["0", "-1.00"])
def test_neg37_non_positive_payment_rejected(l2001, amount):
    assert apply_payment(l2001, amount).rejection == "NON_POSITIVE"


# --- Amortization engine properties ----------------------------------------------------------


@pytest.mark.parametrize(
    ("principal", "apr", "n"),
    [
        ("10050", "17.99", 12),
        ("9500", "17.99", 12),
        ("25000", "12.99", 12),
        ("1234.56", "24.99", 7),
    ],
)
def test_schedule_retires_exactly_to_zero(principal, apr, n):
    s = amortize(principal, apr, n)
    assert s.rows[-1].balance == M("0.00")
    assert sum(r.principal for r in s.rows) == s.opening_balance
    assert s.total_paid == sum(r.payment for r in s.rows)
    for r in s.rows:  # every figure is a whole cent
        for v in (r.payment, r.principal, r.interest, r.balance):
            assert v == v.quantize(M("0.01"))


def test_floats_are_refused():
    with pytest.raises(TypeError):
        D(0.1)  # type: ignore[arg-type]
