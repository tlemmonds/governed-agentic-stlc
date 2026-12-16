"""Jira stories and open bugs (D25). All offline: a mock transport and synthetic payloads."""

from __future__ import annotations

import json

import httpx
import pytest

from stlc.cli import _unquote
from stlc.console.identity import DemoSso
from stlc.console.server import Console
from stlc.defects import analyse, defect_ref
from stlc.stories import tracker
from stlc.stories.ado import StoryError, StoryNotConfigured, StoryNotFound
from stlc.stories.jira import (
    JiraDefectSource,
    JiraStories,
    parse_request,
    severity,
    split_criteria,
)

TOKEN = "synthetic-token"
KNOWN = {"AC-02", "AC-03", "FR-S1", "FR-S6"}
FIELD_LIST = [
    {"id": "summary", "name": "Summary"},
    {"id": "customfield_7", "name": "Acceptance Criteria"},
]


@pytest.fixture(autouse=True)
def _jira(monkeypatch):
    monkeypatch.setenv("TRACKER", "jira")
    monkeypatch.setenv("JIRA_PROJECT", "EVER")


def issue(key="EVER-12", kind="Story", desc="", ac=None, **fields):
    return {
        "key": key,
        "fields": {
            "summary": "Cash advance",
            "issuetype": {"name": kind},
            "status": {"name": "To Do"},
            "labels": [],
            "assignee": {"displayName": "Pat Example"},
            **fields,
        },
        "renderedFields": {"description": desc, "customfield_7": ac},
    }


def jira(handler, fields=FIELD_LIST) -> JiraStories:
    def route(req: httpx.Request) -> httpx.Response:
        assert TOKEN not in str(req.url)
        assert req.headers["Authorization"].startswith("Basic ")
        if req.url.path == "/rest/api/3/field":
            return httpx.Response(200, json=fields)
        return handler(req)

    return JiraStories(
        "https://example.atlassian.net/",
        "ever",
        "qa@everdemo.example",
        TOKEN,
        transport=httpx.MockTransport(route),
    )


def ok(body):
    return lambda _req: httpx.Response(200, json=body)


@pytest.mark.parametrize(
    "text, want",
    [
        ("I would like to test EVER-12", "EVER-12"),
        ("ever-012 please", "EVER-12"),
        ("user story 12", "EVER-12"),
        ("#12", "EVER-12"),
        ("what covers AC-02?", None),
        ("look at TC-128051", None),
        ("OTHER-5", None),
    ],
)
def test_request_parsing(text, want):
    assert parse_request(text, "EVER") == want


def test_story_from_the_criteria_field_without_person_fields():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(
            200,
            json=issue(
                desc="<p>As a borrower, I want to draw, so that I have cash.</p>",
                ac="<ul><li>Draw cap (FR-S6)</li><li>Fee (AC-02, NEG-99)</li></ul>",
            ),
        )

    s = jira(handler).get(12, KNOWN)
    assert seen[0].url.path == "/rest/api/3/issue/EVER-12"
    asked = seen[0].url.params["fields"]
    assert "assignee" not in asked and "*" not in asked and "customfield_7" in asked
    assert (s.id, s.state, s.url) == (
        "EVER-12",
        "To Do",
        "https://example.atlassian.net/browse/EVER-12",
    )
    assert s.criteria_links == [["FR-S6"], ["AC-02"]] and s.unknown_ids == ["NEG-99"]
    assert s.layout.statement["as_a"] == "borrower"
    assert "Pat Example" not in s.model_dump_json()


def test_criteria_section_of_the_description_is_used_when_there_is_no_field():
    desc = (
        "<p>Intro</p><h2><a name='x'></a>Acceptance Criteria</h2><ul><li>One FR-S1</li></ul>"
        "<h2>Notes</h2><p>Later</p>"
    )
    s = jira(ok(issue(desc=desc)), fields=[]).get("EVER-12", KNOWN)
    assert s.acceptance_criteria == ["One FR-S1"] and s.requirements == ["FR-S1"]
    assert "Intro" in s.description and "Later" in s.description and "One" not in s.description
    assert split_criteria("<p>No section</p>") == ("<p>No section</p>", "")


def test_only_the_configured_project_is_read():
    calls = []
    j = jira(lambda r: calls.append(r) or httpx.Response(200, json=issue(key="OTHER-3")))
    with pytest.raises(StoryNotFound):
        j.get("OTHER-3")
    assert not calls
    with pytest.raises(StoryNotFound):  # moved out of the project: Jira follows the move
        j.get("EVER-3")


def test_refusals_are_explained():
    with pytest.raises(StoryError, match="JIRA_API_TOKEN"):
        jira(lambda r: httpx.Response(401)).get(1)
    with pytest.raises(StoryError, match="suspended"):
        jira(lambda r: httpx.Response(403, text="suspended-inactivity")).get(1)
    with pytest.raises(StoryNotFound, match="EVER-1 not found"):
        jira(lambda r: httpx.Response(404)).get(1)


@pytest.mark.parametrize(
    "name, want",
    [
        ("Highest", "1 - Highest"),
        ("Medium", "3 - Medium"),
        ("P1", "1 - P1"),
        ("2 - High", "2 - High"),
        ("Urgent-ish", "Urgent-ish"),
        (None, None),
    ],
)
def test_severity(name, want):
    assert severity(name) == want


STATUSES = [
    {
        "name": "Bug",
        "statuses": [
            {"name": "To Do", "statusCategory": {"key": "new"}},
            {"name": "Done", "statusCategory": {"key": "done"}},
        ],
    }
]


def test_open_bugs_are_paged_and_mapped_by_text_and_linked_story():
    link = {"outwardIssue": {"key": "EVER-12", "fields": {"issuetype": {"name": "Story"}}}}

    def handler(req):
        if req.url.path == "/rest/api/3/project/EVER/statuses":
            return httpx.Response(200, json=STATUSES)
        body = json.loads(req.content)
        assert "assignee" not in body["fields"]
        if body["jql"].startswith("key in"):
            return httpx.Response(200, json={"issues": [issue(ac="<ul><li>FR-S6</li></ul>")]})
        assert "statusCategory != Done" in body["jql"]
        if "nextPageToken" not in body:
            bug = issue("EVER-20", "Bug", "<p>Breaks FR-S1</p>", priority={"name": "High"})
            return httpx.Response(200, json={"issues": [bug], "nextPageToken": "n"})
        bugs = [
            issue("EVER-21", "Bug", issuelinks=[link], priority={"name": "Low"}),
            issue("EVER-22", "Bug", priority={"name": "Odd"}),
        ]
        return httpx.Response(200, json={"issues": bugs})

    snap = JiraDefectSource(jira(handler), links={}).snapshot(KNOWN)
    assert snap.status == "checked" and snap.open_states == ["To Do"]
    a, b, c = snap.defects
    assert (a.id, a.severity, a.requirements) == ("EVER-20", "2 - High", ["FR-S1"])
    assert (b.requirements, b.mapped_from) == (["FR-S6"], ["story EVER-12"])
    assert "Pat Example" not in snap.model_dump_json()
    an = analyse(snap, KNOWN, [])
    assert an.known["FR-S1"] == ["EVER-20"] and an.unmapped_blockers == ["EVER-22"]
    assert type(an).model_validate_json(an.model_dump_json()) == an
    assert (defect_ref("EVER-20"), defect_ref(11)) == ("EVER-20", "#11")


def test_a_project_that_cannot_be_seen_is_not_checked_never_empty():
    snap = JiraDefectSource(jira(lambda r: httpx.Response(404)), links={}).snapshot(KNOWN)
    assert snap.status == "not_checked" and "EVER" in snap.reason


def test_jira_is_the_default_and_never_falls_back_to_ado(monkeypatch):
    monkeypatch.delenv("TRACKER")
    for k in ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    for k in ("ADO_ORG_URL", "ADO_PROJECT", "ADO_PAT"):
        monkeypatch.setenv(k, "leftover")
    with pytest.raises(StoryNotConfigured, match="JIRA_API_TOKEN"):
        tracker.stories()
    snap = tracker.defects().snapshot(set())
    assert (snap.status, snap.source) == ("not_checked", "jira")
    monkeypatch.setenv("TRACKER", "jirra")
    with pytest.raises(StoryNotConfigured, match="TRACKER"):
        tracker.kind()


def test_console_shows_a_jira_story_and_records_it_on_a_proposal(tmp_path):
    def handler(req):
        if req.url.path.endswith("/statuses"):
            return httpx.Response(200, json=STATUSES)
        if req.url.path.endswith("/search/jql"):
            return httpx.Response(200, json={"issues": []})
        return httpx.Response(200, json=issue(ac="<ul><li>Cap</li></ul>"))

    links = {"EVER-12": {"criteria": {1: ["FR-S6"]}}}
    c = Console(
        tmp_path,
        stories=jira(handler),
        story_links=links,
        agent_enabled=False,
        identity=DemoSso("qa@everdemo.example"),
    )
    res = c.ask("I would like to test ever-12")
    assert res["tracker"]["label"] == "Jira" and res["story"]["id"] == "EVER-12"
    assert res["story"]["requirements"] == ["FR-S6"]
    assert (res["open_defects"]["status"], res["open_defects"]["source"]) == ("checked", "jira")
    args = {"bugs": "none", "spec_version": "current", "mode": "replay", "story_id": "12"}
    assert c.validate_proposal(args)["story_id"] == "EVER-12"


def test_env_values_may_be_quoted():
    assert _unquote('"Pat Example"') == "Pat Example" and _unquote("'x'") == "x"
    assert _unquote('a"b"') == 'a"b"' and _unquote('"') == '"'
