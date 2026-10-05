"""Test cases from TestMu AI Test Manager (formerly LambdaTest), for the console. Read-only.

Stories in Azure DevOps cite Test Manager cases by their display ID (``TC-48186``). This client
looks them up in one project (``TM_PROJECT``, default "EverDemo Lending") over the Test Manager
REST API, with the TestMu credentials the live tier already uses (``LT_USERNAME`` /
``LT_ACCESS_KEY``) in a Basic auth header, never in a URL. Only test-case fields are kept;
person fields (created by, updated by, who started a session) are dropped (non-negotiable 1).
Nothing here writes to Test Manager, and nothing it returns decides a verdict: these are the
team's manual/Kane test cases, shown next to the pipeline's own scenarios.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any

import httpx
from pydantic import BaseModel, Field

from stlc.stories.ado import html_text

API = {
    "us": "https://test-manager-api.lambdatest.com",
    "eu": "https://eu-test-manager-api.lambdatest.com",
}
APP_URL = "https://test-manager.lambdatest.com"
DEFAULT_PROJECT = "EverDemo Lending"
_TC_ID = re.compile(r"\bTC-(\d{1,9})\b", re.I)
_MAX_PAGES = 50


class TestManagerError(RuntimeError):
    __test__ = False


class TestManagerNotConfigured(TestManagerError):
    pass


class TmCase(BaseModel):
    id: str  # display ID, e.g. TC-48186
    key: str  # Test Manager's own test_case_id
    title: str = ""
    status: str = ""  # Live, Ready, Unverified, ...
    automation_status: str = ""
    priority: str = ""
    type: str = ""
    folder: str = ""
    tags: list[str] = Field(default_factory=list)
    description: str = ""  # details only
    preconditions: str = ""  # details only
    url: str | None = None


def tc_ids(text: str) -> list[str]:
    """Test Manager display IDs mentioned in ``text``, normalized, in order of first mention."""
    out: list[str] = []
    for m in _TC_ID.finditer(text or ""):
        tid = f"TC-{int(m.group(1))}"
        if tid not in out:
            out.append(tid)
    return out


class TestManager:
    """Read one Test Manager project's test cases (list cached for ``ttl_s`` seconds)."""

    __test__ = False  # not a pytest class

    def __init__(
        self,
        username: str,
        access_key: str,
        project: str = DEFAULT_PROJECT,
        region: str = "us",
        transport: httpx.BaseTransport | None = None,
        timeout: float = 20.0,
        ttl_s: float = 300.0,
    ):
        if not (username and access_key):
            raise TestManagerNotConfigured(
                "TestMu Test Manager is not configured: set LT_USERNAME and LT_ACCESS_KEY"
            )
        if region not in API:
            raise TestManagerNotConfigured(f"TM_REGION must be one of {sorted(API)}")
        self.project = project
        self.ttl_s = ttl_s
        self.client = httpx.Client(
            base_url=API[region],
            auth=(username, access_key),
            headers={"Accept": "application/json"},
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
        )
        self._project_id: str | None = None
        self._cases: tuple[float, list[TmCase]] | None = None
        self._details: dict[str, TmCase] = {}

    @classmethod
    def from_env(cls, **kw) -> TestManager:
        return cls(
            os.environ.get("LT_USERNAME", "").strip(),
            os.environ.get("LT_ACCESS_KEY", "").strip(),
            os.environ.get("TM_PROJECT", "").strip() or DEFAULT_PROJECT,
            os.environ.get("TM_REGION", "").strip() or "us",
            **kw,
        )

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            r = self.client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise TestManagerError(f"Test Manager unreachable: {type(exc).__name__}") from exc
        if r.status_code in (301, 302, 401, 403):
            raise TestManagerError(
                f"Test Manager refused the request (HTTP {r.status_code}): check LT_USERNAME "
                "and LT_ACCESS_KEY"
            )
        if r.status_code == 404:
            raise TestManagerError(f"Test Manager: not found ({path})")
        if r.status_code != 200:
            raise TestManagerError(f"Test Manager returned HTTP {r.status_code}")
        return r.json()

    def project_id(self) -> str:
        if self._project_id is None:
            rows = self._get("/api/v1/projects", {"filter[name]": self.project}).get("data") or []
            exact = [p for p in rows if p.get("name") == self.project]
            if not exact:
                raise TestManagerError(f"no Test Manager project named {self.project!r}")
            self._project_id = str(exact[0]["project_id"])
        return self._project_id

    def _case(self, raw: dict[str, Any], detail: bool = False) -> TmCase:
        pid = raw.get("project_id") or self.project_id()
        path = raw.get("path") or []
        return TmCase(
            id=str(raw.get("internal_id") or ""),
            key=str(raw.get("test_case_id") or ""),
            title=str(raw.get("title") or ""),
            status=str(raw.get("status") or ""),
            automation_status=str(raw.get("automation_status") or ""),
            priority=str(raw.get("priority") or ""),
            type=str(raw.get("type") or ""),
            folder=" / ".join(str(p.get("name", "")) for p in path if isinstance(p, dict)),
            tags=[str(t.get("name")) for t in raw.get("tags") or [] if isinstance(t, dict)],
            description=html_text(raw.get("description")) if detail else "",
            preconditions=html_text(raw.get("preconditions")) if detail else "",
            url=f"{APP_URL}/projects/{pid}/test-cases/{raw.get('test_case_id')}",
        )

    def cases(self) -> list[TmCase]:
        """Every test case in the project (summaries), newest first as the API returns them."""
        if self._cases and time.monotonic() - self._cases[0] < self.ttl_s:
            return self._cases[1]
        pid, out = self.project_id(), []
        for page in range(1, _MAX_PAGES + 1):
            body = self._get(f"/api/v1/projects/{pid}/test-cases", {"page": page, "per_page": 100})
            out += [self._case(r) for r in body.get("data") or [] if r.get("internal_id")]
            if page >= int((body.get("pagination") or {}).get("last_page") or 0):
                break
        self._cases = (time.monotonic(), out)
        return out

    def detail(self, case: TmCase) -> TmCase:
        if case.key not in self._details:
            raw = self._get(f"/api/v2/test-cases/{case.key}").get("data") or {}
            self._details[case.key] = self._case(raw, detail=True)
        return self._details[case.key]

    def find(self, ids: list[str], detail: bool = True) -> tuple[list[TmCase], list[str]]:
        """The named cases (with descriptions when ``detail``) and the IDs not in the project."""
        by_id = {c.id.upper(): c for c in self.cases()}
        found, missing = [], []
        for tid in ids:
            c = by_id.get(tid.upper())
            if c is None:
                missing.append(tid)
            else:
                found.append(self.detail(c) if detail else c)
        return found, missing

    def search(self, query: str, limit: int = 20) -> list[TmCase]:
        """Cases whose title or tags contain any of the query's words, most matches first."""
        words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2]
        scored = []
        for c in self.cases():
            hay = " ".join([c.title, *c.tags]).lower()
            n = sum(w in hay for w in words)
            if n:
                scored.append((-n, c.id, c))
        return [c for *_, c in sorted(scored)[:limit]]

    def close(self) -> None:
        self.client.close()
