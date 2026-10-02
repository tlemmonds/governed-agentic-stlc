"""Hand-authored replay fixtures for the analyse and design specialists.

Written by the pipeline builder because no API key was available when the replay suite was
built. They are labelled ``hand-authored`` in the fixture file and in the audit log's model
field, so they can never pass for model output. Replace them with real recordings via
``LLM_PROVIDER=record`` once a key is available.
"""

from __future__ import annotations

import json
from pathlib import Path

from stlc.agents import analyse as analyse_agent
from stlc.agents import design as design_agent
from stlc.agents.analyse import Ambiguity, Analysis, TestableItem
from stlc.agents.design import DesignedCase, ParamValue, TestDesign
from stlc.brd import ingest
from stlc.config import REPO_ROOT
from stlc.coverage.model import load_model
from stlc.hitl import RULE_QUESTIONS
from stlc.llm_gateway import LLMSettings, write_hand_authored_fixture

NOTE = (
    "Hand-authored by the pipeline builder (Claude Code session, no ANTHROPIC_API_KEY at build "
    "time). Not model output. Re-record with LLM_PROVIDER=record."
)
SEED_DESIGN = REPO_ROOT / "fixtures" / "coverage" / "seed_boundary_design.json"

_ATTESTATION = {
    "NFR-04": "Password hashing and storage are not observable from outside the application.",
}
_AMBIGUITIES = [
    Ambiguity(
        requirement_ids=["FR-S8", "AC-04"],
        question="Is a payment exactly equal to accrued interest accepted or rejected?",
        why="FR-S8 only says a payment that does not cover accrued interest is rejected.",
        severity="blocking",
    ),
    Ambiguity(
        requirement_ids=["AC-03", "FR-S6", "NEG-26"],
        question="Does the advance ceiling apply to the requested amount (AC-03) or to the draw "
        "(FR-S6 as amended by NEG-26)?",
        why="AC-03 says 'above available credit'; the FR-S6 amendment puts the ceiling "
        "on the draw.",
        severity="major",
    ),
    Ambiguity(
        requirement_ids=["NEG-18", "FR-O5"],
        question="Is a monthly debt of exactly $0 a validation error?",
        why="NEG-18 lists 'zero' debt alongside negative and non-numeric values.",
        severity="minor",
    ),
]


def analysis_for(spec_version: str) -> Analysis:
    brd = ingest(spec_version)
    items = [
        TestableItem(
            requirement_id=r.id,
            testability="attestation" if r.id in _ATTESTATION else "external",
            note=_ATTESTATION.get(r.id, "Observable through the UI or the JSON API."),
        )
        for r in brd.requirements.values()
        if r.in_scope
    ]
    return Analysis(
        testable_items=items,
        ambiguities=_AMBIGUITIES,
        model_notes=[
            "Exact DTI 0.45 needs debt = 0.0375 x income in whole cents; 23,999.99 and 40,001 "
            "cannot reach it.",
            "RFAI inputs make every other parameter irrelevant; model them as N/A.",
        ],
    )


def seed_design() -> TestDesign:
    raw = json.loads(SEED_DESIGN.read_text(encoding="utf-8"))
    intents = {
        "NEG-01": "Income exactly at the minimum is not a hard stop",
        "NEG-02": "Income one cent below the minimum",
        "NEG-03": "Credit score exactly at the floor",
        "NEG-04": "Credit score one below the floor",
        "NEG-05": "DTI exactly at the ceiling",
        "NEG-06": "DTI above the ceiling",
        "NEG-09": "Requested one cent above the eligibility cap",
        "NEG-10": "Fractional cap is floored to the dollar",
        "NEG-12": "Tier A boundary: score 720, requested at the cap",
        "NEG-15": "Tier B boundary at DTI 0.45",
        "NEG-16": "Tier C just below the tier B score",
        "BR-02": "Unverified bank requests more information",
    }
    cases = []
    for item in raw["cases"]:
        key = next(c for c in item["covers"] if c in intents)
        cases.append(
            DesignedCase(
                intent=intents[key],
                covers=item["covers"],
                params=[ParamValue(name=k, value=v) for k, v in item["case"].items()],
            )
        )
    return TestDesign(cases=cases)


def author_fixtures(settings: LLMSettings | None = None) -> list[Path]:
    """Write analyse fixtures for every spec version and the design fixture per clarification."""
    from stlc.brd.fetch import load_manifest

    settings = settings or LLMSettings(provider="replay")
    model = load_model()
    written = []
    for label in load_manifest().versions:
        brd = ingest(label)
        written.append(
            write_hand_authored_fixture(
                settings,
                analyse_agent.TASK,
                analyse_agent.SYSTEM,
                analyse_agent.build_prompt(brd, model),
                Analysis,
                analysis_for(label),
                NOTE,
            )
        )
    q = RULE_QUESTIONS["PAYMENT_EQUAL_TO_INTEREST"]
    brd = ingest("current")
    for clarification in [None, *(o.label for o in q.options)]:
        written.append(
            write_hand_authored_fixture(
                settings,
                design_agent.TASK,
                design_agent.SYSTEM,
                design_agent.build_prompt(brd, model, clarification),
                TestDesign,
                seed_design(),
                NOTE,
            )
        )
    return written
