"""The deterministic hub: a LangGraph state machine is the ONLY router.

Agents never call each other; every node returns typed updates to the hub. Each node is
wrapped so it emits node_started / node_finished / node_failed events, and any exception
fails the run CLOSED (status ``failed_closed``) and routes to publish_report, so even a
halted run leaves a bundle and an audit trail. Human checkpoints use ``interrupt``; the
runner answers them through a HumanGate and resumes from the persisted checkpoint.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from stlc.agents import analyse as analyse_agent
from stlc.agents import classify as classify_agent
from stlc.agents import design as design_agent
from stlc.audit import AuditLog, sha256_json
from stlc.brd import check_rules_against_brd, ingest
from stlc.brd.requirements import BrdDocument
from stlc.change import inventory
from stlc.config import Rules, load_scope, rules_for, spec_overlay
from stlc.coverage.engine import CoverageEngine
from stlc.coverage.model import ParameterModel, load_model
from stlc.defects import (
    DEFAULT_BLOCKER_MAX_SEVERITY,
    DefectAnalysis,
    DefectSource,
    UncheckedSource,
    load_paths,
)
from stlc.defects import analyse as analyse_defects
from stlc.defects import dumps as defects_json
from stlc.execution.backend import ExecutionBackend
from stlc.execution.reconcile import reconcile as reconcile_all
from stlc.findings import Finding, classify
from stlc.gating import (
    GateResult,
    critical_ids,
    evaluate,
    load_gating,
    readiness,
    target_strength,
)
from stlc.generation_checks import MAX_ATTEMPTS, check_design
from stlc.hitl import (
    Attestation,
    DecisionStore,
    HumanDecision,
    QuestionAnswer,
    ReviewAnswer,
    SignoffAnswer,
    edit_rate,
    is_human,
    model_edit_rate,
    now,
    select_question,
    unified_diff,
)
from stlc.llm_gateway import LLMSettings, call_llm, can_call
from stlc.report.render import BUNDLE_SCHEMA_VERSION, render_file
from stlc.rtm import Rtm
from stlc.rtm import build_rtm as make_rtm
from stlc.scenarios import ScenarioRegistry, build_scenarios
from stlc.state import BrdRef, PipelineState, ProposedCase

MAX_GAP_LOOPS = 3
MAX_READINESS_RETURNS = 2  # D21: then a still-blocked plan fails closed


@dataclass
class Deps:
    """Everything a node needs that is not state. Injected; never checkpointed."""

    audit: AuditLog
    llm: LLMSettings
    backend: ExecutionBackend
    engine: CoverageEngine
    decisions: DecisionStore
    registry: ScenarioRegistry
    run_dir: Path
    defects: DefectSource | None = None  # D24: the open-defect tracker


class FailClosed(Exception):
    """Raised by a node to stop the run with a recorded reason."""


def _jsonable(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_jsonable(v) for v in obj]
    return obj


def _interrupt_kind(exc: GraphInterrupt) -> tuple[str | None, str | None]:
    try:
        value = exc.args[0][0].value
        return value.get("kind"), sha256_json(value)
    except (IndexError, AttributeError, TypeError):
        return None, None


NodeFn = Callable[[PipelineState, Deps], dict[str, Any]]


def node(name: str) -> Callable[[NodeFn], Callable]:
    """Wrap a node: emit lifecycle events and convert any failure into a closed run."""

    def deco(fn: NodeFn) -> Callable:
        def wrapped(state: PipelineState, config: RunnableConfig) -> dict[str, Any]:
            deps: Deps = config["configurable"]["deps"]
            deps.audit.append(name, "system", event="node_started")
            try:
                update = fn(state, deps) or {}
            except GraphInterrupt as exc:
                kind, phash = _interrupt_kind(exc)
                deps.audit.append(
                    name, "system", event="hitl_requested", input_hash=phash, detail={"kind": kind}
                )
                raise
            except Exception as exc:  # noqa: BLE001 - every failure must fail closed
                reason = f"{name}: {type(exc).__name__}: {exc}"
                deps.audit.append(name, "system", event="node_failed", detail={"error": reason})
                return {"status": "failed_closed", "halt_reason": reason}
            deps.audit.append(
                name, "system", event="node_finished", output_hash=sha256_json(_jsonable(update))
            )
            return update

        wrapped.__name__ = name
        return wrapped

    return deco


def _brd(state: PipelineState) -> BrdDocument:
    brd = ingest(state.brd.spec_version)
    if brd.sha256 != state.brd.sha256:
        raise FailClosed("BRD snapshot changed during the run")
    return brd


def _rules(state: PipelineState) -> Rules:
    return rules_for(state.brd.spec_version).with_overrides(state.rules_overrides)


# --- Nodes -----------------------------------------------------------------------------------


@node("ingest_brd")
def ingest_brd(state: PipelineState, deps: Deps) -> dict:
    brd = ingest(state.spec_version)
    drift = check_rules_against_brd(brd, rules_for(brd.spec_version))
    overlay = spec_overlay(brd.spec_version)
    model = load_model()
    t = target_strength(model.requirements, load_gating())
    deps.audit.append(
        "ingest_brd",
        "system",
        output_hash=brd.sha256,
        brd_ids=brd.ids(),
        detail={
            "spec_version": brd.spec_version,
            "brd_version": brd.version,
            "sha256": brd.sha256,
            "requirements": len(brd.requirements),
            "in_scope": sum(r.in_scope for r in brd.requirements.values()),
            "rules_drift": [d.model_dump() for d in drift],
            "model": model.name,
            "model_fingerprint": model.fingerprint(),
            "target_strength": t,
            # D32: only a version with its own rules records them here
            **({"spec_rules": overlay["rules"]} if overlay else {}),
        },
    )
    ref = BrdRef(spec_version=brd.spec_version, version=brd.version, sha256=brd.sha256)
    return {"brd": ref, "model": model, "target_t": t}


@node("ingest_defects")
def ingest_defects(state: PipelineState, deps: Deps) -> dict:
    """D24: snapshot the open defects and work out where they block testability. Code only:
    no LLM maps a defect or decides what it blocks. Not checked is recorded, never 'none'."""
    brd = _brd(state)
    source = deps.defects or UncheckedSource("none", "no defect tracker is set for this run")
    snapshot = source.snapshot(set(brd.requirements))
    cfg = load_gating()["dimensions"].get("open_defects") or {}
    analysis = analyse_defects(
        snapshot,
        {r.id for r in brd.requirements.values() if r.in_scope},
        load_paths(),
        int(cfg.get("blocker_max_severity", DEFAULT_BLOCKER_MAX_SEVERITY)),
    )
    _write(deps.run_dir / "defects.json", defects_json(snapshot))
    deps.audit.append(
        "ingest_defects",
        "system",
        event="tool_call",
        output_hash=sha256_json(snapshot.model_dump(mode="json")),
        brd_ids=sorted({r for d in snapshot.defects for r in d.requirements}),
        detail={
            "status": snapshot.status,
            "source": snapshot.source,
            "reason": snapshot.reason,
            "open": len(snapshot.defects),
            "blocked_paths": analysis.blocked_paths,
            "known": analysis.known,
            "unmapped": analysis.unmapped,
        },
    )
    return {"defects": snapshot, "defect_analysis": analysis}


@node("analyse")
def analyse(state: PipelineState, deps: Deps) -> dict:
    brd = _brd(state)
    prompt = analyse_agent.build_prompt(brd, state.model)
    result, _ = call_llm(
        analyse_agent.TASK,
        analyse_agent.SYSTEM,
        prompt,
        analyse_agent.Analysis,
        deps.llm,
        deps.audit,
        brd_ids=[r.id for r in brd.requirements.values() if r.in_scope],
    )
    unknown = sorted(
        {
            rid
            for a in result.ambiguities
            for rid in a.requirement_ids
            if rid not in brd.requirements
        }
        | {
            t.requirement_id
            for t in result.testable_items
            if t.requirement_id not in brd.requirements
        }
    )
    if unknown:
        raise FailClosed(f"analysis cites requirement IDs not in the BRD: {unknown}")
    return {"analysis": result}


@node("hitl_1")
def hitl_1(state: PipelineState, deps: Deps) -> dict:
    ambiguities = state.analysis.ambiguities if state.analysis else []
    q = select_question(rules_for(state.brd.spec_version), ambiguities)
    if q is None:
        return {}
    stored = deps.decisions.get(q.id)
    if stored:
        deps.audit.append(
            "hitl_1",
            f"human:{stored.decided_by}",
            event="hitl_resolved",
            brd_ids=q.requirement_ids,
            human_decision={**stored.model_dump(), "reused_from_decisions_file": True},
        )
        return {"question": q, "clarification": stored, "rules_overrides": stored.applies}

    payload = {"kind": "question", "question": q.model_dump()}
    if state.defect_analysis:  # D24: the human sees the open-defect picture while answering
        payload["defects"] = state.defect_analysis.model_dump(mode="json")
    ans = QuestionAnswer.model_validate(interrupt(payload))
    if not is_human(ans.actor):
        raise FailClosed("a clarifying question can only be answered by a named human")
    if q.options and ans.answer not in {o.value for o in q.options}:
        raise FailClosed(f"answer {ans.answer!r} is not one of the offered options")
    decision = HumanDecision(
        question_id=q.id,
        answer=ans.answer,
        statement=ans.statement or ans.answer,
        decided_by=ans.actor.removeprefix("human:"),
        decided_at=now(),
        source=f"hitl_1 run {state.run_id}",
        applies={q.resolves: ans.answer} if q.resolves else {},
    )
    deps.decisions.put(decision)
    deps.audit.append(
        "hitl_1",
        ans.actor,
        event="hitl_resolved",
        brd_ids=q.requirement_ids,
        human_decision=decision.model_dump(),
    )
    return {"question": q, "clarification": decision, "rules_overrides": decision.applies}


@node("design")
def design(state: PipelineState, deps: Deps) -> dict:
    attempt = state.design_attempts + 1
    feedback = None
    if state.check_reports and not state.check_reports[-1].passed:
        feedback = state.check_reports[-1].problems
        deps.audit.append("design", "system", event="retry", detail={"attempt": attempt})
    brd = _brd(state)
    clar = state.clarification.statement if state.clarification else None
    prompt = design_agent.build_prompt(brd, state.model, clar, feedback)
    result, _ = call_llm(
        design_agent.TASK,
        design_agent.SYSTEM,
        prompt,
        design_agent.TestDesign,
        deps.llm,
        deps.audit,
        brd_ids=list(state.model.requirements),
    )
    return {"design": result, "design_attempts": attempt}


@node("generation_checks")
def generation_checks(state: PipelineState, deps: Deps) -> dict:
    report = check_design(state.design, _brd(state), state.model, state.design_attempts)
    deps.audit.append(
        "generation_checks",
        "system",
        detail=report.model_dump(),
        output_hash=sha256_json(report.model_dump()),
    )
    update: dict[str, Any] = {"check_reports": [*state.check_reports, report]}
    if report.passed:
        update["proposed"] = [
            ProposedCase(case=dc.as_case(), covers=dc.covers, intent=dc.intent, origin="design")
            for dc in state.design.cases
        ]
    elif state.design_attempts >= MAX_ATTEMPTS:
        update["status"] = "failed_closed"
        update["halt_reason"] = (
            f"generation checks failed {MAX_ATTEMPTS} times; first problems: "
            + "; ".join(report.problems[:3])
        )
    return update


@node("coverage_analysis")
def coverage_analysis(state: PipelineState, deps: Deps) -> dict:
    cases = [p.case for p in state.proposed]
    coverage = dict(state.coverage)
    for t in sorted({2, state.target_t}):
        rep = deps.engine.measure(state.model, cases, t)
        prev = coverage.get(f"t{t}", {})
        coverage[f"t{t}"] = {
            "before": prev.get("before", rep.model_dump(mode="json")),
            "after": rep.model_dump(mode="json"),
        }
    deps.audit.append(
        "coverage_analysis",
        "system",
        tool_calls=[{"engine": deps.engine.name}],
        detail={
            k: {
                "before": v["before"]["covered"],
                "after": v["after"]["covered"],
                "total": v["after"]["total"],
            }
            for k, v in coverage.items()
        },
    )
    return {"coverage": coverage}


@node("gap_fill")
def gap_fill(state: PipelineState, deps: Deps) -> dict:
    new = deps.engine.fill(state.model, [p.case for p in state.proposed], state.target_t)
    deps.audit.append(
        "gap_fill",
        "system",
        event="tool_call",
        tool_calls=[{"engine": deps.engine.name, "t": state.target_t, "added": len(new)}],
    )
    added = [
        ProposedCase(
            case=c,
            covers=[],
            intent=f"gap-fill: closes t={state.target_t} tuples",
            origin="gap_fill",
        )
        for c in new
    ]
    loops = state.gap_loops + 1 if new else MAX_GAP_LOOPS
    return {"proposed": [*state.proposed, *added], "gap_loops": loops}


def _standing(deps: Deps) -> dict[str, Attestation]:
    scope = load_scope()
    return {rid: a for rid, a in deps.decisions.attestations().items() if rid in scope.attestation}


def _planned(state: PipelineState, deps: Deps, scenarios: list) -> Rtm:
    _, critical = _gating_inputs(state)
    return make_rtm(
        _brd(state),
        load_scope(),
        _rules(state),
        scenarios,
        [],
        [],
        [],
        state.coverage,
        state.model.requirements if state.model else (),
        state.review,
        _standing(deps),
        critical,
        planned=True,
    )


@node("plan_readiness")
def plan_readiness(state: PipelineState, deps: Deps) -> dict:
    """D21: judge the proposed plan before a human approves it or anything runs. The oracle
    runs on a scratch registry, so previewed cases never take a permanent SC-### ID."""
    cases = [(p.case, p.covers, p.origin) for p in state.proposed]
    preview = build_scenarios(cases, _brd(state), _rules(state), deps.registry.scratch())
    gating, _ = _gating_inputs(state)
    result = readiness(
        _planned(state, deps, preview),
        preview,
        state.coverage,
        None,
        state.check_reports,
        gating,
        "plan",
        state.defect_analysis,
    )
    deps.audit.append(
        "plan_readiness", "system", event="gate_result", detail=result.model_dump(mode="json")
    )
    return {"readiness_plan": result}


def _inventory(state: PipelineState, deps: Deps) -> dict:
    cases = [(p.case, p.covers, p.origin) for p in state.proposed]
    preview = build_scenarios(cases, _brd(state), _rules(state), deps.registry.scratch())
    return inventory(preview, deps.registry)


def _write(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


@node("hitl_2a")
def hitl_2a(state: PipelineState, deps: Deps) -> dict:
    proposed = [p.model_dump() for p in state.proposed]
    returned = bool(state.readiness_returns and state.readiness)
    base = list(state.approved) if returned else list(state.proposed)  # what "approve" approves
    params = {k: list(v) for k, v in state.model.parameters.items()}
    cov = "; ".join(
        f"{k}: {v['before']['covered']}/{v['before']['total']} -> "
        f"{v['after']['covered']}/{v['after']['total']}"
        for k, v in state.coverage.items()
    )
    summary = (
        f"{len(proposed)} cases ({sum(p['origin'] == 'design' for p in proposed)} designed, "
        f"{sum(p['origin'] == 'gap_fill' for p in proposed)} gap-fill). Coverage {cov}."
    )
    ready = state.readiness if returned else state.readiness_plan
    if ready:
        summary += (
            f" Readiness before execution: {ready.verdict} (the best verdict this plan can get)"
            + (f"; blocked by {', '.join(ready.hard_blockers)}" if ready.hard_blockers else "")
            + "."
        )
    if returned:
        summary = (
            "Sent back: the approved set has new hard blocker(s) "
            f"({', '.join(state.readiness.hard_blockers)}), so it was not executed. " + summary
        )
    payload: dict[str, Any] = {
        "kind": "review",
        "summary": summary,
        "cases": [p.model_dump() for p in base],
        "model_parameters": params,
        "coverage": state.coverage,
        "readiness": ready.model_dump(mode="json") if ready else None,
        "returned": returned,
        # D27: which tests exist already. After a return the registry holds this set's new IDs,
        # so "new" could no longer be told apart and is not claimed.
        "inventory": None if returned else _inventory(state, deps),
    }
    ans = ReviewAnswer.model_validate(interrupt(payload))
    hitl_dir = deps.run_dir / "hitl"
    tag = f"2a_return{state.readiness_returns}" if returned else "2a"
    review: dict[str, Any] = {
        "decision": ans.decision,
        "actor": ans.actor,
        "human": is_human(ans.actor),
        "reason": ans.reason,
        "at": now(),
        "proposed_path": _write(hitl_dir / f"{tag}_proposed.json", json.dumps(proposed, indent=2)),
        "proposed_hash": sha256_json(proposed),
    }
    update: dict[str, Any] = {}
    if ans.decision == "reject":
        update = {
            "status": "rejected",
            "halt_reason": f"test set rejected by {ans.actor}: {ans.reason}",
        }
        approved_cases, model = [], state.model
    elif ans.decision == "approve":
        approved_cases, model = base, state.model
    else:
        new_params = ans.model_parameters or params
        model = ParameterModel(
            name=state.model.name,
            parameters={k: tuple(v) for k, v in new_params.items()},
            constraints=state.model.constraints,
            requirements=state.model.requirements,
            default_strength=state.model.default_strength,
        )
        before_keys = {json.dumps(p.case, sort_keys=True) for p in state.proposed}
        approved_cases = []
        for raw in ans.cases or []:
            pc = ProposedCase.model_validate(raw)
            if json.dumps(pc.case, sort_keys=True) not in before_keys:
                pc = pc.model_copy(update={"origin": "human_edit"})
            problems = model.validate_case(pc.case)
            if problems:
                raise FailClosed(f"edited case {pc.case} is invalid: {problems}")
            approved_cases.append(pc)
        approved = [p.model_dump() for p in approved_cases]
        review["cases_diff_path"] = _write(
            hitl_dir / f"{tag}_cases.diff", unified_diff(proposed, approved, "cases")
        )
        review["model_diff_path"] = _write(
            hitl_dir / f"{tag}_model.diff",
            unified_diff([params], [{k: list(v) for k, v in model.parameters.items()}], "model"),
        )
    approved = [p.model_dump() for p in approved_cases]
    review["approved_path"] = _write(
        hitl_dir / f"{tag}_approved.json", json.dumps(approved, indent=2)
    )
    review["approved_hash"] = sha256_json(approved)
    review["edit_rate_cases"] = edit_rate(proposed, approved) if ans.decision != "reject" else None
    review["edit_rate_model"] = model_edit_rate(
        params, {k: list(v) for k, v in model.parameters.items()}
    )
    coverage = dict(state.coverage)
    if ans.decision != "reject":  # an emptied set measures 0%, not the proposed coverage
        for t in sorted({2, state.target_t}):
            rep = deps.engine.measure(model, [p.case for p in approved_cases], t)
            coverage[f"t{t}"] = {
                **coverage.get(f"t{t}", {}),
                "approved": rep.model_dump(mode="json"),
            }
    deps.audit.append(
        "hitl_2a",
        ans.actor,
        event="hitl_resolved",
        human_decision=review,
        input_hash=review["proposed_hash"],
        output_hash=review["approved_hash"],
    )
    return {
        **update,
        "review": review,
        "approved": approved_cases,
        "model": model,
        "coverage": coverage,
    }


@node("build_scenarios")
def build_scenarios_node(state: PipelineState, deps: Deps) -> dict:
    brd = _brd(state)
    cases = [(p.case, p.covers, p.origin) for p in state.approved]
    scenarios = build_scenarios(cases, brd, _rules(state), deps.registry)
    deps.registry.save()
    deps.audit.append(
        "build_scenarios",
        "system",
        output_hash=sha256_json([s.model_dump(mode="json") for s in scenarios]),
        brd_ids=sorted({r for s in scenarios for r in s.covers}),
        detail={
            "scenarios": len(scenarios),
            "undetermined": [s.id for s in scenarios if s.expected_status == "undetermined"],
            "rules_overrides": state.rules_overrides,
        },
    )
    return {"scenarios": scenarios}


@node("readiness_gate")
def readiness_gate(state: PipelineState, deps: Deps) -> dict:
    """D21: the approved set, with its oracle values, judged before anything executes. A
    hard blocker never executes: one the human's edits introduced goes back to HITL-2a (at
    most MAX_READINESS_RETURNS times); one the human approved knowingly fails closed."""
    gating, _ = _gating_inputs(state)
    result = readiness(
        _planned(state, deps, state.scenarios),
        state.scenarios,
        state.coverage,
        state.review,
        state.check_reports,
        gating,
        "approved",
        state.defect_analysis,
    )
    deps.audit.append(
        "readiness_gate", "system", event="gate_result", detail=result.model_dump(mode="json")
    )
    update: dict[str, Any] = {"readiness": result}
    if not result.hard_blockers:
        return update
    # blockers the human already saw (in the plan, or when the set was sent back) and approved
    seen = set(state.readiness_plan.hard_blockers) if state.readiness_plan else set()
    if state.readiness_returns and state.readiness:
        seen |= set(state.readiness.hard_blockers)
    new = [t for t in result.hard_blockers if t not in seen]
    if new and state.readiness_returns < MAX_READINESS_RETURNS:
        deps.audit.append(
            "readiness_gate",
            "system",
            event="retry",
            detail={"back_to": "hitl_2a", "new_hard_blockers": new},
        )
        return {**update, "readiness_returns": state.readiness_returns + 1, "scenarios": []}
    hard = [r for d in result.dimensions if d.status == "hard" for r in d.reasons]
    return {
        **update,
        "status": "failed_closed",
        "halt_reason": "readiness gate: hard blocker(s) before execution, so nothing was "
        "executed: " + "; ".join(hard),
    }


def _after_readiness(s: PipelineState) -> str:
    if s.status != "running":
        return "publish_report"
    return "hitl_2a" if s.readiness and s.readiness.hard_blockers else "execute"


@node("execute")
def execute(state: PipelineState, deps: Deps) -> dict:
    obs = deps.backend.execute(state.scenarios, deps.run_dir)
    deps.audit.append(
        "execute",
        "system",
        event="tool_call",
        tool_calls=[
            {
                "backend": deps.backend.name,
                "mode": deps.backend.mode,
                "scenarios": len(state.scenarios),
                "observations": len(obs),
                "missing": sum(o.status == "missing" for o in obs),
                "errors": sum(o.status == "error" for o in obs),
            }
        ],
        output_hash=sha256_json([o.model_dump(mode="json") for o in obs]),
    )
    return {"observations": obs}


@node("reconcile")
def reconcile(state: PipelineState, deps: Deps) -> dict:
    recs = reconcile_all(state.scenarios, state.observations)
    counts: dict[str, int] = {}
    for r in recs:
        counts[r.status] = counts.get(r.status, 0) + 1
    deps.audit.append("reconcile", "system", detail={"status_counts": counts})
    return {"reconciliation": recs}


def _gating_inputs(state: PipelineState) -> tuple[dict, set[str]]:
    gating = load_gating()
    return gating, critical_ids(gating)


def _known(f: Finding, by_kind: dict[str, str], defects: DefectAnalysis) -> Finding:
    """The open defects that explain a finding: a product defect on a requirement with an open
    defect, or any finding on a tier an open blocker cuts off. A label only: the
    classification, and so the verdict, never changes because a defect is already known."""
    ids: set[int] = set()
    if f.classification == "PRODUCT_DEFECT":
        ids |= set(defects.known_on(f.requirements))
    tier = (f.source or "").split(":", 1)[0]
    if tier in ("api", "ui") and f.scenario_id in by_kind:
        ids |= set(defects.tier_blocked_by(by_kind[f.scenario_id], tier))
    return f.model_copy(update={"known_defects": sorted(ids)}) if ids else f


@node("classify_failures")
def classify_failures(state: PipelineState, deps: Deps) -> dict:
    brd = _brd(state)
    gating, critical = _gating_inputs(state)
    by_kind = {s.id: s.kind for s in state.scenarios}
    findings = classify(
        state.scenarios,
        state.reconciliation,
        state.observations,
        brd,
        critical,
        int(gating["dimensions"]["stability"]["max_retries"]),
    )
    if state.defect_analysis:  # D24: label findings an open defect already explains
        findings = [_known(f, by_kind, state.defect_analysis) for f in findings]
    counts: dict[str, int] = {}
    for f in findings:
        counts[f.classification] = counts.get(f.classification, 0) + 1
    by_id = {s.id: s for s in state.scenarios}
    defects = [f for f in findings if f.classification == "PRODUCT_DEFECT"]
    drafts = {f.id: classify_agent.template_draft(f, by_id[f.scenario_id]) for f in defects}
    llm_note = "no product defects"
    if defects:
        prompt = classify_agent.build_prompt(defects, by_id)
        schema = classify_agent.DefectDrafts
        if can_call(classify_agent.TASK, classify_agent.SYSTEM, prompt, schema, deps.llm):
            result, _ = call_llm(
                classify_agent.TASK,
                classify_agent.SYSTEM,
                prompt,
                schema,
                deps.llm,
                deps.audit,
                brd_ids=sorted({r for f in defects for r in f.requirements}),
            )
            # Prose only: a draft for an unknown finding is dropped, never a new finding.
            drafts.update({d.finding_id: d for d in result.drafts if d.finding_id in drafts})
            llm_note = "LLM-drafted prose; classification and values are deterministic"
        else:
            llm_note = "template drafts only: no replay fixture for the LLM draft task"
    deps.audit.append(
        "classify_failures",
        "system",
        output_hash=sha256_json([f.model_dump(mode="json") for f in findings]),
        brd_ids=sorted({r for f in findings for r in f.requirements}),
        detail={"counts": counts, "defect_drafts": len(drafts), "drafts": llm_note, "filed": 0},
    )
    return {"findings": findings, "defect_drafts": list(drafts.values())}


def _rtm(state: PipelineState, attestations: dict) -> Rtm:
    _, critical = _gating_inputs(state)
    return make_rtm(
        _brd(state),
        load_scope(),
        _rules(state),
        state.scenarios,
        state.reconciliation,
        state.observations,
        state.findings,
        state.coverage,
        state.model.requirements if state.model else (),
        state.review,
        attestations,
        critical,
    )


def _gate(state: PipelineState, rtm: Rtm) -> GateResult:
    gating, _ = _gating_inputs(state)
    executed = sum(r.status != "UNDETERMINED" for r in state.reconciliation)
    return evaluate(
        rtm, state.findings, state.coverage, state.review, state.check_reports, executed, gating
    )


@node("build_rtm")
def build_rtm(state: PipelineState, deps: Deps) -> dict:
    standing = _standing(deps)
    for a in standing.values():
        deps.audit.append(
            "build_rtm",
            f"human:{a.attested_by}",
            event="hitl_resolved",
            brd_ids=[a.requirement],
            human_decision={**a.model_dump(), "reused_from_decisions_file": True},
        )
    rtm = _rtm(state, standing)
    counts: dict[str, int] = {}
    for r in rtm.rows:
        counts[r.status] = counts.get(r.status, 0) + 1
    deps.audit.append(
        "build_rtm",
        "system",
        output_hash=sha256_json(rtm.model_dump(mode="json")),
        detail={
            "status_counts": counts,
            "orphan_requirements": rtm.orphan_requirements,
            "orphan_scenarios": rtm.orphan_scenarios,
        },
    )
    return {"rtm": rtm, "attestations": standing}


@node("confidence_gate")
def confidence_gate(state: PipelineState, deps: Deps) -> dict:
    gate = _gate(state, state.rtm)
    deps.audit.append("confidence_gate", "system", event="gate_result", detail=gate.model_dump())
    return {"gate": gate}


@node("verdict")
def verdict(state: PipelineState, deps: Deps) -> dict:
    gate = state.gate
    deps.audit.append(
        "verdict",
        "system",
        detail={"proposed": gate.verdict, "hard_blockers": gate.hard_blockers, "soft": gate.soft},
    )
    return {}


@node("hitl_2b")
def hitl_2b(state: PipelineState, deps: Deps) -> dict:
    gate = state.gate
    summary = f"Proposed verdict {gate.verdict}. " + " ".join(gate.reasons)
    issues = set(gate.spec_issues)
    ans = SignoffAnswer.model_validate(
        interrupt(
            {
                "kind": "signoff",
                "verdict": gate.verdict,
                "summary": summary,
                "gate": gate.model_dump(),
                "attestation_required": gate.attestation_required,
                "spec_issues": [f.model_dump() for f in state.findings if f.id in issues],
            }
        )
    )
    if ans.decision == "override" and (not ans.reason or not ans.override_verdict):
        raise FailClosed("an override needs a verdict and a recorded reason")
    if ans.decision == "override" and not is_human(ans.actor):
        raise FailClosed("only a named human can override the verdict")
    human = is_human(ans.actor)
    update: dict[str, Any] = {}
    attested = {r: t for r, t in ans.attestations.items() if r in gate.attestation_required}
    if attested:
        if not human:
            raise FailClosed("only a named human can attest a requirement (D8)")
        attestations = dict(state.attestations)
        for rid, text in attested.items():
            a = Attestation(
                requirement=rid,
                statement=text,
                attested_by=ans.actor.removeprefix("human:"),
                attested_at=now(),
                source=f"hitl_2b run {state.run_id}",
            )
            deps.decisions.put_attestation(a)
            attestations[rid] = a
        # Re-evaluate deterministically with the new attestations; the human signs that.
        rtm = _rtm(state, attestations)
        gate = _gate(state, rtm)
        deps.audit.append("hitl_2b", "system", event="gate_result", detail=gate.model_dump())
        update = {"rtm": rtm, "attestations": attestations, "gate": gate}
    final = ans.override_verdict if ans.decision == "override" else gate.verdict
    if not human:
        final = None  # never final on the system's authority: NOT HUMAN SIGNED
    signoff = {
        **ans.model_dump(),
        "human": human,
        "proposed": gate.verdict,
        "final": final,
        "at": now(),
    }
    deps.audit.append("hitl_2b", ans.actor, event="hitl_resolved", human_decision=signoff)
    return {**update, "signoff": signoff, "final_verdict": final}


def build_bundle(state: PipelineState, deps: Deps) -> dict[str, Any]:
    """The single data source for the static report and the future web console."""
    events = [
        r.model_dump(mode="json", include={"seq", "ts", "event", "step", "actor"})
        for r in deps.audit.records()
    ]
    signoff = state.signoff or {}
    return {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "run": {
            "run_id": state.run_id,
            "status": "complete" if state.status == "running" else state.status,
            "halt_reason": state.halt_reason,
            "brd": state.brd.model_dump() if state.brd else None,
            "rules_overrides": state.rules_overrides,
            "metadata": {},  # filled by the runner (presenter-only, outside the graph)
        },
        "verdict": {
            "proposed": state.gate.verdict if state.gate else None,
            "final": state.final_verdict,
            "status": "SIGNED" if signoff.get("human") else ("UNSIGNED" if signoff else None),
            "provisional": state.gate.provisional if state.gate else None,
            "signed_by": signoff.get("actor"),
            "human_signed": bool(signoff.get("human")),
            "override_reason": signoff.get("reason")
            if signoff.get("decision") == "override"
            else None,
        },
        "gate": state.gate.model_dump(mode="json") if state.gate else None,
        "readiness": {
            "plan": state.readiness_plan.model_dump(mode="json") if state.readiness_plan else None,
            "approved": state.readiness.model_dump(mode="json") if state.readiness else None,
            "returns": state.readiness_returns,
        },
        "defects": {
            "snapshot": state.defects.model_dump(mode="json") if state.defects else None,
            "analysis": state.defect_analysis.model_dump(mode="json")
            if state.defect_analysis
            else None,
        },
        "clarification": state.clarification.model_dump() if state.clarification else None,
        "open_questions": [
            a.model_dump() for a in (state.analysis.ambiguities if state.analysis else [])
        ],
        "generation_checks": [c.model_dump() for c in state.check_reports],
        "coverage": state.coverage,
        "review": state.review,
        "signoff": state.signoff,
        "scenarios": [s.model_dump(mode="json") for s in state.scenarios],
        "observations": [o.model_dump(mode="json") for o in state.observations],
        "reconciliation": [r.model_dump(mode="json") for r in state.reconciliation],
        "findings": [f.model_dump(mode="json") for f in state.findings],
        "defect_drafts": [
            {**d.model_dump(mode="json"), "status": "draft - not filed"}
            for d in state.defect_drafts
        ],
        "rtm": state.rtm.model_dump(mode="json") if state.rtm else None,
        "audit_excerpt": events[-60:],
    }


@node("publish_report")
def publish_report(state: PipelineState, deps: Deps) -> dict:
    bundle = build_bundle(state, deps)
    bundle_path = deps.run_dir / "bundle.json"
    bundle_path.write_text(json.dumps(bundle, indent=2, default=str) + "\n", encoding="utf-8")
    html_path = render_file(bundle_path)
    deps.audit.append(
        "publish_report",
        "system",
        output_hash=sha256_json(bundle),
        detail={"bundle": str(bundle_path), "html": str(html_path)},
    )
    update: dict[str, Any] = {"report": {"bundle": str(bundle_path), "html": str(html_path)}}
    if state.status == "running":
        update["status"] = "complete"
    return update


# --- Wiring ------------------------------------------------------------------------------------


def _ok(next_node: str) -> Callable[[PipelineState], str]:
    def route(s: PipelineState) -> str:
        return next_node if s.status == "running" else "publish_report"

    return route


def _after_checks(s: PipelineState) -> str:
    if s.status != "running":
        return "publish_report"
    return "coverage_analysis" if s.check_reports[-1].passed else "design"


def _after_coverage(s: PipelineState) -> str:
    if s.status != "running":
        return "publish_report"
    complete = all(v["after"]["covered"] == v["after"]["total"] for v in s.coverage.values())
    return "plan_readiness" if complete or s.gap_loops >= MAX_GAP_LOOPS else "gap_fill"


ORDER = [
    ("ingest_brd", ingest_brd),
    ("ingest_defects", ingest_defects),
    ("analyse", analyse),
    ("hitl_1", hitl_1),
    ("design", design),
    ("generation_checks", generation_checks),
    ("coverage_analysis", coverage_analysis),
    ("gap_fill", gap_fill),
    ("plan_readiness", plan_readiness),
    ("hitl_2a", hitl_2a),
    ("build_scenarios", build_scenarios_node),
    ("readiness_gate", readiness_gate),
    ("execute", execute),
    ("reconcile", reconcile),
    ("classify_failures", classify_failures),
    ("build_rtm", build_rtm),
    ("confidence_gate", confidence_gate),
    ("verdict", verdict),
    ("hitl_2b", hitl_2b),
    ("publish_report", publish_report),
]


def build_graph(checkpointer=None):
    g = StateGraph(PipelineState)
    for name, fn in ORDER:
        g.add_node(name, fn)
    g.add_edge(START, "ingest_brd")
    linear = ["ingest_brd", "ingest_defects", "analyse", "hitl_1", "design"]
    for a, b in zip(linear, linear[1:], strict=False):
        g.add_conditional_edges(a, _ok(b))
    g.add_conditional_edges("design", _ok("generation_checks"))
    g.add_conditional_edges("generation_checks", _after_checks)
    g.add_conditional_edges("coverage_analysis", _after_coverage)
    g.add_conditional_edges("gap_fill", _ok("coverage_analysis"))
    g.add_conditional_edges("plan_readiness", _ok("hitl_2a"))
    g.add_conditional_edges("hitl_2a", _ok("build_scenarios"))
    g.add_conditional_edges("build_scenarios", _ok("readiness_gate"))
    g.add_conditional_edges("readiness_gate", _after_readiness)
    tail = [
        "execute",
        "reconcile",
        "classify_failures",
        "build_rtm",
        "confidence_gate",
        "verdict",
        "hitl_2b",
        "publish_report",
    ]
    for a, b in zip(tail, tail[1:], strict=False):
        g.add_conditional_edges(a, _ok(b))
    g.add_edge("publish_report", END)
    return g.compile(checkpointer=checkpointer)
