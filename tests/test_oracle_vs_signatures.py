"""Cross-check: the oracle reproduces every API-tier 'correct' value in the AUT team's
independently written bug signatures, and never the 'wrong' value. Test-only use of
expected_findings.yaml."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from stlc.oracle import Application, LoanState, apply_payment, cash_advance, underwrite

SIGS = yaml.safe_load((Path(__file__).parent / "expected_findings.yaml").read_text("utf-8"))[
    "signatures"
]
L2001 = LoanState(
    loan_id="L2001", current_balance="9500.00", credit_limit="12000", apr="17.99", term_months=12
)
_REASON_TEXT = {  # AUT reason strings, used here only to format the oracle like the AUT summary
    "INCOME": "Annual income below minimum ($24000)",
    "CREDIT": "Credit score below floor (580)",
    "DTI": "DTI above ceiling (45%)",
}


def _summarize(r) -> str:
    if r.decision == "Decline":
        return f"Decline ({'; '.join(_REASON_TEXT[c] for c in r.reason_codes)})"
    if r.decision == "Counter-Offer":
        return f"Counter-Offer {r.counter_offer_amount} tier {r.tier} @ {r.apr}%"
    if r.decision == "Approve":
        return f"Approve tier {r.tier} @ {r.apr}%"
    return r.decision


def _app(**kw) -> Application:
    base = {
        "annual_income": "60000",
        "credit_score": 700,
        "monthly_debt": "500",
        "bank_verified": True,
        "requested_amount": "10000",
    }
    return Application(**{**base, **kw})


UNDERWRITING = {
    "B01": _app(credit_score=580),
    "B02": _app(annual_income="48000", monthly_debt="1800"),
    "B03": _app(annual_income="48000", monthly_debt="1800.40"),
    "B04": _app(annual_income="40001", credit_score=740, requested_amount="25000"),
    "B05": _app(credit_score=720, monthly_debt="1800"),
    "B14": _app(annual_income="50000", credit_score=620, monthly_debt="2200"),
}


@pytest.mark.parametrize("bug", sorted(UNDERWRITING))
def test_underwriting_signatures(bug):
    got = _summarize(underwrite(UNDERWRITING[bug]))
    assert got == SIGS[bug]["correct"]
    assert got != SIGS[bug]["wrong"]


def test_b06_advance_of_full_available_is_rejected():
    out = cash_advance(L2001, "2500.00")
    assert f"rejected 400; balance {out.new_balance}" == SIGS["B06"]["correct"]


def test_b07_fee_rounding():
    out = cash_advance(L2001, "10.05")
    assert f"fee {out.fee}; draw {out.draw}" == SIGS["B07"]["correct"]


def test_b08_rate_precision():
    odd = L2001.model_copy(update={"current_balance": Decimal("9499.99")})
    interest = odd.schedule().first_interest
    first_payment = cash_advance(L2001, "500").first_payment
    assert f"interest {interest}; AC-02 first payment {first_payment}" == SIGS["B08"]["correct"]


def test_b09_payment_balance():
    assert str(apply_payment(L2001, "1000.00").new_balance) in SIGS["B09"]["correct"].replace(
        ",", ""
    )


def test_b10_pre_advance_first_payment_is_the_stale_value():
    assert str(L2001.schedule().first_payment) in SIGS["B10"]["wrong"]
