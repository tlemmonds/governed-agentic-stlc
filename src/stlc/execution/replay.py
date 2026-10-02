"""Replay backend: deterministic playback of observations recorded from real live runs.

Fixture layout: ``fixtures/replay/<set>/observations.jsonl`` (one Observation per line) plus
``manifest.json`` written by ``demo record``. Observations are matched by scenario KEY (the
content hash), so a recording stays valid however IDs are numbered. A scenario/tier with no
recorded observation comes back as ``missing``: missing evidence is never a pass.
"""

from __future__ import annotations

import json
from pathlib import Path

from stlc.config import REPO_ROOT
from stlc.execution.backend import Observation, missing
from stlc.scenarios import Scenario

REPLAY_DIR = REPO_ROOT / "fixtures" / "replay"


class ReplayBackend:
    mode = "replay"

    def __init__(self, fixture_set: str, root: Path = REPLAY_DIR):
        self.name = "replay"
        self.dir = Path(root) / fixture_set
        self._by_key: dict[tuple[str, str], list[Observation]] = {}
        path = self.dir / "observations.jsonl"
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    obs = Observation.model_validate_json(line)
                    self._by_key.setdefault((obs.scenario_key, obs.tier), []).append(obs)

    def manifest(self) -> dict:
        path = self.dir / "manifest.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def execute(self, scenarios: list[Scenario], run_dir: Path) -> list[Observation]:
        out: list[Observation] = []
        for s in scenarios:
            for tier in s.tiers:
                recorded = self._by_key.get((s.key, tier))
                if not recorded:
                    out.append(missing(s, tier, "replay", "no recorded observation"))
                    continue
                out += [
                    o.model_copy(update={"scenario_id": s.id, "source": "replay"}) for o in recorded
                ]
        return out
