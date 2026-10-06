"""Open-defect analysis in the Understand phase (D24): mapping, testability blockers, the
readiness gate's open_defects dimension, finding labels, the Azure DevOps reader (mock
transport, synthetic payloads) and the demo seeder. All offline."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import httpx

from stlc.audit import read_records
from stlc.brd import ingest
from stlc.config import REPO_ROOT, default_rules, load_scope
from stlc.defects import (
    DefectSnapshot,
    FixtureSource,
    OpenDefect,
    TestabilityPath,
    analyse,
    load_paths,
    not_checked,
)
from stlc.demo.seed_defects import BUGS, TAG, seed
from stlc.findings import Finding
from stlc.gating import critical_ids, load_gating, readiness
from stlc.graph import _known
from stlc.hitl import AutoApproveGate
from stlc.rtm import build_rtm
from stlc.runner import RunConfig, start
from stlc.scenarios import ScenarioRegistry, build_scenarios
from stlc.stories.ado import AdoStories
from stlc.stories.ado_defects import AdoDefectSource

PAT = "synthetic-pat-0123456789"
ORG = "https://dev.azure.com/org"
DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"
SIGN_IN = OpenDefect(
    id=901, title="Sign in disabled", state="New", severity="2 - High", requirements=["FR-S1"]
)
FEE = OpenDefect(
    id=902,
    title="Fee rounds down",
    state="Active",
    severity="3 - Medium",
    requirements=["FR-S5", "NEG-30"],
)
NO_SEV = OpenDefect(id=903, title="Something odd", state="New")
LOW_UNMAPPED = OpenDefect(id=904, title="Typo", state="New", severity="4 - Low")


def _brd():
    return ingest("current")


def _in_scope(brd) -> set[str]:
    return {r.id for r in brd.requirements.values() if r.in_scope}


def _snap(*defects) -> DefectSnapshot:
    return DefectSnapshot(status="checked", source="test", taken_at="t", defects=list(defects))


def test_the_repo_paths_name_only_brd_requirements():
    brd = _brd()
    paths = load_paths()
    assert {p.id for p in paths} >= {"sign_in_ui", "apply_ui", "clean_state"}
    for p in paths:
        assert set(p.requirements) <= set(brd.requirements), p.id


def test_blockers_risks_and_unmapped_are_told_apart():
    brd = _brd()
    an = analyse(_snap(SIGN_IN, FEE, NO_SEV, LOW_UNMAPPED), _in_scope(brd), load_paths())
    by = {i.defect: i for i in an.impacts}
    # a severity-2 bug on sign-in (out of scope itself) blocks the sign-in route
    assert by[901].blocker and by[901].paths == ["sign_in_ui"] and by[901].requirements == []
    assert an.blocked_paths == {"sign_in_ui": [901]}
    # a severity-3 bug is a known defect on its in-scope requirements, never a blocker
    assert not by[902].blocker and by[902].requirements == ["FR-S5", "NEG-30"]
    assert an.known == {"FR-S5": [902], "NEG-30": [902]}
    # no stated severity is a blocker (fail closed); unmapped is listed, never dropped
    assert by[903].blocker and by[903].unmapped
    assert an.unmapped == [903, 904] and an.unmapped_blockers == [903]


def test_a_route_is_blocked_only_on_its_own_tiers_and_kinds():
    path = TestabilityPath(
        id="p", label="P", requirements=["FR-S1"], tiers=["ui"], kinds=["payment"]
    )
    an = analyse(_snap(SIGN_IN), {"FR-S1"}, [path])
    assert an.tier_blocked_by("payment", "ui") == [901]
    assert an.tier_blocked_by("payment", "api") == []
    assert an.tier_blocked_by("underwriting", "ui") == []


def _readiness(defects):
    brd = _brd()
    scenarios = build_scenarios([], brd, default_rules(), ScenarioRegistry().scratch())
    gating = load_gating()
    rtm = build_rtm(
        brd,
        load_scope(),
        default_rules(),
        scenarios,
        [],
        [],
        [],
        {},
        (),
        None,
        {},
        critical_ids(gating),
        planned=True,
    )
    return scenarios, readiness(rtm, scenarios, {}, None, [], gating, "plan", defects)


def test_readiness_forecasts_where_open_defects_block_testing():
    brd = _brd()
    an = analyse(_snap(SIGN_IN, FEE, NO_SEV), _in_scope(brd), load_paths())
    scenarios, res = _readiness(an)
    dim = next(d for d in res.dimensions if d.name == "open_defects")
    kinds = {s.id: (s.kind, s.tiers) for s in scenarios}
    ui_only = [sid for sid, (k, t) in kinds.items() if k == "cash_advance_double_confirm"]
    both = [sid for sid, (k, t) in kinds.items() if k == "payment" and t == ("api", "ui")]
    text = " ".join(dim.reasons)
    # UI-only servicing tests cannot reach the AUT; dual-tier ones keep the API tier
    assert "open_defect_blocks_scenario" in dim.triggers and ui_only[0] in text
    assert "open_defect_blocks_tier" in dim.triggers and both[0] in text
    assert "known_open_defect" in dim.triggers and "FR-S5 #902" in text
    assert "unmapped_open_defect" in dim.triggers and "#903" in text
    # forecasts are soft: they inform the human at HITL-2a, they do not stop the run
    assert not {"open_defect_blocks_scenario", "open_defect_blocks_tier"} & set(res.hard_blockers)
    assert {"open_defect_blocks_scenario", "open_defect_blocks_tier"} <= set(res.soft)


def test_not_checked_is_never_read_as_no_defects():
    an = analyse(not_checked("azure-devops", "Azure DevOps is not configured"), set(), [])
    _, res = _readiness(an)
    assert "open_defects_not_checked" in res.soft
    _, clean = _readiness(analyse(_snap(), set(), []))
    assert "open_defects" in [d.name for d in clean.dimensions]
    assert not [t for d in clean.dimensions if d.name == "open_defects" for t in d.triggers]


def test_a_finding_an_open_defect_explains_is_labelled_not_reclassified():
    brd = _brd()
    an = analyse(_snap(SIGN_IN, FEE), _in_scope(brd), load_paths())
    defect = Finding(
        id="F-1",
        scenario_id="SC-1",
        requirements=["FR-S5"],
        classification="PRODUCT_DEFECT",
        source="api",
        reason="fee",
    )
    missing = Finding(
        id="F-2",
        scenario_id="SC-2",
        requirements=["AC-04"],
        classification="MISSING_EVIDENCE",
        source="ui:playwright:chrome",
        reason="no screen",
    )
    kinds = {"SC-1": "cash_advance", "SC-2": "payment"}
    assert _known(defect, kinds, an).known_defects == [902]
    labelled = _known(missing, kinds, an)
    assert labelled.known_defects == [901] and labelled.classification == "MISSING_EVIDENCE"
    api_side = missing.model_copy(update={"source": "api"})
    assert _known(api_side, kinds, an).known_defects == []


def test_a_replay_fixture_without_a_snapshot_never_names_the_set(tmp_path):
    snap = FixtureSource(tmp_path / "demo-red" / "defects.json").snapshot(set())
    assert snap.status == "not_checked" and "demo-red" not in snap.model_dump_json()


# --- Azure DevOps (mock transport) ----------------------------------------------------------

BUG_FIELDS = {
    "System.WorkItemType": "Bug",
    "System.AssignedTo": {"displayName": "Pat Example", "uniqueName": "pat@example.com"},
}


def _ado(handler) -> AdoStories:
    return AdoStories(ORG, "EverDemo", PAT, transport=httpx.MockTransport(handler))


def _handler(seen: list):
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        assert PAT not in str(req.url)
        path = req.url.path
        if path.endswith("/workitemtypes/Bug/states"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"name": "New", "category": "Proposed"},
                        {"name": "Active", "category": "InProgress"},
                        {"name": "Resolved", "category": "Resolved"},
                        {"name": "Closed", "category": "Completed"},
                    ]
                },
            )
        if path.endswith("/wiql"):
            q = json.loads(req.content)["query"]
            assert "IN ('Active', 'New')" in q and "'Resolved'" not in q
            return httpx.Response(200, json={"workItems": [{"id": 11}, {"id": 12}]})
        if path.endswith("/_apis/wit/workitems"):
            ids = req.url.params["ids"]
            if ids == "11,12":
                return httpx.Response(
                    200,
                    json={
                        "value": [
                            {
                                "id": 11,
                                "fields": {
                                    **BUG_FIELDS,
                                    "System.Title": "Login broken (FR-S1)",
                                    "System.State": "New",
                                    "Microsoft.VSTS.Common.Severity": "2 - High",
                                },
                            },
                            {
                                "id": 12,
                                "fields": {
                                    **BUG_FIELDS,
                                    "System.Title": "Ceiling wrong",
                                    "System.State": "Active",
                                    "Microsoft.VSTS.TCM.ReproSteps": "<p>see story</p>",
                                    "Microsoft.VSTS.Common.Severity": "3 - Medium",
                                },
                                "relations": [
                                    {
                                        "rel": "System.LinkTypes.Related",
                                        "url": f"{ORG}/_apis/wit/workItems/169",
                                    }
                                ],
                            },
                        ]
                    },
                )
            assert ids == "169"
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": 169,
                            "fields": {
                                "System.WorkItemType": "User Story",
                                "System.Title": "Advance ceiling",
                                "Microsoft.VSTS.Common.AcceptanceCriteria": (
                                    "<ul><li>Draw cap (FR-S6)</li></ul>"
                                ),
                            },
                        }
                    ]
                },
            )
        return httpx.Response(404)

    return handler


def test_ado_open_bugs_are_mapped_by_their_text_and_their_linked_story():
    seen: list = []
    snap = AdoDefectSource(_ado(_handler(seen)), links={}).snapshot(set(_brd().requirements))
    assert snap.status == "checked" and snap.open_states == ["Active", "New"]
    a, b = snap.defects
    assert (a.id, a.requirements, a.mapped_from) == (11, ["FR-S1"], ["bug text"])
    assert (b.id, b.requirements, b.mapped_from) == (12, ["FR-S6"], ["story 169"])
    assert "Pat Example" not in snap.model_dump_json()  # person fields are never kept
    assert all(r.headers["Authorization"].startswith("Basic ") for r in seen)


def test_an_ado_refusal_is_not_checked_not_empty():
    snap = AdoDefectSource(_ado(lambda req: httpx.Response(401)), links={}).snapshot(set())
    assert snap.status == "not_checked" and "HTTP 401" in snap.reason and not snap.defects


def test_seeding_is_labelled_synthetic_and_safe_to_rerun():
    posted = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/wiql"):
            assert TAG in json.loads(req.content)["query"]
            return httpx.Response(200, json={"workItems": [{"id": 5}]})
        if req.method == "GET":
            return httpx.Response(
                200, json={"value": [{"id": 5, "fields": {"System.Title": BUGS[0].title}}]}
            )
        assert req.headers["Content-Type"] == "application/json-patch+json"
        posted.append(json.loads(req.content))
        return httpx.Response(200, json={"id": 100 + len(posted)})

    lines = seed(_ado(handler), ORG)
    assert lines[0].startswith("exists") and len(posted) == len(BUGS) - 1
    for ops in posted:
        fields = {o["path"]: o["value"] for o in ops}
        assert fields["/fields/System.Title"].startswith("[SYNTHETIC]")
        assert fields["/fields/System.Tags"] == TAG
        assert "not observed in the AUT" in fields["/fields/Microsoft.VSTS.TCM.ReproSteps"]
    linked = [o for ops in posted for o in ops if o["path"] == "/relations/-"]
    assert linked and linked[0]["value"]["url"] == f"{ORG}/_apis/wit/workItems/169"


# --- end to end (replay) --------------------------------------------------------------------


def test_a_replay_run_records_the_snapshot_and_weighs_it_before_execution(tmp_path):
    fixture = tmp_path / "replay" / "none"
    fixture.mkdir(parents=True)
    (fixture / "defects.json").write_text(_snap(SIGN_IN, FEE).model_dump_json(), "utf-8")
    shutil.copy(DEMO_DECISIONS, tmp_path / "decisions.yaml")
    out = start(
        RunConfig(
            run_id="d1",
            mode="replay",
            fixture_set="none",
            replay_root=str(tmp_path / "replay"),
            decisions_path=str(tmp_path / "decisions.yaml"),
            registry_path=str(tmp_path / "reg.json"),
            auto_approve=True,
        ),
        AutoApproveGate(),
        runs_root=tmp_path / "runs",
    )
    bundle = json.loads(Path(out.bundle).read_text("utf-8"))
    assert bundle["defects"]["snapshot"]["status"] == "checked"
    assert bundle["defects"]["analysis"]["blocked_paths"] == {"sign_in_ui": [901]}
    plan = bundle["readiness"]["plan"]
    dim = next(d for d in plan["dimensions"] if d["name"] == "open_defects")
    assert "open_defect_blocks_tier" in dim["triggers"]
    # nothing was recorded, so every observation is missing: the UI-tier ones on servicing
    # tests are labelled with the sign-in bug that explains them, still MISSING_EVIDENCE
    ui = [
        f
        for f in bundle["findings"]
        if f["source"].startswith("ui") and 901 in f.get("known_defects", [])
    ]
    assert ui and {f["classification"] for f in ui} == {"MISSING_EVIDENCE"}
    assert out.verdict == "RED"  # missing evidence is never a pass, known defect or not
    steps = [r.step for r in read_records(Path(out.run_dir) / "audit.jsonl")]
    assert steps.index("ingest_defects") < steps.index("analyse")
    assert (Path(out.run_dir) / "defects.json").exists()
    assert "Open defects" in Path(out.html).read_text("utf-8")
