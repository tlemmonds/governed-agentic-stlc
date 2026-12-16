"""Open defects in the Understand phase (D24): where known defects will block testability.

Deterministic, no LLM. A run takes one snapshot of the open defects (the issue tracker's
open Bugs, or the replay fixture's recorded snapshot), maps each to BRD requirements,
and works out where they block testing:

* A defect on requirement X is a **known defect**: a test of X is expected to fail, which is a
  valid result, not a testability blocker.
* A defect on a **testability path** (``config/dependencies.yaml``: the flows a test tier must
  pass through, e.g. servicing sign-in for the UI tier) blocks every scenario routed through
  that path on that tier. Only blocker-severity defects block (``gating.yaml``).
* A defect GATE cannot map to any requirement is listed for a human to map. It is never
  dropped, and a blocker-severity one is never assumed harmless.

A snapshot that could not be taken is ``not_checked``, never "no open defects".
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

import yaml
from pydantic import BaseModel, Field

from stlc.config import config_dir

DEFAULT_BLOCKER_MAX_SEVERITY = 2  # 1 - Critical, 2 - High

DefectId = int | str  # 11 (Azure DevOps) or EVER-11 (Jira)


def defect_ref(id_: DefectId) -> str:
    """How a defect is written for people: ``#11``, or the Jira key as it is."""
    return f"#{id_}" if isinstance(id_, int) else id_


class OpenDefect(BaseModel):
    id: DefectId
    title: str
    state: str
    severity: str | None = None  # as the tracker states it, e.g. "2 - High"
    priority: int | None = None
    tags: list[str] = Field(default_factory=list)
    requirements: list[str] = Field(default_factory=list)  # BRD IDs, in the BRD
    unknown_ids: list[str] = Field(default_factory=list)  # BRD-looking IDs not in the BRD
    mapped_from: list[str] = Field(default_factory=list)  # "bug text", "story 169", ...

    @property
    def severity_rank(self) -> int | None:
        m = re.match(r"\s*(\d)", self.severity or "")
        return int(m.group(1)) if m else None


class DefectSnapshot(BaseModel):
    status: Literal["checked", "not_checked"]
    source: str  # "jira", "azure-devops", "replay fixture", ...
    reason: str | None = None  # why it was not checked
    taken_at: str | None = None
    open_states: list[str] = Field(default_factory=list)
    defects: list[OpenDefect] = Field(default_factory=list)


class DefectSource(Protocol):
    def snapshot(self, known_ids: set[str]) -> DefectSnapshot: ...


def not_checked(source: str, reason: str) -> DefectSnapshot:
    return DefectSnapshot(status="not_checked", source=source, reason=reason)


class UncheckedSource:
    """No defect tracker is configured: the run says so instead of assuming none."""

    def __init__(self, source: str, reason: str):
        self.source, self.reason = source, reason

    def snapshot(self, known_ids: set[str]) -> DefectSnapshot:
        return not_checked(self.source, self.reason)


class FixtureSource:
    """A recorded snapshot (replay): ``defects.json`` in the replay fixture set. The set's
    name is never repeated: it names the AUT bug preset, which the graph must not see."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def snapshot(self, known_ids: set[str]) -> DefectSnapshot:
        if not self.path.exists():
            return not_checked("replay fixture", "no defect snapshot was recorded for this replay")
        snap = DefectSnapshot.model_validate_json(self.path.read_text(encoding="utf-8"))
        return snap.model_copy(update={"source": f"replay fixture ({snap.source})"})


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# --- testability paths ---------------------------------------------------------------------


class TestabilityPath(BaseModel):
    __test__ = False  # not a pytest class

    id: str
    label: str
    requirements: list[str]
    tiers: list[Literal["api", "ui"]]
    kinds: list[str]  # scenario kinds routed through it; "*" = all

    def routes(self, kind: str, tier: str) -> bool:
        return tier in self.tiers and ("*" in self.kinds or kind in self.kinds)


def load_paths(path: Path | None = None) -> list[TestabilityPath]:
    path = path or config_dir() / "dependencies.yaml"
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return [TestabilityPath(id=k, **v) for k, v in (raw.get("paths") or {}).items()]


# --- analysis ------------------------------------------------------------------------------


class DefectImpact(BaseModel):
    defect: DefectId
    blocker: bool  # severity at or above the blocker threshold (unknown severity counts)
    requirements: list[str]  # the in-scope requirements it is a known defect on
    paths: list[str]  # testability paths it sits on (blocked if ``blocker``)
    unmapped: bool


class DefectAnalysis(BaseModel):
    status: Literal["checked", "not_checked"]
    source: str
    reason: str | None = None
    blocker_max_severity: int = DEFAULT_BLOCKER_MAX_SEVERITY
    open: int = 0
    impacts: list[DefectImpact] = Field(default_factory=list)
    blocked_paths: dict[str, list[DefectId]] = Field(default_factory=dict)  # path -> defect ids
    path_labels: dict[str, str] = Field(default_factory=dict)
    path_routes: dict[str, dict[str, list[str]]] = Field(default_factory=dict)  # tiers/kinds
    known: dict[str, list[DefectId]] = Field(default_factory=dict)  # requirement -> defect ids
    unmapped: list[DefectId] = Field(default_factory=list)
    unmapped_blockers: list[DefectId] = Field(default_factory=list)

    def tier_blocked_by(self, kind: str, tier: str) -> list[DefectId]:
        """Defects blocking scenarios of ``kind`` on ``tier``."""
        out: set[DefectId] = set()
        for pid, ids in self.blocked_paths.items():
            r = self.path_routes.get(pid, {})
            if tier in r.get("tiers", []) and (
                "*" in r.get("kinds", []) or kind in r.get("kinds", [])
            ):
                out |= set(ids)
        return sorted(out)

    def known_on(self, requirements: list[str] | tuple[str, ...]) -> list[DefectId]:
        return sorted({d for r in requirements for d in self.known.get(r, [])})


def analyse(
    snapshot: DefectSnapshot,
    in_scope: set[str],
    paths: list[TestabilityPath],
    blocker_max_severity: int = DEFAULT_BLOCKER_MAX_SEVERITY,
) -> DefectAnalysis:
    out = DefectAnalysis(
        status=snapshot.status,
        source=snapshot.source,
        reason=snapshot.reason,
        blocker_max_severity=blocker_max_severity,
        open=len(snapshot.defects),
        path_labels={p.id: p.label for p in paths},
        path_routes={p.id: {"tiers": list(p.tiers), "kinds": list(p.kinds)} for p in paths},
    )
    for d in snapshot.defects:
        rank = d.severity_rank
        blocker = rank is None or rank <= blocker_max_severity  # unknown severity: fail closed
        on_paths = [p.id for p in paths if set(d.requirements) & set(p.requirements)]
        known = [r for r in d.requirements if r in in_scope]
        unmapped = not d.requirements
        out.impacts.append(
            DefectImpact(
                defect=d.id, blocker=blocker, requirements=known, paths=on_paths, unmapped=unmapped
            )
        )
        if blocker:
            for p in on_paths:
                out.blocked_paths.setdefault(p, []).append(d.id)
        for r in known:
            out.known.setdefault(r, []).append(d.id)
        if unmapped:
            out.unmapped.append(d.id)
            if blocker:
                out.unmapped_blockers.append(d.id)
    return out


def dumps(snapshot: DefectSnapshot) -> str:
    return json.dumps(snapshot.model_dump(mode="json"), indent=2) + "\n"
