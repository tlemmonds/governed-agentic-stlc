"""D31: accepted test changes become a draft pull request on the AUT repo. Only Kane files,
only after a named human asks, on a new branch, and never through the local clone's checkout.
Offline: a bare local repository stands in for GitHub and a stub for ``gh``."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from tests.test_aut_repo import _git, _write
from tests.test_console import Client, FakeStories, _console
from tests.test_test_changes import FakeTm, _change

from stlc import test_pr
from stlc.agents.test_author import FileDraft, TestDrafts
from stlc.agents.test_impact import TestImpact
from stlc.audit import verify
from stlc.llm_gateway import LLMCall
from stlc.stories.aut_repo import AutRepo
from stlc.test_changes import TestChangeLog

T = ".testmuai/tests/Servicing/Svc-CashAdv-Validate"
BODY = """---
mode: testing
tags: [servicing, cash-advance]
---

# {title}

Covers FR-S6.

## Step 1
1. Call POST {{{{everdemo_base_url}}}}/api/loans/L2001/cash-advance with {{"amount":"{amount}"}}.
2. Assert that {{{{q.status}}}} is {status}.
"""


def _out(repo: Path, *args: str) -> str:
    cmd = ["git", "-C", str(repo), *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def aut(tmp_path: Path, monkeypatch) -> Path:
    """A clone whose origin is a bare repository, with a fake ``gh`` first on PATH."""
    remote, r, bin_ = tmp_path / "remote.git", tmp_path / "aut", tmp_path / "bin"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _write(r, f"{T}/minimum_test.md", BODY.format(title="Minimum", amount="10", status=200))
    _write(r, f"{T}/rounding_test.md", BODY.format(title="Rounding", amount="10.05", status=200))
    _write(
        r, ".testmuai/case-map.json", f'{{"cases":[{{"file":"{T}/minimum_test.md","tc":"TC-7"}}]}}'
    )
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    _git(r, "remote", "add", "origin", str(remote))
    _git(r, "push", "-q", "origin", "main")
    bin_.mkdir()
    gh = bin_ / "gh"
    gh.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path}/gh.args\ncat > {tmp_path}/gh.body\n'
        "echo https://github.com/o/aut/pull/9\n"
    )
    gh.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\nname = t\nemail = t@example.test\n")
    import os

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setattr(test_pr, "_GITHUB", re.compile(f"({re.escape(str(remote))})"))
    monkeypatch.setenv("AUT_REPO_PULL_REQUESTS", "1")
    return r


class Stories(FakeStories):
    def get(self, ref, known):
        s = super().get(ref, known)
        return s.model_copy(
            update={
                "acceptance_criteria": ["The minimum advance goes from $10 to $25. One a day."],
                "tags": ["CashAdvance"],
            }
        )


def _setup(tmp_path, monkeypatch, aut, drafts):
    """A console whose proposal holds one new, one modified and one obsolete Kane test, and one
    change to a scenario that only GATE holds."""
    impact = TestImpact(
        summary="s",
        changes=[
            _change(title="Second advance the same day"),
            _change(title="Minimum", action="modify", target="TC-7"),
            _change(
                title="Rounding",
                action="obsolete",
                target="kane:Servicing/Svc-CashAdv-Validate/rounding",
            ),
            _change(title="Fee", action="modify", target="SC-008"),
        ],
    )

    def fake(result):
        def call(task, system, user, schema, settings, audit=None, brd_ids=None):
            out = result(user) if callable(result) else result
            meta = {"provider": "replay", "model": "fake", "prompt_hash": "p", "output_hash": "o"}
            return out, LLMCall(task=task, **meta)

        return call

    con = _console(
        tmp_path, stories=Stories(), test_manager=FakeTm(), aut_repo=AutRepo(aut, "main")
    )
    ids = {"TC-7", "SC-008", "kane:Servicing/Svc-CashAdv-Validate/rounding"}
    real = con._impact_input
    monkeypatch.setattr(con, "_impact_input", lambda s: (real(s)[0], ids, real(s)[2]))
    monkeypatch.setattr("stlc.test_changes.call_llm", fake(impact))
    monkeypatch.setattr(test_pr, "call_llm", fake(drafts))
    return con


def _drafts(minimum_amount="25", minimum_status=200, slug="second-advance"):
    def make(user):
        import json

        out = []
        for c in json.loads(user)["changes"]:
            new = c["action"] == "new"
            out.append(
                FileDraft(
                    change_id=c["id"],
                    suite="Servicing/Svc-CashAdv-Validate" if new else "",
                    slug=slug if new else "",
                    content=BODY.format(
                        title=c["title"],
                        amount="50" if new else minimum_amount,
                        status=400 if new else minimum_status,
                    ),
                    open_questions=["How does a test move to the next day?"] if new else [],
                )
            )
        return TestDrafts(files=out)

    return make


def _accept_all(c):
    code, r = c.post("/api/stories/169/test-changes", {})
    assert code == 200 and len(r["actions"]) == 4, r
    for a in r["actions"]:
        path = f"/api/stories/169/test-changes/{a['id']}/decide"
        assert c.post(path, {"decision": "accept"})[0] == 200


def test_accepted_changes_become_a_draft_pull_request(tmp_path, monkeypatch, aut):
    con = _setup(tmp_path, monkeypatch, aut, _drafts())
    (aut / "unsaved.txt").write_text("someone's work in progress")
    before = (_out(aut, "for-each-ref"), _out(aut, "status", "--porcelain"))
    c = Client(con)
    try:
        code, err = c.post("/api/stories/169/test-files", {})
        assert code == 400 and "accept" in err["error"]
        _accept_all(c)
        code, st = c.post("/api/stories/169/test-files", {})
        assert code == 200, st
        d = st["draft"]
        assert [(f["status"], f["path"].split("/")[-1]) for f in d["files"]] == [
            ("added", "second-advance_test.md"),
            ("modified", "minimum_test.md"),  # found through the case map
            ("deleted", "rounding_test.md"),
        ]
        assert [a["target"] for a in d["follow_up"]] == ["SC-008"]
        assert not any(f["check_values"] for f in d["files"])
        assert not (tmp_path / "gh.args").exists()  # drafting sends nothing

        code, _ = c.post("/api/stories/169/pull-request", {"draft_id": "stale"})
        assert code == 409
        code, st = c.post("/api/stories/169/pull-request", {"draft_id": d["draft_id"]})
        assert code == 200, st
        assert st["opened"]["url"].endswith("/pull/9")
        assert st["opened"]["actor"] == "human:web.tester@everdemo.example"
        code, err = c.post("/api/stories/169/pull-request", {"draft_id": d["draft_id"]})
        assert code == 409 and "already opened" in err["error"]
    finally:
        c.close()

    remote = tmp_path / "remote.git"
    branch = st["opened"]["branch"]
    changed = _out(remote, "diff", "--no-renames", "--name-status", "main", branch).splitlines()
    assert sorted(x.split("\t")[0] for x in changed) == ["A", "D", "M"]
    assert _out(remote, "rev-parse", "main") == _out(aut, "rev-parse", "main")  # base not moved
    assert before == (_out(aut, "for-each-ref"), _out(aut, "status", "--porcelain"))
    args = (tmp_path / "gh.args").read_text().split("\n")
    assert "--draft" in args and "merge" not in args
    text = (tmp_path / "gh.body").read_text()
    assert "Don't merge this before the feature" in text and "SC-008" in text
    assert "How does a test move to the next day?" in text
    assert verify(TestChangeLog(con.test_changes_root, 169).path).ok


def test_a_value_from_nowhere_needs_a_person(tmp_path, monkeypatch, aut):
    con = _setup(tmp_path, monkeypatch, aut, _drafts(minimum_status=777))
    c = Client(con)
    try:
        _accept_all(c)
        _, st = c.post("/api/stories/169/test-files", {})
        d = st["draft"]
        assert "777" in d["files"][1]["check_values"][0]
        code, err = c.post("/api/stories/169/pull-request", {"draft_id": d["draft_id"]})
        assert code == 400 and "confirm" in err["error"]
        ok = {"draft_id": d["draft_id"], "values_checked": True}
        assert c.post("/api/stories/169/pull-request", ok)[0] == 200
    finally:
        c.close()


def test_a_file_that_changed_on_the_base_branch_is_not_overwritten(tmp_path, monkeypatch, aut):
    con = _setup(tmp_path, monkeypatch, aut, _drafts())
    c = Client(con)
    try:
        _accept_all(c)
        _, st = c.post("/api/stories/169/test-files", {})
        other = tmp_path / "other"
        remote = str(tmp_path / "remote.git")
        subprocess.run(["git", "clone", "-q", "-b", "main", remote, str(other)], check=True)
        _write(other, f"{T}/minimum_test.md", "changed by someone else\n")
        _git(other, "commit", "-qam", "other")
        _git(other, "push", "-q", "origin", "main")
        code, err = c.post("/api/stories/169/pull-request", {"draft_id": st["draft"]["draft_id"]})
        assert code == 502 and "draft the files again" in err["error"]
        assert not (tmp_path / "gh.args").exists()
    finally:
        c.close()


@pytest.mark.parametrize("slug", ["../../x", "Bad Slug", "minimum"])
def test_a_draft_cannot_choose_an_unsafe_or_taken_path(tmp_path, monkeypatch, aut, slug):
    con = _setup(tmp_path, monkeypatch, aut, _drafts(slug=slug))
    c = Client(con)
    try:
        _accept_all(c)
        assert c.post("/api/stories/169/test-files", {})[0] == 502
    finally:
        c.close()


def test_off_by_default(tmp_path, monkeypatch, aut):
    monkeypatch.delenv("AUT_REPO_PULL_REQUESTS")
    con = _setup(tmp_path, monkeypatch, aut, _drafts())
    c = Client(con)
    try:
        _, r = c.post("/api/stories/169/test-changes", {})
        assert r["pull_request"] is None
        assert c.post("/api/stories/169/test-files", {})[0] == 403
        assert c.post("/api/stories/169/pull-request", {"draft_id": "x"})[0] == 403
    finally:
        c.close()


def test_values_may_come_from_the_story_the_old_file_or_the_fee_rule():
    story = "The minimum goes from $10 to $25."
    old = "Verify the balance is $9,500.00."
    new = "\n".join(
        [
            "3. Enter '25.00' into the Amount field.",
            "Verify the fee is $2.50.",
            "Verify the new balance is $9,527.50.",
            "Verify $24.99 is refused under NEG-30 for L2001.",
            "Enter 60.",
            "Verify available credit is $2,445.00.",  # 2,500 less two draws of 27.50
            "Verify the limit reads $61.",
        ]
    )
    odd = test_pr.unsupported_values(new, old, story, "Assert that credit is 2500.")
    assert len(odd) == 1 and odd[0].startswith("61 in:")
