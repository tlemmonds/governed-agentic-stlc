"""Append-only, hash-chained run log (JSONL): the audit trail AND the structured event stream.

Every record has a typed ``event``, the ``run_id``, a monotonic ``seq`` and a timestamp, and
carries the previous record's hash, so any edit, deletion or reordering breaks the chain and
``verify`` reports where. Payloads are redacted before they are hashed and written. LLM calls
are logged by hashes only (prompt/output), never by content. A future web console tails this
file; it is the single event source.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from stlc.redact import redact

GENESIS = "0" * 64
EventType = Literal[
    "run_started",
    "run_finished",
    "node_started",
    "node_finished",
    "node_failed",
    "tool_call",
    "llm_call",
    "gate_result",
    "hitl_requested",
    "hitl_resolved",
    "retry",
    "record",
]


def sha256_json(obj: Any) -> str:
    """Stable hash of any JSON-able object (sorted keys, str() for non-JSON types)."""
    payload = json.dumps(obj, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class AuditRecord(BaseModel):
    seq: int
    run_id: str
    ts: str
    event: EventType
    step: str
    actor: str  # "system", "llm:<model>", "human:<name>", "auto-approve (non-human)", ...
    model: str | None = None
    prompt_hash: str | None = None
    input_hash: str | None = None
    output_hash: str | None = None
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    brd_ids: list[str] = Field(default_factory=list)
    human_decision: dict[str, Any] | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    prev_hash: str
    hash: str = ""

    def compute_hash(self) -> str:
        body = self.model_dump(mode="json", exclude={"hash"})
        return sha256_json(body)


class AuditLog:
    """Append-only writer. Re-opening an existing log continues its chain."""

    def __init__(self, path: Path, run_id: str):
        self.path = Path(path)
        self.run_id = run_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq, self._prev = 0, GENESIS
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rec = json.loads(line)
                    self._seq, self._prev = rec["seq"] + 1, rec["hash"]

    def append(
        self, step: str, actor: str, event: EventType = "record", **fields: Any
    ) -> AuditRecord:
        """Redact, chain, hash and append one record."""
        rec = AuditRecord(
            seq=self._seq,
            run_id=self.run_id,
            ts=datetime.now(UTC).isoformat(timespec="milliseconds"),
            event=event,
            step=step,
            actor=actor,
            prev_hash=self._prev,
            **redact(fields),
        )
        rec.hash = rec.compute_hash()
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(rec.model_dump_json() + "\n")
        self._seq, self._prev = rec.seq + 1, rec.hash
        return rec

    def records(self) -> list[AuditRecord]:
        return read_records(self.path)


def read_records(path: Path) -> list[AuditRecord]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [AuditRecord.model_validate_json(line) for line in lines if line.strip()]


class VerifyResult(BaseModel):
    ok: bool
    records: int
    errors: list[str]


def verify(path: Path) -> VerifyResult:
    """Validate sequence numbers, per-record hashes and the prev-hash chain."""
    errors: list[str] = []
    prev = GENESIS
    lines = [ln for ln in Path(path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    for i, line in enumerate(lines):
        try:
            rec = AuditRecord.model_validate_json(line)
        except ValueError as exc:
            errors.append(f"line {i + 1}: unparseable ({exc.__class__.__name__})")
            break
        if rec.seq != i:
            errors.append(f"line {i + 1}: seq {rec.seq}, expected {i}")
        if rec.prev_hash != prev:
            errors.append(f"line {i + 1}: prev_hash does not match previous record")
        if rec.compute_hash() != rec.hash:
            errors.append(f"line {i + 1}: record hash mismatch (content altered)")
        prev = rec.hash
    return VerifyResult(ok=not errors, records=len(lines), errors=errors)
