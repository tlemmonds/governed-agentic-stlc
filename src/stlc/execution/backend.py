"""ExecutionBackend interface and the evidence record every backend produces.

Backends are constructed OUTSIDE the graph (by the CLI / demo controller) and injected, so the
graph never learns which AUT bug preset or fixture set is behind them.
"""

from __future__ import annotations

import re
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


_VISIBILITY = {"true": "present", "false": "absent"}

# UI fields whose element is on every result screen of their flow (decision panel, advance
# receipt, payment result). Not observing one means the screen did not render: the attempt
# failed. Any other field's element can be legitimately absent (no APR on a decline).
ANCHOR_FIELDS = frozenset({"decision", "decision_after_plaid", "new_balance"})


_DECISIONS = ("Counter-Offer", "Approve", "Decline", "RFAI")


def _decision_word(v: str) -> str:
    """A decision read from its container ("DECISION Counter-Offer") becomes the one decision
    word it holds; text with none or several is left as is, so it cannot match."""
    found = [d for d in _DECISIONS if re.search(rf"(?<![\w-]){re.escape(d)}(?![\w-])", v, re.I)]
    return found[0] if len(found) == 1 else v


def ui_value(field: str, raw: Any) -> str:
    """Normalize one value Kane stored from the screen. ``confirm_control`` is read as a
    visibility boolean; '' means the element was not observed."""
    v = str(raw).strip()
    if field == "confirm_control":  # visibility boolean, or a count of matching buttons
        if v.isdigit():
            return "present" if int(v) > 0 else "absent"
        return _VISIBILITY.get(v.lower(), v)
    if v.lower() == "none":
        return ""
    return _decision_word(v) if field.startswith("decision") else v
