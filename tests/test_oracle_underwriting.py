"""Underwriting oracle: BRD §4 decision sequence, boundaries, personas, reachability."""

from __future__ import annotations

import itertools
from decimal import Decimal

import pytest

from stlc.brd import ingest
from stlc.oracle import Application, reachability, underwrite
from stlc.oracle.underwriting import compute_dti

M = Decimal
CLEAN = {
    "annual_income": "60000",
    "credit_score": 700,
    "monthly_debt": "500",
    "bank_verified": True,
    "requested_amount": "10000",
}


def uw(rules=None, **overrides):
    return underwrite(Application(**{**CLEAN, **overrides}), rules)


# --- Hard stops: NEG-01..06 -------------------------------------------------------------------


def test_neg01_income_exactly_minimum_is_not_a_hard_stop():
    r = uw(annual_income="24000", requested_amount="5000")
    assert r.decision == "Approve" and r.rule == "BR-07"


def test_neg02_income_below_minimum_declines_naming_income():
    r = uw(annual_income="23999.99", requested_amount="5000")
    assert r.decision == "Decline" and r.reason_codes == ("INCOME",)


def test_neg03_score_exactly_580_is_tier_c():
    r = uw(credit_score=580)
    assert (r.decision, r.tier, r.apr) == ("Approve", "C", M("24.99"))


def test_neg04_score_579_declines_naming_credit():
    r = uw(credit_score=579)
    assert r.decision == "Decline" and r.reason_codes == ("CREDIT",)


def test_neg05_dti_exactly_045_is_not_a_hard_stop():
    r = uw(annual_income="48000", monthly_debt="1800")
    assert compute_dti(M("48000"), M("1800")) == M("0.45")
    assert (r.decision, r.tier, r.apr) == ("Approve", "B", M("17.99"))


def test_neg06_dti_04501_declines_naming_dti():
    r = uw(annual_income="48000", monthly_debt="1800.40")
    assert r.dti == M("0.4501")
    assert r.decision == "Decline" and r.reason_codes == ("DTI",)


def test_all_hard_stops_are_reported_together():
    r = uw(annual_income="20000", credit_score=500, monthly_debt="1000")
    assert r.reason_codes == ("INCOME", "CREDIT", "DTI")


# --- Eligibility cap: NEG-09, NEG-10 ----------------------------------------------------------


def test_requested_exactly_at_cap_is_approved():
    r = uw(requested_amount="30000")
    assert r.decision == "Approve" and r.approved_amount == M("30000")


def test_neg09_cap_plus_one_cent_counters_at_cap():
    r = uw(requested_amount="30000.01")
    assert r.decision == "Counter-Offer" and r.counter_offer_amount == M("30000")


def test_neg10_counter_offer_is_floored_to_the_dollar():
    r = uw(annual_income="40001", credit_score=740, requested_amount="25000")
    assert r.decision == "Counter-Offer"
    assert r.counter_offer_amount == M("20000")
    assert (r.tier, r.apr) == ("A", M("12.99"))


# --- Tier boundaries: NEG-12..16 --------------------------------------------------------------


@pytest.mark.parametrize(
    ("neg", "score", "income", "debt", "dti", "tier", "apr"),
    [
        ("NEG-12", 720, "60000", "1800", "0.36", "A", "12.99"),
        ("NEG-13", 720, "60000", "1800.50", "0.3601", "B", "17.99"),
        ("NEG-14", 719, "60000", "1500", "0.3", "B", "17.99"),
        ("NEG-15", 660, "48000", "1800", "0.45", "B", "17.99"),
        ("NEG-16", 659, "48000", "1800", "0.45", "C", "24.99"),
    ],
)
def test_tier_boundaries(neg, score, income, debt, dti, tier, apr):
    r = uw(credit_score=score, annual_income=income, monthly_debt=debt, requested_amount="1000")
    assert r.dti == M(dti), neg
    assert (r.decision, r.tier, r.apr) == ("Approve", tier, M(apr)), neg


# --- RFAI: BR-01, BR-02, NEG-22 --------------------------------------------------------------


@pytest.mark.parametrize(
    "field", ["annual_income", "credit_score", "monthly_debt", "bank_verified"]
)
def test_br01_missing_required_input_is_rfai(field):
    r = uw(**{field: None})
    assert (r.decision, r.rule, r.missing) == ("RFAI", "BR-01", (field,))


def test_br02_unverified_bank_is_rfai():
    r = uw(bank_verified=False)
    assert (r.decision, r.rule, r.reason_codes) == ("RFAI", "BR-02", ("BANK_UNVERIFIED",))


# --- Personas (BRD §3), driven from the parsed BRD ----------------------------------------------

PERSONA_DETAIL = {
    "C1001": {"decision": "Approve", "tier": "A", "approved_amount": M("25000")},
    "C1002": {"decision": "Counter-Offer", "tier": "B", "counter_offer_amount": M("20000")},
    "C1003": {"decision": "Decline", "reason_codes": ("DTI",)},
    "C1004": {"decision": "Decline", "reason_codes": ("CREDIT",)},
    "C1005": {"decision": "RFAI", "reason_codes": ("BANK_UNVERIFIED",)},
}


def _persona_app(p, **overrides) -> Application:
    fields = {
        "annual_income": p.annual_income,
        "credit_score": p.credit_score,
        "monthly_debt": p.monthly_debt,
        "bank_verified": p.bank_verified,
        "requested_amount": p.requested,
    }
    return Application(**{**fields, **overrides})


@pytest.mark.parametrize("customer_id", sorted(PERSONA_DETAIL))
def test_personas_match_brd_expected_outcome(customer_id):
    persona = next(p for p in ingest().personas if p.customer_id == customer_id)
    r = underwrite(_persona_app(persona))
    assert r.decision == persona.expected_decision  # BRD's own expected column
    for field, value in PERSONA_DETAIL[customer_id].items():
        assert getattr(r, field) == value, (customer_id, field)


def test_neg22_ravi_after_plaid_verification_is_approved():
    ravi = next(p for p in ingest().personas if p.customer_id == "C1005")
    r = underwrite(_persona_app(ravi, bank_verified=True))
    assert (r.decision, r.tier) == ("Approve", "B")


# --- Unreachable branches: BR-04 (NEG-17), BR-06 (NEG-11) ---------------------------------------


def test_br04_and_br06_are_unreachable_under_published_constants():
    ev = reachability()
    assert ev["BR-04"].reachable is False and ev["BR-04"].covering_requirement == "NEG-17"
    assert ev["BR-06"].reachable is False and ev["BR-06"].covering_requirement == "NEG-11"


def test_br04_br06_never_fire_in_a_boundary_sweep():
    """Engine unit evidence for NEG-11/NEG-17: sweep the post-hard-stop space."""
    incomes = ["24000", "24000.01", "40001", "100000"]
    scores = [*range(575, 590), 659, 660, 661, 719, 720, 721, 850]
    dtis = ["0", "0.2", "0.36", "0.3601", "0.44", "0.45"]
    fired = set()
    for income, score, dti in itertools.product(incomes, scores, dtis):
        debt = (M(dti) * M(income) / 12).quantize(M("0.0001"))
        for requested in ("1000", "1000000"):
            fired.add(
                uw(
                    annual_income=income,
                    credit_score=score,
                    monthly_debt=str(debt),
                    requested_amount=requested,
                ).rule
            )
    assert fired.isdisjoint({"BR-04", "BR-06"})
    assert {"BR-03", "BR-05", "BR-07"} <= fired


def test_br06_fires_when_constants_make_it_reachable(rules):
    altered = rules.with_overrides({"INCOME_MULTIPLE_CAP": "0.01"})  # 24,000 x 0.01 = 240 < 1,000
    assert reachability(altered)["BR-06"].reachable is True
    r = uw(altered, requested_amount="5000")
    assert (r.decision, r.rule, r.reason_codes) == ("Decline", "BR-06", ("BELOW_COUNTER_FLOOR",))


def test_br04_fires_when_constants_make_it_reachable(rules):
    altered = rules.with_overrides({"DTI_HARD_CEILING": "0.50"})  # tiers stop at 0.45
    assert reachability(altered)["BR-04"].reachable is True
    r = uw(altered, annual_income="48000", monthly_debt="1900")  # DTI 0.475
    assert (r.decision, r.rule) == ("Decline", "BR-04")


# --- Rule-change seam (AC-06) ----------------------------------------------------------------


def test_income_multiple_cap_change_moves_marcus(rules):
    marcus = next(p for p in ingest().personas if p.customer_id == "C1002")
    at_060 = underwrite(_persona_app(marcus), rules.with_overrides({"INCOME_MULTIPLE_CAP": "0.60"}))
    assert (at_060.decision, at_060.counter_offer_amount) == ("Counter-Offer", M("24000"))
    at_075 = underwrite(_persona_app(marcus), rules.with_overrides({"INCOME_MULTIPLE_CAP": "0.75"}))
    assert (at_075.decision, at_075.approved_amount) == ("Approve", M("30000"))


def test_oracle_is_deterministic():
    a = uw(credit_score=640, monthly_debt="1234.56")
    assert all(uw(credit_score=640, monthly_debt="1234.56") == a for _ in range(5))
