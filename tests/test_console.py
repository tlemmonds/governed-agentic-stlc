"""Phase 7 web console: a run started in the browser stops at each human checkpoint, a named
human answers over HTTP, the verdict is signed; answers are matched to their checkpoint by
hash; a parked run resumes after a console restart; cross-origin and non-human answers are
refused; a live run resumes only under the demo controller."""

from __future__ import annotations

import json
import shutil
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from stlc.config import REPO_ROOT
from stlc.console.server import Console, serve
from stlc.hitl import ParkRun, WebHumanGate, validate_answer

DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"
REGISTRY = REPO_ROOT / "scenarios" / "registry.json"
HUMAN = "human:Web Tester"


class Client:
    def __init__(self, console: Console):
        self.httpd = serve(console, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, path: str):
        with urllib.request.urlopen(self.base + path) as r:
            body = r.read()
            return json.loads(body) if r.headers["Content-Type"] == "application/json" else body

    def post(self, path: str, obj: dict, headers: dict | None = None):
        h = {"Content-Type": "application/json", "X-STLC-Console": "1", **(headers or {})}
        req = urllib.request.Request(self.base + path, json.dumps(obj).encode(), h, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def wait(self, run_id: str, until, timeout: float = 120.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            s = self.get(f"/api/runs/{run_id}")
            if until(s):
                return s
            time.sleep(0.2)
        raise AssertionError(f"timed out; last state {s['status']}")


def _console(tmp_path: Path, **kw) -> Console:
    shutil.copy(DEMO_DECISIONS, tmp_path / "decisions.yaml")
    if not (tmp_path / "reg.json").exists():
        shutil.copy(REGISTRY, tmp_path / "reg.json")
    return Console(
        tmp_path / "runs",
        registry_path=tmp_path / "reg.json",
        replay_decisions=tmp_path / "decisions.yaml",
        **kw,
    )


def _at(kind: str):
    return lambda s: (s["checkpoint"] or {}).get("kind") == kind


def test_a_run_is_answered_and_signed_in_the_browser(tmp_path):
    c = Client(_console(tmp_path))
    try:
        assert b"STLC Console" in c.get("/")
        status, body = c.post("/api/runs", {"bugs": "none", "mode": "replay"})
        assert status == 201
        rid = body["run_id"]

        s = c.wait(rid, _at("review"))
        assert s["status"] == "waiting_for_human" and s["checkpoint"]["payload"]["cases"]
        review = s["checkpoint"]
        assert c.post(
            f"/api/runs/{rid}/answer",
            {
                "payload_hash": review["payload_hash"],
                "answer": {"decision": "approve", "actor": HUMAN},
            },
        ) == (200, {"result": "delivered"})

        s = c.wait(rid, _at("signoff"))
        assert s["checkpoint"]["payload"]["verdict"] == "GREEN"
        # an answer naming the earlier checkpoint is refused, not applied to this one
        stale = {
            "payload_hash": review["payload_hash"],
            "answer": {"decision": "sign", "actor": HUMAN},
        }
        assert c.post(f"/api/runs/{rid}/answer", stale)[0] == 409
        sign = {
            "payload_hash": s["checkpoint"]["payload_hash"],
            "answer": {"decision": "sign", "actor": HUMAN},
        }
        assert c.post(f"/api/runs/{rid}/answer", sign)[0] == 200

        s = c.wait(rid, lambda s: s["status"] == "complete")
        assert (s["verdict"], s["final"], s["signed_by"]) == ("GREEN", "GREEN", HUMAN)
        assert s["human_signed"] and s["metadata"]["channel"] == "web-console"
        assert b"release confidence" in c.get(f"/runs/{rid}/report.html")
        events = c.get(f"/api/runs/{rid}/events")
        assert [e["seq"] for e in events] == list(range(len(events)))
        hitl = [e for e in events if e["event"] == "hitl_resolved"]
        assert {e["actor"] for e in hitl} >= {HUMAN}
        assert c.get(f"/api/runs/{rid}/events?after={events[-3]['seq']}") == events[-2:]
        assert [r["run_id"] for r in c.get("/api/runs")] == [rid]
    finally:
        c.close()


def test_a_parked_run_resumes_after_a_console_restart(tmp_path):
    first = Client(_console(tmp_path, wait_timeout_s=0.3))
    try:
        rid = first.post("/api/runs", {"bugs": "none", "mode": "replay"})[1]["run_id"]
        parked = first.wait(rid, lambda s: s["status"] == "parked")
    finally:
        first.close()
    assert parked["checkpoint"]["kind"] == "review"

    second = Client(_console(tmp_path))  # a new process: no in-memory state
    try:
        cp = second.get(f"/api/runs/{rid}")["checkpoint"]
        ans = {
            "payload_hash": cp["payload_hash"],
            "answer": {"decision": "approve", "actor": HUMAN},
        }
        assert second.post(f"/api/runs/{rid}/answer", ans) == (200, {"result": "resumed"})
        s = second.wait(rid, _at("signoff"))
        second.post(
            f"/api/runs/{rid}/answer",
            {
                "payload_hash": s["checkpoint"]["payload_hash"],
                "answer": {"decision": "sign", "actor": HUMAN},
            },
        )
        s = second.wait(rid, lambda s: s["status"] == "complete")
        assert s["final"] == "GREEN"
    finally:
        second.close()


def test_refuses_cross_origin_non_human_and_live_requests(tmp_path):
    c = Client(_console(tmp_path))
    try:
        body = {"bugs": "none", "mode": "replay"}
        assert c.post("/api/runs", body, {"X-STLC-Console": ""})[0] == 403
        assert c.post("/api/runs", body, {"Origin": "https://evil.example"})[0] == 403
        assert c.post("/api/runs", {"bugs": "none", "mode": "live"})[0] == 400  # no --allow-live
        assert c.post("/api/runs", {"bugs": "all", "mode": "replay"})[0] == 400

        rid = c.post("/api/runs", body)[1]["run_id"]
        cp = c.wait(rid, _at("review"))["checkpoint"]
        for actor in ("auto-approve (non-human)", "human:", "Web Tester"):
            ans = {
                "payload_hash": cp["payload_hash"],
                "answer": {"decision": "approve", "actor": actor},
            }
            assert c.post(f"/api/runs/{rid}/answer", ans)[0] == 400, actor
        bad = {"payload_hash": cp["payload_hash"], "answer": {"decision": "maybe", "actor": HUMAN}}
        assert c.post(f"/api/runs/{rid}/answer", bad)[0] == 400
        with pytest.raises(urllib.error.HTTPError):
            c.get("/runs/..%2F..%2Fpyproject.toml/report.html")
        with pytest.raises(urllib.error.HTTPError):
            c.get("/api/runs/does-not-exist")
    finally:
        c.close()


def test_web_gate_matches_answers_by_checkpoint_hash(tmp_path):
    from stlc.audit import sha256_json

    payload = {"kind": "review", "summary": "x"}
    gate = WebHumanGate(tmp_path, timeout_s=0.3)
    gate.submit("stale", {"decision": "approve", "actor": HUMAN})
    with pytest.raises(ParkRun):
        gate.respond(payload)  # the stale answer is dropped; nothing else arrives
    assert not (tmp_path / "pending.json").exists()

    gate = WebHumanGate(tmp_path, timeout_s=5)
    threading.Timer(0.2, gate.submit, (sha256_json(payload), {"decision": "approve"})).start()
    assert gate.respond(payload) == {"decision": "approve"}

    seeded = WebHumanGate(tmp_path, timeout_s=0.1, seed=(sha256_json(payload), {"ok": 1}))
    assert seeded.respond(payload) == {"ok": 1}


def test_validate_answer_requires_a_named_human():
    assert validate_answer("review", {"decision": "approve", "actor": HUMAN})["actor"] == HUMAN
    with pytest.raises(ValueError):
        validate_answer("review", {"decision": "approve", "actor": "human:  "})
    with pytest.raises(ValueError):
        validate_answer("generation_failed", {"actor": HUMAN})


def test_resuming_a_live_run_reapplies_its_preset_under_the_controller(tmp_path, monkeypatch):
    from stlc.demo import launch as launch_mod
    from stlc.runner import RunConfig

    d = tmp_path / "run-x"
    d.mkdir()
    cfg = RunConfig(
        run_id="run-x",
        mode="live",
        aut_base_url="https://aut.example",
        metadata={"aut_bug_preset": "demo-red"},
    )
    (d / "run.json").write_text(cfg.model_dump_json(), encoding="utf-8")
    calls = []

    def fake_controlled_run(base, preset, run, **kw):
        calls.append((base, preset))
        return "resumed-under-controller"

    monkeypatch.setattr("stlc.demo.controller.controlled_run", fake_controlled_run)
    out = launch_mod.relaunch("run-x", gate=None, runs_root=tmp_path, log=lambda m: None)
    assert out == "resumed-under-controller"
    assert calls == [("https://aut.example", "demo-red")]
