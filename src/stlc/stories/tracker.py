"""Which issue tracker GATE reads (D25): ``TRACKER=jira`` (the default) or ``ado``.

There is no fallback from one to the other: if the chosen tracker is not configured, GATE says
so, so leftover settings for the old one are never read by mistake.
"""

from __future__ import annotations

import os
from typing import Any

from stlc.defects import DefectSource, UncheckedSource
from stlc.stories import ado, jira
from stlc.stories.ado import StoryNotConfigured

LABELS = {"jira": "Jira", "ado": "Azure DevOps"}
SOURCES = {"jira": "jira", "ado": "azure-devops"}


def kind() -> str:
    k = os.environ.get("TRACKER", "").strip().lower() or "jira"
    if k not in LABELS:
        raise StoryNotConfigured(f"TRACKER must be one of {sorted(LABELS)}, not {k!r}")
    return k


def label() -> str:
    return LABELS[kind()]


def source() -> str:
    """The tracker's name in run records."""
    return SOURCES[kind()]


def info() -> dict[str, str]:
    return {"kind": kind(), "label": label(), "example": example()}


def _project() -> str:
    return os.environ.get("JIRA_PROJECT", "").strip().upper()


def example() -> str:
    return f"{_project() or 'PROJ'}-12" if kind() == "jira" else "169"


def stories() -> Any:
    return jira.JiraStories.from_env() if kind() == "jira" else ado.AdoStories.from_env()


def defects(reader: Any = None, links: dict[int | str, dict] | None = None) -> DefectSource:
    """The open-defect source; one that says "not checked" when the tracker isn't set up."""
    try:
        reader = reader if reader is not None else stories()
    except StoryNotConfigured as exc:
        return UncheckedSource(source(), str(exc))
    if kind() == "jira":
        return jira.JiraDefectSource(reader, links)
    from stlc.stories.ado_defects import AdoDefectSource

    return AdoDefectSource(reader, links)


def parse_request(text: str) -> int | str | None:
    if kind() == "jira":
        project = _project()
        return jira.parse_request(text, project) if project else None
    return ado.parse_request(text)


def story_ref(ref: int | str) -> int | str:
    """One spelling per issue (cache and link keys): an int for ADO, ``EVER-12`` for Jira."""
    text = str(ref).strip().lstrip("#")
    if kind() == "jira":
        project = _project()
        return f"{project}-{int(text)}" if text.isdigit() and project else text.upper()
    if not text.isdigit():
        raise ado.StoryNotFound(f"{text[:40]!r} is not an Azure DevOps work item number")
    return int(text)
