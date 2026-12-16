"""D29: suggested test changes for a story. A model proposes new / modified / obsolete tests;
GATE's rules check every id and reject stated expected values; a named human accepts, rejects
or defers each one in an append-only, hash-chained log; nothing is written anywhere else."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.test_console import Client, FakeStories, _console

from stlc.agents.test_impact import SYSTEM, TASK, TestChange, TestImpact
from stlc.audit import read_records, verify
from stlc.console.identity import DemoSso
from stlc.defects import UncheckedSource
from stlc.llm_gateway import LLMSettings, write_hand_authored_fixture
from stlc.stories.testmanager import TmCase
from stlc.test_changes import TestChangeLog, accepted, action_id, check


def _change(**kw) -> TestChange:
    base = {
        "action": "new",
        "target": None,
        "title": "Receipt shows the new balance after an advance",
        "criteria": [1],
        "requirements": ["AC-02"],
        "change": "Draw an advance on an active loan and read the receipt's balance line.",
        "reason": "AC1 adds the balance to the receipt.",
    }
    return TestChange(**{**base, **kw})


def test_rules_keep_grounded_actions_and_drop_the_rest_with_a_reason():
    impact = TestImpact(
        summary="s",
        changes=[
            _change(),
            _change(title="Advance flow", action="modify", target="SC-007"),
            _change(title="Old receipt", action="obsolete", target="TC-48186"),
            _change(title="Invented", action="modify", target="SC-999"),
            _change(title="New with a target", target="SC-007"),
            _change(title="Bad id", requirements=["XX-01"]),
            _change(title="Bad AC", criteria=[7]),
            _change(title="Value", change="The balance should be $10,050.00 after the draw."),
            _change(title="Rate", reason="The APR is expected to read 12.99%."),
            _change(),  # duplicate of the first
        ],
    )
    kept, dropped = check(impact, {"SC-007", "TC-48186"}, {"AC-02", "FR-S5"}, n_criteria=2)
    assert [k["title"] for k in kept] == [
        "Receipt shows the new balance after an advance",
        "Advance flow",
        "Old receipt",
    ]
    why = {d["title"]: " ".join(d["problems"]) for d in dropped}
    assert "not one of the tests shown" in why["Invented"]
    assert "cannot target" in why["New with a target"]
    assert "not in the BRD: XX-01" in why["Bad id"]
    assert "no acceptance criterion 7" in why["Bad AC"]
    assert "expected value" in why["Value"] and "expected value" in why["Rate"]
    assert any("duplicate" in " ".join(d["problems"]) for d in dropped)
    assert kept[0]["id"] == action_id(kept[0])  # stable: same action, same id


class FakeTm:
    project = "EverDemo"

    def __init__(self):
        self._cases = [
            TmCase(id="TC-50001", key="k1", title="Cash advance receipt totals", status="Live"),
            TmCase(id="TC-50002", key="k2", title="Login page loads", status="Live"),
        ]

    def cases(self):
        return self._cases

    def find(self, ids, detail=True):
        by = {c.id: c for c in self._cases}
        return [by[i] for i in ids if i in by], [i for i in ids if i not in by]


def _settings(tmp_path: Path) -> LLMSettings:
    return LLMSettings(provider="replay", fixture_dir=tmp_path / "llm")


def test_story_card_offers_related_test_manager_cases(tmp_path):
    con = _console(tmp_path, test_manager=FakeTm())
    rel = con.ask_story(169)["test_manager_related"]
    assert [c["id"] for c in rel["cases"]] == ["TC-50001"]  # "cash advance receipt"
    assert set(rel["cases"][0]["matched"]) >= {"cash", "advance", "receipt"}


def test_proposal_is_checked_stored_reused_and_decided_by_a_named_human(tmp_path):
    settings = _settings(tmp_path)
    con = _console(tmp_path, test_manager=FakeTm(), impact_settings=settings)
    inp, test_ids, brd_ids = con._impact_input(169)
    assert "TC-50001" in test_ids and "expected" not in str(inp["repo_tests"])
    import json

    write_hand_authored_fixture(
        settings,
        TASK,
        SYSTEM,
        json.dumps(inp, indent=1, sort_keys=True),
        TestImpact,
        TestImpact(
            summary="The receipt gains a balance line; one Test Manager case needs it.",
            changes=[
                _change(),
                _change(title="Receipt totals incl. balance", action="modify", target="TC-50001"),
                _change(title="Made up", action="obsolete", target="TC-99999"),
            ],
        ),
        note="test",
    )
    c = Client(con)
    try:
        code, r = c.post("/api/stories/169/test-changes", {})
        assert code == 200 and r["status"] == "ok", r
        assert [a["action"] for a in r["actions"]] == ["new", "modify"]
        assert r["open"] == 2 and r["dropped"][0]["target"] == "TC-99999"
        assert r["model"] == "fixture:hand-authored"  # provenance shown, never passed off
        code, again = c.post("/api/stories/169/test-changes", {})
        assert again["ts"] == r["ts"]  # same inputs: the stored proposal, no new model call

        new, mod = r["actions"]
        base = f"/api/stories/169/test-changes/{mod['id']}/decide"
        code, err = c.post(base, {"decision": "reject", "reason": ""})
        assert code == 400 and "why" in err["error"]
        code, err = c.post(base, {"decision": "approve", "reason": "x"})
        assert code == 400
        code, d = c.post(base, {"decision": "defer", "reason": "wait for the UI copy"})
        assert code == 200 and d["actor"] == "human:web.tester@everdemo.example"
        code, d = c.post(
            f"/api/stories/169/test-changes/{new['id']}/decide",
            {"decision": "accept", "reason": "", "actor": "human:someone.else"},
        )
        assert code == 200 and d["actor"] == "human:web.tester@everdemo.example"  # page can't name
        code, err = c.post("/api/stories/169/test-changes/nope/decide", {"decision": "accept"})
        assert code == 404
        code, r2 = c.post("/api/stories/169/test-changes", {})
        assert r2["open"] == 0
        assert {a["decision"]["decision"] for a in r2["actions"]} == {"accept", "defer"}
    finally:
        c.close()

    log = TestChangeLog(con.test_changes_root, 169)
    assert verify(log.path).ok
    events = [r.event for r in read_records(log.path)]
    assert events.count("llm_call") == 1 and events.count("hitl_resolved") == 2
    acc = accepted(con.test_changes_root, 169)
    assert [a["action"]["title"] for a in acc] == [new["title"]]


def test_without_a_model_the_card_says_why_and_nothing_is_invented(tmp_path):
    con = _console(tmp_path, test_manager=FakeTm(), impact_settings=_settings(tmp_path))
    r = con.test_changes(169)
    assert r["status"] == "unavailable" and "no replay fixture" in r["reason"]
    assert r["previous"] is None


def test_nobody_signed_in_cannot_decide(tmp_path):
    con = _console(tmp_path, identity=DemoSso(None), impact_settings=_settings(tmp_path))
    c = Client(con)
    try:
        code, _ = c.post("/api/stories/169/test-changes/abc/decide", {"decision": "accept"})
        assert code == 401
    finally:
        c.close()


def test_jira_story_keys_name_the_log_and_nothing_else_can(tmp_path):
    log = TestChangeLog(tmp_path, "EVER-12")
    assert log.path == tmp_path / "story-EVER-12.jsonl"
    assert TestChangeLog(tmp_path, "169").story_id == 169
    for bad in ("../x-1", "EVER-12/..", "ever", "EVER-", ""):
        with pytest.raises(ValueError):
            TestChangeLog(tmp_path, bad)


def test_a_repo_unit_test_can_be_the_target():
    impact = TestImpact(
        summary="s", changes=[_change(action="modify", target="node:decision#cap-applies")]
    )
    kept, dropped = check(impact, {"node:decision#cap-applies"}, {"AC-02"}, n_criteria=1)
    assert len(kept) == 1 and not dropped


def test_jira_story_gets_suggestions_and_an_old_ado_card_does_not(tmp_path, monkeypatch):
    class Stories(FakeStories):
        def get(self, ref, known):
            return super().get(169, known).model_copy(update={"id": ref})

    con = _console(
        tmp_path,
        stories=Stories(),
        test_manager=FakeTm(),
        defects=UncheckedSource("jira", "test"),
        impact_settings=_settings(tmp_path),
    )
    monkeypatch.setenv("TRACKER", "jira")
    monkeypatch.setenv("JIRA_PROJECT", "EVER")
    c = Client(con)
    try:
        code, r = c.post("/api/stories/EVER-12/test-changes", {})
        assert code == 200 and "no replay fixture" in r["reason"]  # reached the model step
        code, err = c.post("/api/stories/169/test-changes", {})
        assert code == 409 and "Azure DevOps" in err["error"]
        for bad in ("..", "EVER-12%2F..", "nope"):
            code, _ = c.post(f"/api/stories/{bad}/test-changes", {})
            assert code in (400, 404)
    finally:
        c.close()
