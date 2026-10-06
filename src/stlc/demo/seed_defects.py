"""``demo seed-defects``: create synthetic Bugs in Azure DevOps for the D24 demo.

Demo-only and the only code that writes to Azure DevOps (the pipeline reads it). Every bug is
plainly synthetic: the title starts with [SYNTHETIC], it carries the ``gate-synthetic`` tag,
and its repro steps say it was not observed in the AUT. Each one shows a different way an open
defect reaches the Understand phase's analysis:

* a blocker on a testability path (servicing sign-in blocks the UI tier for servicing tests),
* a known defect named by BRD ID (a lower severity: a risk, not a blocker),
* a defect mapped only through the user story it is linked to,
* a blocker that names nothing, which a human must map.

Re-running is safe: a bug whose synthetic title already exists is left alone.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from stlc.stories.ado import AdoStories

TAG = "gate-synthetic"
NOTE = (
    "<p><i>Synthetic defect seeded by GATE (stlc demo seed-defects) to demonstrate open-defect "
    "analysis. It was not observed in the AUT. Close it when the demo is over.</i></p>"
)


@dataclass(frozen=True)
class SeedBug:
    title: str
    severity: str
    priority: int
    repro: str
    link_story: int | None = None


BUGS = (
    SeedBug(
        "[SYNTHETIC] Servicing sign-in: Sign in stays disabled after one failed attempt",
        "2 - High",
        1,
        "<p>Affects FR-S1 (sign-in with username and password).</p><ol><li>Open the servicing "
        "portal sign-in page.</li><li>Enter a wrong password and submit.</li><li>Correct the "
        "password.</li></ol><p>Expected: Sign in submits. Actual: the button stays disabled "
        "until the page is reloaded.</p>",
    ),
    SeedBug(
        "[SYNTHETIC] Cash-advance receipt rounds a half-cent fee down",
        "3 - Medium",
        2,
        "<p>Affects FR-S5 (fee model) and NEG-30 (fee rounding).</p><ol><li>Request a $10.05 "
        "advance.</li><li>Confirm.</li></ol><p>Expected: the fee is rounded half-up as the BRD "
        "states. Actual: the receipt shows it rounded down.</p>",
    ),
    SeedBug(
        "[SYNTHETIC] Advance ceiling checked against the requested amount, not the draw",
        "2 - High",
        1,
        "<p>See the linked user story.</p><ol><li>Pick a loan with available credit "
        "close to the requested amount.</li><li>Request an advance whose amount fits but whose "
        "amount plus fee does not.</li></ol><p>Expected: rejected. Actual: accepted.</p>",
        link_story=169,
    ),
    SeedBug(
        "[SYNTHETIC] Dashboard sometimes shows the previous balance after a payment",
        "2 - High",
        2,
        "<ol><li>Sign in and make a payment.</li><li>Return to the dashboard.</li></ol>"
        "<p>Expected: the new balance. Actual: intermittently the old balance until refresh.</p>",
    ),
)


def _existing_titles(ado: AdoStories) -> set[str]:
    ids = ado.query(
        "SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
        f"AND [System.WorkItemType] = 'Bug' AND [System.Tags] CONTAINS '{TAG}'"
    )
    return {str((i.get("fields") or {}).get("System.Title")) for i in ado.items(ids)}


def _ops(bug: SeedBug, org_url: str) -> list[dict[str, Any]]:
    ops: list[dict[str, Any]] = [
        {"op": "add", "path": "/fields/System.Title", "value": bug.title},
        {"op": "add", "path": "/fields/Microsoft.VSTS.TCM.ReproSteps", "value": bug.repro + NOTE},
        {"op": "add", "path": "/fields/Microsoft.VSTS.Common.Severity", "value": bug.severity},
        {"op": "add", "path": "/fields/Microsoft.VSTS.Common.Priority", "value": bug.priority},
        {"op": "add", "path": "/fields/System.Tags", "value": TAG},
    ]
    if bug.link_story:
        ops.append(
            {
                "op": "add",
                "path": "/relations/-",
                "value": {
                    "rel": "System.LinkTypes.Related",
                    "url": f"{org_url.rstrip('/')}/_apis/wit/workItems/{bug.link_story}",
                },
            }
        )
    return ops


def seed(ado: AdoStories, org_url: str, bugs: tuple[SeedBug, ...] = BUGS) -> list[str]:
    """Create the missing synthetic bugs; returns one line per bug for the operator."""
    have = _existing_titles(ado)
    out = []
    for bug in bugs:
        if bug.title in have:
            out.append(f"exists   {bug.title}")
            continue
        made = ado.call(
            "POST",
            f"/{ado.project}/_apis/wit/workitems/$Bug",
            content=json.dumps(_ops(bug, org_url)),
            headers={"Content-Type": "application/json-patch+json"},
        )
        out.append(f"created  #{made['id']} {bug.title}")
    return out
