"""Confidence gating. Phase 3 ships config loading and a PROVISIONAL fail-closed gate only.

The provisional gate can return RED or YELLOW, never GREEN: a release verdict needs the full
per-dimension gate (Phase 5).
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from stlc.config import config_dir
from stlc.execution.reconcile import Reconciliation

Verdict = Literal["GREEN", "YELLOW", "RED"]


def load_gating(path: Path | None = None) -> dict:
    return yaml.safe_load((path or config_dir() / "gating.yaml").read_text(encoding="utf-8"))


def critical_ids(gating: dict) -> set[str]:
    return set(gating["risk_tiers"]["critical"])


def target_strength(requirements: tuple[str, ...] | list[str], gating: dict) -> int:
    """Strength to gap-fill a model to: critical t if the model covers any critical requirement."""
    cov = gating["dimensions"]["combinatorial_coverage"]
    if critical_ids(gating) & set(requirements):
        return int(cov["critical"]["t"])
    return int(cov["standard"]["t"])


class GateResult(BaseModel):
    verdict: Verdict
    provisional: bool
    hard_blockers: list[str] = Field(default_factory=list)
    soft: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


def provisional_gate(recs: list[Reconciliation], human_reviewed: bool) -> GateResult:
    """RED on any mismatch, missing evidence or missing human approval; otherwise YELLOW."""
    hard, reasons = [], []
    mism = [r.scenario_id for r in recs if r.status == "MISMATCH"]
    miss = [r.scenario_id for r in recs if r.status == "MISSING_EVIDENCE"]
    und = [r.scenario_id for r in recs if r.status == "UNDETERMINED"]
    if mism:
        hard.append("oracle_mismatch_unclassified")
        reasons.append(f"{len(mism)} scenario(s) disagree with the oracle: {', '.join(mism[:10])}")
    if miss:
        hard.append("requirement_without_evidence")
        reasons.append(f"{len(miss)} scenario(s) have missing evidence: {', '.join(miss[:10])}")
    if not human_reviewed:
        hard.append("human_approval_missing_or_bypassed")
        reasons.append("test set was not approved by a named human (auto-approve)")
    soft = []
    if und:
        soft.append("spec_undetermined")
        reasons.append(
            f"{len(und)} scenario(s) have no spec-determined expectation: {', '.join(und)}"
        )
    reasons.append("provisional gate: per-dimension confidence gating is not built yet (Phase 5)")
    return GateResult(
        verdict="RED" if hard else "YELLOW",
        provisional=True,
        hard_blockers=hard,
        soft=soft,
        reasons=reasons,
    )
