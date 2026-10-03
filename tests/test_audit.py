"""Hash-chained run log: integrity, tamper detection, redaction, typed events."""

from __future__ import annotations

import json

import pytest

from stlc.audit import AuditLog, verify
from stlc.redact import MASK, redact_text


@pytest.fixture
def log(tmp_path):
    a = AuditLog(tmp_path / "audit.jsonl", "run-test")
    a.append("runner", "system", event="run_started")
    a.append("ingest_brd", "system", event="node_started")
    a.append("ingest_brd", "system", event="node_finished", output_hash="ab" * 32)
    a.append("hitl_1", "human:Ada", event="hitl_resolved", human_decision={"answer": "reject"})
    return a


def test_chain_verifies(log):
    result = verify(log.path)
    assert result.ok and result.records == 4


def test_reopening_continues_the_chain(log):
    AuditLog(log.path, "run-test").append("runner", "system", event="run_finished")
    assert verify(log.path).ok
    assert [r.seq for r in log.records()] == [0, 1, 2, 3, 4]


def test_edited_record_is_detected(log):
    lines = log.path.read_text("utf-8").splitlines()
    rec = json.loads(lines[3])
    rec["human_decision"]["answer"] = "accept"
    lines[3] = json.dumps(rec)
    log.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = verify(log.path)
    assert not result.ok and any("hash mismatch" in e for e in result.errors)


def test_deleted_record_is_detected(log):
    lines = log.path.read_text("utf-8").splitlines()
    del lines[1]
    log.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert not verify(log.path).ok


def test_events_are_typed(tmp_path):
    a = AuditLog(tmp_path / "a.jsonl", "r")
    with pytest.raises(ValueError):
        a.append("x", "system", event="made_up_event")


def test_secret_env_values_are_redacted(tmp_path, monkeypatch):
    monkeypatch.setenv("LT_ACCESS_KEY", "SUPERSECRETKEY123")
    a = AuditLog(tmp_path / "a.jsonl", "r")
    a.append(
        "execute",
        "system",
        event="tool_call",
        tool_calls=[{"cmd": "hyperexecute --user u --key SUPERSECRETKEY123"}],
    )
    text = (tmp_path / "a.jsonl").read_text("utf-8")
    assert "SUPERSECRETKEY123" not in text and MASK in text
    assert verify(tmp_path / "a.jsonl").ok


@pytest.mark.parametrize(
    "raw",
    [
        "kane-cli run --access-key abcd1234efgh",
        "https://mcp.lambdatest.com/sse?accessKey=abcd1234efgh&x=1",
        "Authorization: Bearer abcd1234efgh",
        "key sk-ant-api03-abcdefghijklmnop",
        "https://user:abcd1234efgh@hub.lambdatest.com/wd/hub",
    ],
)
def test_credential_patterns_are_redacted(raw):
    assert "abcd1234efgh" not in redact_text(raw) and "sk-ant-api03-abcdefgh" not in redact_text(
        raw
    )


def test_share_links_are_redacted():
    from stlc.redact import redact_text

    url = "https://test-manager.lambdatest.com/x/dashboard/share/US_9MFOH962GWOZVBB5P435?type=s"
    assert "US_9MFOH962" not in redact_text(url) and "/share/" in redact_text(url)
