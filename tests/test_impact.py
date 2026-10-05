"""Impact analysis (kickoff spec §8, §12.4): affected requirements, outcome flips on the same
inputs, re-materialized boundary cases and the incremental re-run set. Offline."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from stlc.brd import ingest
from stlc.config import REPO_ROOT, default_rules
from stlc.hitl import AutoApproveGate
from stlc.impact import impact, scenarios_from_bundle
from stlc.runner import RunConfig, start
from stlc.scenarios import ScenarioRegistry

DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"
REGISTRY = REPO_ROOT / "scenarios" / "registry.json"


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    root = tmp_path_factory.mktemp("impact")
    shutil.copy(DEMO_DECISIONS, root / "decisions.yaml")
    shutil.copy(REGISTRY, root / "reg.json")
    cfg = RunConfig(
        run_id="impact-base",
        mode="replay",
        fixture_set="none",
        decisions_path=str(root / "decisions.yaml"),
        registry_path=str(root / "reg.json"),
        auto_approve=True,
    )
    out = start(cfg, AutoApproveGate(), runs_root=root / "runs")
    spec, overrides, scenarios = scenarios_from_bundle(Path(out.bundle))
    rules = default_rules().with_overrides(overrides)
    return root, spec, rules, scenarios


def _impact(run, value):
    root, spec, rules, scenarios = run
    registry = ScenarioRegistry(root / "reg.json")
    return impact({"INCOME_MULTIPLE_CAP": value}, scenarios, ingest(spec), rules, registry)


def _marcus(rep):
    return {c.field: (c.before, c.after) for c in rep.outcome_changes if c.scenario_id == "SC-002"}


def test_cap_change_names_the_dependent_requirements_and_marcus(run):
    rep = _impact(run, "0.60")
    assert {"BR-05", "BR-07", "AC-06", "NEG-09", "NEG-10"} <= set(rep.affected_requirements)
    assert rep.old_values == {"INCOME_MULTIPLE_CAP": "0.50"}
    assert _marcus(rep) == {"amount": ("20000", "24000")}  # still a counter-offer, larger
    assert "SC-002" in rep.rerun and "SC-002" in rep.rerun_tiers["ui"]


def test_at_075_marcus_flips_to_approve(run):  # D7
    assert _marcus(_impact(run, "0.75")) == {
        "amount": ("20000", "30000"),
        "decision": ("Counter-Offer", "Approve"),
    }


def test_rerun_set_is_incremental(run):
    _, _, _, scenarios = run
    rep = _impact(run, "0.60")
    servicing = {s.id for s in scenarios if s.kind in ("cash_advance", "payment", "interest")}
    assert not servicing & set(rep.rerun)  # the cap never touches servicing evidence
    assert rep.unchanged + len(rep.rerun) == len(scenarios)
    # cap-defined boundary cases are re-materialized onto the new cap
    for r in rep.replaced:
        assert r.case["requested_vs_cap"] in ("exactly_cap", "cap_plus_0.01")
        assert r.new_inputs["requested_amount"] != r.old_inputs["requested_amount"]


def test_the_persisted_rule_decisions_are_kept(run):
    rep = _impact(run, "0.60")  # FR-S8's human decision must not resurface as "undetermined"
    assert not [c for c in rep.outcome_changes if c.scenario_id == "SC-020"]


def test_unknown_constant_is_refused_and_registry_untouched(run):
    root = run[0]
    before = (root / "reg.json").read_text("utf-8")
    with pytest.raises(KeyError):
        impact({"NOT_A_RULE": "1"}, run[3], ingest(run[1]), run[2], ScenarioRegistry())
    _impact(run, "0.60")
    assert (root / "reg.json").read_text("utf-8") == before
    assert json.loads(before)["ids"]
