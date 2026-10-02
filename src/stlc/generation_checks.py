"""Deterministic checks on the design specialist's proposal (no LLM).

Schema validity is enforced by the gateway (pydantic). Here: every ``covers`` ID exists in the
BRD and is in scope; every parameter value is in the model; every case is constraint-valid;
no duplicates; and no parameter smuggles in an expected value.
"""

from __future__ import annotations

import json

from pydantic import BaseModel

from stlc.agents.design import TestDesign
from stlc.brd.requirements import BrdDocument
from stlc.coverage.model import ParameterModel

MAX_ATTEMPTS = 3
_EXPECTED_WORDS = ("expected", "outcome", "result", "decision", "verdict", "pass", "fail")


class CheckReport(BaseModel):
    attempt: int
    passed: bool
    problems: list[str]
    valid_cases: int
    total_cases: int


def check_design(
    design: TestDesign, brd: BrdDocument, model: ParameterModel, attempt: int
) -> CheckReport:
    """Validate a proposal. ``problems`` doubles as feedback for the next design attempt."""
    problems: list[str] = []
    seen: dict[str, int] = {}
    valid = 0
    for i, dc in enumerate(design.cases):
        label = f"case {i + 1} ({dc.intent[:40]})"
        names = [p.name for p in dc.params]
        dupes = {n for n in names if names.count(n) > 1}
        if dupes:
            problems.append(f"{label}: parameter given twice: {sorted(dupes)}")
        smuggled = [n for n in names if any(w in n.lower() for w in _EXPECTED_WORDS)]
        if smuggled:
            problems.append(f"{label}: expected-value fields are not allowed: {smuggled}")
        for rid in dc.covers:
            req = brd.requirements.get(rid)
            if req is None:
                problems.append(f"{label}: covers {rid}, which is not a BRD requirement ID")
            elif not req.in_scope:
                problems.append(f"{label}: covers {rid}, which is out of scope")
        case = dc.as_case()
        case_problems = [] if smuggled else model.validate_case(case)
        problems += [f"{label}: {p}" for p in case_problems]
        key = json.dumps(case, sort_keys=True)
        if key in seen:
            problems.append(f"{label}: duplicate of case {seen[key] + 1}")
        else:
            seen[key] = i
        if not case_problems and not smuggled and not dupes:
            valid += 1
    return CheckReport(
        attempt=attempt,
        passed=not problems,
        problems=problems,
        valid_cases=valid,
        total_cases=len(design.cases),
    )
