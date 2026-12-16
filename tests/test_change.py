"""D27: existing versus new tests, and what a story's stated rule change does to them."""

from __future__ import annotations

import json
import shutil

import pytest

from stlc.change import change_analysis, inventory, stated_change
from stlc.config import REPO_ROOT, default_rules
from stlc.hitl import AutoApproveGate
from stlc.impact import scenarios_from_bundle
from stlc.runner import RunConfig, start
from stlc.scenarios import ScenarioRegistry

DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"
REGISTRY = REPO_ROOT / "scenarios" / "registry.json"


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    root = tmp_path_factory.mktemp("change")
    shutil.copy(DEMO_DECISIONS, root / "decisions.yaml")
    shutil.copy(REGISTRY, root / "reg.json")
    cfg = RunConfig(
        run_id="change-base",
        mode="replay",
        fixture_set="none",
        decisions_path=str(root / "decisions.yaml"),
        registry_path=str(root / "reg.json"),
        auto_approve=True,
    )
    out = start(cfg, AutoApproveGate(), runs_root=root / "runs")
    spec, overrides, scenarios = scenarios_from_bundle(out.bundle)
    return root, spec, default_rules().with_overrides(overrides), scenarios


def _analyse(run, text):
    root, spec, rules, scenarios = run
    registry = ScenarioRegistry(root / "reg.json")
    return change_analysis(stated_change(text), "r", spec, scenarios, rules, registry)


def test_a_rule_change_is_read_only_in_its_fixed_form():
    said = stated_change("Text. Rule change: INCOME_MULTIPLE_CAP from 0.50 to 0.60. More")
    assert said == {"constant": "INCOME_MULTIPLE_CAP", "from": "0.50", "to": "0.60"}
    assert stated_change("raise the cap from 50% to 60%") is None


def test_every_test_is_still_valid_updated_or_replaced(run):
    before = (run[0] / "reg.json").read_text("utf-8")
    a = _analyse(run, "Rule change: INCOME_MULTIPLE_CAP from 0.50 to 0.60")
    updated = {u["id"] for u in a["updated"]}
    assert a["available"] and a["derives_boundaries"]
    assert len(a["unchanged"]) + len(updated) + len(a["retired"]) == a["total"] == len(run[3])
    assert not updated & set(a["retired"])
    assert updated == {"SC-002"}
    assert a["updated"][0]["changes"] == [{"field": "amount", "before": "20000", "after": "24000"}]
    assert sorted(r for n in a["new"] for r in n["replaces"]) == a["retired"]
    assert a["new"] and not a["reused"]
    assert (run[0] / "reg.json").read_text("utf-8") == before  # analysis creates nothing


def test_a_rule_without_derived_boundaries_says_so(run):
    a = _analyse(run, "Rule change: MIN_ADVANCE from 10 to 25")
    assert a["new"] == [] and a["derives_boundaries"] is False
    assert {u["id"] for u in a["updated"]} >= {"SC-009"}


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Rule change: INCOME_MULTIPLE_CAP from 0.40 to 0.60", "GATE tests 0.50"),
        ("Rule change: INCOME_MULTIPLE_CAP from 0.40 to 0.5", "nothing changes"),
        ("Rule change: DAILY_LIMIT from 1 to 2", "not a rule GATE tests"),
    ],
)
def test_a_change_that_cannot_be_analysed_gives_the_reason(run, text, reason):
    a = _analyse(run, text)
    assert not a["available"] and reason in a["reason"]


def test_inventory_tells_new_tests_from_existing_ones(run, tmp_path):
    root, _, _, scenarios = run
    registry = ScenarioRegistry(root / "reg.json")
    assert all(t["id"] for t in inventory(scenarios, registry)["tests"])
    dropped = scenarios[-1]
    ids = {k: v for k, v in registry.ids.items() if k != dropped.key}
    (tmp_path / "reg.json").write_text(json.dumps({"ids": ids}), encoding="utf-8")
    inv = inventory(scenarios, ScenarioRegistry(tmp_path / "reg.json"))
    assert [t["title"] for t in inv["tests"] if not t["id"]] == [dropped.title]
