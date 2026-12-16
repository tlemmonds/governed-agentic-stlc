"""Confidence gating: deterministic, config-driven, dimension by dimension (spec §9).

Nothing is blended into one score. Each dimension raises named triggers; ``gating.yaml``
says which triggers are hard blockers (RED) and which are soft thresholds (YELLOW). A trigger
the config does not list is treated as a hard blocker (fail closed). GREEN only when no
dimension raises anything.

:func:`readiness` applies the same rules to the plan before execution (D21), so a gap is
found while it can still be fixed; :func:`evaluate` judges the results after execution.
Readiness also judges the open defects found in the Understand phase (D24): where a known
defect blocks a scenario's route to the AUT, before any time is spent executing it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from stlc.config import config_dir
from stlc.defects import DefectAnalysis, DefectId, defect_ref
from stlc.findings import Finding
from stlc.generation_checks import CheckReport
from stlc.hitl import AUTO_ACTOR
from stlc.rtm import Rtm
from stlc.scenarios import Scenario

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


class Dimension(BaseModel):
    name: str
    status: Literal["pass", "soft", "hard"] = "pass"
    triggers: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)


class GateResult(BaseModel):
    verdict: Verdict
    provisional: bool = False
    hard_blockers: list[str] = Field(default_factory=list)
    soft: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    dimensions: list[Dimension] = Field(default_factory=list)
    human_signed_inputs: bool = False  # HITL-2a approved by a named human
    attestation_required: list[str] = Field(default_factory=list)
    spec_issues: list[str] = Field(default_factory=list)  # finding ids routed to a human
    stage: Literal["plan", "approved", "results"] = "results"  # readiness stages: D21
    not_judged: list[str] = Field(default_factory=list)  # dimensions that need results


def _ids(findings: list[Finding], cls: str) -> list[Finding]:
    return [f for f in findings if f.classification == cls]


def _list(items: list[str], n: int = 8) -> str:
    return ", ".join(items[:n]) + (f" (+{len(items) - n} more)" if len(items) > n else "")


def _requirement_coverage(rtm: Rtm, dims: dict, *, planned: bool = False) -> Dimension:
    d = Dimension(name="requirement_coverage")
    in_scope = [
        r for r in rtm.rows if r.in_scope and r.status not in ("ATTESTED", "ATTESTATION_PENDING")
    ]
    ok = ("COVERED", "UNREACHABLE_BY_DESIGN") + (("PLANNED",) if planned else ())
    covered = [r for r in in_scope if r.status in ok]
    ratio = len(covered) / max(len(in_scope), 1)
    d.metrics = {
        "in_scope": len(in_scope),
        "covered": len(covered),
        "ratio": round(ratio, 4),
        "out_of_scope": sum(not r.in_scope for r in rtm.rows),
    }
    if ratio < float(dims["requirement_coverage"]["hard_min"]):
        d.triggers.append("requirement_without_evidence")
        d.reasons.append(
            (
                f"{len(rtm.orphan_requirements)} in-scope requirement(s) have no planned "
                "scenario, so they cannot get evidence: "
                if planned
                else f"{len(rtm.orphan_requirements)} in-scope requirement(s) have no evidence: "
            )
            + _list(rtm.orphan_requirements)
        )
    if rtm.orphan_scenarios:
        d.triggers.append("orphan_scenario")
        d.reasons.append(
            f"scenario(s) linked to no in-scope requirement: {_list(rtm.orphan_scenarios)}"
        )
    return d


def _attestation(rtm: Rtm) -> tuple[Dimension, list[str]]:
    d = Dimension(name="attestation")
    pending = [r.requirement for r in rtm.rows if r.status == "ATTESTATION_PENDING"]
    d.metrics = {
        "attested": [r.requirement for r in rtm.rows if r.status == "ATTESTED"],
        "pending": pending,
    }
    if pending:
        d.triggers.append("attestation_pending")
        d.reasons.append(
            f"residual risk: {_list(pending)} can only be confirmed by a named human "
            "attestation (D8)"
        )
    return d, pending


def _combinatorial(coverage: dict[str, dict[str, Any]], dims: dict) -> Dimension:
    d = Dimension(name="combinatorial_coverage")
    cov_cfg = dims["combinatorial_coverage"]
    targets = {f"t{c['t']}": float(c["min"]) for c in (cov_cfg["standard"], cov_cfg["critical"])}
    for key, v in sorted(coverage.items()):
        rep = v.get("approved", v["after"])
        got = rep["covered"] / max(rep["total"], 1)
        d.metrics[key] = round(got, 4)
        need = targets.get(key)
        if need is not None and got < need:
            d.triggers.append("combinatorial_below_target")
            d.reasons.append(f"{key} coverage {got:.2%} is below the {need:.0%} target")
    return d


def _review(review: dict[str, Any] | None, dims: dict) -> tuple[Dimension, bool]:
    d = Dimension(name="review")
    human = bool(review and review.get("human"))
    if review is None:
        d.triggers.append("human_approval_missing_or_bypassed")
        d.reasons.append("the test set has no recorded HITL-2a decision")
    elif not human and review.get("actor") != AUTO_ACTOR:
        d.triggers.append("human_approval_missing_or_bypassed")
        d.reasons.append(f"the test set was approved by a non-human actor {review.get('actor')!r}")
    elif not human:
        d.reasons.append(
            "NOT HUMAN SIGNED: the test set was auto-approved (CI/replay); this verdict can "
            "never become final"
        )
    rate_cases = (review or {}).get("edit_rate_cases") or 0.0
    d.metrics = {"edit_rate_cases": rate_cases, "human": human}
    if rate_cases > float(dims["review"]["max_edit_rate_soft"]):
        d.triggers.append("high_edit_rate")
        d.reasons.append(
            f"heavy human rewrite: {rate_cases:.0%} of proposed cases changed at HITL-2a"
        )
    return d, human


def _generation(check_reports: list[CheckReport], dims: dict) -> Dimension:
    d = Dimension(name="generation_checks")
    if dims["generation_checks"]["must_pass"] and not (check_reports and check_reports[-1].passed):
        d.triggers.append("generation_checks_failed")
        d.reasons.append("the approved design did not pass the generation checks")
    return d


def _grade(out: list[Dimension], gating: dict) -> tuple[list[str], list[str], list[str]]:
    hard_cfg = set(gating.get("hard_blockers", []))
    soft_cfg = set(gating.get("soft_thresholds", []))
    hard, soft, reasons = [], [], []
    for d in out:
        for t in d.triggers:
            if t in soft_cfg and t not in hard_cfg:
                soft.append(t)
                d.status = "hard" if d.status == "hard" else "soft"
            else:
                hard.append(t)
                d.status = "hard"
        reasons += d.reasons
    if not hard and not soft:
        reasons.append("every dimension clears its threshold")
    return hard, soft, reasons


def evaluate(
    rtm: Rtm,
    findings: list[Finding],
    coverage: dict[str, dict[str, Any]],
    review: dict[str, Any] | None,
    check_reports: list[CheckReport],
    executed: int,
    gating: dict,
) -> GateResult:
    dims = gating["dimensions"]
    out: list[Dimension] = [_requirement_coverage(rtm, dims)]
    att, pending = _attestation(rtm)
    out += [att, _combinatorial(coverage, dims)]

    # execution_evidence ----------------------------------------------------------------
    d = Dimension(name="execution_evidence")
    defects = _ids(findings, "PRODUCT_DEFECT")
    missing = _ids(findings, "MISSING_EVIDENCE")
    gaps = _ids(findings, "EVIDENCE_GAP")
    d.metrics = {"product_defects": len(defects), "missing": len(missing), "gaps": len(gaps)}
    if defects:
        d.triggers.append("oracle_mismatch_classified_PRODUCT_DEFECT")
        d.reasons.append(
            f"{len(defects)} product defect(s) against the oracle, on requirement(s) "
            + _list(sorted({r for f in defects for r in f.requirements}))
            + ": "
            + " (details under Findings), e.g. "
            + "; ".join(f"{f.scenario_id} {f.reason}" for f in defects[:2])
        )
    if missing:
        d.triggers.append("execution_evidence_missing")
        d.reasons.append(
            f"{len(missing)} expected observation(s) missing (never a pass): "
            + "; ".join(f"{f.scenario_id} {f.reason}" for f in missing[:4])
        )
    if gaps:
        d.triggers.append("evidence_gap_covered")
        d.reasons.append(
            "UI evidence gap, covered by the API tier (D13): "
            + "; ".join(f"{f.scenario_id} {f.reason}" for f in gaps)
        )
    out.append(d)

    # spec ------------------------------------------------------------------------------
    d = Dimension(name="spec")
    disc = _ids(findings, "SPEC_OR_ORACLE_DISCREPANCY")
    und = _ids(findings, "UNDETERMINED")
    if disc:
        d.triggers.append("spec_or_oracle_discrepancy")
        d.reasons.append(
            "spec criterion disagrees with the oracle (a human decides; no defect filed): "
            + "; ".join(f"{f.scenario_id} {f.reason}" for f in disc)
        )
    if und:
        d.triggers.append("spec_undetermined")
        d.reasons.append(
            f"{len(und)} scenario(s) have no spec-determined expectation: "
            + _list([f.scenario_id for f in und])
        )
    out.append(d)

    # stability -------------------------------------------------------------------------
    d = Dimension(name="stability")
    flaky = _ids(findings, "FLAKY")
    persistent = [f for f in flaky if f.source]
    intermittent = sorted({f.scenario_id for f in flaky if not f.source})
    rate = len(intermittent) / max(executed, 1)
    d.metrics = {"flaky_rate": round(rate, 4), "persistent": len(persistent)}
    if rate > float(dims["stability"]["max_flaky_rate"]):
        d.triggers.append("flaky_above_threshold")
        d.reasons.append(
            f"stability: flaky rate {rate:.1%} is above "
            f"{float(dims['stability']['max_flaky_rate']):.0%}: {_list(intermittent)}"
        )
    if persistent:
        d.triggers.append("persistent_browser_failure")
        d.reasons.append("; ".join(f"{f.scenario_id} {f.reason}" for f in persistent))
    out.append(d)

    # tool_agreement (Kane AND Playwright must agree, D2) ---------------------------------
    d = Dimension(name="tool_agreement")
    dis = _ids(findings, "TOOL_DISAGREEMENT")
    crit = [f for f in dis if f.critical]
    if crit:
        d.triggers.append("kane_playwright_disagreement_on_critical")
        d.reasons.append(
            "Kane and Playwright disagree on a critical requirement: "
            + "; ".join(f"{f.scenario_id} {f.reason}" for f in crit)
        )
    if len(dis) > len(crit):
        d.triggers.append("tool_disagreement")
        d.reasons.append(
            "Kane and Playwright disagree: "
            + "; ".join(f"{f.scenario_id} {f.reason}" for f in dis if not f.critical)
        )
    out.append(d)

    rev, human = _review(review, dims)
    out += [rev, _generation(check_reports, dims)]

    hard, soft, reasons = _grade(out, gating)
    return GateResult(
        verdict="RED" if hard else ("YELLOW" if soft else "GREEN"),
        hard_blockers=hard,
        soft=soft,
        reasons=reasons,
        dimensions=out,
        human_signed_inputs=human,
        attestation_required=pending,
        spec_issues=[f.id for f in disc],
    )


def _open_defects(defects: DefectAnalysis, scenarios: list[Scenario]) -> Dimension:
    """D24: what the open defects do to this plan's testability (readiness only)."""
    d = Dimension(name="open_defects")
    if defects.status == "not_checked":
        d.triggers.append("open_defects_not_checked")
        d.reasons.append(
            f"open defects were not checked ({defects.source}: {defects.reason}), so a "
            "defect that blocks testing cannot be ruled out"
        )
        return d
    blocked_all, blocked_tier, known = [], [], []
    for s in scenarios:
        by_tier = {t: defects.tier_blocked_by(s.kind, t) for t in s.tiers}
        hit = {t: ids for t, ids in by_tier.items() if ids}
        ids = sorted({i for v in hit.values() for i in v})
        if hit and len(hit) == len(s.tiers):
            blocked_all.append((s.id, ids))
        elif hit:
            blocked_tier.append((s.id, sorted(hit), ids))
        k = defects.known_on(s.covers)
        if k:
            known.append((s.id, k))
    d.metrics = {
        "open": defects.open,
        "blocked_paths": defects.blocked_paths,
        "scenarios_blocked": len(blocked_all),
        "scenarios_tier_blocked": len(blocked_tier),
        "scenarios_on_known_defects": len(known),
        "unmapped": defects.unmapped,
    }

    def bugs(ids: list[DefectId]) -> str:
        return ", ".join(defect_ref(i) for i in ids)

    if blocked_all:
        d.triggers.append("open_defect_blocks_scenario")
        d.reasons.append(
            f"{len(blocked_all)} scenario(s) cannot reach the AUT on any tier because an open "
            "blocker defect sits on their route: "
            + _list([f"{sid} ({bugs(ids)})" for sid, ids in blocked_all])
        )
    if blocked_tier:
        d.triggers.append("open_defect_blocks_tier")
        d.reasons.append(
            f"{len(blocked_tier)} scenario(s) lose a tier to an open blocker defect, so that "
            "tier gives no evidence; the other tier still tests them: "
            + _list([f"{sid} {'/'.join(t)} ({bugs(ids)})" for sid, t, ids in blocked_tier])
        )
    if known:
        d.triggers.append("known_open_defect")
        reqs = sorted(defects.known)
        d.reasons.append(
            f"{len(known)} scenario(s) test requirement(s) with an open defect "
            f"({_list([f'{r} {bugs(defects.known[r])}' for r in reqs])}): expect them to fail "
            "for a known reason"
        )
    if defects.unmapped_blockers:
        d.triggers.append("unmapped_open_defect")
        d.reasons.append(
            f"open blocker defect(s) {bugs(defects.unmapped_blockers)} name no BRD requirement, "
            "so GATE cannot tell what they block: a human must map them"
        )
    return d


# Dimensions that need execution evidence; the readiness gate cannot judge them (D21).
AFTER_EXECUTION = ("execution_evidence", "stability", "tool_agreement")


def readiness(
    rtm: Rtm,
    scenarios: list[Scenario],
    coverage: dict[str, dict[str, Any]],
    review: dict[str, Any] | None,
    check_reports: list[CheckReport],
    gating: dict,
    stage: Literal["plan", "approved"],
    defects: DefectAnalysis | None = None,
) -> GateResult:
    """The readiness gate (D21): the same gating.yaml, judged on the plan before execution.

    ``rtm`` is the planned matrix (``build_rtm(..., planned=True)``). The verdict is a ceiling:
    the best the run can get once it executes. ``plan`` is judged on the proposed set before
    HITL-2a (no review yet); ``approved`` on the set the human approved, after build_scenarios.
    ``defects`` is the Understand phase's open-defect analysis (D24), when the run took one.
    """
    dims = gating["dimensions"]
    out: list[Dimension] = [_requirement_coverage(rtm, dims, planned=True)]
    att, pending = _attestation(rtm)
    out += [att, _combinatorial(coverage, dims)]
    d = Dimension(name="spec")
    und = [s.id for s in scenarios if s.expected_status == "undetermined"]
    if und:
        d.triggers.append("spec_undetermined")
        d.reasons.append(
            f"{len(und)} scenario(s) have no spec-determined expectation, so the oracle has "
            f"nothing to check them against: {_list(und)}"
        )
    out.append(d)
    if defects is not None:
        out.append(_open_defects(defects, scenarios))
    human = False
    if stage == "approved":
        rev, human = _review(review, dims)
        out.append(rev)
    out.append(_generation(check_reports, dims))
    hard, soft, reasons = _grade(out, gating)
    return GateResult(
        verdict="RED" if hard else ("YELLOW" if soft else "GREEN"),
        stage=stage,
        hard_blockers=hard,
        soft=soft,
        reasons=reasons,
        dimensions=out,
        human_signed_inputs=human,
        attestation_required=pending,
        not_judged=list(AFTER_EXECUTION),
    )
