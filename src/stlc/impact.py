"""Impact analysis: what a rule-constant change touches, and the incremental re-run set.

Deterministic and offline. Given a change such as ``INCOME_MULTIPLE_CAP=0.60`` and the
scenarios of a completed run, it reports:

* the affected requirements (the BRD dependency map, ``rules.yaml``) and the scenarios linked
  to them;
* every existing scenario whose oracle outcome flips under the new constant, on the SAME
  concrete inputs (personas, servicing, matrix cases alike);
* the boundary cases that must be re-materialized because their inputs are defined by the
  constant ("requested exactly at the cap", "cap + $0.01"): under a new cap the old inputs
  no longer sit on the boundary, so new scenarios replace them on the next run.

The incremental re-run set is the flips plus the re-materialized boundaries; every other
scenario keeps its inputs and its expected outcome, so its evidence stands. Analysis only (D7):
nothing is executed and the scenario registry is not written.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field

from stlc.brd.requirements import BrdDocument
from stlc.config import Rules
from stlc.oracle import Application, underwrite
from stlc.scenarios import Scenario, ScenarioRegistry, _uw_expected, build_scenarios

# Case values whose concrete inputs are defined by a rule constant (coverage model).
BOUNDARY_VALUES = {"requested_vs_cap": ("exactly_cap", "cap_plus_0.01")}


class OutcomeChange(BaseModel):
    scenario_id: str
    title: str
    matrix: bool = False  # a combinatorial case (not a persona or catalog scenario)
    field: str
    before: str
    after: str


class Replacement(BaseModel):
    scenario_id: str  # retired
    title: str
    case: dict[str, str]
    old_inputs: dict[str, str]
    new_inputs: dict[str, str]
    new_expected: dict[str, str]


class ImpactReport(BaseModel):
    change: dict[str, str]
    old_values: dict[str, str]
    affected_requirements: list[str]
    linked_scenarios: list[str] = Field(default_factory=list)  # cover an affected requirement
    outcome_changes: list[OutcomeChange] = Field(default_factory=list)
    replaced: list[Replacement] = Field(default_factory=list)
    rerun: list[str] = Field(default_factory=list)  # existing scenario IDs to re-run
    rerun_tiers: dict[str, list[str]] = Field(default_factory=dict)  # tier -> scenario IDs
    unchanged: int = 0


def _expected_same_inputs(s: Scenario, rebuilt: dict[str, Scenario], rules: Rules) -> dict:
    """The oracle's expectation for ``s``'s own concrete inputs under ``rules``."""
    if s.case is None:  # personas, catalog variants, servicing: inputs never depend on rules
        return rebuilt[s.key].expected
    app = Application.model_validate(
        {k: (v or None) for k, v in s.inputs.items() if k in Application.model_fields}
    )
    return _uw_expected(underwrite(app, rules))


def _is_boundary(case: dict[str, str]) -> bool:
    return any(case.get(p) in vals for p, vals in BOUNDARY_VALUES.items())


def impact(
    change: dict[str, str],
    scenarios: list[Scenario],
    brd: BrdDocument,
    rules: Rules,
    registry: ScenarioRegistry,
) -> ImpactReport:
    new_rules = rules.with_overrides(change)  # KeyError on an unknown constant
    order = list(brd.requirements)
    affected = sorted(
        {rid for c in change for rid in brd.dependency_map.get(c, ())}, key=order.index
    )
    cases = [(s.case, list(s.covers), s.origin) for s in scenarios if s.case is not None]
    rebuilt_list = build_scenarios(cases, brd, new_rules, registry)
    rebuilt = {s.key: s for s in rebuilt_list}
    by_case = {json.dumps(s.case, sort_keys=True): s for s in rebuilt_list if s.case}

    report = ImpactReport(
        change=change,
        old_values={c: str(rules.constant(c)) for c in change},
        affected_requirements=affected,
        linked_scenarios=[s.id for s in scenarios if set(s.covers) & set(affected)],
    )
    rerun: set[str] = set()
    for old in scenarios:
        after = _expected_same_inputs(old, rebuilt, new_rules)
        flips = [
            OutcomeChange(
                scenario_id=old.id,
                title=old.title,
                matrix=old.case is not None,
                field=f,
                before=old.expected.get(f, ""),
                after=after.get(f, ""),
            )
            for f in sorted(set(old.expected) | set(after))
            if old.expected.get(f, "") != after.get(f, "")
        ]
        report.outcome_changes += flips
        new = by_case.get(json.dumps(old.case, sort_keys=True)) if old.case else None
        if new is not None and new.inputs != old.inputs and _is_boundary(old.case):
            report.replaced.append(
                Replacement(
                    scenario_id=old.id,
                    title=old.title,
                    case=old.case,
                    old_inputs=old.inputs,
                    new_inputs=new.inputs,
                    new_expected=new.expected,
                )
            )
        if flips or any(r.scenario_id == old.id for r in report.replaced):
            rerun.add(old.id)
        else:
            report.unchanged += 1
    by_id = {s.id: s for s in scenarios}
    report.rerun = sorted(rerun)
    for sid in report.rerun:
        for tier in by_id[sid].tiers:
            report.rerun_tiers.setdefault(tier, []).append(sid)
    return report


def scenarios_from_bundle(bundle_path: Path) -> tuple[str, dict[str, str], list[Scenario]]:
    """(spec_version, the run's human-decided rule overrides, scenarios) of a completed run."""
    bundle = json.loads(Path(bundle_path).read_text(encoding="utf-8"))
    brd = bundle["run"]["brd"] or {}
    scen = [Scenario.model_validate(s) for s in bundle.get("scenarios", [])]
    return brd.get("spec_version", "current"), bundle["run"].get("rules_overrides", {}), scen
