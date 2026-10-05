"""Unit tests for classify_failures (stlc.findings) and the per-dimension gate (stlc.gating):
the D13 rules, fail-closed defaults and the config-driven hard/soft split."""

from __future__ import annotations

import copy

import pytest

from stlc.brd import ingest
from stlc.execution.backend import Observation
from stlc.execution.reconcile import reconcile_one
from stlc.findings import CriterionBinding, classify
from stlc.gating import evaluate, load_gating
from stlc.hitl import AUTO_ACTOR
from stlc.rtm import Rtm, RtmRow
from stlc.scenarios import Scenario

CRITICAL = {"AC-01", "AC-02", "BR-03", "BR-05", "BR-07"}


@pytest.fixture(scope="module")
def brd():
    return ingest("current")


def _persona(**kw) -> Scenario:
    base = dict(
        id="SC-900",
        key="k900",
        kind="persona_flow",
        title="Persona test",
        tiers=("api", "ui"),
        covers=("AC-01", "BR-03"),
        origin="persona",
        inputs={"customer_id": "C1003"},
        expected={"decision": "Decline", "tier": "", "apr": "", "amount": "", "reasons": "DTI"},
    )
    return Scenario(**{**base, **kw})


def _obs(
    s: Scenario,
    tier,
    engine=None,
    browser=None,
    attempt=1,
    status="ok",
    values=None,
    error=None,
    raw=None,
) -> Observation:
    return Observation(
        scenario_id=s.id,
        scenario_key=s.key,
        tier=tier,
        engine=engine,
        browser=browser,
        attempt=attempt,
        status=status,
        values=values or {},
        error=error,
        source="replay",
        raw=raw or {},
    )


def _api(s):
    return _obs(s, "api", "http", values=dict(s.expected))


def _classify(s, obs, brd, bindings=()):
    rec = reconcile_one(s, obs)
    return classify([s], [rec], obs, brd, CRITICAL, 1, list(bindings))


def test_browser_that_never_renders_the_anchor_is_stability(brd):
    s = _persona()
    obs = [
        _api(s),
        _obs(s, "ui", "kane", "chrome", values={"decision": "Decline"}),
        _obs(s, "ui", "playwright", "chrome", values={"decision": "Decline"}),
        _obs(s, "ui", "playwright", "webkit", 1, "error", error="not observed: decision"),
        _obs(
            s,
            "ui",
            "playwright",
            "webkit",
            2,
            "error",
            error="Assertion failed: the element with data-testid 'decision-value' is displayed",
        ),
    ]
    [f] = _classify(s, obs, brd)
    assert f.classification == "FLAKY" and f.source == "playwright:webkit"
    assert f.reason.startswith("stability:")


def test_a_browser_failing_for_another_reason_is_missing_evidence(brd):
    s = _persona()
    obs = [
        _api(s),
        _obs(s, "ui", "kane", "chrome", values={"decision": "Decline"}),
        _obs(s, "ui", "playwright", "webkit", status="error", error="TimeoutError: page.goto"),
    ]
    [f] = _classify(s, obs, brd)
    assert f.classification == "MISSING_EVIDENCE"


def test_no_stability_excuse_when_the_other_sources_show_a_defect(brd):
    s = _persona()
    obs = [
        _api(s),
        _obs(s, "ui", "kane", "chrome", values={"decision": "Approve"}),
        _obs(s, "ui", "playwright", "webkit", status="error", error="not observed: decision"),
    ]
    classes = {f.classification for f in _classify(s, obs, brd)}
    assert classes == {"PRODUCT_DEFECT", "MISSING_EVIDENCE"}


def test_dropped_field_is_a_covered_gap_only_if_the_api_matches(brd):
    s = _persona(
        expected={
            "decision": "Approve",
            "tier": "A",
            "apr": "12.99",
            "amount": "25000",
            "reasons": "",
        }
    )
    ui = {"decision": "Approve", "amount": "$25,000.00"}
    kane = _obs(s, "ui", "kane", "chrome", values=ui, raw={"dropped_fields": ["apr"]})
    pw = _obs(s, "ui", "playwright", "chrome", values=ui)
    [gap] = _classify(s, [_api(s), kane, pw], brd)
    assert gap.classification == "EVIDENCE_GAP" and gap.field == "apr"

    bad_api = _obs(s, "api", "http", values={**s.expected, "apr": "17.99"})
    classes = {f.classification for f in _classify(s, [bad_api, kane, pw], brd)}
    assert "EVIDENCE_GAP" not in classes and "PRODUCT_DEFECT" in classes


def test_ui_equal_to_api_but_both_wrong_is_a_defect(brd):
    s = _persona(
        expected={
            "decision": "Approve",
            "tier": "B",
            "apr": "17.99",
            "amount": "20000",
            "reasons": "",
        }
    )
    api = _obs(s, "api", "http", values={**s.expected, "amount": "19994"})
    ui = _obs(
        s,
        "ui",
        "kane",
        "chrome",
        values={"decision": "Approve", "apr": "17.99%", "amount": "$19,994.00"},
    )
    [f] = _classify(s, [api, ui], brd)
    assert f.classification == "PRODUCT_DEFECT" and f.ui_equals_api is True and f.critical


def test_kane_and_playwright_disagreeing_on_a_critical_requirement(brd):
    s = _persona()
    obs = [
        _api(s),
        _obs(s, "ui", "kane", "chrome", values={"decision": "Decline"}),
        _obs(s, "ui", "playwright", "chrome", values={"decision": "Decline (DTI)"}),
    ]
    dis = [f for f in _classify(s, obs, brd) if f.classification == "TOOL_DISAGREEMENT"]
    assert dis and dis[0].critical


def test_criterion_that_is_no_longer_stated_fails_safe_as_a_discrepancy(brd):
    s = Scenario(
        id="SC-901",
        key="k901",
        kind="interest",
        title="t",
        tiers=("api",),
        covers=("NEG-38",),
        origin="catalog",
        inputs={"balance": "9499.99"},
        expected={"first_interest": "142.42"},
    )
    b = CriterionBinding(
        requirement="NEG-38", kind="interest", inputs={}, field="first_interest", amount=99
    )
    [f] = _classify(s, [_api(s)], brd, [b])
    assert f.classification == "SPEC_OR_ORACLE_DISCREPANCY" and f.criterion == "<not stated>"


# --- gate ------------------------------------------------------------------------------


def _row(rid, status="COVERED", in_scope=True):
    return RtmRow(requirement=rid, family="AC", text="", in_scope=in_scope, status=status)


def _gate(gating=None, rows=None, findings=(), review="human", coverage=None, edit=0.0):
    rev = {
        "decision": "approve",
        "human": review == "human",
        "edit_rate_cases": edit,
        "actor": {"human": "human:X", "auto": AUTO_ACTOR}.get(review, review),
    }

    class Report:
        passed = True

    cov = coverage or {"t2": {"after": {"covered": 10, "total": 10}}}
    rtm = Rtm(rows=rows or [_row("AC-02")])
    return evaluate(
        rtm,
        list(findings),
        cov,
        None if review is None else rev,
        [Report()],
        10,
        gating or load_gating(),
    )


def test_clean_evidence_is_green_and_auto_approve_is_reported_not_blocking():
    assert _gate().verdict == "GREEN"
    auto = _gate(review="auto")
    assert auto.verdict == "GREEN" and not auto.human_signed_inputs
    assert any("NOT HUMAN SIGNED" in r for r in auto.reasons)


def test_missing_or_bypassed_human_approval_is_red():
    assert "human_approval_missing_or_bypassed" in _gate(review=None).hard_blockers
    assert _gate(review="llm:some-model").verdict == "RED"


def test_requirement_without_evidence_is_red():
    rtm_rows = [_row("AC-02"), _row("AC-03", status="GAP")]
    g = _gate(rows=rtm_rows)
    assert g.verdict == "RED" and "requirement_without_evidence" in g.hard_blockers


def test_soft_thresholds_are_yellow():
    assert _gate(edit=0.5).soft == ["high_edit_rate"]
    low = {"t3": {"after": {"covered": 90, "total": 100}}}
    assert _gate(coverage=low).soft == ["combinatorial_below_target"]
    assert _gate(rows=[_row("NFR-04", "ATTESTATION_PENDING")]).soft == ["attestation_pending"]


def test_a_trigger_the_config_does_not_list_fails_closed_as_hard():
    gating = copy.deepcopy(load_gating())
    gating["soft_thresholds"].remove("high_edit_rate")
    g = _gate(gating=gating, edit=0.5)
    assert g.verdict == "RED" and g.hard_blockers == ["high_edit_rate"]
