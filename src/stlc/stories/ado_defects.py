"""Open defects from Azure DevOps (D24): read-only, one snapshot per run.

"Open" is taken from Azure DevOps itself: a Bug whose state is in the Proposed or InProgress
category (so a renamed or added state is classified by the tracker, not by a list kept here).
A bug maps to BRD requirements by the IDs its own text names (title, repro steps, description,
tags) and through the user stories it is linked to (their text and ``config/story_links.yaml``).
Person fields are never read.
"""

from __future__ import annotations

from typing import Any

from stlc.defects import DefectSnapshot, OpenDefect, not_checked, now
from stlc.stories.ado import AdoStories, StoryError, brd_ids, html_text, to_story
from stlc.stories.links import apply_links, load_links

OPEN_CATEGORIES = ("Proposed", "InProgress")
SOURCE = "azure-devops"


def _wiql_list(values: list[str]) -> str:
    return ", ".join("'" + v.replace("'", "''") + "'" for v in values)


def _priority(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _linked_ids(item: dict[str, Any]) -> list[int]:
    out = []
    for rel in item.get("relations") or []:
        url = str(rel.get("url", ""))
        if "/_apis/wit/workItems/" in url or "/_apis/wit/workitems/" in url:
            tail = url.rsplit("/", 1)[-1]
            if tail.isdigit():
                out.append(int(tail))
    return out


class AdoDefectSource:
    def __init__(self, ado: AdoStories, links: dict[int, dict] | None = None):
        self.ado = ado
        self.links = links

    @classmethod
    def from_env(cls) -> AdoDefectSource:
        return cls(AdoStories.from_env())

    def snapshot(self, known_ids: set[str]) -> DefectSnapshot:
        try:
            return self._snapshot(known_ids)
        except StoryError as exc:
            return not_checked(SOURCE, str(exc))

    def _snapshot(self, known_ids: set[str]) -> DefectSnapshot:
        cats = self.ado.state_categories("Bug")
        open_states = sorted(s for s, c in cats.items() if c in OPEN_CATEGORIES)
        if not open_states:
            return not_checked(SOURCE, "Azure DevOps reports no open state for the Bug type")
        ids = self.ado.query(
            "SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
            "AND [System.WorkItemType] = 'Bug' "
            f"AND [System.State] IN ({_wiql_list(open_states)}) ORDER BY [System.Id]"
        )
        bugs = self.ado.items(ids, relations=True)
        linked = sorted({i for b in bugs for i in _linked_ids(b)})
        stories = {
            int(it["id"]): it
            for it in self.ado.items(linked)
            if (it.get("fields") or {}).get("System.WorkItemType") == "User Story"
        }
        links = self.links if self.links is not None else load_links()
        defects = []
        for b in bugs:
            f = b.get("fields") or {}
            tags = [t.strip() for t in str(f.get("System.Tags") or "").split(";") if t.strip()]
            text = " ".join(
                [
                    str(f.get("System.Title") or ""),
                    html_text(f.get("Microsoft.VSTS.TCM.ReproSteps")),
                    html_text(f.get("System.Description")),
                    *tags,
                ]
            )
            named = brd_ids(text)
            reqs = [r for r in named if r in known_ids]
            unknown = [r for r in named if r not in known_ids]
            mapped_from = ["bug text"] if reqs else []
            for sid in _linked_ids(b):
                if sid not in stories:
                    continue
                story = apply_links(to_story(stories[sid], known_ids), known_ids, links)
                new = [r for r in story.requirements if r not in reqs]
                if new:
                    reqs += new
                    mapped_from.append(f"story {sid}")
            defects.append(
                OpenDefect(
                    id=int(b["id"]),
                    title=str(f.get("System.Title") or ""),
                    state=str(f.get("System.State") or ""),
                    severity=f.get("Microsoft.VSTS.Common.Severity"),
                    priority=_priority(f.get("Microsoft.VSTS.Common.Priority")),
                    tags=tags,
                    requirements=reqs,
                    unknown_ids=unknown,
                    mapped_from=mapped_from,
                )
            )
        return DefectSnapshot(
            status="checked",
            source=SOURCE,
            taken_at=now(),
            open_states=open_states,
            defects=defects,
        )
