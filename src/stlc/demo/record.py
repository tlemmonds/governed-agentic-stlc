"""``demo record --bugs <preset>``: run the pipeline LIVE under a preset and save the evidence
as replay fixtures (``fixtures/replay/<preset>/``). Replay plays back only what the real AUT
and the real TestMu tooling produced; nothing is synthesized.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from stlc.execution.replay import REPLAY_DIR
from stlc.redact import redact


def save_fixtures(bundle_path: Path, preset: str, extra: dict, root: Path = REPLAY_DIR) -> Path:
    """Copy a live run's observations into ``<root>/<preset>/`` with a provenance manifest."""
    bundle = json.loads(Path(bundle_path).read_text("utf-8"))
    obs = [o for o in bundle["observations"] if o["source"] == "live"]
    if not obs:
        raise RuntimeError("live run produced no observations; nothing to record")
    dest = Path(root) / preset
    dest.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(redact({**o, "source": "replay"}), sort_keys=True) for o in obs]
    (dest / "observations.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    statuses: dict[str, int] = {}
    for r in bundle["reconciliation"]:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    manifest = {
        "aut_bug_preset": preset,
        "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source_run": bundle["run"]["run_id"],
        "brd": bundle["run"]["brd"],
        "observations": len(obs),
        "reconciliation_at_record_time": statuses,
        **extra,
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return dest
