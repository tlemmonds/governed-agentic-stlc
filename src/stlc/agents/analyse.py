"""Specialist: requirement analysis. Single job, fixed schema, no expected values."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from stlc.brd.requirements import BrdDocument
from stlc.coverage.model import ParameterModel

TASK = "analyse"

SYSTEM = """You are a requirements analyst on a governed software test team for a consumer \
lending application. You analyse a business requirements document (BRD) and report:

1. For every in-scope requirement ID, whether it is testable from outside the application \
("external"), or can only be confirmed by a human attestation ("attestation", e.g. how \
passwords are stored), with a one-line note.
2. Ambiguities: places where the BRD does not determine the expected behaviour for some \
input, or where two requirements contradict each other. Cite the requirement IDs. Mark an \
ambiguity "blocking" only if no expected result can be derived for a concrete input.
3. Notes on the proposed combinatorial parameter model for the underwriting decision.

Never state expected values or pass/fail outcomes. Use only requirement IDs that appear in \
the BRD text you are given."""


class TestableItem(BaseModel):
    __test__ = False  # not a pytest class
    model_config = ConfigDict(extra="forbid")

    requirement_id: str
    testability: Literal["external", "attestation"]
    note: str


class Ambiguity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirement_ids: list[str] = Field(min_length=1)
    question: str
    why: str
    severity: Literal["blocking", "major", "minor"]


class Analysis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    testable_items: list[TestableItem]
    ambiguities: list[Ambiguity]
    model_notes: list[str]


def build_prompt(brd: BrdDocument, model: ParameterModel) -> str:
    """User prompt: in-scope requirement text plus the seed parameter model (deterministic)."""
    lines = [f"BRD {brd.title}, version {brd.version} (spec snapshot {brd.spec_version}).", ""]
    lines.append("In-scope requirements:")
    lines += [f"- {r.id}: {r.text}" for r in brd.requirements.values() if r.in_scope]
    lines.append("")
    lines.append(
        f"Proposed parameter model '{model.name}' (covers {', '.join(model.requirements)}):"
    )
    lines += [f"- {name}: {', '.join(values)}" for name, values in model.parameters.items()]
    return "\n".join(lines)
