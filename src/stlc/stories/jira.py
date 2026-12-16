"""User stories and open bugs from Jira Cloud (D25). Read-only.

Issues are read over the Jira REST API (v3) with an API token from the environment
(``JIRA_BASE_URL``, ``JIRA_PROJECT``, ``JIRA_EMAIL``, ``JIRA_API_TOKEN``), sent as a Basic auth
header, never in a URL. Only issues in ``JIRA_PROJECT`` are read, and only a named list of
fields is requested, so person fields (assignee, reporter, ...) never leave Jira
(non-negotiable 1). Rich text comes from Jira's own HTML rendering and goes through the same
plain-text and layout code as an Azure DevOps story.

Acceptance criteria come from a custom field called "Acceptance Criteria" when the site has one
with a value, otherwise from the "Acceptance criteria" section of the description.
"""

from __future__ import annotations

import os
import re
from typing import Any

import httpx
from bs4 import BeautifulSoup

from stlc.defects import DefectSnapshot, OpenDefect, not_checked, now
from stlc.stories.ado import (
    Story,
    StoryError,
    StoryNotConfigured,
    StoryNotFound,
    _criteria,
    brd_ids,
    html_text,
    layout,
)
from stlc.stories.links import apply_links, load_links

SOURCE = "jira"
ENV = ("JIRA_BASE_URL", "JIRA_PROJECT", "JIRA_EMAIL", "JIRA_API_TOKEN")
FIELDS = ["summary", "issuetype", "status", "priority", "labels", "components", "description"]
STORY_TYPES = ("story", "user story")
_PAGE = 100
_MAX_PAGES = 50
_AC_HEADING = re.compile(r"^\s*acceptance\s+criteri(?:a|on)\s*:?\s*$", re.I)
_NUMBER = re.compile(
    r"\b(?:user\s*stor(?:y|ies)|stor(?:y|ies)|issues?|tickets?|us|bug|task)"
    r"\s*(?:number|no\.?|id)?\s*[:#-]?\s*(\d{1,9})\b",
    re.I,
)
_BARE = re.compile(r"^\s*#?(\d{1,9})\s*$")
# Jira's priority names on the scale GATE's blocker threshold uses (1 critical ... 5 lowest)
_RANK = {
    "highest": 1, "blocker": 1, "critical": 1,
    "high": 2, "major": 2,
    "medium": 3, "moderate": 3,
    "low": 4, "minor": 4,
    "lowest": 5, "trivial": 5,
}  # fmt: skip


def severity(name: str | None) -> str | None:
    """``High`` -> ``2 - High``. A name GATE doesn't know keeps no rank, so it counts as a
    blocker (fail closed) instead of being guessed at."""
    name = (name or "").strip()
    if not name:
        return None
    if re.match(r"\d", name):
        return name
    if m := re.match(r"(?:p|s|sev)[ -]?([1-5])\b", name, re.I):
        return f"{m.group(1)} - {name}"
    rank = _RANK.get(name.lower())
    return f"{rank} - {name}" if rank else name


def split_criteria(description_html: str) -> tuple[str, str]:
    """(description without its "Acceptance criteria" section, that section), as HTML."""
    soup = BeautifulSoup(description_html or "", "html.parser")
    heads = ["h1", "h2", "h3", "h4", "h5", "h6"]
    start = next(
        (t for t in soup.find_all([*heads, "p"]) if _AC_HEADING.match(t.get_text(" "))), None
    )
    if start is None:
        return description_html or "", ""
    section = []
    for sib in list(start.next_siblings):
        if getattr(sib, "name", None) in heads:
            break
        section.append(sib.extract())
    start.extract()
    return str(soup), "".join(str(s) for s in section)


def _value(raw: Any) -> str:
    """A custom field's text: a plain string, or a select option's value."""
    if isinstance(raw, dict):
        raw = raw.get("value") or raw.get("name")
    return raw if isinstance(raw, str) else ""


class JiraStories:
    """Fetch issues from one Jira Cloud project."""

    def __init__(
        self,
        base_url: str,
        project: str,
        email: str,
        token: str,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 20.0,
    ):
        if not (base_url and project and email and token):
            raise StoryNotConfigured(f"Jira is not configured: set {', '.join(ENV)} in .env")
        self.base_url = base_url.rstrip("/")
        self.project = project.strip().upper()
        self.client = httpx.Client(
            base_url=self.base_url,
            auth=(email, token),
            headers={"Accept": "application/json"},
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
        )
        self._custom: dict[str, str] | None = None

    @classmethod
    def from_env(cls, **kw) -> JiraStories:
        return cls(*(os.environ.get(k, "").strip() for k in ENV), **kw)

    def call(self, method: str, path: str, *, not_found: str = "", **kw: Any) -> Any:
        """One REST call; any refusal or outage is a StoryError (never an empty answer)."""
        try:
            r = self.client.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise StoryError(f"Jira unreachable: {type(exc).__name__}") from exc
        if r.status_code == 404 and not_found:
            raise StoryNotFound(not_found)
        if r.status_code in (301, 302, 401, 403):
            if "suspended" in r.text:
                raise StoryError(
                    "the Jira site is suspended: a site admin must reactivate it at "
                    "admin.atlassian.com"
                )
            raise StoryError(
                f"Jira refused the request (HTTP {r.status_code}): check JIRA_BASE_URL, "
                "JIRA_EMAIL and JIRA_API_TOKEN, and that the account can browse the project"
            )
        if r.status_code != 200:
            raise StoryError(f"Jira returned HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError as exc:
            raise StoryError("Jira returned something that is not JSON") from exc

    def key(self, ref: int | str) -> str:
        """``12``, ``#12`` or ``ever-12`` -> ``EVER-12``; an issue elsewhere is refused."""
        ref = str(ref).strip().lstrip("#").upper()
        if ref.isdigit():
            return f"{self.project}-{int(ref)}"
        if re.fullmatch(rf"{re.escape(self.project)}-\d{{1,9}}", ref):
            return ref
        raise StoryNotFound(f"{ref[:40]!r} is not an issue in the Jira project {self.project}")

    def custom_fields(self) -> dict[str, str]:
        """Field ID by lower-case name, for the two custom fields GATE reads if they exist."""
        if self._custom is None:
            self._custom = {}
            for f in self.call("GET", "/rest/api/3/field"):
                name = str(f.get("name", "")).strip().lower()
                if name in ("acceptance criteria", "severity"):
                    self._custom.setdefault(name, str(f["id"]))
        return self._custom

    def to_story(self, issue: dict[str, Any], known_ids: set[str] | None = None) -> Story:
        f, html = issue.get("fields") or {}, issue.get("renderedFields") or {}
        desc, criteria = html.get("description") or "", ""
        if fid := self.custom_fields().get("acceptance criteria"):
            rendered = html.get(fid)
            criteria = rendered if isinstance(rendered, str) else ""
            criteria = criteria or _value(f.get(fid))
        if not html_text(criteria):
            desc, criteria = split_criteria(desc)
        s = Story(
            id=issue["key"],
            type=str((f.get("issuetype") or {}).get("name") or ""),
            title=str(f.get("summary") or ""),
            state=str((f.get("status") or {}).get("name") or ""),
            area=", ".join(str(c.get("name", "")) for c in f.get("components") or []),
            description=html_text(desc),
            acceptance_criteria=_criteria(criteria),
            tags=[str(t) for t in f.get("labels") or []],
            url=f"{self.base_url}/browse/{issue['key']}",
            layout=layout(desc, criteria),
        )
        mentioned = brd_ids(" ".join([s.title, s.description, *s.acceptance_criteria, *s.tags]))
        known = known_ids if known_ids is not None else set(mentioned)
        s.requirements = [r for r in mentioned if r in known]
        s.unknown_ids = [r for r in mentioned if r not in known]
        s.criteria_links = [[r for r in brd_ids(c) if r in known] for c in s.acceptance_criteria]
        if s.requirements:
            s.link_source = ["story text"]
        return s

    def get(self, ref: int | str, known_ids: set[str] | None = None) -> Story:
        key = self.key(ref)
        missing = f"{key} not found in Jira (or this account cannot see it)"
        issue = self.call(
            "GET",
            f"/rest/api/3/issue/{key}",
            params={
                "fields": ",".join([*FIELDS, *self.custom_fields().values()]),
                "expand": "renderedFields",
            },
            not_found=missing,
        )
        if not str(issue.get("key", "")).startswith(f"{self.project}-"):
            raise StoryNotFound(missing)  # Jira follows an issue moved to another project
        return self.to_story(issue, known_ids)

    def search(self, jql: str, extra: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        """Every issue matching ``jql``; a list that can't be read to its end is an error."""
        body: dict[str, Any] = {
            "jql": jql,
            "fields": [*FIELDS, *self.custom_fields().values(), *extra],
            "expand": "renderedFields",
            "maxResults": _PAGE,
        }
        out: list[dict[str, Any]] = []
        for _ in range(_MAX_PAGES):
            res = self.call("POST", "/rest/api/3/search/jql", json=body)
            out += res.get("issues") or []
            token = res.get("nextPageToken")
            if not token:
                return out
            body["nextPageToken"] = token
        raise StoryError("Jira returned more issues than GATE reads")

    def open_bug_states(self) -> list[str]:
        """Names of the project's Bug statuses that Jira does not categorise as done."""
        rows = self.call(
            "GET",
            f"/rest/api/3/project/{self.project}/statuses",
            not_found=f"Jira project {self.project} not found (or this account cannot see it)",
        )
        return sorted(
            {
                s["name"]
                for t in rows
                if str(t.get("name", "")).lower() == "bug"
                for s in t.get("statuses") or []
                if (s.get("statusCategory") or {}).get("key") != "done"
            }
        )

    def close(self) -> None:
        self.client.close()


def _linked_stories(issue: dict[str, Any]) -> list[str]:
    """Keys of the stories a bug links to (issue links, or its parent)."""
    f = issue.get("fields") or {}
    near = [link.get(side) for link in f.get("issuelinks") or [] for side in _SIDES]
    out: list[str] = []
    for other in [*near, f.get("parent")]:
        if not other:
            continue
        kind = ((other.get("fields") or {}).get("issuetype") or {}).get("name", "")
        if str(kind).lower() in STORY_TYPES and other["key"] not in out:
            out.append(other["key"])
    return out


_SIDES = ("inwardIssue", "outwardIssue")


class JiraDefectSource:
    """Open Jira bugs, mapped to BRD requirements by the same rules as D24."""

    def __init__(self, jira: JiraStories, links: dict[int | str, dict] | None = None):
        self.jira, self.links = jira, links

    def snapshot(self, known_ids: set[str]) -> DefectSnapshot:
        try:
            return self._snapshot(known_ids)
        except StoryError as exc:
            return not_checked(SOURCE, str(exc))

    def _snapshot(self, known_ids: set[str]) -> DefectSnapshot:
        jira = self.jira
        # asked first: a search on a project the account cannot see can come back empty
        states = jira.open_bug_states()
        if not states:
            return not_checked(SOURCE, f"Jira project {jira.project} has no open Bug status")
        bugs = jira.search(
            f'project = "{jira.project}" AND issuetype = Bug AND statusCategory != Done '
            "ORDER BY key",
            extra=("issuelinks", "parent"),
        )
        links = self.links if self.links is not None else load_links()
        own = f"{jira.project}-"
        wanted = sorted({k for b in bugs for k in _linked_stories(b) if k.startswith(own)})
        stories: dict[str, Story] = {}
        for i in range(0, len(wanted), _PAGE):
            for it in jira.search(f"key in ({', '.join(wanted[i : i + _PAGE])})"):
                story = jira.to_story(it, known_ids)
                stories[it["key"]] = apply_links(story, known_ids, links)
        sev = jira.custom_fields().get("severity")
        defects = []
        for b in bugs:
            f, tags = b.get("fields") or {}, [str(t) for t in b["fields"].get("labels") or []]
            body = html_text((b.get("renderedFields") or {}).get("description"))
            title = str(f.get("summary") or "")
            named = brd_ids(" ".join([title, body, *tags]))
            reqs = [r for r in named if r in known_ids]
            mapped_from = ["bug text"] if reqs else []
            for key in _linked_stories(b):
                new = [r for r in (stories[key].requirements if key in stories else [])]
                new = [r for r in new if r not in reqs]
                if new:
                    reqs += new
                    mapped_from.append(f"story {key}")
            priority = (f.get("priority") or {}).get("name")
            defects.append(
                OpenDefect(
                    id=b["key"],
                    title=title,
                    state=str((f.get("status") or {}).get("name") or ""),
                    severity=severity((_value(f.get(sev)) if sev else "") or priority),
                    tags=tags,
                    requirements=reqs,
                    unknown_ids=[r for r in named if r not in known_ids],
                    mapped_from=mapped_from,
                )
            )
        return DefectSnapshot(
            status="checked", source=SOURCE, taken_at=now(), open_states=states, defects=defects
        )


def parse_request(text: str, project: str) -> str | None:
    """The issue in "I would like to test EVER-12" (or "story 12", "#12", "12"). Only keys in
    ``project`` count, so a BRD ID (AC-02) or a Test Manager ID (TC-101) is never taken for one."""
    text = text or ""
    if m := re.search(rf"\b{re.escape(project)}-(\d{{1,9}})\b", text, re.I):
        return f"{project.upper()}-{int(m.group(1))}"
    m = _NUMBER.search(text) or _BARE.match(text)
    return f"{project.upper()}-{int(m.group(1))}" if m else None
