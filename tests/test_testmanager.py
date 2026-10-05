"""TestMu AI Test Manager for the console: read-only lookups of the TC-##### cases a story
cites, credentials in the header only, person fields dropped, failures never fatal. Offline:
the Test Manager API is a mock transport and every payload is synthetic."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from stlc.stories.ado import Story
from stlc.stories.testmanager import TestManager, TestManagerError, TestManagerNotConfigured, tc_ids

USER, KEY = "synthetic-user", "synthetic-key-0123456789"
P1 = "01PROJECTEVERDEMOLENDING00"


def _row(n: int, title: str, key: str, **kw) -> dict:
    return {
        "project_id": P1,
        "test_case_id": key,
        "internal_id": f"TC-{n}",
        "title": title,
        "status": kw.get("status", "Live"),
        "automation_status": "Automated",
        "priority": "Medium",
        "type": "Functional",
        "path": [],
        "created_by": 4242,  # person fields: must never reach the console
        "updated_by": 4242,
        "session_started_by": "someone@example.com",
        "tags": kw.get("tags", []),
    }


PAGES = {
    1: [_row(101, "Reject cash advance below minimum", "K101", tags=[{"name": "cash-advance"}])],
    2: [_row(102, "Make a payment", "K102", status="Unverified")],
}


def _handler(seen: list):
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path == "/api/v1/projects":
            assert request.url.params["filter[name]"] == "EverDemo Lending"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"project_id": "P-OTHER", "name": "EverDemo"},
                        {"project_id": P1, "name": "EverDemo Lending"},
                    ]
                },
            )
        if path == f"/api/v1/projects/{P1}/test-cases":
            page = int(request.url.params["page"])
            return httpx.Response(
                200,
                json={"data": PAGES[page], "pagination": {"last_page": 2, "current_page": page}},
            )
        if path == "/api/v2/test-cases/K101":
            detail = {
                **PAGES[1][0],
                "description": "<p>Request <b>$9.99</b>; expect a rejection.</p>",
                "preconditions": "Reset loan L2003 first.",
                "path": [{"id": "F1", "name": "Servicing"}],
            }
            return httpx.Response(200, json={"data": detail})
        return httpx.Response(404)

    return handle


def _tm(seen: list | None = None) -> TestManager:
    seen = [] if seen is None else seen
    return TestManager(USER, KEY, transport=httpx.MockTransport(_handler(seen)))


def test_tc_ids_are_normalized_in_order():
    assert tc_ids("tc-0101 then TC-102, again TC-101 and TC-x") == ["TC-101", "TC-102"]


def test_finds_cited_cases_with_details_and_credentials_only_in_the_header():
    seen: list[httpx.Request] = []
    tm = _tm(seen)
    found, missing = tm.find(["TC-101", "TC-999"])
    assert missing == ["TC-999"]
    (c,) = found
    assert (c.id, c.title, c.status, c.folder, c.tags) == (
        "TC-101",
        "Reject cash advance below minimum",
        "Live",
        "Servicing",
        ["cash-advance"],
    )
    assert c.description == "Request $9.99; expect a rejection."
    assert c.preconditions == "Reset loan L2003 first."
    assert c.url == f"https://test-manager.lambdatest.com/projects/{P1}/test-cases/K101"
    dumped = json.dumps(c.model_dump())
    assert "4242" not in dumped and "example.com" not in dumped  # no person fields
    token = base64.b64encode(f"{USER}:{KEY}".encode()).decode()
    for r in seen:
        assert KEY not in str(r.url) and r.headers["Authorization"] == f"Basic {token}"
    assert {r.url.params.get("page") for r in seen if "test-cases" in r.url.path} >= {"1", "2"}


def test_list_is_cached_and_search_ranks_by_title_and_tags():
    seen: list = []
    tm = _tm(seen)
    tm.cases()
    tm.cases()
    assert sum(r.url.path.endswith("/test-cases") for r in seen) == 2  # two pages, once
    assert [c.id for c in tm.search("cash advance")] == ["TC-101"]
    assert tm.search("zzz") == []


@pytest.mark.parametrize("status", [401, 403, 500])
def test_errors_never_echo_the_key(status):
    tm = TestManager(USER, KEY, transport=httpx.MockTransport(lambda r: httpx.Response(status)))
    with pytest.raises(TestManagerError) as exc:
        tm.cases()
    assert KEY not in str(exc.value)


def test_not_configured_is_a_clear_error(monkeypatch):
    for k in ("LT_USERNAME", "LT_ACCESS_KEY"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(TestManagerNotConfigured, match="LT_ACCESS_KEY"):
        TestManager.from_env()


class _Stories:
    def get(self, wid, known_ids=None):
        return Story(id=169, title="Cash advance", description="Coverage: TC-101, TC-999")


def _console(tmp_path, tm):
    from stlc.console.identity import DemoSso
    from stlc.console.server import Console

    return Console(
        tmp_path / "runs",
        stories=_Stories(),
        story_links={},
        agent_enabled=False,
        identity=DemoSso("qa.engineer@everdemo.example"),
        test_manager=tm,
    )


def test_story_card_shows_the_cited_test_manager_cases(tmp_path):
    res = _console(tmp_path, _tm()).ask_story(169)
    tm = res["test_manager"]
    assert tm["available"] and tm["project"] == "EverDemo Lending"
    assert [c["id"] for c in tm["cases"]] == ["TC-101"] and tm["missing"] == ["TC-999"]


def test_test_manager_failure_never_hides_the_story(tmp_path):
    broken = TestManager(USER, KEY, transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    res = _console(tmp_path, broken).ask_story(169)
    assert res["story"]["id"] == 169
    assert res["test_manager"]["available"] is False and "refused" in res["test_manager"]["error"]


def test_agent_tool_reads_and_searches(tmp_path):
    con = _console(tmp_path, _tm())
    out = con.test_manager_lookup(["tc-101"], "payment")
    assert [c["id"] for c in out["cases"]] == ["TC-101"] and out["not_found"] == []
    assert [c["id"] for c in out["search"]] == ["TC-102"]
