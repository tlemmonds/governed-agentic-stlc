"""Typed pipeline state carried by the LangGraph hub. Nodes return partial updates.

The state never contains the AUT bug preset or any bug-control information: the execution
backend is injected from outside (see ``graph.Deps``).
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from stlc.agents.analyse import Analysis
from stlc.agents.classify import DefectDraft
from stlc.agents.design import TestDesign
from stlc.coverage.model import ParameterModel
from stlc.defects import DefectAnalysis, DefectSnapshot
from stlc.execution.backend import Observation
from stlc.execution.reconcile import Reconciliation
from stlc.findings import Finding
from stlc.gating import GateResult
from stlc.generation_checks import CheckReport
from stlc.hitl import Attestation, HumanDecision, Question
from stlc.rtm import Rtm
from stlc.scenarios import Scenario

Status = Literal["running", "failed_closed", "rejected", "complete"]


class BrdRef(BaseModel):
    spec_version: str
    version: str
    sha256: str


class ProposedCase(BaseModel):
    case: dict[str, str]
    covers: list[str]
    intent: str
    origin: Literal["design", "gap_fill", "human_edit"]


class PipelineState(BaseModel):
    run_id: str
    spec_version: str = "current"
    status: Status = "running"
    halt_reason: str | None = None

    brd: BrdRef | None = None
    rules_overrides: dict[str, str] = Field(default_factory=dict)

    defects: DefectSnapshot | None = None  # D24: open defects, one snapshot per run
    defect_analysis: DefectAnalysis | None = None  # where they block testability
    analysis: Analysis | None = None
    question: Question | None = None
    clarification: HumanDecision | None = None

    design: TestDesign | None = None
    design_attempts: int = 0
    check_reports: list[CheckReport] = Field(default_factory=list)

    model: ParameterModel | None = None
    target_t: int = 2
    proposed: list[ProposedCase] = Field(default_factory=list)
    gap_loops: int = 0
    coverage: dict[str, dict[str, Any]] = Field(default_factory=dict)  # "t2"/"t3" -> before/after

    readiness_plan: GateResult | None = None  # D21: judged on the proposed set
    review: dict[str, Any] | None = None
    approved: list[ProposedCase] = Field(default_factory=list)

    scenarios: list[Scenario] = Field(default_factory=list)
    readiness: GateResult | None = None  # D21: judged on the approved set
    readiness_returns: int = 0  # times the approved set went back to HITL-2a
    observations: list[Observation] = Field(default_factory=list)
    reconciliation: list[Reconciliation] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    defect_drafts: list[DefectDraft] = Field(default_factory=list)
    attestations: dict[str, Attestation] = Field(default_factory=dict)
    rtm: Rtm | None = None

    gate: GateResult | None = None
    signoff: dict[str, Any] | None = None
    final_verdict: str | None = None
    report: dict[str, str] | None = None
