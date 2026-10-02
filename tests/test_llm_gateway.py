"""LLM gateway: replay fails closed, provenance is labelled, record writes fixtures."""

from __future__ import annotations

import json

import pytest
from pydantic import BaseModel

from stlc import llm_gateway
from stlc.audit import AuditLog
from stlc.llm_gateway import (
    LLMFixtureMissing,
    LLMSettings,
    call_llm,
    prompt_hash,
    write_hand_authored_fixture,
)


class Out(BaseModel):
    answer: str


@pytest.fixture
def settings(tmp_path):
    return LLMSettings(provider="replay", fixture_dir=tmp_path / "llm")


def test_missing_fixture_fails_closed(settings):
    with pytest.raises(LLMFixtureMissing):
        call_llm("t", "sys", "user", Out, settings)


def test_hand_authored_fixture_is_labelled_in_audit(settings, tmp_path):
    write_hand_authored_fixture(settings, "t", "sys", "user", Out, Out(answer="x"), "by hand")
    audit = AuditLog(tmp_path / "a.jsonl", "r")
    result, call = call_llm("t", "sys", "user", Out, settings, audit)
    assert result.answer == "x"
    assert call.model == "fixture:hand-authored"
    rec = audit.records()[-1]
    assert rec.event == "llm_call" and rec.model == "fixture:hand-authored"
    assert rec.prompt_hash == call.prompt_hash and rec.output_hash == call.output_hash
    assert "user" not in json.dumps(rec.detail)  # hashes only, no prompt content


def test_prompt_change_misses_the_fixture(settings):
    write_hand_authored_fixture(settings, "t", "sys", "user", Out, Out(answer="x"), "by hand")
    with pytest.raises(LLMFixtureMissing):
        call_llm("t", "sys", "user (changed)", Out, settings)


def test_prompt_hash_covers_schema():
    class Other(BaseModel):
        answer: int

    assert prompt_hash("t", "s", "u", Out) != prompt_hash("t", "s", "u", Other)


def test_record_mode_writes_a_recorded_fixture(settings, monkeypatch):
    monkeypatch.setattr(
        llm_gateway,
        "_call_anthropic",
        lambda s, sy, u, schema: (schema(answer="live"), "claude-opus-5-5", "req_1"),
    )
    rec_settings = settings.model_copy(update={"provider": "record"})
    _, call = call_llm("t", "sys", "user", Out, rec_settings)
    assert call.model == "claude-opus-5-5"
    replayed, rcall = call_llm("t", "sys", "user", Out, settings)
    assert replayed.answer == "live" and rcall.model == "fixture:recorded:claude-opus-5-5"


def test_default_model_is_opus():
    assert LLMSettings().model == "claude-opus-5-5"


def test_secrets_are_redacted_from_prompts(settings, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secretvalue-123456")
    seen = {}

    def fake(s, system, user, schema):
        seen["user"] = user
        return schema(answer="ok"), "m", None

    monkeypatch.setattr(llm_gateway, "_call_anthropic", fake)
    call_llm(
        "t",
        "sys",
        "key=sk-ant-secretvalue-123456",
        Out,
        settings.model_copy(update={"provider": "anthropic"}),
    )
    assert "secretvalue" not in seen["user"]
