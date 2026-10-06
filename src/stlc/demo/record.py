"""``demo record --bugs <preset>``: run the pipeline LIVE under a preset and save the evidence
as replay fixtures (``fixtures/replay/<preset>/``). Replay plays back only what the real AUT
and the real TestMu tooling produced; nothing is synthesized. The run's open-defect snapshot
(D24) is kept too, so a replay judges testability against the defects open at record time.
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
    gaps = [o for o in obs if o["status"] == "missing"]
    if not obs or gaps:
        raise RuntimeError(
            f"refusing to record an incomplete run: {len(gaps)} of {len(obs)} planned "
            "observations are missing (fix the execution layer, then record again)"
        )
    if preset == "none":
        sources: dict[tuple, bool] = {}
        for o in obs:
            k = (o["scenario_id"], o["tier"], o.get("engine"), o.get("browser"))
            sources[k] = sources.get(k, False) or o["status"] == "ok"
        broken = sorted(k for k, ok in sources.items() if not ok)
        if broken:
            listed = ", ".join(f"{sc} {tier}:{eng}:{br}" for sc, tier, eng, br in broken[:8])
            raise RuntimeError(
                f"refusing to record a clean baseline with {len(broken)} source(s) that never "
                f"produced a clean attempt ({listed}); on a bug-free AUT that is an execution "
                "problem, not a finding"
            )
    dest = Path(root) / preset
    dest.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(redact({**o, "source": "replay"}), sort_keys=True) for o in obs]
    (dest / "observations.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    snap = (bundle.get("defects") or {}).get("snapshot")
    if snap and snap.get("status") == "checked":
        (dest / "defects.json").write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")
    else:  # never replay a stale snapshot from an earlier recording
        (dest / "defects.json").unlink(missing_ok=True)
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
