"""The console's intake agent (D18): Claude with read-only tools and one propose_run, driven by
a manual loop. Offline: a scripted fake stands in for the Anthropic client."""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from stlc.agents.intake import TOOL_NAMES, TOOLS, ChatSession, IntakeAgent
from stlc.audit import AuditLog, verify
from stlc.config import REPO_ROOT
from stlc.console.identity import DemoSso
from stlc.console.server import Console
from stlc.llm_gateway import LLMError, LLMSettings

DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"
REGISTRY = REPO_ROOT / "scenarios" / "registry.json"
LOGIN = "chat.tester@everdemo.example"  # synthetic demo-SSO login
HUMAN = f"human:{LOGIN}"


def text(t):
    return SimpleNamespace(type="text", text=t)


def use(i, name, **inp):
    return SimpleNamespace(type="tool_use", id=f"tu_{i}", name=name, input=inp)


def resp(stop, *blocks):
    return SimpleNamespace(
        stop_reason=stop,
        content=list(blocks),
        model="claude-opus-5-5",
        usage=SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0),
    )


class FakeClient:
    """Returns scripted responses; records every request (with a snapshot of messages)."""

    def __init__(self, *responses, error_at: int | None = None):
        self.responses, self.calls, self.error_at = list(responses), [], error_at
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append({**kw, "messages": list(kw["messages"])})
        if self.error_at is not None and len(self.calls) - 1 == self.error_at:
            import anthropic
            import httpx

            raise anthropic.APIConnectionError(request=httpx.Request("POST", "https://x"))
        return self.responses.pop(0)


class FakeStories:
    def get(self, wid, known_ids=None):
        from stlc.stories.ado import Story, StoryNotFound

        if wid != 169:
            raise StoryNotFound(f"work item {wid} not found")
        return Story(
            id=169,
            type="User Story",
            title="Cash advance receipt",
            state="Active",
            acceptance_criteria=["New balance shown (AC-02)"],
            requirements=["AC-02", "FR-S5"],
        )


def _console(tmp_path: Path, client=None, **kw) -> Console:
    shutil.copy(DEMO_DECISIONS, tmp_path / "decisions.yaml")
    shutil.copy(REGISTRY, tmp_path / "reg.json")
    return Console(
        tmp_path / "runs",
        registry_path=tmp_path / "reg.json",
        replay_decisions=tmp_path / "decisions.yaml",
        story_links={},
        stories=FakeStories(),
        llm_client=client,
        agent_enabled=client is not None,
        identity=DemoSso(LOGIN),
        **kw,
    )


def _session(tmp_path) -> ChatSession:
    return ChatSession(id="chat-t", audit=AuditLog(tmp_path / "chat.jsonl", "chat-t"))


def test_the_agent_can_only_read_and_propose():
    # Adding a tool that acts (start a run, sign, approve, change rules or flags) must be a
    # deliberate decision (D18), not a quiet edit: this set is the boundary.
    assert {
        "get_user_story",
        "get_requirements",
        "search_requirements",
        "list_runs",
        "get_run_summary",
        "get_test_manager_cases",  # read-only (D22)
        "get_open_defects",  # read-only (D24)
        "propose_run",
    } == TOOL_NAMES
    for t in TOOLS:
        assert t["strict"] and t["input_schema"]["additionalProperties"] is False


def test_story_lookup_then_proposal_starts_nothing(tmp_path):
    client = FakeClient(
        resp("tool_use", text("Let me look."), use(1, "get_user_story", work_item_id=169)),
        resp(
            "tool_use",
            use(
                2,
                "propose_run",
                bugs="none",
                spec_version="current",
                mode="replay",
                story_id=169,
                reason="Baseline for story 169",
            ),
        ),
        resp("end_turn", text("Story 169 maps to AC-02 and FR-S5. I proposed a replay run.")),
    )
    con = _console(tmp_path, client)
    session = _session(tmp_path)
    out = IntakeAgent(con, LLMSettings(effort="medium"), client).turn(
        session, "test user story 169", HUMAN
    )

    assert out.text.startswith("Story 169 maps to AC-02")
    assert out.tools_used == ["get_user_story", "propose_run"]
    story, proposal = out.cards
    assert story["type"] == "story" and story["story"]["id"] == 169
    assert proposal == {
        "type": "proposal",
        "bugs": "none",
        "spec_version": "current",
        "mode": "replay",
        "story_id": 169,
        "story_title": "Cash advance receipt",
        "reason": "Baseline for story 169",
    }
    assert not list((tmp_path / "runs").glob("*/run.json"))  # nothing was started

    first = client.calls[0]
    assert first["model"] == "claude-opus-5-5" and first["fallbacks"] == "default"
    assert first["betas"] == ["server-side-fallback-2026-07-01"]
    assert first["output_config"] == {"effort": "medium"}
    assert first["system"][0]["cache_control"] == {"type": "ephemeral"}
    second = client.calls[1]["messages"]
    results = second[-1]["content"]
    assert results[0]["tool_use_id"] == "tu_1" and "Cash advance receipt" in results[0]["content"]
    assert verify(tmp_path / "chat.jsonl").ok
    events = [r.event for r in AuditLog(tmp_path / "chat.jsonl", "chat-t").records()]
    assert events.count("llm_call") == 3 and events.count("tool_call") == 2


def test_user_text_is_redacted_before_it_reaches_the_model(tmp_path):
    client = FakeClient(resp("end_turn", text("ok")))
    IntakeAgent(_console(tmp_path, client), LLMSettings(), client).turn(
        _session(tmp_path), "my key is sk-ant-api03-abcdefghijklmnopqrst", HUMAN
    )
    assert "abcdefghijklmnop" not in client.calls[0]["messages"][0]["content"]


def test_bad_tool_calls_come_back_as_errors(tmp_path):
    client = FakeClient(
        resp(
            "tool_use",
            use(1, "start_run", bugs="none"),
            use(
                2,
                "propose_run",
                bugs="none",
                spec_version="current",
                mode="live",
                story_id=None,
                reason="x",
            ),
            use(3, "get_user_story", work_item_id=7),
        ),
        resp("end_turn", text("Those did not work.")),
    )
    out = IntakeAgent(_console(tmp_path, client), LLMSettings(), client).turn(
        _session(tmp_path), "start it", HUMAN
    )
    results = client.calls[1]["messages"][-1]["content"]
    assert [r.get("is_error") for r in results] == [True, True, True]
    assert "unknown tool" in results[0]["content"]
    assert "live runs are off" in results[1]["content"]
    assert out.cards == []


def test_refusal_and_round_cap(tmp_path):
    con = _console(tmp_path, None)
    refused = FakeClient(resp("refusal"))
    out = IntakeAgent(con, LLMSettings(), refused).turn(_session(tmp_path), "x", HUMAN)
    assert "can't help" in out.text

    looping = FakeClient(*[resp("tool_use", use(i, "list_runs", limit=1)) for i in range(8)])
    out = IntakeAgent(con, LLMSettings(), looping).turn(_session(tmp_path), "loop", HUMAN)
    assert "stopped after several lookups" in out.text and len(looping.calls) == 8


def test_an_api_failure_rolls_the_turn_back(tmp_path):
    client = FakeClient(resp("tool_use", use(1, "list_runs", limit=1)), error_at=1)
    session = _session(tmp_path)
    with pytest.raises(LLMError):
        IntakeAgent(_console(tmp_path, client), LLMSettings(), client).turn(session, "x", HUMAN)
    assert session.messages == []  # the failed turn is gone; history stays valid


def test_chat_endpoint_keeps_the_conversation_and_records_who_started_the_run(tmp_path):
    client = FakeClient(
        resp(
            "tool_use",
            use(
                1,
                "propose_run",
                bugs="none",
                spec_version="current",
                mode="replay",
                story_id=169,
                reason="Check story 169",
            ),
        ),
        resp("end_turn", text("Proposed.")),
        resp("end_turn", text("You're welcome.")),
    )
    con = _console(tmp_path, client)
    first = con.chat(None, "test story 169")
    assert first["mode"] == "agent" and first["cards"][0]["type"] == "proposal"
    second = con.chat(first["session_id"], "thanks")
    assert second["session_id"] == first["session_id"]
    assert len(client.calls[2]["messages"]) == 5  # the first turn's messages plus this one

    rid = con.start_run(
        "none",
        "replay",
        "current",
        169,
        proposal={"session_id": first["session_id"], "reason": "Check story 169"},
    )
    meta = con.handles[rid].gate  # started; wait for its run.json
    import time

    for _ in range(100):
        if (tmp_path / "runs" / rid / "run.json").exists():
            break
        time.sleep(0.05)
    md = con.state(rid)["metadata"]
    assert md["started_by"] == HUMAN and md["proposed_by"]["reason"] == "Check story 169"
    assert meta is not None


def test_without_a_key_the_console_falls_back_to_pattern_mode(tmp_path):
    con = _console(tmp_path, None)
    res = con.chat(None, "I would like to test user story 169")
    assert res["mode"] == "pattern" and res["cards"][0]["story"]["id"] == 169


def test_search_ranks_by_matched_words_and_finds_section_matches(tmp_path):
    con = _console(tmp_path, None)
    rows = con.search_requirements("advance exceeding available credit")
    ids = [r["requirement"] for r in rows]
    assert {"FR-S6", "AC-03", "NEG-26", "NEG-27"} <= set(ids[:6])  # none says "cash"
    assert all(rows[i]["matched"] for i in range(len(rows)))
    assert len(rows[0]["matched"]) >= len(rows[-1]["matched"])
    assert con.search_requirements("the and") == []


def test_a_reopened_conversation_keeps_its_context_after_a_restart(tmp_path):
    first = FakeClient(resp("end_turn", text("Story 169 is about cash advances.")))
    con = _console(tmp_path, first)
    sid = con.chat(None, "what is story 169?")["session_id"]
    later = FakeClient(resp("end_turn", text("Yes, the same story.")))
    restarted = _console(tmp_path, later)  # a new process: nothing in memory
    out = restarted.chat(sid, "and is that the one we discussed?")
    assert out["session_id"] == sid and out["text"] == "Yes, the same story."
    sent = later.calls[0]["messages"]
    assert [m["role"] for m in sent] == ["user", "assistant", "user"]
    assert sent[0]["content"] == "what is story 169?"
    assert sent[1]["content"] == "Story 169 is about cash advances."
    assert len(restarted.conversation(sid)["turns"]) == 2


def test_the_agent_says_what_it_is_doing(tmp_path):
    from stlc.agents.intake import tool_status

    client = FakeClient(
        resp("tool_use", use(1, "get_user_story", work_item_id=169)),
        resp("end_turn", text("Here it is.")),
    )
    seen: list[str] = []
    con = _console(tmp_path, client)
    con.chat(None, "show me story 169", seen.append)
    assert seen[0] == "Thinking"
    assert "Searching Azure DevOps for work item 169" in seen
    assert seen[-1] == "Putting the answer together"
    assert tool_status("get_test_manager_cases", {"ids": ["TC-1"], "query": None}) == (
        "Searching TestMu Test Manager for TC-1"
    )
    assert tool_status("search_requirements", {"query": "cash fee"}) == (
        "Searching the BRD for 'cash fee'"
    )
