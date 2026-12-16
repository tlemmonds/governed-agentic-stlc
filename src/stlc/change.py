"""What a story's rule change means for the test set: which existing tests stand, which need a
new expected result, and which new cases are needed (D27).

A story states the change in one fixed form, ``Rule change: INCOME_MULTIPLE_CAP from 0.50 to
0.60``. It is parsed, never interpreted by a model, and measured by :mod:`stlc.impact` on the
scenarios of a completed run. Analysis only: nothing runs, no rule changes, and the scenario
registry is not written.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import ValidationError

from stlc.brd import ingest
from stlc.config import Rules
from stlc.impact import impact
from stlc.scenarios import Scenario, ScenarioRegistry, scenario_key

_RULE_CHANGE = re.compile(
    r"\brule change\s*:\s*([A-Z][A-Z_]+)\s+from\s+\$?([\d.,]*\d)\s+to\s+\$?([\d.,]*\d)", re.I
)
# The only constant whose boundary cases the coverage model defines relative to it, so the only
# one GATE can derive replacements for. For any other, it must say so rather than report "0 new".
DERIVES_BOUNDARIES = frozenset({"INCOME_MULTIPLE_CAP"})


def stated_change(text: str) -> dict[str, str] | None:
    """The first rule change a story states: ``{constant, from, to}``."""
    m = _RULE_CHANGE.search(text or "")
    if not m:
        return None
    return {
        "constant": m[1].upper(),
        "from": m[2].replace(",", ""),
        "to": m[3].replace(",", ""),
    }


def _same(a: Any, b: Any) -> bool:
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except InvalidOperation:
        return False


def change_analysis(
    change: dict[str, str],
    run_id: str,
    spec_version: str,
    scenarios: list[Scenario],
    rules: Rules,
    registry: ScenarioRegistry,
) -> dict[str, Any]:
    """Sort a completed run's tests by what ``change`` does to each of them."""
    name, to = change["constant"], change["to"]
    out: dict[str, Any] = {"change": change, "run_id": run_id, "available": False}
    try:
        current = rules.constant(name)
        rules.with_overrides({name: to})
    except KeyError:
        return {**out, "reason": f"{name} is not a rule GATE tests."}
    except ValidationError:
        return {**out, "reason": f"{to} is not a valid value for {name}."}
    out["current"] = str(current)
    if _same(current, to):
        return {**out, "reason": f"{name} is already {current}, so nothing changes."}
    if not _same(current, change["from"]):
        why = f"The story says {name} is {change['from']} today, but GATE tests {current}."
        return {**out, "reason": why}

    rep = impact({name: to}, scenarios, ingest(spec_version), rules, registry.scratch())
    by_id = {s.id: s for s in scenarios}
    replaced = {r.scenario_id for r in rep.replaced}
    updated: dict[str, dict[str, Any]] = {}
    for c in rep.outcome_changes:
        if c.scenario_id in replaced:
            continue  # its inputs move too, so it is listed once, as replaced
        s = by_id[c.scenario_id]
        row = updated.setdefault(
            s.id, {"id": s.id, "title": s.title, "tiers": list(s.tiers), "changes": []}
        )
        row["changes"].append({"field": c.field, "before": c.before, "after": c.after})
    new: dict[str, dict[str, Any]] = {}
    reused: list[str] = []
    for r in rep.replaced:
        key = scenario_key("underwriting", r.new_inputs)
        if key in registry.ids:
            reused.append(registry.ids[key])
            continue
        row = new.setdefault(
            key,
            {
                "replaces": [],
                "boundary": r.case.get("requested_vs_cap", ""),
                "inputs": r.new_inputs,
                "changed_inputs": {
                    k: {"before": r.old_inputs.get(k, ""), "after": v}
                    for k, v in r.new_inputs.items()
                    if r.old_inputs.get(k) != v
                },
                "expected": r.new_expected,
            },
        )
        row["replaces"].append(r.scenario_id)
    touched = replaced | set(updated)
    return {
        **out,
        "available": True,
        "total": len(scenarios),
        "requirements": rep.affected_requirements,
        "unchanged": [s.id for s in scenarios if s.id not in touched],
        "updated": list(updated.values()),
        "retired": sorted(replaced),
        "new": list(new.values()),
        "reused": sorted(set(reused)),
        "derives_boundaries": name in DERIVES_BOUNDARIES,
    }


def inventory(scenarios: list[Scenario], registry: ScenarioRegistry) -> dict[str, Any]:
    """Which of a plan's tests already have a permanent ID and which are new. Call it before the
    registry takes the new ones; a new test has no SC-### until the plan is approved."""
    return {
        "total": len(scenarios),
        "tests": [
            {
                "id": registry.ids.get(s.key),
                "title": s.title,
                "covers": list(s.covers),
                "tiers": list(s.tiers),
            }
            for s in scenarios
        ],
    }
