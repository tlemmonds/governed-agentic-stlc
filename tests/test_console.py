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
from stlc.console.identity import DemoSso, IdentityNotConfigured
from stlc.console.server import Console, serve
from stlc.hitl import ParkRun, WebHumanGate, validate_answer

DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"
REGISTRY = REPO_ROOT / "scenarios" / "registry.json"
LOGIN = "web.tester@everdemo.example"  # synthetic demo-SSO login
HUMAN = f"human:{LOGIN}"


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
                if r.headers["Content-Type"] == "application/x-ndjson":  # /api/chat streams
                    lines = [json.loads(x) for x in r.read().decode().splitlines() if x.strip()]
                    self.statuses = [x["status"] for x in lines if "status" in x]
                    last = lines[-1]
                    if "error" in last:
                        return last["code"], {"error": last["error"]}
                    return r.status, last["done"]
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


class FakeStories:
    """Stands in for Azure DevOps (synthetic story)."""

    def get(self, work_item_id, known_ids=None):
        from stlc.stories.ado import Story, StoryNotFound

        if work_item_id != 169:
            raise StoryNotFound(f"work item {work_item_id} not found")
        return Story(
            id=169,
            type="User Story",
            title="Cash advance receipt",
            state="Active",
            acceptance_criteria=["New balance shown (AC-02)"],
            requirements=["AC-02", "FR-S5"],
        )


def _console(tmp_path: Path, **kw) -> Console:
    shutil.copy(DEMO_DECISIONS, tmp_path / "decisions.yaml")
    if not (tmp_path / "reg.json").exists():
        shutil.copy(REGISTRY, tmp_path / "reg.json")
    return Console(
        tmp_path / "runs",
        registry_path=tmp_path / "reg.json",
        replay_decisions=tmp_path / "decisions.yaml",
        story_links={},
        stories=kw.pop("stories", FakeStories()),
        identity=kw.pop("identity", DemoSso(LOGIN, "Web Tester")),
        **kw,
    )


def _at(kind: str):
    return lambda s: (s["checkpoint"] or {}).get("kind") == kind


def test_a_run_is_answered_and_signed_in_the_browser(tmp_path):
    c = Client(_console(tmp_path))
    try:
        assert b"GATE" in c.get("/") and b"EverDemo" in c.get("/")
        assert b'href="#/architecture"' in c.get("/")  # top-bar link to the architecture page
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
                "answer": {"decision": "approve", "actor": "human:Someone Else"},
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
        assert s["metadata"]["started_by"] == HUMAN
        assert s["metadata"]["identity"] == {"provider": "demo-sso", "verified": False}
        assert b"release confidence" in c.get(f"/runs/{rid}/report.html")
        events = c.get(f"/api/runs/{rid}/events")
        assert [e["seq"] for e in events] == list(range(len(events)))
        hitl = [e for e in events if e["event"] == "hitl_resolved"]
        assert {e["actor"] for e in hitl} >= {HUMAN}
        assert not any("Someone Else" in e["actor"] for e in events)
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


def test_ask_for_a_story_then_test_it(tmp_path):
    c = Client(_console(tmp_path))
    try:
        assert c.post("/api/ask", {"text": "what's up"})[1]["kind"] == "help"
        assert c.post("/api/ask", {"text": "test story 7"})[0] == 404

        status, res = c.post("/api/ask", {"text": "I would like to test USER STORY 169"})
        assert status == 200 and res["kind"] == "story"
        assert res["story"]["title"] == "Cash advance receipt"
        assert [r["requirement"] for r in res["requirements"]] == ["AC-02", "FR-S5"]
        assert res["latest_run"] is None and res["requirements"][0]["status"] is None

        rid = c.post("/api/runs", {"bugs": "demo-red", "mode": "replay", "story_id": 169})[1][
            "run_id"
        ]
        s = c.wait(rid, _at("review"))
        assert s["metadata"]["story"]["id"] == 169
        assert s["metadata"]["story"]["requirements"] == ["AC-02", "FR-S5"]
        c.post(
            f"/api/runs/{rid}/answer",
            {
                "payload_hash": s["checkpoint"]["payload_hash"],
                "answer": {"decision": "approve", "actor": HUMAN},
            },
        )
        s = c.wait(rid, _at("signoff"))
        c.post(
            f"/api/runs/{rid}/answer",
            {
                "payload_hash": s["checkpoint"]["payload_hash"],
                "answer": {"decision": "sign", "actor": HUMAN},
            },
        )
        c.wait(rid, lambda s: s["status"] == "complete")

        focus = c.get(f"/api/runs/{rid}/focus")
        rows = {r["requirement"]: r for r in focus["requirements"]}
        assert rows["AC-02"]["classification"] == "PRODUCT_DEFECT"  # B08 on the receipt
        assert focus["findings"] and all(
            {"AC-02", "FR-S5"} & set(f["requirements"]) for f in focus["findings"]
        )
        # asking again now shows the requirement status from that completed run
        again = c.post("/api/ask", {"text": "story 169"})[1]
        assert again["latest_run"] == rid
        assert again["requirements"][0]["status"] == "COVERED"
    finally:
        c.close()


def test_ado_not_configured_is_reported(tmp_path, monkeypatch):
    for k in ("ADO_ORG_URL", "ADO_PROJECT", "ADO_PAT"):
        monkeypatch.delenv(k, raising=False)
    c = Client(_console(tmp_path, stories=None))
    try:
        status, body = c.post("/api/ask", {"text": "test story 169"})
        assert status == 503 and "ADO_PAT" in body["error"]
    finally:
        c.close()


def test_console_page_script_parses(tmp_path):
    """The page is hand-written JS with no build step: a syntax error blanks the console."""
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    html = (Path(__file__).parents[1] / "src/stlc/console/static/console.html").read_text("utf-8")
    script = tmp_path / "console.js"
    script.write_text(html.split("<script>")[1].split("</script>")[0], encoding="utf-8")
    result = subprocess.run([node, "--check", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_story_card_lists_existing_test_cases_per_criterion(tmp_path):
    """No test case is created: the story's criteria are matched to existing scenarios."""
    from stlc.stories.ado import Story

    class Stories:
        def get(self, wid, known_ids=None):
            return Story(
                id=169,
                title="Cash advance",
                acceptance_criteria=[
                    "Minimum: below $10 rejected (AC-03)",
                    "Applies once (FR-S4)",
                    "Unlinked",
                ],
                criteria_links=[["AC-03"], ["FR-S4"], []],
                requirements=["AC-03", "FR-S4"],
            )

    con = _console(tmp_path, stories=Stories())
    assert con.ask_story(169)["test_cases"]["available"] is False  # no completed run yet
    c = Client(con)
    try:
        rid = c.post("/api/runs", {"bugs": "none", "mode": "replay"})[1]["run_id"]
        s = c.wait(rid, _at("review"))
        review = s["checkpoint"]["payload"]
        c.post(
            f"/api/runs/{rid}/answer",
            {
                "payload_hash": s["checkpoint"]["payload_hash"],
                "answer": {"decision": "approve", "actor": HUMAN},
            },
        )
        s = c.wait(rid, _at("signoff"))
        c.post(
            f"/api/runs/{rid}/answer",
            {
                "payload_hash": s["checkpoint"]["payload_hash"],
                "answer": {"decision": "sign", "actor": HUMAN},
            },
        )
        c.wait(rid, lambda s: s["status"] == "complete")
    finally:
        c.close()
    before = sorted((tmp_path / "reg.json").read_text("utf-8"))
    inv = review["inventory"]  # D27: every test in this plan already has an ID
    assert inv["total"] == len(inv["tests"]) > 0 and all(t["id"] for t in inv["tests"])
    assert con.ask_story(169)["change"] is None  # the story states no rule change
    tc = con.ask_story(169)["test_cases"]
    assert tc["run_id"] == rid and tc["aut_bug_preset"] == "none"
    first, second, third = tc["criteria"]
    assert {t["id"] for t in first["test_cases"]} >= {"SC-009", "SC-010", "SC-012"}
    assert all("AC-03" in t["covers"] for t in first["test_cases"])
    assert [t["id"] for t in second["test_cases"]] == ["SC-007"]
    assert second["test_cases"][0]["expected"] == {
        "new_balance": "10050.00",
        "confirm_control": "absent",
    }
    assert {t["result"] for t in first["test_cases"]} == {"PASS"}
    assert third["requirements"] == [] and third["test_cases"] == []
    assert sorted((tmp_path / "reg.json").read_text("utf-8")) == before  # nothing created


def test_nobody_signed_in_means_nothing_is_recorded(tmp_path):
    c = Client(_console(tmp_path, identity=DemoSso(None)))
    try:
        assert c.get("/api/config")["user"] is None
        assert c.post("/api/runs", {"bugs": "none", "mode": "replay"})[0] == 401
        assert c.post("/api/chat", {"text": "test story 169"})[0] == 401
        assert c.post("/api/runs/x/answer", {"payload_hash": "h", "answer": {}})[0] == 401
        assert c.get("/api/runs") == []
    finally:
        c.close()


def test_demo_sso_identity():
    who = DemoSso("QA.Engineer@EverDemo.example").current()
    assert who.login == "qa.engineer@everdemo.example" and who.name == "Qa Engineer"
    assert who.actor == "human:qa.engineer@everdemo.example" and who.verified is False
    assert DemoSso("  ").current() is None
    with pytest.raises(IdentityNotConfigured):
        DemoSso("Todd Lemmonds")  # a typed name is not a login


def test_page_never_builds_html_from_strings():
    # Agent replies are rendered as Markdown by building DOM nodes; text that quotes Azure
    # DevOps content must never be parsed as markup.
    page = (Path(__file__).parents[1] / "src/stlc/console/static/console.html").read_text("utf-8")
    script = page[page.index("<script>") :]
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert sink not in script, sink
    assert "function md(" in script and 'rel: "noopener noreferrer"' in script


def test_conversations_are_saved_listed_and_private(tmp_path):
    c = Client(_console(tmp_path, agent_enabled=False))
    try:
        assert c.get("/api/chats") == []
        status, first = c.post("/api/chat", {"text": "I would like to test user story 169"})
        assert status == 200 and first["session_id"].startswith("chat-")
        assert first["title"] == "Story 169 · Cash advance receipt"
        sid = first["session_id"]
        assert c.post("/api/chat", {"session_id": sid, "text": "hello"})[1]["session_id"] == sid
        assert c.post("/api/chat", {"text": "story 999"})[0] == 404  # a failed turn saves nothing
        (row,) = c.get("/api/chats")
        assert (row["id"], row["turns"]) == (sid, 2)
        conv = c.get(f"/api/chats/{sid}")
        assert [t["user"] for t in conv["turns"]] == [
            "I would like to test user story 169",
            "hello",
        ]
        assert conv["turns"][0]["reply"]["cards"][0]["story"]["id"] == 169
        assert conv["owner"] == LOGIN
    finally:
        c.close()
    # another signed-in user sees none of it, and cannot open or continue it
    other = Client(
        _console(tmp_path, agent_enabled=False, identity=DemoSso("someone.else@everdemo.example"))
    )
    try:
        assert other.get("/api/chats") == []
        with pytest.raises(urllib.error.HTTPError) as exc:
            other.get(f"/api/chats/{sid}")
        assert exc.value.code == 404
        assert other.post("/api/chat", {"session_id": sid, "text": "hi"})[0] == 404
        with pytest.raises(urllib.error.HTTPError):
            other.get("/api/chats/..%2Fsecrets")
    finally:
        other.close()


def test_chat_streams_what_gate_is_doing(tmp_path):
    c = Client(_console(tmp_path, agent_enabled=False))
    try:
        status, res = c.post("/api/chat", {"text": "story 169"})
        assert status == 200 and res["cards"][0]["story"]["id"] == 169
        assert c.statuses[:2] == [
            "Reading your request",
            "Searching Azure DevOps for 169",
        ]
        assert "Finding this repo's test cases for each criterion" in c.statuses
    finally:
        c.close()


def test_deleting_a_chat_removes_it_from_history_but_keeps_the_audit_log(tmp_path):
    from stlc.audit import read_records, verify

    c = Client(_console(tmp_path, agent_enabled=False))
    other = Client(
        _console(tmp_path, agent_enabled=False, identity=DemoSso("someone.else@everdemo.example"))
    )
    try:
        sid = c.post("/api/chat", {"text": "story 169"})[1]["session_id"]
        keep = c.post("/api/chat", {"text": "hello"})[1]["session_id"]
        body = {}
        assert c.post(f"/api/chats/{sid}/delete", body, {"X-STLC-Console": ""})[0] == 403
        assert other.post(f"/api/chats/{sid}/delete", body)[0] == 404  # not theirs
        assert c.post(f"/api/chats/{sid}/delete", body) == (200, {"deleted": sid})
        assert [r["id"] for r in c.get("/api/chats")] == [keep]
        with pytest.raises(urllib.error.HTTPError) as exc:
            c.get(f"/api/chats/{sid}")
        assert exc.value.code == 404
        assert c.post(f"/api/chats/{sid}/delete", body)[0] == 404  # already gone
        log = tmp_path / "runs" / "_console" / f"{sid}.jsonl"
        recs = read_records(log)
        assert recs[-1].step == "conversation_deleted" and recs[-1].actor == HUMAN
        assert verify(log).ok
    finally:
        c.close()
        other.close()


def test_story_card_shows_the_open_defects_on_its_requirements(tmp_path):
    """D24: open bugs on the story's requirements (and unmapped ones), with their computed
    impact; a defect source that fails leaves the story readable, marked not checked."""
    from stlc.defects import DefectSnapshot, OpenDefect

    class Defects:
        def snapshot(self, known_ids):
            return DefectSnapshot(
                status="checked",
                source="test",
                taken_at="t",
                defects=[
                    OpenDefect(
                        id=1,
                        title="Fee",
                        state="New",
                        severity="3 - Medium",
                        requirements=["FR-S5"],
                    ),
                    OpenDefect(
                        id=2,
                        title="Sign in",
                        state="New",
                        severity="2 - High",
                        requirements=["FR-S1"],
                    ),
                    OpenDefect(id=3, title="Odd", state="New", severity="2 - High"),
                ],
            )

    od = _console(tmp_path, defects=Defects()).ask_story(169)["open_defects"]
    rows = {d["id"]: d for d in od["defects"]}
    assert set(rows) == {1, 3}  # #2 is on FR-S1, not on this story's requirements
    assert rows[1]["known_on"] == ["FR-S5"] and not rows[1]["blocker"]
    assert rows[3]["unmapped"] and rows[3]["blocker"]
    assert {d["id"] for d in _console(tmp_path, defects=Defects()).open_defects()["defects"]} == {
        1,
        2,
        3,
    }

    class Broken:
        def snapshot(self, known_ids):
            raise RuntimeError("boom")

    od = _console(tmp_path, defects=Broken()).ask_story(169)["open_defects"]
    assert od["status"] == "not_checked" and od["defects"] == []
