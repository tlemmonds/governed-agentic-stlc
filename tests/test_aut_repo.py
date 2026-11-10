"""D26: the AUT repo's own Kane tests, read-only at one commit and matched to a story by
criterion citation, BRD ID or topic tags. Uncommitted files and the bug-injection tree are
never read."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from stlc.stories.aut_repo import AutRepo, AutRepoNotConfigured, match, topics

KANE = """---
mode: testing
tags: [{tags}]
---

# {title}

## Step 1
{body}
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        check=True,
        capture_output=True,
    )


def _write(repo: Path, rel: str, text: str) -> None:
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "aut"
    r.mkdir()
    _git(r, "init", "-q")
    t = ".testmuai/tests"
    _write(
        r,
        f"{t}/Servicing/Svc-CashAdv-Validate/reject-cash-advance-request-below_test.md",
        KANE.format(
            tags="servicing, cash-advance, negative",
            title="Reject below minimum",
            body="Enter 9.99 and check the error.",
        ),
    )
    _write(
        r,
        f"{t}/Svc-Negative-CashAdvance/neg-26-ceiling-applies-to-the-draw_test.md",
        KANE.format(tags="servicing", title="NEG-26 ceiling on the draw", body="See FR-S6."),
    )
    _write(
        r,
        f"{t}/Servicing/Svc-Pay/pay-on-time_test.md",
        KANE.format(
            tags="servicing, cash-advance, regression",
            title="Some other test",
            body="Nothing linked.",
        ),
    )
    _write(
        r,
        f"{t}/Origination/apply_test.md",
        KANE.format(tags="origination", title="Apply", body="AC-99 is not a BRD id."),
    )
    _write(
        r,
        "exports/playwright/reject-cash-advance-request-below/test.py",
        'testmu.configure(\n    name="Reject below minimum",\n    tc_id="TC-48186",\n)\n',
    )
    _write(r, "bugs/ui-bugs.spec.js", "// bug injection specs: never read\n")
    _write(r, "test/bugs.inject.test.js", "test('bug preset demo-red flips the fee', () => {});\n")
    _write(
        r,
        "test/routes.contract.test.js",
        (
            "import test from 'node:test';\n"
            "test('GET /health', async () => {});\n"
            "test('cash-advance ceiling applies to the draw (FR-S6 amended)', async () => {\n"
            "  // NEG-26 too\n"
            "});\n"
        ),
    )
    _write(
        r,
        "test/amortization.test.js",
        (
            'test("cash advance fee rounds to cents", () => {});\n'
            "test('schedule ends at zero', () => {});\n"
        ),
    )
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "tests")
    _write(
        r,
        f"{t}/Servicing/uncommitted_test.md",
        KANE.format(tags="servicing, cash-advance", title="Not committed", body=""),
    )
    return r


BRD = {"AC-03", "FR-S6", "NEG-26", "NEG-27", "AC-02"}


def test_reads_committed_kane_tests_and_links_their_test_manager_case(repo):
    commit, tests = AutRepo(repo).tests(BRD)
    assert len(commit) == 40
    by = {t.slug: t for t in tests if t.kind == "kane"}
    assert set(by) == {
        "reject-cash-advance-request-below",
        "neg-26-ceiling-applies-to-the-draw",
        "pay-on-time",
        "apply",
    }  # the uncommitted file is not read
    below = by["reject-cash-advance-request-below"]
    assert below.id == "kane:Servicing/Svc-CashAdv-Validate/reject-cash-advance-request-below"
    assert below.tc_id == "TC-48186" and below.export.endswith("/test.py")
    assert below.tags == ["servicing", "cash-advance", "negative"]
    assert by["neg-26-ceiling-applies-to-the-draw"].requirements == ["FR-S6", "NEG-26"]
    assert by["apply"].requirements == []  # AC-99 is not in the BRD
    assert all("bugs" not in t.path for t in tests)  # neither bugs/ nor test/bugs.*


def test_unit_and_contract_tests_are_one_row_per_test_case(repo):
    _, tests = AutRepo(repo).tests(BRD)
    node = {t.id: t for t in tests if t.kind != "kane"}
    assert set(node) == {
        "node:routes.contract#get-health",
        "node:routes.contract#cash-advance-ceiling-applies-to-the-draw-fr-s6-amended",
        "node:amortization#cash-advance-fee-rounds-to-cents",
        "node:amortization#schedule-ends-at-zero",
    }
    ceiling = node["node:routes.contract#cash-advance-ceiling-applies-to-the-draw-fr-s6-amended"]
    assert ceiling.kind == "contract" and ceiling.line == 3
    assert ceiling.requirements == ["FR-S6", "NEG-26"]  # from its name and its body
    assert node["node:amortization#schedule-ends-at-zero"].kind == "unit"


def test_matches_a_story_by_citation_then_requirement_then_area(repo):
    _, tests = AutRepo(repo).tests(BRD)
    rows = match(
        tests,
        ["AC-03", "FR-S6", "NEG-26"],
        ["CashAdvance", "Servicing", "EverDemo"],
        [["Svc-CashAdv-Validate: reject-below"], []],
    )
    got = [(r["slug"], r["kind"], r["match"], r["criteria"]) for r in rows]
    assert got == [
        ("reject-cash-advance-request-below", "kane", "cited", [1]),
        ("neg-26-ceiling-applies-to-the-draw", "kane", "requirement", []),
        ("pay-on-time", "kane", "area", []),
        ("cash-advance-ceiling-applies-to-the-draw-fr-s6-amended", "contract", "requirement", []),
        ("cash-advance-fee-rounds-to-cents", "unit", "area", []),
    ]
    assert rows[2]["shared_topics"] == ["cash-advance", "servicing"]
    assert rows[4]["shared_topics"] == ["cash-advance"]  # named in the test, no tags


def test_topics_normalise_tag_styles():
    assert topics(["CashAdvance", "cash-advance", "EverDemo", "regression"]) == {"cash-advance"}


def test_not_configured_is_a_clear_refusal(tmp_path, monkeypatch):
    monkeypatch.delenv("AUT_REPO_PATH", raising=False)
    with pytest.raises(AutRepoNotConfigured, match="AUT_REPO_PATH"):
        AutRepo.from_env()
    with pytest.raises(AutRepoNotConfigured, match="not a git repository"):
        AutRepo(tmp_path)


def test_story_card_and_proposal_input_carry_the_repo_tests(repo, tmp_path):
    from tests.test_console import _console
    from tests.test_test_changes import FakeTm

    from stlc.test_changes import _TEST_ID

    tm = FakeTm()
    tm._cases[0].id = "TC-48186"  # the Test Manager copy of the repo test
    con = _console(tmp_path, test_manager=tm, aut_repo=AutRepo(repo))
    card = con.ask_story(169)["aut_repo_tests"]
    assert card["available"] and card["repo"] == "aut" and card["total"] == 8
    inp, ids, _ = con._impact_input(169)
    assert inp["aut_repo"]["commit"] == card["commit"]
    kane_ids = {t["id"] for t in inp["aut_repo"]["tests"]}
    assert kane_ids <= ids and all(_TEST_ID.match(i) for i in kane_ids)
    # the Test Manager case synced from a repo test is listed once, as the repo test
    tm_ids = {t["id"] for t in inp["test_manager_cases"]}
    if "kane:Servicing/Svc-CashAdv-Validate/reject-cash-advance-request-below" in kane_ids:
        assert "TC-48186" not in tm_ids
