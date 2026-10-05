"""User stories from Azure DevOps, for the console's "What would you like to test today?".

Read-only. The work item is fetched over the ADO REST API (7.1) with a personal access token
from the environment (``ADO_ORG_URL``, ``ADO_PROJECT``, ``ADO_PAT``), sent as a Basic auth
header, never in a URL. Only story fields are kept (title, type, state, description,
acceptance criteria, tags, area/iteration, link); person fields (assigned to, created by, ...)
are dropped (non-negotiable 1), and HTML is reduced to plain text. Nothing here calls an LLM:
the request is parsed by pattern and requirements are linked by the BRD IDs a story mentions.
"""

from __future__ import annotations

import base64
import os
import re
from typing import Any

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

API_VERSION = "7.1"
STORY_FIELDS = {
    "System.Title": "title",
    "System.WorkItemType": "type",
    "System.State": "state",
    "System.AreaPath": "area",
    "System.IterationPath": "iteration",
}
_REQUEST = re.compile(
    r"\b(?:user\s*stor(?:y|ies)|stor(?:y|ies)|work\s*items?|pbi|us|wi|bug|feature|task)"
    r"\s*(?:number|no\.?|id)?\s*[:#-]?\s*(\d{1,9})\b",
    re.I,
)
_BARE = re.compile(r"^\s*#?(\d{1,9})\s*$")
_BRD_ID = re.compile(r"\b(?:(BR|NFR|AC|NEG)-?(\d{1,2})|(FR-[OSAC])-?(\d{1,2}))\b", re.I)


class StoryError(RuntimeError):
    pass


class StoryNotConfigured(StoryError):
    pass


class StoryNotFound(StoryError):
    pass


class Story(BaseModel):
    id: int
    type: str = ""
    title: str = ""
    state: str = ""
    area: str = ""
    iteration: str = ""
    description: str = ""
    acceptance_criteria: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    url: str | None = None
    requirements: list[str] = Field(default_factory=list)  # BRD IDs the story mentions
    unknown_ids: list[str] = Field(default_factory=list)  # BRD-shaped IDs not in the BRD
    criteria_links: list[list[str]] = Field(default_factory=list)  # BRD IDs per criterion
    link_source: list[str] = Field(default_factory=list)  # "story text", "config/story_links.yaml"


def parse_request(text: str) -> int | None:
    """The work-item number in "I would like to test USER STORY 169" (or "#169", "169")."""
    m = _REQUEST.search(text or "") or _BARE.match(text or "")
    return int(m.group(1)) if m else None


_BLOCKS = ["p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table"]


def html_text(html: str | None) -> str:
    """Plain text: line breaks at block elements and <br>, inline markup flattened."""
    soup = BeautifulSoup(html or "", "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(_BLOCKS):
        tag.insert_after("\n")
    lines = [re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in soup.get_text().splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _criteria(html: str | None) -> list[str]:
    soup = BeautifulSoup(html or "", "html.parser")
    items = [li.get_text(" ").strip() for li in soup.find_all("li")]
    if not items:
        items = [ln.strip() for ln in soup.get_text("\n").splitlines()]
    return [re.sub(r"\s+", " ", i) for i in items if i.strip()]


def brd_ids(text: str) -> list[str]:
    """BRD-style requirement IDs mentioned in ``text``, normalized (``ac-2`` -> ``AC-02``,
    ``FR-S06`` -> ``FR-S6``), in order of first mention."""
    out: list[str] = []
    for m in _BRD_ID.finditer(text):
        if m.group(1):
            rid = f"{m.group(1).upper()}-{int(m.group(2)):02d}"
        else:
            rid = f"{m.group(3).upper()}{int(m.group(4))}"
        if rid not in out:
            out.append(rid)
    return out


def to_story(item: dict[str, Any], known_ids: set[str] | None = None) -> Story:
    f = item.get("fields") or {}
    s = Story(id=int(item["id"]), **{v: str(f.get(k) or "") for k, v in STORY_FIELDS.items()})
    s.description = html_text(f.get("System.Description"))
    s.acceptance_criteria = _criteria(f.get("Microsoft.VSTS.Common.AcceptanceCriteria"))
    s.tags = [t.strip() for t in str(f.get("System.Tags") or "").split(";") if t.strip()]
    s.url = ((item.get("_links") or {}).get("html") or {}).get("href")
    mentioned = brd_ids(" ".join([s.title, s.description, *s.acceptance_criteria, *s.tags]))
    known = known_ids if known_ids is not None else set(mentioned)
    s.requirements = [r for r in mentioned if r in known]
    s.unknown_ids = [r for r in mentioned if r not in known]
    s.criteria_links = [[r for r in brd_ids(c) if r in known] for c in s.acceptance_criteria]
    if s.requirements:
        s.link_source = ["story text"]
    return s


class AdoStories:
    """Fetch work items from one Azure DevOps project."""

    def __init__(
        self,
        org_url: str,
        project: str,
        pat: str,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 20.0,
    ):
        if not (org_url and project and pat):
            raise StoryNotConfigured(
                "Azure DevOps is not configured: set ADO_ORG_URL, ADO_PROJECT and ADO_PAT in .env"
            )
        token = base64.b64encode(f":{pat}".encode()).decode()
        self.project = project
        self.client = httpx.Client(
            base_url=org_url.rstrip("/"),
            headers={"Authorization": f"Basic {token}", "Accept": "application/json"},
            transport=transport,
            timeout=timeout,
            follow_redirects=False,  # an auth redirect means a bad token, not a story
        )

    @classmethod
    def from_env(cls, **kw) -> AdoStories:
        return cls(
            os.environ.get("ADO_ORG_URL", ""),
            os.environ.get("ADO_PROJECT", ""),
            os.environ.get("ADO_PAT", ""),
            **kw,
        )

    def get(self, work_item_id: int, known_ids: set[str] | None = None) -> Story:
        path = f"/{self.project}/_apis/wit/workitems/{int(work_item_id)}"
        try:
            r = self.client.get(path, params={"api-version": API_VERSION})
        except httpx.HTTPError as exc:
            raise StoryError(f"Azure DevOps unreachable: {type(exc).__name__}") from exc
        if r.status_code == 404:
            raise StoryNotFound(f"work item {work_item_id} not found in {self.project}")
        if r.status_code in (203, 302, 401, 403):
            raise StoryError(
                f"Azure DevOps refused the request (HTTP {r.status_code}): check ADO_PAT "
                "(needs Work Items: Read) and ADO_ORG_URL"
            )
        if r.status_code != 200:
            raise StoryError(f"Azure DevOps returned HTTP {r.status_code}")
        return to_story(r.json(), known_ids)

    def close(self) -> None:
        self.client.close()
