"""Owner-maintained story -> BRD links (``config/story_links.yaml``), for stories that do not
name BRD IDs themselves. Links only: the test cases shown for a story are always the repo's
existing scenarios that cover the linked requirements."""

from __future__ import annotations

from pathlib import Path

import yaml

from stlc.config import config_dir
from stlc.stories.ado import Story

LINKS_FILE = "config/story_links.yaml"


def load_links(path: Path | None = None) -> dict[int | str, dict]:
    path = path or config_dir() / "story_links.yaml"
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {
        int(k) if str(k).isdigit() else str(k).upper(): v or {}
        for k, v in (raw.get("stories") or {}).items()
    }


def apply_links(story: Story, known_ids: set[str], links: dict[int | str, dict]) -> Story:
    """Add the configured links to ``story`` (IDs not in the BRD are reported, not used)."""
    entry = links.get(story.id)
    if not entry:
        return story
    per = {int(k): [str(r) for r in v] for k, v in (entry.get("criteria") or {}).items()}
    n = max([len(story.acceptance_criteria), *per]) if per else len(story.acceptance_criteria)
    crit = [list(c) for c in story.criteria_links] + [[] for _ in range(n)]
    crit = crit[:n]
    for i, ids in per.items():
        for rid in ids:
            if rid not in known_ids:
                if rid not in story.unknown_ids:
                    story.unknown_ids.append(rid)
            elif rid not in crit[i - 1]:
                crit[i - 1].append(rid)
    extra = [str(r) for r in entry.get("requirements", [])]
    story.criteria_links = crit
    for rid in [r for c in crit for r in c] + [r for r in extra if r in known_ids]:
        if rid not in story.requirements:
            story.requirements.append(rid)
    story.link_source = [*story.link_source, LINKS_FILE]
    return story
