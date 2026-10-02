"""build_scenarios (immutable IDs, oracle expectations) and reconcile (UI = API = oracle)."""

from __future__ import annotations

import pytest

from stlc.brd import ingest
from stlc.config import default_rules
from stlc.execution.backend import Observation
from stlc.execution.reconcile import normalize, reconcile_one
from stlc.scenarios import ScenarioRegistry, build_scenarios

CASE = {
    "income": "48000",
    "score": "580",
    "dti_class": "le_0.36",
    "requested_vs_cap": "within",
    "bank_verified": "yes",
    "inputs_complete": "yes",
}


@pytest.fixture
def registry(tmp_path):
    return ScenarioRegistry(tmp_path / "registry.json")


@pytest.fixture
def scenarios(registry):
    rules = default_rules().with_overrides({"PAYMENT_EQUAL_TO_INTEREST": "reject"})
    return build_scenarios([(CASE, ["NEG-03"], "design")], ingest(), rules, registry)


def _by_title(scenarios, text):
    return next(s for s in scenarios if text in s.title)


def test_ids_are_immutable_across_runs(registry, scenarios, tmp_path):
    registry.save()
    again = build_scenarios(
        [(CASE, ["NEG-03"], "design")],
        ingest(),
        default_rules().with_overrides({"PAYMENT_EQUAL_TO_INTEREST": "reject"}),
        ScenarioRegistry(tmp_path / "registry.json"),
    )
    assert [(s.id, s.key) for s in again] == [(s.id, s.key) for s in scenarios]


def test_new_scenario_gets_next_id_and_old_ids_never_move(registry, scenarios):
    before = dict(registry.ids)
    extra = {**CASE, "score": "760"}
    build_scenarios(
        [(extra, ["NEG-01"], "design"), (CASE, ["NEG-03"], "design")],
        ingest(),
        default_rules().with_overrides({"PAYMENT_EQUAL_TO_INTEREST": "reject"}),
        registry,
    )
    assert all(registry.ids[k] == v for k, v in before.items())
    assert len(registry.ids) == len(before) + 1


def test_expected_values_come_from_the_oracle(scenarios):
    ac02 = _by_title(scenarios, "AC-02 headline")
    assert ac02.expected["new_balance"] == "10050.00" and ac02.expected["first_payment"] == "921.34"
    assert ac02.tiers == ("api", "ui")
    uw = next(s for s in scenarios if s.kind == "underwriting")
    assert (uw.expected["decision"], uw.expected["tier"]) == ("Approve", "C")
    assert "NEG-03" in uw.covers and "ui" in uw.tiers  # NEG-03 is a UI boundary pick


def test_equal_interest_payment_follows_the_human_decision(scenarios):
    s = _by_title(scenarios, "exactly equal to accrued interest")
    assert s.expected_status == "determined" and s.expected["status"] == "rejected"


def test_equal_interest_payment_is_undetermined_without_a_decision(tmp_path):
    out = build_scenarios([], ingest(), default_rules(), ScenarioRegistry(tmp_path / "r.json"))
    s = _by_title(out, "exactly equal to accrued interest")
    assert s.expected_status == "undetermined" and s.expected == {} and "FR-S8" in s.open_question


def test_ravi_persona_covers_the_plaid_path(scenarios):
    ravi = next(s for s in scenarios if s.inputs.get("customer_id") == "C1005")
    assert ravi.expected["decision"] == "RFAI"
    assert ravi.expected["decision_after_plaid"] == "Approve"
    assert {"NEG-22", "BR-02", "AC-01"} <= set(ravi.covers)


# --- reconcile -------------------------------------------------------------------------------


def _obs(s, tier, values, browser=None, attempt=1, status="ok"):
    return Observation(
        scenario_id=s.id,
        scenario_key=s.key,
        tier=tier,
        browser=browser,
        attempt=attempt,
        status=status,
        values=values,
        source="replay",
    )


AC02_API = {
    "status": "accepted",
    "fee": "50.00",
    "draw": "550.00",
    "cash_delivered": "500.00",
    "new_balance": "10050.00",
    "available_after": "1950.00",
    "first_payment": "921.34",
}
AC02_UI = {
    "status": "accepted",
    "fee": "$50.00",
    "cash_delivered": "$500.00",
    "new_balance": "$10,050.00",
    "first_payment": "$921.34",
}


def test_normalize():
    assert normalize("$10,050.00") == "10050.00" and normalize("17.99%") == "17.99"
    assert normalize(" Approve ") == "Approve"


def test_all_agree_is_a_pass(scenarios):
    s = _by_title(scenarios, "AC-02 headline")
    r = reconcile_one(s, [_obs(s, "api", AC02_API), _obs(s, "ui", AC02_UI, "chrome")])
    assert r.status == "PASS"
    assert all(f.ui_equals_api in (True, None) for f in r.fields)


def test_ui_equals_api_but_both_disagree_with_oracle(scenarios):
    """The B08 case a UI-to-API reconcile alone would miss."""
    s = _by_title(scenarios, "AC-02 headline")
    api = {**AC02_API, "first_payment": "921.33"}
    ui = {**AC02_UI, "first_payment": "$921.33"}
    r = reconcile_one(s, [_obs(s, "api", api), _obs(s, "ui", ui, "chrome")])
    fp = next(f for f in r.fields if f.field == "first_payment")
    assert r.status == "MISMATCH"
    assert fp.ui_equals_api is True and fp.oracle_match_api is False


def test_ui_differs_from_api(scenarios):
    """The B09 shape: API correct, UI stale."""
    s = _by_title(scenarios, "Payment reconciliation")
    api = {
        "status": "accepted",
        "interest": "142.42",
        "principal": "857.58",
        "new_balance": "8642.42",
    }
    ui = {**api, "new_balance": "$9,500.00"}
    r = reconcile_one(s, [_obs(s, "api", api), _obs(s, "ui", ui, "chrome")])
    nb = next(f for f in r.fields if f.field == "new_balance")
    assert r.status == "MISMATCH" and nb.ui_equals_api is False and nb.oracle_match_api is True


def test_missing_tier_is_never_a_pass(scenarios):
    s = _by_title(scenarios, "AC-02 headline")
    assert reconcile_one(s, [_obs(s, "api", AC02_API)]).status == "MISSING_EVIDENCE"
    assert reconcile_one(s, []).status == "MISSING_EVIDENCE"


def test_missing_field_is_missing_evidence(scenarios):
    s = _by_title(scenarios, "AC-02 headline")
    partial = {k: v for k, v in AC02_API.items() if k != "first_payment"}
    r = reconcile_one(s, [_obs(s, "api", partial), _obs(s, "ui", AC02_UI, "chrome")])
    assert r.status == "MISSING_EVIDENCE"


def test_retry_that_passes_is_flaky_not_clean(scenarios):
    s = _by_title(scenarios, "AC-02 headline")
    r = reconcile_one(
        s,
        [
            _obs(s, "api", AC02_API),
            _obs(s, "ui", {}, "webkit", attempt=1, status="error"),
            _obs(s, "ui", AC02_UI, "webkit", attempt=2),
        ],
    )
    assert r.status == "FLAKY_PASS" and r.flaky and r.retries == 1


def test_undetermined_scenario_is_reported_as_such(tmp_path):
    out = build_scenarios([], ingest(), default_rules(), ScenarioRegistry(tmp_path / "r.json"))
    s = _by_title(out, "exactly equal to accrued interest")
    assert reconcile_one(s, []).status == "UNDETERMINED"
