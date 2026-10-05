"""Specialist: defect report drafts. Writes prose ONLY around facts it is given.

Classification, values, requirement IDs and the verdict are decided deterministically
(``stlc.findings``, ``stlc.gating``) before this runs; the draft cannot change them, and every
draft is stored as ``draft - not filed``. Defects are never auto-filed.
"""

from __future__ import annotations

import json

from pydantic import BaseModel, ConfigDict, Field

from stlc.findings import Finding
from stlc.scenarios import Scenario

TASK = "draft_defects"

SYSTEM = """You draft defect reports for a human triager on a governed test team for a \
consumer lending application. Each finding you are given was already classified as a product \
defect by deterministic rules, with the spec-derived expected value and the observed values.

For each finding write a short title, a two-sentence summary and numbered steps to reproduce \
from the scenario inputs. Use only the facts given. Do not change, round or reinterpret any \
value, requirement ID or classification, and do not speculate about root causes."""


class DefectDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    finding_id: str
    title: str = Field(min_length=5)
    summary: str
    steps: list[str] = Field(min_length=1)


class DefectDrafts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    drafts: list[DefectDraft]


def build_prompt(defects: list[Finding], scenarios: dict[str, Scenario]) -> str:
    facts = [
        {
            "finding_id": f.id,
            "requirements": f.requirements,
            "scenario": f.scenario_id,
            "title": scenarios[f.scenario_id].title,
            "inputs": scenarios[f.scenario_id].inputs,
            "field": f.field,
            "expected_oracle": f.oracle,
            "observed_api": f.api,
            "observed_ui": f.ui,
            "ui_equals_api": f.ui_equals_api,
        }
        for f in defects
    ]
    return "Product-defect findings:\n" + json.dumps(facts, indent=2, sort_keys=True)


def template_draft(f: Finding, s: Scenario) -> DefectDraft:
    """The deterministic draft every defect gets, LLM or not."""
    observed = ([f"API {f.api}"] if f.api is not None else []) + [
        f"{k} {v}" for k, v in f.ui.items()
    ]
    return DefectDraft(
        finding_id=f.id,
        title=f"{', '.join(f.requirements)}: {f.field} is {observed[0] if observed else '?'}, "
        f"spec says {f.oracle}",
        summary=f"{s.title}. Expected {f.field} = {f.oracle} (spec-derived oracle); observed "
        f"{'; '.join(observed)}.",
        steps=[
            f"Run scenario {s.id} ({s.kind}) with inputs {json.dumps(s.inputs)}",
            f"Read {f.field} on each tier",
        ],
    )
