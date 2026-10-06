"""Run driver (outside the graph): builds deps, persists checkpoints, answers checkpoints
through a HumanGate, parks and resumes runs.

Runs live in ``runs/<run_id>/``: ``run.json`` (how to rebuild deps), ``audit.jsonl`` (event
stream + audit), ``checkpoints.sqlite`` (LangGraph state; resume survives restarts),
``hitl/``, ``bundle.json`` and ``report.html``. Presenter-only metadata (e.g. the AUT bug
preset) is kept in run.json and merged into the bundle AFTER the graph finishes; the graph
never sees it.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import BaseModel, Field

from stlc.audit import AuditLog, sha256_json
from stlc.config import REPO_ROOT
from stlc.coverage.engine import get_engine
from stlc.defects import DefectSource, FixtureSource, UncheckedSource
from stlc.execution.backend import ExecutionBackend
from stlc.execution.replay import REPLAY_DIR, ReplayBackend
from stlc.graph import Deps, build_graph
from stlc.hitl import DECISIONS_PATH, DecisionStore, HumanGate, ParkRun
from stlc.llm_gateway import LLMSettings
from stlc.report.render import render_file
from stlc.scenarios import REGISTRY_PATH, ScenarioRegistry
from stlc.state import PipelineState

RUNS_ROOT = REPO_ROOT / "runs"


def _checkpoint_types() -> list[tuple[str, str]]:
    """Explicit allow-list for checkpoint deserialization (nothing else is revived)."""
    from stlc.agents.analyse import Ambiguity, Analysis, TestableItem
    from stlc.agents.classify import DefectDraft
    from stlc.agents.design import DesignedCase, ParamValue, TestDesign
    from stlc.coverage.model import Condition, Constraint, ParameterModel
    from stlc.defects import DefectAnalysis, DefectImpact, DefectSnapshot, OpenDefect
    from stlc.execution.backend import Observation
    from stlc.execution.reconcile import FieldCheck, Reconciliation
    from stlc.findings import Finding
    from stlc.gating import Dimension, GateResult
    from stlc.generation_checks import CheckReport
    from stlc.hitl import Attestation, HumanDecision, Option, Question
    from stlc.rtm import Rtm, RtmRow
    from stlc.scenarios import Scenario
    from stlc.state import BrdRef, PipelineState, ProposedCase

    types = [
        Ambiguity,
        Analysis,
        TestableItem,
        DesignedCase,
        ParamValue,
        TestDesign,
        Condition,
        Constraint,
        ParameterModel,
        DefectAnalysis,
        DefectImpact,
        DefectSnapshot,
        OpenDefect,
        Observation,
        FieldCheck,
        Reconciliation,
        GateResult,
        Dimension,
        Finding,
        Rtm,
        RtmRow,
        Attestation,
        DefectDraft,
        CheckReport,
        HumanDecision,
        Option,
        Question,
        Scenario,
        BrdRef,
        PipelineState,
        ProposedCase,
    ]
    return [(t.__module__, t.__name__) for t in types]


class RunConfig(BaseModel):
    run_id: str
    mode: Literal["live", "replay"]
    spec_version: str = "current"
    fixture_set: str | None = None  # replay only
    replay_root: str = str(REPLAY_DIR)
    auto_approve: bool = False
    llm_provider: Literal["anthropic", "replay", "record"] = "replay"
    decisions_path: str = str(DECISIONS_PATH)
    registry_path: str = str(REGISTRY_PATH)
    engine: str = "covaric"
    aut_base_url: str | None = None  # live only; defaults to AUT_BASE_URL
    api_runner: Literal["hyperexecute", "local"] = "hyperexecute"
    ui: bool = True
    browsers: list[str] = Field(default_factory=lambda: ["chrome", "webkit"])
    concurrency: int = 10
    ui_action_timeout_ms: int = 15000
    metadata: dict[str, Any] = Field(default_factory=dict)  # presenter-only, never in graph


class RunOutcome(BaseModel):
    run_id: str
    run_dir: str
    status: str  # complete | failed_closed | rejected | parked
    verdict: str | None = None  # the gate's verdict (proposed)
    final_verdict: str | None = None  # only ever set by a named human's sign-off
    human_signed: bool = False
    parked_at: str | None = None
    halt_reason: str | None = None
    bundle: str | None = None
    html: str | None = None


def new_run_id() -> str:
    return datetime.now(UTC).strftime("run-%Y%m%dT%H%M%SZ-") + secrets.token_hex(2)


def _backend(cfg: RunConfig) -> ExecutionBackend:
    if cfg.mode == "replay":
        if not cfg.fixture_set:
            raise ValueError("replay mode needs a fixture set")
        return ReplayBackend(cfg.fixture_set, Path(cfg.replay_root))
    from stlc.aut.client import aut_base_url
    from stlc.execution.live import LiveBackend

    return LiveBackend(
        cfg.aut_base_url or aut_base_url(),
        api_runner=cfg.api_runner,
        ui=cfg.ui,
        browsers=tuple(cfg.browsers),
        concurrency=cfg.concurrency,
        ui_action_timeout_ms=cfg.ui_action_timeout_ms,
    )


def _defects(cfg: RunConfig) -> DefectSource:
    """D24: a live run reads Azure DevOps; a replay run its fixture set's recorded snapshot."""
    if cfg.mode == "replay":
        return FixtureSource(Path(cfg.replay_root) / (cfg.fixture_set or "") / "defects.json")
    import os

    if not all(os.environ.get(k) for k in ("ADO_ORG_URL", "ADO_PROJECT", "ADO_PAT")):
        return UncheckedSource("azure-devops", "Azure DevOps is not configured")
    from stlc.stories.ado_defects import AdoDefectSource

    return AdoDefectSource.from_env()


def _deps(cfg: RunConfig, run_dir: Path, audit: AuditLog) -> Deps:
    return Deps(
        audit=audit,
        llm=LLMSettings.from_env(provider=cfg.llm_provider),
        backend=_backend(cfg),
        engine=get_engine(cfg.engine),
        decisions=DecisionStore(Path(cfg.decisions_path)),
        registry=ScenarioRegistry(Path(cfg.registry_path)),
        run_dir=run_dir,
        defects=_defects(cfg),
    )


def _drive(cfg: RunConfig, run_dir: Path, gate: HumanGate, first_input: Any) -> RunOutcome:
    audit = AuditLog(run_dir / "audit.jsonl", cfg.run_id)
    deps = _deps(cfg, run_dir, audit)
    conn = sqlite3.connect(str(run_dir / "checkpoints.sqlite"), check_same_thread=False)
    try:
        serde = JsonPlusSerializer(allowed_msgpack_modules=_checkpoint_types())
        graph = build_graph(SqliteSaver(conn, serde=serde))
        config = {"configurable": {"thread_id": cfg.run_id, "deps": deps}}
        graph.invoke(first_input, config)
        while True:
            snap = graph.get_state(config)
            if not snap.interrupts:
                break
            payload = snap.interrupts[0].value
            try:
                answer = gate.respond(payload)
            except ParkRun as exc:
                # The checkpoint itself is saved too, so a later answer (the web console's,
                # after a restart) can be matched to exactly this checkpoint by its hash.
                parked = {
                    "kind": payload.get("kind"),
                    "reason": str(exc),
                    "payload_hash": sha256_json(payload),
                    "payload": payload,
                }
                (run_dir / "parked.json").write_text(
                    json.dumps(parked, indent=2, default=str), encoding="utf-8"
                )
                audit.append(
                    "runner", "system", detail={"parked": payload.get("kind"), "reason": str(exc)}
                )
                return RunOutcome(
                    run_id=cfg.run_id,
                    run_dir=str(run_dir),
                    status="parked",
                    parked_at=payload.get("kind"),
                    halt_reason=str(exc),
                )
            graph.invoke(Command(resume=answer), config)
        state = PipelineState.model_validate(graph.get_state(config).values)
    finally:
        conn.close()
    (run_dir / "parked.json").unlink(missing_ok=True)

    outcome = RunOutcome(
        run_id=cfg.run_id,
        run_dir=str(run_dir),
        status=state.status,
        verdict=state.gate.verdict if state.gate else None,
        final_verdict=state.final_verdict,
        halt_reason=state.halt_reason,
    )
    if state.report:
        bundle_path = Path(state.report["bundle"])
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        bundle["run"]["metadata"] = cfg.metadata
        bundle_path.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
        outcome.bundle, outcome.html = str(bundle_path), str(render_file(bundle_path))
        outcome.human_signed = bool(bundle["verdict"]["human_signed"])
    audit.append("runner", "system", event="run_finished", detail=outcome.model_dump())
    return outcome


def start(cfg: RunConfig, gate: HumanGate, runs_root: Path = RUNS_ROOT) -> RunOutcome:
    """Start a new run."""
    run_dir = runs_root / cfg.run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    (run_dir / "run.json").write_text(cfg.model_dump_json(indent=2) + "\n", encoding="utf-8")
    audit = AuditLog(run_dir / "audit.jsonl", cfg.run_id)
    audit.append(
        "runner",
        "system",
        event="run_started",
        detail={
            "mode": cfg.mode,
            "spec_version": cfg.spec_version,
            "auto_approve": cfg.auto_approve,
            "llm_provider": cfg.llm_provider,
            # presenter-only metadata (e.g. aut_bug_preset): recorded, never routed into the graph
            "run_metadata": cfg.metadata,
        },
    )
    state = PipelineState(run_id=cfg.run_id, spec_version=cfg.spec_version)
    return _drive(cfg, run_dir, gate, state)


def resume(run_id: str, gate: HumanGate, runs_root: Path = RUNS_ROOT) -> RunOutcome:
    """Resume a parked run from its persisted checkpoint (works after a restart)."""
    run_dir = runs_root / run_id
    cfg = RunConfig.model_validate_json((run_dir / "run.json").read_text(encoding="utf-8"))
    AuditLog(run_dir / "audit.jsonl", run_id).append("runner", "system", detail={"resumed": True})
    return _drive(cfg, run_dir, gate, None)
