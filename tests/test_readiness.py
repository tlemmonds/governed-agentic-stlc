"""The readiness gate (D21): the confidence gate's rules, judged on the plan before execution."""

from __future__ import annotations

from stlc.brd import ingest
from stlc.config import default_rules, load_scope
from stlc.gating import AFTER_EXECUTION, critical_ids, load_gating, readiness
from stlc.rtm import build_rtm
from stlc.scenarios import ScenarioRegistry, build_scenarios


def _plan(scenarios, coverage=None):
    gating = load_gating()
    brd = ingest("current")
    rtm = build_rtm(
        brd,
        load_scope(),
        default_rules(),
        scenarios,
        [],
        [],
        [],
        coverage or {},
        (),
        None,
        {},
        critical_ids(gating),
        planned=True,
    )
    return rtm, gating


def test_requirements_nothing_will_test_block_before_execution():
    rtm, gating = _plan([])
    res = readiness(rtm, [], {}, None, [], gating, "plan")
    assert res.verdict == "RED" and "requirement_without_evidence" in res.hard_blockers
    assert "no planned scenario" in " ".join(res.reasons)
    assert res.stage == "plan" and res.not_judged == list(AFTER_EXECUTION)
    names = [d.name for d in res.dimensions]
    assert "review" not in names and not set(AFTER_EXECUTION) & set(names)


def test_a_planned_requirement_is_not_a_gap_and_undetermined_is_soft(tmp_path):
    reg = ScenarioRegistry(tmp_path / "reg.json")
    scenarios = build_scenarios([], ingest("current"), default_rules(), reg)
    rtm, gating = _plan(scenarios)
    planned = {r.requirement for r in rtm.rows if r.status == "PLANNED"}
    assert planned and not planned & set(rtm.orphan_requirements)
    res = readiness(rtm, scenarios, {}, None, [], gating, "plan")
    und = [s.id for s in scenarios if s.expected_status == "undetermined"]
    assert bool(und) == ("spec_undetermined" in res.soft)  # FR-S8 is open without HITL-1


def test_low_combinatorial_coverage_of_the_approved_set_is_known_before_execution():
    rtm, gating = _plan([])
    cov = {"t2": {"after": {"covered": 10, "total": 10}, "approved": {"covered": 4, "total": 10}}}
    res = readiness(rtm, [], cov, None, [], gating, "plan")
    assert "combinatorial_below_target" in res.soft


def test_scratch_registry_never_touches_the_real_one(tmp_path):
    reg = ScenarioRegistry(tmp_path / "reg.json")
    scratch = reg.scratch()
    scratch.assign("new-key")
    assert "new-key" not in reg.ids
    try:
        scratch.save()
    except RuntimeError:
        pass
    else:
        raise AssertionError("a scratch registry must refuse to save")
    assert not (tmp_path / "reg.json").exists()
