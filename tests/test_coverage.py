"""Coverage layer: model, materializer, both engines, gap-fill, artifacts."""

from __future__ import annotations

import json
import sys
from decimal import Decimal

import pytest
import yaml

from stlc.config import config_dir
from stlc.coverage import gap_fill, get_engine, load_model, write_coverage_artifacts
from stlc.coverage.covaric_adapter import CovaricEngine
from stlc.coverage.fallback import FallbackEngine
from stlc.coverage.materialize import (
    NotMaterializable,
    debt_for,
    materialize,
    outcome_profile,
    requested_for,
)
from stlc.coverage.model import forbid
from stlc.oracle import underwrite
from stlc.oracle.underwriting import compute_dti

ENGINES = [CovaricEngine(), FallbackEngine()]
M = Decimal


@pytest.fixture(scope="module")
def model():
    return load_model()


@pytest.fixture(scope="module")
def seed(model):
    return model.valid_cases()[::40]  # 8 deterministic, valid cases


# --- Model -----------------------------------------------------------------------------------


def test_spec_model_size_and_pairwise_bound():
    raw = yaml.safe_load((config_dir() / "model.yaml").read_text("utf-8"))["parameters"]
    sizes = sorted(len(v) for v in raw.values())
    assert sizes == [2, 2, 3, 4, 4, 7]
    assert 2 * 2 * 3 * 4 * 4 * 7 == 1344  # kickoff spec §6
    assert sizes[-1] * sizes[-2] == 28  # pairwise lower bound


def test_constrained_space(model):
    valid = model.valid_cases()
    assert len(valid) == 296  # 294 open-gate + 1 BR-02 + 1 BR-01
    gate_closed = [c for c in valid if c["score"] == "N/A"]
    assert len(gate_closed) == 2
    assert all(c["income"] == c["dti_class"] == c["requested_vs_cap"] == "N/A" for c in gate_closed)


@pytest.mark.parametrize(
    "case",
    [
        {"income": "24000", "score": "N/A"},  # N/A is all-or-nothing
        {"bank_verified": "no", "income": "24000"},
        {"bank_verified": "yes", "income": "N/A"},
        {"inputs_complete": "one_missing", "bank_verified": "yes"},
        {"inputs_complete": "yes", "bank_verified": "N/A"},
        {"income": "40001", "dti_class": "eq_0.45"},
    ],
)
def test_invalid_pairs_are_directly_forbidden(model, case):
    assert not model.is_consistent(case)


def test_fingerprint_is_stable_and_sensitive(model):
    assert model.fingerprint() == load_model().fingerprint()
    assert model.with_constraints([forbid({"score": "760"})]).fingerprint() != model.fingerprint()


# --- Materializer ----------------------------------------------------------------------------


def test_every_valid_case_materializes_with_the_right_dti_class(model, rules):
    for case in model.valid_cases():
        app = materialize(case, rules).application
        if case["dti_class"] == "N/A":
            continue
        dti = compute_dti(app.annual_income, app.monthly_debt)
        expected = {
            "le_0.36": dti <= M("0.36"),
            "0.36_to_0.45": M("0.36") < dti < M("0.45"),
            "eq_0.45": dti == M("0.45"),
            "gt_0.45": dti > M("0.45"),
        }
        assert expected[case["dti_class"]], (case, dti)
        assert app.monthly_debt == app.monthly_debt.quantize(M("0.01"))


@pytest.mark.parametrize("income", ["23999.99", "40001"])
def test_exact_045_is_not_materializable_in_cents(income):
    with pytest.raises(NotMaterializable):
        debt_for(M(income), "eq_0.45")


def test_exact_045_at_48000_is_neg05():
    assert debt_for(M("48000"), "eq_0.45") == M("1800.00")


@pytest.mark.parametrize(
    ("income", "position", "amount"),
    [
        ("48000", "within", "12000"),
        ("48000", "exactly_cap", "24000"),
        ("48000", "cap_plus_0.01", "24000.01"),
        ("40001", "exactly_cap", "20000"),
        ("23999.99", "exactly_cap", "11999"),
    ],
)
def test_requested_relative_to_cap(income, position, amount):
    assert requested_for(M(income), position) == M(amount)


def test_gate_cases_materialize_to_rfai(model):
    for case in model.valid_cases():
        if case["inputs_complete"] != "yes":
            assert underwrite(materialize(case).application).rule == "BR-01"
        elif case["bank_verified"] != "yes":
            assert underwrite(materialize(case).application).rule == "BR-02"


def test_model_never_produces_unreachable_outcomes(model):
    """Spec §6 exclusion of BR-04/BR-06-only combinations is empty by proof."""
    profile = outcome_profile(model.valid_cases())
    assert "BR-04" not in profile and "BR-06" not in profile
    assert {"BR-01", "BR-02", "BR-03", "BR-05", "BR-07"} <= profile.keys()


# --- Engines ---------------------------------------------------------------------------------


@pytest.mark.parametrize("t", [2, 3])
def test_engines_agree_on_the_denominator(model, seed, t):
    c, f = (e.measure(model, seed, t) for e in ENGINES)
    assert (c.total, c.covered) == (f.total, f.covered)
    assert set(c.uncovered) == set(f.uncovered)


@pytest.mark.parametrize("engine", ENGINES, ids=lambda e: e.name)
@pytest.mark.parametrize("t", [2, 3])
def test_gap_fill_reaches_full_coverage(engine, model, seed, t):
    result = gap_fill(engine, model, seed, t)
    assert not result.before.complete and result.before.uncovered
    assert result.after.complete and result.after.uncovered == ()
    assert result.after.num_cases == len(seed) + len(result.added)
    assert all(model.validate_case(c) == [] for c in result.added)


@pytest.mark.parametrize("engine", ENGINES, ids=lambda e: e.name)
def test_generation_is_deterministic(engine, model, seed):
    assert engine.fill(model, seed, 2) == engine.fill(model, seed, 2)


@pytest.mark.parametrize("engine", ENGINES, ids=lambda e: e.name)
def test_pairwise_from_scratch_is_compact(engine, model):
    cases = engine.fill(model, [], 2)
    assert 29 <= len(cases) <= 40  # lower bound 28 real pairs + the N/A row
    assert engine.measure(model, cases, 2).complete


@pytest.mark.parametrize("engine", ENGINES, ids=lambda e: e.name)
def test_invalid_seed_is_rejected(engine, model):
    bad = {**model.valid_cases()[0], "score": "999"}
    with pytest.raises(ValueError, match="not a model value"):
        engine.fill(model, [bad], 2)
    with pytest.raises(ValueError, match="violates"):
        engine.measure(model, [{**model.valid_cases()[0], "income": "N/A"}], 2)


@pytest.mark.parametrize("engine", ENGINES, ids=lambda e: e.name)
def test_fill_honours_extra_constraints(engine, model):
    extra = [forbid({"score": "760"})]
    assert all(c["score"] != "760" for c in engine.fill(model, [], 2, extra))


def test_get_engine_prefers_covaric_and_falls_back(monkeypatch):
    assert get_engine().name == "covaric"
    for mod in [m for m in sys.modules if m == "covaric" or m.startswith("covaric.")]:
        monkeypatch.setitem(sys.modules, mod, None)  # simulate "not installed"
    monkeypatch.delitem(sys.modules, "stlc.coverage.covaric_adapter", raising=False)
    assert get_engine().name == "builtin-fallback"


def test_coverage_artifacts_persist_uncovered_tuples(model, seed, tmp_path):
    result = gap_fill(CovaricEngine(), model, seed, 2)
    data = json.loads(write_coverage_artifacts(result, tmp_path).read_text("utf-8"))
    assert data["before"]["percent"] == str(result.before.percent)
    assert len(data["before"]["uncovered_human"]) == result.before.total - result.before.covered
    assert data["after"]["uncovered"] == [] and len(data["added"]) == len(result.added)
    assert "->" in result.summary()
