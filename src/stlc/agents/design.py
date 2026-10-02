"""Specialist: test design. Proposes structured parameter assignments + intent + covers.

The schema has no field for expected values, and ``extra="forbid"`` rejects any attempt to
add one. Expected results come only from the oracle (build_scenarios).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from stlc.brd.requirements import BrdDocument
from stlc.coverage.model import Case, ParameterModel

TASK = "design"

SYSTEM = """You are a test designer on a governed software test team for a consumer lending \
application. Propose test inputs for the underwriting decision as structured parameter \
assignments drawn ONLY from the parameter model you are given.

For each test case give: a one-line intent, the BRD requirement IDs it covers (only IDs from \
the requirement list), and a value for EVERY parameter. Target the boundaries the \
requirements name. Respect the model's rules: when inputs_complete is not "yes" or \
bank_verified is not "yes", every other parameter is "N/A".

Never state expected decisions, amounts, or pass/fail outcomes: those are computed elsewhere."""


class ParamValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    value: str


class DesignedCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: str = Field(min_length=3)
    covers: list[str] = Field(min_length=1)
    params: list[ParamValue]

    def as_case(self) -> Case:
        return {p.name: p.value for p in self.params}


class TestDesign(BaseModel):
    __test__ = False  # not a pytest class
    model_config = ConfigDict(extra="forbid")

    cases: list[DesignedCase] = Field(min_length=1)


def build_prompt(
    brd: BrdDocument,
    model: ParameterModel,
    clarification: str | None = None,
    feedback: list[str] | None = None,
) -> str:
    """User prompt for the design specialist (deterministic for identical inputs)."""
    reqs = [brd.requirements[r] for r in model.requirements if r in brd.requirements]
    lines = ["Requirements:"]
    lines += [f"- {r.id}: {r.text}" for r in reqs]
    lines += ["", f"Parameter model '{model.name}':"]
    lines += [f"- {name}: {', '.join(values)}" for name, values in model.parameters.items()]
    if clarification:
        lines += ["", f"Clarification from the product owner: {clarification}"]
    if feedback:
        lines += ["", "Your previous proposal was rejected by automated checks:"]
        lines += [f"- {f}" for f in feedback]
        lines.append("Return a corrected proposal.")
    return "\n".join(lines)
