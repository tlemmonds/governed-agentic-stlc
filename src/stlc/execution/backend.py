"""ExecutionBackend interface and the evidence record every backend produces.

Backends are constructed OUTSIDE the graph (by the CLI / demo controller) and injected, so the
graph never learns which AUT bug preset or fixture set is behind them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from stlc.scenarios import Scenario


class Observation(BaseModel):
    """One observed execution of one scenario on one tier (and browser, for UI)."""

    scenario_id: str
    scenario_key: str
    tier: Literal["api", "ui"]
    browser: str | None = None
    attempt: int = 1
    status: Literal["ok", "error", "missing"]
    values: dict[str, str] = Field(default_factory=dict)
    error: str | None = None
    duration_ms: int | None = None
    engine: str | None = None  # "kane", "playwright", "hyperexecute", "http"
    source: Literal["live", "replay"]
    ref: str | None = None  # fixture path, Kane session, HyperExecute job/task id
    raw: dict[str, Any] = Field(default_factory=dict)  # redacted raw evidence (responses)


@runtime_checkable
class ExecutionBackend(Protocol):
    name: str
    mode: Literal["live", "replay"]

    def execute(self, scenarios: list[Scenario], run_dir: Path) -> list[Observation]:
        """Run every applicable tier of every scenario. Must return an observation (possibly
        status="missing") for each (scenario, tier) pair; never silently skip one."""
        ...


def missing(s: Scenario, tier: str, source: str, reason: str) -> Observation:
    return Observation(
        scenario_id=s.id,
        scenario_key=s.key,
        tier=tier,
        status="missing",
        error=reason,
        source=source,
    )
