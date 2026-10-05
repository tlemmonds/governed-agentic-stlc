"""The recorded live evidence (fixtures/replay/<preset>/) replays offline to the outcome it
was recorded with (reconciliation level; the gated outcomes are in test_demo_outcomes.py)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from stlc.config import REPO_ROOT
from stlc.hitl import AutoApproveGate
from stlc.runner import RunConfig, start

REPLAY = REPO_ROOT / "fixtures" / "replay"
DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"


def _replay(tmp_path: Path, preset: str) -> dict:
    if not (REPLAY / preset / "observations.jsonl").exists():
        pytest.skip(f"no recorded fixtures for {preset}")
    decisions = tmp_path / "decisions.yaml"
    shutil.copy(DEMO_DECISIONS, decisions)
    cfg = RunConfig(
        run_id=f"replay-{preset}",
        mode="replay",
        fixture_set=preset,
        decisions_path=str(decisions),
        registry_path=str(tmp_path / "reg.json"),
        auto_approve=True,
        metadata={"aut_bug_preset": preset},
    )
    out = start(cfg, AutoApproveGate(), runs_root=tmp_path / "runs")
    assert out.status == "complete"
    return json.loads(Path(out.bundle).read_text("utf-8"))


def _by_scenario(bundle: dict) -> dict[str, dict]:
    scen = {s["id"]: s for s in bundle["scenarios"]}
    return {
        r["scenario_id"]: {**r, "scenario": scen[r["scenario_id"]]}
        for r in bundle["reconciliation"]
    }


def test_clean_recording_replays_with_every_scenario_passing(tmp_path):
    bundle = _replay(tmp_path, "none")
    assert {o["source"] for o in bundle["observations"]} == {"replay"}
    assert all(o["status"] == "ok" for o in bundle["observations"])
    recs = _by_scenario(bundle)
    # OBS-01 is fixed (AUT 95c68a0): Marcus's counter-offer now reads $20,000.00 on screen.
    assert {r["status"] for r in recs.values()} == {"PASS"}
    marcus = next(r for r in recs.values() if r["scenario"]["inputs"].get("customer_id") == "C1002")
    assert set(next(f for f in marcus["fields"] if f["field"] == "amount")["ui"].values()) == {
        "$20,000.00"
    }


def test_flaky_recording_shows_b15_on_webkit_only(tmp_path):
    bundle = _replay(tmp_path, "flaky")
    recs = _by_scenario(bundle)
    # No product value differs from the oracle: B15 changes timing, not data.
    assert not [
        sid
        for sid, r in recs.items()
        if any(f["oracle_match_api"] is False or f["oracle_match_ui"] is False for f in r["fields"])
    ]
    # Every failed UI attempt is WebKit not showing the decision panel in time.
    failed = [o for o in bundle["observations"] if o["tier"] == "ui" and o["status"] != "ok"]
    assert failed and {o["browser"] for o in failed} == {"webkit"}
    assert all("decision" in o["error"] for o in failed)
    # Evidence gaps: B15 (a WebKit replay with no clean attempt), or a field the authoring
    # check dropped because Kane read it from the wrong element, disclosed on the observation.
    dropped = {
        (o["scenario_id"], f)
        for o in bundle["observations"]
        if o.get("engine") == "kane"
        for f in o.get("raw", {}).get("dropped_fields", [])
    }
    b15 = set()
    for sid, r in recs.items():
        for m in r["missing"]:
            if m == "ui:playwright:webkit":
                b15.add(sid)
            else:  # ui:<engine>:<browser>:<field>
                assert (sid, m.rsplit(":", 1)[1]) in dropped, (sid, m)
    assert b15


def _field(rec: dict, name: str) -> dict:
    return next(f for f in rec["fields"] if f["field"] == name)


def test_demo_red_recording_shows_b01_b08_b09(tmp_path):
    bundle = _replay(tmp_path, "demo-red")
    recs = _by_scenario(bundle)
    assert not [r for r in recs.values() if r["status"] == "MISSING_EVIDENCE"]

    def with_covers(rid, kind=None):
        return [
            r
            for r in recs.values()
            if rid in r["scenario"]["covers"] and (kind is None or r["scenario"]["kind"] == kind)
        ]

    # B01: the credit floor at 580 declines. On screen too (Ava with score 580, all engines).
    ui580 = next(r for r in recs.values() if r["scenario"]["inputs"].get("ui_persona") == "C1001")
    d = _field(ui580, "decision")
    assert (d["oracle"], d["api"]) == ("Approve", "Decline")
    assert set(d["ui"].values()) == {"Decline"} and len(d["ui"]) == 3
    # B08: AC-02 first payment and NEG-38 interest are a cent low, the UI agreeing with the API.
    (ac02,) = [r for r in with_covers("AC-02", "cash_advance") if "ui" in r["scenario"]["tiers"]]
    fp = _field(ac02, "first_payment")
    assert (fp["oracle"], fp["api"], set(fp["ui"].values())) == ("921.34", "921.33", {"$921.33"})
    neg38 = [r for r in with_covers("NEG-38") if r["status"] == "MISMATCH"]
    assert neg38 and all(
        _field(r, f)["api"] == "142.41"
        for r in neg38
        for f in ("interest", "first_interest")
        if any(x["field"] == f for x in r["fields"])
    )
    # B09: after the AC-04 payment the screen still shows the old balance; the API moved on.
    (pay,) = [
        r
        for r in recs.values()
        if r["scenario"]["kind"] == "payment" and r["scenario"]["tiers"] == ["api", "ui"]
    ]
    nb = _field(pay, "new_balance")
    assert set(nb["ui"].values()) == {"$9,500.00"} and nb["api"] != "9500.00"
