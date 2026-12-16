"""User stories from Azure DevOps, for the console's "What would you like to test today?".

Read-only. The work item is fetched over the ADO REST API (7.1) with a personal access token
from the environment (``ADO_ORG_URL``, ``ADO_PROJECT``, ``ADO_PAT``), sent as a Basic auth
header, never in a URL. Only story fields are kept (title, type, state, description,
acceptance criteria, tags, area/iteration, link); person fields (assigned to, created by, ...)
are dropped (non-negotiable 1), and HTML is reduced to plain text, plus a display layout (the
"As a / I want / so that" statement, headed sections, labelled criteria with their refs)
read from the HTML structure. Nothing here calls an LLM: the request is parsed by pattern and
requirements are linked by the BRD IDs a story mentions.
"""

from __future__ import annotations

import base64
import os
import re
from typing import Any

import httpx
from bs4 import BeautifulSoup, NavigableString, Tag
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


class Item(BaseModel):
    label: str = ""  # the bold lead-in ("Minimum"), if any
    text: str = ""
    refs: list[str] = Field(default_factory=list)  # a trailing "[Svc-A, Svc-B]"


class Section(BaseModel):
    heading: str = ""
    paragraphs: list[str] = Field(default_factory=list)
    items: list[Item] = Field(default_factory=list)


class Layout(BaseModel):
    """How the story reads, for display only: nothing is linked or decided from it."""

    statement: dict[str, str] | None = None  # as_a, i_want, so_that
    overview: list[str] = Field(default_factory=list)  # lead paragraphs besides the statement
    sections: list[Section] = Field(default_factory=list)
    criteria: list[Item] = Field(default_factory=list)  # parallel to acceptance_criteria


class Story(BaseModel):
    id: int | str  # 169 (Azure DevOps) or EVER-12 (Jira)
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
    layout: Layout = Field(default_factory=Layout)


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
        tag.insert_before("\n")  # text run straight into a heading still breaks
        tag.insert_after("\n")
    lines = [re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in soup.get_text().splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _criteria(html: str | None) -> list[str]:
    soup = BeautifulSoup(html or "", "html.parser")
    items = [li.get_text(" ").strip() for li in soup.find_all("li")]
    if not items:
        items = [ln.strip() for ln in soup.get_text("\n").splitlines()]
    return [re.sub(r"\s+", " ", i) for i in items if i.strip()]


_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_LEAD = re.compile(r"^[\s\u2014\u2013:\-]+")
_REFS = re.compile(r"\s*\[([^\[\]]+)\]\s*\.?\s*$")
_DASH_LABEL = re.compile(r"^([^\u2014\u2013:]{1,40}?)\s+[\u2014\u2013]\s+(.+)$")
_STATEMENT = re.compile(
    r"^\s*As an?\s+(?P<as_a>.+?),?\s+I (?:want|need|would like)\s+(?:to\s+)?(?P<i_want>.+?)"
    r"(?:,?\s+so that\s+(?P<so_that>.+?))?\.?\s*$",
    re.I | re.S,
)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _item(node: Tag | str) -> Item:
    """One list entry: a bold lead-in becomes the label, a trailing [..] the refs."""
    label = ""
    if isinstance(node, Tag):
        kids = [c for c in node.children if not (isinstance(c, NavigableString) and not c.strip())]
        if kids and getattr(kids[0], "name", None) in ("b", "strong"):
            label = _clean(kids[0].get_text(" "))
            kids[0].extract()
        text = _clean(node.get_text(" "))
    else:
        text = _clean(node)
    text = _LEAD.sub("", text) if label else text
    if not label and (m := _DASH_LABEL.match(text)):
        label, text = m.group(1).strip(), m.group(2).strip()
    refs: list[str] = []
    if m := _REFS.search(text):
        refs = [r.strip() for r in m.group(1).split(",") if r.strip()]
        text = text[: m.start()].rstrip()
    return Item(label=label, text=text, refs=refs)


def _top(soup: BeautifulSoup) -> list:
    """The meaningful top-level nodes, unwrapping a lone wrapper <div>."""
    nodes = list(soup.contents)
    while True:
        real = [n for n in nodes if not (isinstance(n, NavigableString) and not n.strip())]
        if len(real) == 1 and getattr(real[0], "name", None) == "div":
            nodes = list(real[0].contents)
            continue
        return nodes


def layout(description_html: str | None, criteria_html: str | None) -> Layout:
    out = Layout()
    lead: list[str] = []
    cur: Section | None = None
    loose: list[str] = []  # inline text runs between blocks

    def flush() -> None:
        if text := _clean(" ".join(loose)):
            (cur.paragraphs if cur else lead).append(text)
        loose.clear()

    for node in _top(BeautifulSoup(description_html or "", "html.parser")):
        name = getattr(node, "name", None)
        if name is None or name in ("b", "strong", "i", "em", "span", "a", "u"):
            loose.append(node.get_text(" ") if isinstance(node, Tag) else str(node))
            continue
        if name == "br":
            flush()
            continue
        flush()
        if name in _HEADINGS:
            cur = Section(heading=_clean(node.get_text(" ")))
            out.sections.append(cur)
        elif name in ("ul", "ol"):
            if cur is None:
                cur = Section()
                out.sections.append(cur)
            cur.items += [_item(li) for li in node.find_all("li")]
        elif text := html_text(str(node)):
            for para in text.split("\n"):
                if para.strip():
                    (cur.paragraphs if cur else lead).append(_clean(para))
    flush()
    if lead and (m := _STATEMENT.match(lead[0])):
        out.statement = {k: (v or "").strip() for k, v in m.groupdict().items()}
        lead = lead[1:]
    out.overview = lead

    soup = BeautifulSoup(criteria_html or "", "html.parser")
    lis = soup.find_all("li")
    out.criteria = (
        [_item(li) for li in lis]
        if lis
        else [_item(ln) for ln in soup.get_text("\n").splitlines() if ln.strip()]
    )
    return out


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
    s.layout = layout(
        f.get("System.Description"), f.get("Microsoft.VSTS.Common.AcceptanceCriteria")
    )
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

    def call(self, method: str, path: str, *, not_found: str = "", **kw: Any) -> Any:
        """One REST call; any refusal or outage is a StoryError (never an empty answer)."""
        kw.setdefault("params", {})["api-version"] = API_VERSION
        try:
            r = self.client.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise StoryError(f"Azure DevOps unreachable: {type(exc).__name__}") from exc
        if r.status_code == 404 and not_found:
            raise StoryNotFound(not_found)
        if r.status_code in (203, 302, 401, 403):
            raise StoryError(
                f"Azure DevOps refused the request (HTTP {r.status_code}): check ADO_PAT "
                "(needs Work Items: Read; Read & Write to seed demo bugs) and ADO_ORG_URL"
            )
        if r.status_code not in (200, 201):
            raise StoryError(f"Azure DevOps returned HTTP {r.status_code}")
        return r.json()

    def get(self, work_item_id: int, known_ids: set[str] | None = None) -> Story:
        item = self.call(
            "GET",
            f"/{self.project}/_apis/wit/workitems/{int(work_item_id)}",
            not_found=f"work item {work_item_id} not found in {self.project}",
        )
        return to_story(item, known_ids)

    def query(self, wiql: str) -> list[int]:
        """Work item IDs matching a WIQL query (scoped to this project)."""
        res = self.call("POST", f"/{self.project}/_apis/wit/wiql", json={"query": wiql})
        return [int(w["id"]) for w in res.get("workItems", [])]

    def items(self, ids: list[int], relations: bool = False) -> list[dict[str, Any]]:
        """Raw work items, 200 per request (the API's batch limit)."""
        out: list[dict[str, Any]] = []
        for i in range(0, len(ids), 200):
            params: dict[str, Any] = {"ids": ",".join(str(x) for x in ids[i : i + 200])}
            if relations:
                params["$expand"] = "relations"
            out += self.call("GET", "/_apis/wit/workitems", params=params).get("value", [])
        return out

    def state_categories(self, work_item_type: str) -> dict[str, str]:
        """State name -> category (Proposed, InProgress, Resolved, Completed, Removed)."""
        res = self.call("GET", f"/{self.project}/_apis/wit/workitemtypes/{work_item_type}/states")
        return {s["name"]: s.get("category", "") for s in res.get("value", [])}

    def close(self) -> None:
        self.client.close()
