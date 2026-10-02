"""Deterministic generation checks on the design proposal."""

from __future__ import annotations

import pytest

from stlc.agents.design import DesignedCase, ParamValue, TestDesign
from stlc.agents.hand_authored import seed_design
from stlc.brd import ingest
from stlc.coverage.model import load_model
from stlc.generation_checks import check_design

GOOD = {
    "income": "48000",
    "score": "720",
    "dti_class": "le_0.36",
    "requested_vs_cap": "within",
    "bank_verified": "yes",
    "inputs_complete": "yes",
}


def _design(*cases: tuple[dict, list[str]]) -> TestDesign:
    return TestDesign(
        cases=[
            DesignedCase(
                intent="case",
                covers=covers,
                params=[ParamValue(name=k, value=v) for k, v in params.items()],
            )
            for params, covers in cases
        ]
    )


@pytest.fixture(scope="module")
def ctx():
    return ingest(), load_model()


def test_hand_authored_seed_design_passes(ctx):
    report = check_design(seed_design(), *ctx, attempt=1)
    assert report.passed, report.problems
    assert report.valid_cases == report.total_cases == 12


@pytest.mark.parametrize(
    ("params", "covers", "problem"),
    [
        (GOOD, ["BR-99"], "not a BRD requirement ID"),
        (GOOD, ["AC-09"], "out of scope"),
        ({**GOOD, "score": "999"}, ["BR-07"], "not a model value"),
        ({**GOOD, "bank_verified": "no"}, ["BR-02"], "violates"),
        ({k: v for k, v in GOOD.items() if k != "score"}, ["BR-07"], "missing parameter score"),
        ({**GOOD, "expected_decision": "Approve"}, ["BR-07"], "expected-value fields"),
    ],
)
def test_problems_are_reported_as_feedback(ctx, params, covers, problem):
    report = check_design(_design((params, covers)), *ctx, attempt=1)
    assert not report.passed
    assert any(problem in p for p in report.problems), report.problems


def test_duplicates_are_rejected(ctx):
    report = check_design(_design((GOOD, ["BR-07"]), (GOOD, ["NEG-12"])), *ctx, attempt=1)
    assert any("duplicate" in p for p in report.problems)


def test_schema_forbids_expected_value_fields():
    with pytest.raises(ValueError):
        DesignedCase(intent="x", covers=["BR-07"], params=[], expected="Approve")
