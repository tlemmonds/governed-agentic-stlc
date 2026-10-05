"""Azure DevOps user stories for the console: request parsing, the REST call (credentials in
the header, never the URL), field whitelisting (no person fields), HTML to text, BRD links.
All offline: the ADO API is a mock transport and the payload is synthetic."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from stlc.stories.ado import (
    AdoStories,
    StoryError,
    StoryNotConfigured,
    StoryNotFound,
    brd_ids,
    parse_request,
)

PAT = "synthetic-pat-0123456789"
WORK_ITEM = {
    "id": 169,
    "fields": {
        "System.Title": "Cash advance receipt shows the new balance (AC-02)",
        "System.WorkItemType": "User Story",
        "System.State": "Active",
        "System.AreaPath": "EverDemo\\Servicing",
        "System.IterationPath": "EverDemo\\Sprint 12",
        "System.AssignedTo": {"displayName": "Pat Example", "uniqueName": "pat@example.com"},
        "System.CreatedBy": {"displayName": "Sam Example", "uniqueName": "sam@example.com"},
        "System.Description": "<div>As a borrower I want the <b>receipt</b> to show my new "
        "balance.</div>",
        "Microsoft.VSTS.Common.AcceptanceCriteria": "<ul><li>Fee is 10% (FR-S5)</li>"
        "<li>Fee rounds half-up: neg-30</li><li>Matches AC-99</li></ul>",
        "System.Tags": "servicing; FR-S7",
    },
    "_links": {"html": {"href": "https://dev.azure.com/org/EverDemo/_workitems/edit/169"}},
}
KNOWN = {"AC-02", "FR-S5", "FR-S7", "NEG-30"}


def _source(handler) -> AdoStories:
    return AdoStories(
        "https://dev.azure.com/org", "EverDemo", PAT, transport=httpx.MockTransport(handler)
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I would like to test USER STORY 169", 169),
        ("test story #42", 42),
        ("US-77 please", 77),
        ("work item 12", 12),
        ("Can you test PBI 900?", 900),
        ("169", 169),
        ("hello there", None),
        ("test AC-02", None),
    ],
)
def test_parse_request(text, expected):
    assert parse_request(text) == expected


def test_brd_ids_are_normalized():
    assert brd_ids("ac-2, FR-S06, NEG-38, br-3, NFR-04, FR-O10, AC-02") == [
        "AC-02",
        "FR-S6",
        "NEG-38",
        "BR-03",
        "NFR-04",
        "FR-O10",
    ]


def test_fetches_a_story_with_the_pat_in_the_header_only():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=WORK_ITEM)

    story = _source(handler).get(169, KNOWN)
    req = seen[0]
    assert req.url.path == "/org/EverDemo/_apis/wit/workitems/169"
    assert req.url.params["api-version"] == "7.1"
    assert PAT not in str(req.url)
    assert req.headers["Authorization"] == "Basic " + base64.b64encode(f":{PAT}".encode()).decode()

    assert (story.id, story.type, story.state) == (169, "User Story", "Active")
    assert story.description == "As a borrower I want the receipt to show my new balance."
    assert story.acceptance_criteria == [
        "Fee is 10% (FR-S5)",
        "Fee rounds half-up: neg-30",
        "Matches AC-99",
    ]
    assert story.tags == ["servicing", "FR-S7"]
    assert story.requirements == ["AC-02", "FR-S5", "NEG-30", "FR-S7"]
    assert story.unknown_ids == ["AC-99"]
    assert story.url.endswith("/169")
    dumped = json.dumps(story.model_dump())
    assert "Example" not in dumped and "example.com" not in dumped  # no person fields


@pytest.mark.parametrize(
    ("status", "error"),
    [(404, StoryNotFound), (401, StoryError), (203, StoryError), (500, StoryError)],
)
def test_errors_are_explained_without_the_token(status, error):
    src = _source(lambda r: httpx.Response(status, text="nope"))
    with pytest.raises(error) as exc:
        src.get(1)
    assert PAT not in str(exc.value)


def test_not_configured_is_a_clear_error(monkeypatch):
    for k in ("ADO_ORG_URL", "ADO_PROJECT", "ADO_PAT"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(StoryNotConfigured, match="ADO_PAT"):
        AdoStories.from_env()


def test_story_links_file_adds_per_criterion_links(tmp_path):
    from stlc.stories.ado import Story
    from stlc.stories.links import LINKS_FILE, apply_links, load_links

    f = tmp_path / "story_links.yaml"
    f.write_text(
        "stories:\n  169:\n    criteria:\n      1: [AC-03, FR-S6]\n      2: [FR-S4, XX-9]\n",
        encoding="utf-8",
    )
    story = Story(
        id=169,
        acceptance_criteria=["min (AC-03)", "once"],
        criteria_links=[["AC-03"], []],
        requirements=["AC-03"],
        link_source=["story text"],
    )
    out = apply_links(story, {"AC-03", "FR-S6", "FR-S4"}, load_links(f))
    assert out.criteria_links == [["AC-03", "FR-S6"], ["FR-S4"]]
    assert out.requirements == ["AC-03", "FR-S6", "FR-S4"]
    assert out.unknown_ids == ["XX-9"] and out.link_source == ["story text", LINKS_FILE]
    other = Story(id=7, acceptance_criteria=["x"])
    assert apply_links(other, set(), load_links(f)).link_source == []


def test_repo_links_file_only_names_known_brd_ids():
    from stlc.brd import ingest
    from stlc.stories.links import load_links

    known = set(ingest("current").ids())
    for entry in load_links().values():
        for ids in entry["criteria"].values():
            assert set(ids) <= known


def test_layout_reads_statement_sections_and_labelled_criteria():
    from stlc.stories.ado import html_text, layout

    desc = (
        "As a borrower, I want to draw an advance so that I can pay a bill."
        "<h3>Coverage</h3><ul><li><b>Minimum ($10)</b> — TC-1 blocked below</li>"
        "<li>Fee model — newBalance = prior × 1.10</li></ul>"
    )
    crit = (
        "<ul><li><b>Ceiling</b> — over available credit is rejected. [Svc-A: x, Svc-B] </li>"
        "<li>No label here</li></ul>"
    )
    out = layout(desc, crit)
    assert out.statement == {
        "as_a": "borrower",
        "i_want": "draw an advance",
        "so_that": "I can pay a bill",
    }
    sec = out.sections[0]
    assert sec.heading == "Coverage"
    assert [(i.label, i.text) for i in sec.items] == [
        ("Minimum ($10)", "TC-1 blocked below"),
        ("Fee model", "newBalance = prior × 1.10"),
    ]
    assert [(c.label, c.text, c.refs) for c in out.criteria] == [
        ("Ceiling", "over available credit is rejected.", ["Svc-A: x", "Svc-B"]),
        ("", "No label here", []),
    ]
    assert "bill.\nCoverage" in html_text(desc)  # text running into a heading still breaks
    assert layout("<div>Just a note.</div>", None).overview == ["Just a note."]
