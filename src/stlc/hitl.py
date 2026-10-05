"""Human-in-the-loop checkpoints: payloads, answers, the decisions store, diffs, edit rate.

Graph nodes raise a LangGraph ``interrupt`` with a payload; a :class:`HumanGate` outside the
graph produces the answer, and the graph resumes with it. Runs park on a persisted (SQLite)
checkpointer, so a parked run resumes after a restart. ``CLIHumanGate`` now; a
``WebHumanGate`` (Phase 7) implements the same one-method interface. Nothing becomes final
on the system's authority: ``AutoApproveGate`` exists only for CI/replay and stamps every record
``auto-approve (non-human)``.
"""

from __future__ import annotations

import difflib
import json
import os
import queue
import re
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

import yaml
from pydantic import BaseModel, Field

from stlc.config import REPO_ROOT, Rules

AUTO_ACTOR = "auto-approve (non-human)"
DECISIONS_PATH = REPO_ROOT / "decisions" / "human_decisions.yaml"


# --- Clarifying questions (HITL-1) -------------------------------------------------------------


class Option(BaseModel):
    value: str
    label: str


class Question(BaseModel):
    id: str
    requirement_ids: list[str]
    text: str
    why: str
    options: list[Option] = Field(default_factory=list)  # empty -> free text
    resolves: str | None = None  # rule constant the answer sets, if any


# Unresolved rule constants block the oracle, so they always outrank LLM-found ambiguities.
RULE_QUESTIONS: dict[str, Question] = {
    "PAYMENT_EQUAL_TO_INTEREST": Question(
        id="Q-FR-S8-payment-equals-interest",
        requirement_ids=["FR-S8", "AC-04"],
        text=(
            "FR-S8 rejects a payment that 'does not cover accrued interest'. Is a payment "
            "EXACTLY equal to the accrued interest (principal reduction $0.00, e.g. $142.42 on "
            "L2001) accepted or rejected?"
        ),
        why="The oracle cannot compute an expected result for that input until this is decided.",
        options=[
            Option(value="reject", label="Rejected: a payment must exceed accrued interest"),
            Option(value="accept", label="Accepted: interest paid, balance unchanged"),
        ],
        resolves="PAYMENT_EQUAL_TO_INTEREST",
    )
}


def select_question(rules: Rules, ambiguities: list[Any]) -> Question | None:
    """Exactly one question: the most blocking ambiguity, chosen deterministically."""
    for name, q in RULE_QUESTIONS.items():
        if rules.constant(name) == "unresolved":
            return q
    rank = {"blocking": 0, "major": 1, "minor": 2}
    ranked = sorted(enumerate(ambiguities), key=lambda p: (rank[p[1].severity], p[0]))
    if not ranked or ranked[0][1].severity == "minor":
        return None
    _, amb = ranked[0]
    return Question(
        id="Q-" + "-".join(amb.requirement_ids),
        requirement_ids=amb.requirement_ids,
        text=amb.question,
        why=amb.why,
    )


class HumanDecision(BaseModel):
    question_id: str
    answer: str
    statement: str = ""
    decided_by: str
    decided_at: str
    source: str  # "hitl_1 run <id>", "owner decision D6", ...
    applies: dict[str, str] = Field(default_factory=dict)  # rule constant overrides


class Attestation(BaseModel):
    """A named human's statement that a requirement no test can observe holds (D8)."""

    requirement: str
    statement: str
    attested_by: str
    attested_at: str
    source: str  # "hitl_2b run <id>", "owner decision D14", ...


class DecisionStore:
    """Human decisions and attestations reused across runs (D6, D14). YAML, human-readable."""

    def __init__(self, path: Path = DECISIONS_PATH):
        self.path = Path(path)

    def _doc(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        return yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}

    def _save(self, doc: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        header = "# Human decisions reused across runs (docs/DECISIONS.md D6). Edit only by hand.\n"
        body = yaml.safe_dump(doc, sort_keys=True, allow_unicode=True)
        self.path.write_text(header + body, encoding="utf-8")

    def get(self, question_id: str) -> HumanDecision | None:
        raw = self._doc().get("decisions", {}).get(question_id)
        return HumanDecision(question_id=question_id, **raw) if raw else None

    def put(self, d: HumanDecision) -> None:
        doc = self._doc()
        doc.setdefault("decisions", {})[d.question_id] = d.model_dump(exclude={"question_id"})
        self._save(doc)

    def attestations(self) -> dict[str, Attestation]:
        raw = self._doc().get("attestations", {}) or {}
        return {rid: Attestation(requirement=rid, **a) for rid, a in raw.items()}

    def put_attestation(self, a: Attestation) -> None:
        doc = self._doc()
        doc.setdefault("attestations", {})[a.requirement] = a.model_dump(exclude={"requirement"})
        self._save(doc)


# --- Review (HITL-2a) and sign-off (HITL-2b) -------------------------------------------------


class ReviewAnswer(BaseModel):
    decision: Literal["approve", "edit", "reject"]
    actor: str
    reason: str = ""
    cases: list[dict[str, Any]] | None = None  # edited test set (same shape as proposed)
    model_parameters: dict[str, list[str]] | None = None  # edited parameter model


class SignoffAnswer(BaseModel):
    decision: Literal["sign", "override"]
    actor: str
    reason: str = ""
    override_verdict: Literal["GREEN", "YELLOW", "RED"] | None = None
    attestations: dict[str, str] = Field(default_factory=dict)  # requirement -> statement


class QuestionAnswer(BaseModel):
    answer: str
    actor: str
    statement: str = ""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def is_human(actor: str) -> bool:
    return actor.startswith("human:")


# --- Diffs and edit rate -----------------------------------------------------------------------


def _lines(items: list[dict]) -> list[str]:
    return [json.dumps(i, sort_keys=True) + "\n" for i in items]


def unified_diff(before: list[dict], after: list[dict], name: str) -> str:
    return "".join(
        difflib.unified_diff(_lines(before), _lines(after), f"{name}.proposed", f"{name}.approved")
    )


def edit_rate(before: list[dict], after: list[dict]) -> float:
    """Changed items / total proposed: removed + added (a modified item counts once)."""
    b = {json.dumps(i, sort_keys=True) for i in before}
    a = {json.dumps(i, sort_keys=True) for i in after}
    changed = max(len(b - a), len(a - b))
    return round(changed / max(len(b), 1), 4)


def model_edit_rate(before: dict[str, list[str]], after: dict[str, list[str]]) -> float:
    keys = set(before) | set(after)
    changed = sum(1 for k in keys if list(before.get(k, [])) != list(after.get(k, [])))
    return round(changed / max(len(before), 1), 4)


# --- Human gates (outside the graph) -----------------------------------------------------


class ParkRun(Exception):
    """No answer available now: leave the run parked at its checkpoint for `stlc resume`."""


class HumanGate(Protocol):
    """Answers one checkpoint payload, or raises :class:`ParkRun` to leave the run parked."""

    def respond(self, payload: dict[str, Any]) -> dict[str, Any]: ...


class AutoApproveGate:
    """CI/replay only. Approves and signs as a NON-HUMAN actor; cannot answer questions."""

    def respond(self, payload: dict[str, Any]) -> dict[str, Any]:
        kind = payload["kind"]
        if kind == "review":
            return ReviewAnswer(decision="approve", actor=AUTO_ACTOR).model_dump()
        if kind == "signoff":
            return SignoffAnswer(decision="sign", actor=AUTO_ACTOR).model_dump()
        raise ParkRun(
            f"auto-approve cannot answer a {kind!r} checkpoint; a human must "
            "(record the answer in the decisions file or run interactively)"
        )


ANSWER_MODELS: dict[str, type[BaseModel]] = {}  # filled below the answer models
_HUMAN_ACTOR = re.compile(r"^human:\S.{0,79}$")


def validate_answer(kind: str, answer: dict[str, Any]) -> dict[str, Any]:
    """Schema-check an answer from outside the graph (the web console) before it is
    delivered. Only a named human may answer; the graph re-validates on resume."""
    model = ANSWER_MODELS.get(kind)
    if model is None:
        raise ValueError(f"checkpoint {kind!r} cannot be answered here")
    ans = model.model_validate(answer)
    actor = str(getattr(ans, "actor", ""))
    if not _HUMAN_ACTOR.match(actor) or AUTO_ACTOR in actor:
        raise ValueError("the actor must be a named human: 'human:<your name>'")
    return ans.model_dump()


class WebHumanGate:
    """Checkpoints answered from the web console (D10).

    ``respond`` publishes the pending checkpoint to ``<run_dir>/pending.json`` and waits for
    an answer whose payload hash matches it. A stale answer (for an earlier checkpoint) is
    dropped. With no answer within ``timeout_s`` the run parks (``parked.json``) and can be
    resumed later with a ``seed``: the answer to the parked checkpoint, matched by hash.
    """

    def __init__(
        self,
        run_dir: Path,
        timeout_s: float = 5400,
        seed: tuple[str, dict[str, Any]] | None = None,
    ):
        self.run_dir, self.timeout_s, self.seed = Path(run_dir), timeout_s, seed
        self._answers: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()

    @property
    def pending_path(self) -> Path:
        return self.run_dir / "pending.json"

    def submit(self, payload_hash: str, answer: dict[str, Any]) -> None:
        self._answers.put((payload_hash, answer))

    def respond(self, payload: dict[str, Any]) -> dict[str, Any]:
        from stlc.audit import sha256_json

        phash = sha256_json(payload)
        if self.seed and self.seed[0] == phash:
            answer, self.seed = self.seed[1], None
            return answer
        pending = {
            "kind": payload.get("kind"),
            "payload_hash": phash,
            "payload": payload,
            "since": now(),
        }
        self.pending_path.write_text(json.dumps(pending, default=str), encoding="utf-8")
        deadline = time.monotonic() + self.timeout_s
        try:
            while (left := deadline - time.monotonic()) > 0:
                try:
                    got_hash, answer = self._answers.get(timeout=left)
                except queue.Empty:
                    break
                if got_hash == phash:
                    return answer
        finally:
            self.pending_path.unlink(missing_ok=True)
        raise ParkRun(f"no answer from the web console within {self.timeout_s:.0f}s")


class ParkingGate:
    """Non-interactive and not auto-approved: every checkpoint parks the run."""

    def respond(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise ParkRun(f"waiting for a human at {payload['kind']}")


class CLIHumanGate:
    """Interactive terminal checkpoints (rich prompts; edits via $EDITOR)."""

    def __init__(self, approver: str | None = None):
        from rich.console import Console

        self.console = Console()
        self.approver = approver or os.environ.get("STLC_APPROVER")

    def _actor(self) -> str:
        from rich.prompt import Prompt

        if not self.approver:
            self.approver = Prompt.ask("Your name (recorded as the accountable approver)")
        return f"human:{self.approver}"

    def _edit(self, obj: Any) -> Any:
        editor = os.environ.get("EDITOR") or ("notepad" if os.name == "nt" else "vi")
        with tempfile.NamedTemporaryFile("w+", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(obj, f, indent=2)
            path = f.name
        subprocess.run([editor, path], check=True)
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def respond(self, payload: dict[str, Any]) -> dict[str, Any]:
        from rich.prompt import Prompt

        kind = payload["kind"]
        c = self.console
        if kind == "question":
            q = Question.model_validate(payload["question"])
            c.rule(f"HITL-1 · {q.id} · {', '.join(q.requirement_ids)}")
            c.print(q.text, "\n", f"[dim]{q.why}[/]")
            if q.options:
                for i, o in enumerate(q.options, 1):
                    c.print(f"  {i}. {o.label}")
                pick = Prompt.ask("Choose", choices=[str(i) for i in range(1, len(q.options) + 1)])
                opt = q.options[int(pick) - 1]
                return QuestionAnswer(
                    answer=opt.value, statement=opt.label, actor=self._actor()
                ).model_dump()
            text = Prompt.ask("Answer")
            return QuestionAnswer(answer=text, statement=text, actor=self._actor()).model_dump()
        if kind == "review":
            c.rule("HITL-2a · approve the test set and parameter model")
            c.print(payload["summary"])
            choice = Prompt.ask("approve / edit / reject", choices=["approve", "edit", "reject"])
            actor = self._actor()
            if choice == "edit":
                edited = self._edit(
                    {"cases": payload["cases"], "model_parameters": payload["model_parameters"]}
                )
                return ReviewAnswer(
                    decision="edit",
                    actor=actor,
                    cases=edited["cases"],
                    model_parameters=edited["model_parameters"],
                    reason=Prompt.ask("Reason for the edit"),
                ).model_dump()
            reason = Prompt.ask("Reason", default="") if choice == "reject" else ""
            return ReviewAnswer(decision=choice, actor=actor, reason=reason).model_dump()
        if kind == "signoff":
            c.rule(f"HITL-2b · proposed verdict {payload['verdict']}")
            c.print(payload["summary"])
            attest: dict[str, str] = {}
            for rid in payload.get("attestation_required", []):
                if Prompt.ask(f"Attest {rid}?", choices=["y", "n"], default="n") == "y":
                    attest[rid] = Prompt.ask(f"Attestation statement for {rid}")
            choice = Prompt.ask("sign / override", choices=["sign", "override"])
            actor = self._actor()
            if choice == "override":
                v = Prompt.ask("Override verdict", choices=["GREEN", "YELLOW", "RED"])
                return SignoffAnswer(
                    decision="override",
                    actor=actor,
                    override_verdict=v,
                    reason=Prompt.ask("Recorded reason (required)"),
                    attestations=attest,
                ).model_dump()
            return SignoffAnswer(decision="sign", actor=actor, attestations=attest).model_dump()
        if kind == "generation_failed":
            c.rule("Generation checks failed 3 times; the proposal cannot be used")
            c.print("\n".join(payload["problems"][:30]))
            Prompt.ask("Press enter to stop the run (fail closed)", default="")
            raise ParkRun("generation checks failed; human acknowledged fail-closed")
        raise ValueError(f"unknown checkpoint kind {kind!r}")


ANSWER_MODELS.update(question=QuestionAnswer, review=ReviewAnswer, signoff=SignoffAnswer)
