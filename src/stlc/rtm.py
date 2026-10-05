"""build_rtm: one row per BRD requirement. Deterministic.

Evidence types: ``API`` and ``UI`` (usable observations from a linked scenario),
``ENGINE_UNIT`` + ``UNREACHABLE_BY_DESIGN`` (the oracle's reachability proof for a branch that
cannot fire under the published constants; never a UI coverage gap) and ``ATTESTATION`` (a
named human's statement, D8). Orphan requirements and orphan scenarios are integrity
failures, not warnings.

``planned=True`` builds the same matrix before execution (D21): a requirement with a linked
scenario is PLANNED instead of GAP, so only requirements nothing will test stay GAP.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from stlc.brd.requirements import BrdDocument
from stlc.config import Rules, Scope
from stlc.execution.backend import Observation
from stlc.execution.reconcile import Reconciliation, _final
from stlc.findings import Finding, worst
from stlc.hitl import Attestation
from stlc.oracle.underwriting import reachability
from stlc.scenarios import Scenario

EvidenceType = Literal["UI", "API", "ENGINE_UNIT", "UNREACHABLE_BY_DESIGN", "ATTESTATION"]
RowStatus = Literal[
    "COVERED",
    "PLANNED",
    "GAP",
    "UNREACHABLE_BY_DESIGN",
    "ATTESTED",
    "ATTESTATION_PENDING",
    "OUT_OF_SCOPE",
]


class RtmRow(BaseModel):
    requirement: str
    family: str
    text: str
    in_scope: bool
    scope_reason: str | None = None
    critical: bool = False
    status: RowStatus
    scenarios: list[str] = Field(default_factory=list)
    evidence: list[EvidenceType] = Field(default_factory=list)
    combinatorial: dict[str, float] | None = None  # "t2"/"t3" -> approved coverage ratio
    kane: str = "n/a"  # pass | fail | missing | n/a
    api: str = "n/a"
    stability: dict[str, Any] = Field(default_factory=dict)
    review: str | None = None  # approved | edited | catalog
    classification: str = "PASS"
    findings: list[str] = Field(default_factory=list)
    attestation: Attestation | None = None
    reasons: list[str] = Field(default_factory=list)


class Rtm(BaseModel):
    rows: list[RtmRow]
    orphan_requirements: list[str] = Field(default_factory=list)
    orphan_scenarios: list[str] = Field(default_factory=list)


def _res(o: Observation | None, wrong: bool) -> str:
    if o is None or o.status != "ok":
        return "missing"
    return "fail" if wrong else "pass"


def _summary(results: list[str]) -> str:
    for r in ("fail", "missing", "pass"):
        if r in results:
            return r
    return "n/a"


def build_rtm(
    brd: BrdDocument,
    scope: Scope,
    rules: Rules,
    scenarios: list[Scenario],
    recs: list[Reconciliation],
    observations: list[Observation],
    findings: list[Finding],
    coverage: dict[str, dict[str, Any]],
    model_requirements: tuple[str, ...],
    review: dict[str, Any] | None,
    attestations: dict[str, Attestation],
    critical: set[str],
    *,
    planned: bool = False,
) -> Rtm:
    rec_by = {r.scenario_id: r for r in recs}
    obs_by: dict[str, list[Observation]] = {}
    for o in observations:
        obs_by.setdefault(o.scenario_id, []).append(o)
    unreachable = {
        rid: ev
        for ev in reachability(rules).values()
        if not ev.reachable
        for rid in (ev.rule, ev.covering_requirement)
    }
    comb = {
        k: v.get("approved", v["after"])["covered"] / max(v.get("approved", v["after"])["total"], 1)
        for k, v in coverage.items()
    }
    review_label = None
    if review:
        review_label = {"approve": "approved", "edit": "edited", "reject": "rejected"}[
            review["decision"]
        ]

    rows: list[RtmRow] = []
    for rid, req in brd.requirements.items():
        linked = [s for s in scenarios if rid in s.covers]
        row = RtmRow(
            requirement=rid,
            family=req.family,
            text=req.text,
            in_scope=req.in_scope,
            scope_reason=req.out_of_scope_reason,
            critical=rid in critical,
            status="GAP",
            scenarios=[s.id for s in linked],
        )
        evidence: set[str] = set()
        kane_res: list[str] = []
        api_res: list[str] = []
        retries, flaky, sources = 0, False, {}
        for s in linked:
            mine = [f for f in findings if f.scenario_id == s.id and rid in f.requirements]
            row.findings += [f.id for f in mine]
            wrong = ",".join(f.source or "" for f in mine if f.classification == "PRODUCT_DEFECT")
            for tier in s.tiers:
                finals = _final([x for x in obs_by.get(s.id, []) if x.tier == tier])
                evidence |= {tier.upper() for o in finals.values() if o.status == "ok"}
                if tier == "api":
                    api_res.append(_res(finals.get(None), "api" in wrong))
                    continue
                kane = [lbl for lbl in finals if lbl and lbl.startswith("kane:")]
                kane_res.append(
                    _res(finals[kane[0]] if kane else None, any(k in wrong for k in kane))
                )
                for lbl, o in finals.items():
                    sources[f"{s.id} {lbl}"] = "ok" if o.status == "ok" else (o.error or o.status)
            rec = rec_by.get(s.id)
            if rec:
                retries += rec.retries
            flaky = flaky or any(f.classification == "FLAKY" for f in mine)
            if s.origin in ("design", "gap_fill", "human_edit"):
                row.review = "edited" if s.origin == "human_edit" else review_label
            elif row.review is None:
                row.review = "catalog"
        row.kane, row.api = _summary(kane_res), _summary(api_res)
        row.stability = {"retries": retries, "flaky": flaky, "sources": sources}
        row.classification = worst(
            [f.classification for f in findings if f.id in set(row.findings)]
        )
        if rid in model_requirements:
            row.combinatorial = comb

        if not req.in_scope:
            row.status = "OUT_OF_SCOPE"
            row.reasons.append(req.out_of_scope_reason or "out of scope")
        elif rid in scope.attestation:
            evidence.discard("API")
            evidence.discard("UI")
            row.attestation = attestations.get(rid)
            if row.attestation:
                row.status = "ATTESTED"
                evidence.add("ATTESTATION")
                row.reasons.append(
                    f"attested by {row.attestation.attested_by} ({row.attestation.source})"
                )
            else:
                row.status = "ATTESTATION_PENDING"
                row.reasons.append(f"needs a named human attestation: {scope.attestation[rid]}")
        elif rid in unreachable:
            ev = unreachable[rid]
            row.status = "UNREACHABLE_BY_DESIGN"
            evidence |= {"ENGINE_UNIT", "UNREACHABLE_BY_DESIGN"}
            row.reasons.append(f"{ev.rule} cannot fire: {ev.argument}")
        elif evidence:
            row.status = "COVERED"
        elif planned and any(s.tiers for s in linked):
            row.status = "PLANNED"
            row.reasons.append("planned: " + ", ".join(s.id for s in linked))
        else:
            row.status = "GAP"
            row.reasons.append(
                "no scenario covers it"
                if not linked
                else "linked scenarios produced no usable evidence: "
                + ", ".join(s.id for s in linked)
            )
        row.evidence = sorted(evidence)  # type: ignore[assignment]
        rows.append(row)

    in_scope = {r.requirement for r in rows if r.in_scope}
    return Rtm(
        rows=rows,
        orphan_requirements=[r.requirement for r in rows if r.status == "GAP"],
        orphan_scenarios=[s.id for s in scenarios if not in_scope & set(s.covers)],
    )
