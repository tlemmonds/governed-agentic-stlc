"""End-to-end graph runs in replay mode: auto-approve, park/resume across restart, edit,
reject, generation failure, bundle-only rendering, run metadata isolation."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from stlc.audit import read_records, verify
from stlc.config import REPO_ROOT
from stlc.hitl import AutoApproveGate, DecisionStore, ParkingGate
from stlc.report.render import render_html
from stlc.runner import RunConfig, resume, start
from stlc.state import PipelineState

DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"


class ScriptedGate:
    """TEST-ONLY stand-in for a named human, so park/resume/edit paths can be exercised."""

    def __init__(self, **answers):
        self.answers, self.seen = answers, []

    def respond(self, payload):
        self.seen.append(payload["kind"])
        answer = self.answers[payload["kind"]]
        return answer(payload) if callable(answer) else answer


HUMAN = "human:Test Reviewer"


def _cfg(tmp_path: Path, run_id: str, decisions: Path | None = None, **kw) -> RunConfig:
    if decisions is None:
        decisions = tmp_path / "decisions.yaml"
        shutil.copy(DEMO_DECISIONS, decisions)
    kw.setdefault("auto_approve", True)
    return RunConfig(
        run_id=run_id,
        mode="replay",
        fixture_set="none",
        replay_root=str(tmp_path / "replay"),
        decisions_path=str(decisions),
        registry_path=str(tmp_path / "reg.json"),
        **kw,
    )


def _events(outcome):
    return read_records(Path(outcome.run_dir) / "audit.jsonl")


def test_auto_approved_replay_run_completes_and_fails_closed(tmp_path):
    out = start(
        _cfg(tmp_path, "r1", metadata={"aut_bug_preset": "none"}),
        AutoApproveGate(),
        runs_root=tmp_path / "runs",
    )
    assert out.status == "complete"
    assert out.verdict == "RED"  # no recorded evidence yet: missing evidence is never a pass
    assert out.human_signed is False
    assert verify(Path(out.run_dir) / "audit.jsonl").ok

    bundle = json.loads(Path(out.bundle).read_text("utf-8"))
    assert bundle["verdict"]["signed_by"] == "auto-approve (non-human)"
    assert "requirement_without_evidence" in bundle["gate"]["hard_blockers"]
    assert (
        bundle["coverage"]["t2"]["after"]["covered"] == bundle["coverage"]["t2"]["after"]["total"]
    )
    assert (
        bundle["coverage"]["t3"]["before"]["covered"] < bundle["coverage"]["t3"]["after"]["covered"]
    )
    assert bundle["run"]["metadata"] == {"aut_bug_preset": "none"}

    html = Path(out.html).read_text("utf-8")
    assert "NOT HUMAN SIGNED" in html
    assert html == render_html(bundle)  # the report renders from bundle.json alone


def test_event_stream_covers_every_node(tmp_path):
    out = start(_cfg(tmp_path, "r2"), AutoApproveGate(), runs_root=tmp_path / "runs")
    recs = _events(out)
    events = [r.event for r in recs]
    assert events[0] == "run_started" and events[-1] == "run_finished"
    finished = {r.step for r in recs if r.event == "node_finished"}
    assert {
        "ingest_brd",
        "analyse",
        "hitl_1",
        "design",
        "generation_checks",
        "coverage_analysis",
        "gap_fill",
        "plan_readiness",
        "hitl_2a",
        "build_scenarios",
        "readiness_gate",
        "execute",
        "reconcile",
        "confidence_gate",
        "hitl_2b",
        "publish_report",
    } <= finished
    assert {"llm_call", "gate_result", "hitl_requested", "hitl_resolved", "tool_call"} <= set(
        events
    )
    assert [r.seq for r in recs] == list(range(len(recs)))
    llm = [r for r in recs if r.event == "llm_call"]
    assert llm and all(r.model == "fixture:hand-authored" and r.prompt_hash for r in llm)


def test_graph_state_never_carries_the_bug_preset(tmp_path):
    out = start(
        _cfg(tmp_path, "r3", metadata={"aut_bug_preset": "demo-red"}),
        AutoApproveGate(),
        runs_root=tmp_path / "runs",
    )
    assert "preset" not in " ".join(PipelineState.model_fields)
    node_records = [r for r in _events(out) if r.step not in ("runner",)]
    assert "demo-red" not in json.dumps([r.model_dump() for r in node_records])


def test_missing_decision_parks_at_hitl1_and_resumes_after_restart(tmp_path):
    empty = tmp_path / "fresh_decisions.yaml"
    cfg = _cfg(tmp_path, "r4", decisions=empty)
    parked = start(cfg, AutoApproveGate(), runs_root=tmp_path / "runs")
    assert parked.status == "parked" and parked.parked_at == "question"
    assert (Path(parked.run_dir) / "parked.json").exists()

    # A new gate object and a fresh SQLite connection = a process restart.
    gate = ScriptedGate(
        question={
            "answer": "reject",
            "statement": "Rejected: a payment must exceed accrued interest",
            "actor": HUMAN,
        },
        review={"decision": "approve", "actor": HUMAN},
        signoff={"decision": "sign", "actor": HUMAN},
    )
    done = resume("r4", gate, runs_root=tmp_path / "runs")
    assert done.status == "complete" and done.human_signed is True
    assert gate.seen == ["question", "review", "signoff"]
    stored = DecisionStore(empty).get("Q-FR-S8-payment-equals-interest")
    assert stored.decided_by == "Test Reviewer" and stored.applies == {
        "PAYMENT_EQUAL_TO_INTEREST": "reject"
    }
    assert verify(Path(done.run_dir) / "audit.jsonl").ok
    assert not (Path(done.run_dir) / "parked.json").exists()


def test_non_human_cannot_answer_the_clarifying_question(tmp_path):
    cfg = _cfg(tmp_path, "r5", decisions=tmp_path / "none.yaml")
    gate = ScriptedGate(question={"answer": "reject", "actor": "auto-approve (non-human)"})
    out = start(cfg, gate, runs_root=tmp_path / "runs")
    assert out.status == "failed_closed" and "named human" in out.halt_reason


def test_human_edit_is_stored_with_both_versions_and_edit_rate(tmp_path):
    def keep_designed_only(payload):  # a heavy human rewrite: drop every gap-fill case
        kept = [c for c in payload["cases"] if c["origin"] == "design"]
        return {
            "decision": "edit",
            "actor": HUMAN,
            "reason": "trim to the designed set",
            "cases": kept,
            "model_parameters": payload["model_parameters"],
        }

    gate = ScriptedGate(review=keep_designed_only, signoff={"decision": "sign", "actor": HUMAN})
    out = start(_cfg(tmp_path, "r6"), gate, runs_root=tmp_path / "runs")
    bundle = json.loads(Path(out.bundle).read_text("utf-8"))
    review = bundle["review"]
    assert review["decision"] == "edit" and review["human"] is True
    assert 0.4 < review["edit_rate_cases"] < 1  # above the soft edit-rate threshold
    for key in ("proposed_path", "approved_path", "cases_diff_path", "model_diff_path"):
        assert Path(review[key]).exists()
    diff = Path(review["cases_diff_path"]).read_text("utf-8")
    assert '"origin": "gap_fill"' in diff and "\n+{" not in diff  # removals only
    assert (
        bundle["coverage"]["t2"]["approved"]["covered"]
        < bundle["coverage"]["t2"]["after"]["covered"]
    )


def test_rejected_test_set_stops_but_still_publishes(tmp_path):
    gate = ScriptedGate(review={"decision": "reject", "actor": HUMAN, "reason": "not enough"})
    out = start(_cfg(tmp_path, "r7"), gate, runs_root=tmp_path / "runs")
    assert out.status == "rejected" and out.verdict is None
    assert Path(out.bundle).exists() and verify(Path(out.run_dir) / "audit.jsonl").ok


def test_override_requires_a_reason(tmp_path):
    gate = ScriptedGate(
        review={"decision": "approve", "actor": HUMAN},
        signoff={"decision": "override", "actor": HUMAN, "override_verdict": "GREEN"},
    )
    out = start(_cfg(tmp_path, "r8"), gate, runs_root=tmp_path / "runs")
    assert out.status == "failed_closed" and "reason" in out.halt_reason


def test_llm_failure_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr("stlc.llm_gateway.FIXTURE_DIR", tmp_path / "empty")
    monkeypatch.setattr(
        "stlc.runner.LLMSettings.from_env",
        classmethod(lambda cls, **kw: cls(fixture_dir=tmp_path / "empty", **kw)),
    )
    out = start(_cfg(tmp_path, "r9"), AutoApproveGate(), runs_root=tmp_path / "runs")
    assert out.status == "failed_closed" and "analyse" in out.halt_reason
    assert any(r.event == "node_failed" for r in _events(out))


def test_parking_gate_parks_at_first_human_checkpoint(tmp_path):
    out = start(
        _cfg(tmp_path, "r10", auto_approve=False), ParkingGate(), runs_root=tmp_path / "runs"
    )
    assert out.status == "parked" and out.parked_at == "review"


@pytest.mark.parametrize("run_id", ["dup"])
def test_run_ids_are_never_reused(tmp_path, run_id):
    start(_cfg(tmp_path, run_id), AutoApproveGate(), runs_root=tmp_path / "runs")
    with pytest.raises(FileExistsError):
        start(_cfg(tmp_path, run_id), AutoApproveGate(), runs_root=tmp_path / "runs")


def test_an_edit_that_breaks_readiness_goes_back_then_never_executes(tmp_path):
    # D21: the human empties the test set; the readiness gate sends it back instead of
    # executing, and re-approving the same blocked set fails closed before execution.
    answers = iter(
        [
            {"decision": "edit", "actor": HUMAN, "reason": "drop all", "cases": []},
            {"decision": "approve", "actor": HUMAN},
        ]
    )
    payloads = []

    def review(payload):
        payloads.append(payload)
        ans = next(answers)
        return {**ans, "model_parameters": payload["model_parameters"]}

    out = start(_cfg(tmp_path, "r10"), ScriptedGate(review=review), runs_root=tmp_path / "runs")
    assert out.status == "failed_closed" and out.verdict is None
    first, second = payloads
    assert first["returned"] is False and first["readiness"]["stage"] == "plan"
    assert first["readiness"]["hard_blockers"] == []
    assert second["returned"] is True and second["cases"] == []
    assert "Sent back" in second["summary"]
    assert "requirement_without_evidence" in second["readiness"]["hard_blockers"]

    steps = {r.step for r in _events(out) if r.event == "node_started"}
    assert "execute" not in steps  # a hard plan blocker never executes
    bundle = json.loads(Path(out.bundle).read_text("utf-8"))
    assert bundle["readiness"]["returns"] == 1
    assert "readiness gate" in bundle["run"]["halt_reason"]
    hitl = Path(out.run_dir) / "hitl"
    assert (hitl / "2a_approved.json").exists() and (hitl / "2a_return1_approved.json").exists()
    assert verify(Path(out.run_dir) / "audit.jsonl").ok
