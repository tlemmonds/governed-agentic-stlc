"""Kickoff spec §12 and §14 acceptance: replaying each recorded preset produces the verdict and
findings in tests/expected_findings.yaml, through the full Phase 5 gate (classify_failures,
build_rtm, confidence_gate). expected_findings.yaml is test-only; pipeline code never reads it.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
import yaml

from stlc.config import REPO_ROOT
from stlc.execution.reconcile import normalize
from stlc.hitl import AutoApproveGate, DecisionStore
from stlc.runner import RunConfig, start

REPLAY = REPO_ROOT / "fixtures" / "replay"
DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"
REGISTRY = REPO_ROOT / "scenarios" / "registry.json"
EXPECTED = yaml.safe_load((Path(__file__).parent / "expected_findings.yaml").read_text("utf-8"))[
    "expected_runs"
]
HUMAN = "human:Test Reviewer"


class ScriptedGate:
    """TEST-ONLY stand-in for a named human at HITL-2a/2b."""

    def __init__(self, **answers):
        self.answers, self.seen = answers, []

    def respond(self, payload):
        self.seen.append(payload)
        answer = self.answers[payload["kind"]]
        return answer(payload) if callable(answer) else answer


def _run(root: Path, preset: str, spec: str = "current", gate=None, decisions=None) -> dict:
    if not (REPLAY / preset / "observations.jsonl").exists():
        pytest.skip(f"no recorded fixtures for {preset}")
    if decisions is None:
        decisions = root / "decisions.yaml"
        shutil.copy(DEMO_DECISIONS, decisions)
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy(REGISTRY, root / "reg.json")  # the committed SC-### IDs
    cfg = RunConfig(
        run_id=f"{preset}-{spec}",
        mode="replay",
        spec_version=spec,
        fixture_set=preset,
        decisions_path=str(decisions),
        registry_path=str(root / "reg.json"),
        auto_approve=gate is None,
        metadata={"aut_bug_preset": preset},
    )
    out = start(cfg, gate or AutoApproveGate(), runs_root=root / "runs")
    assert out.status == "complete", out.halt_reason
    bundle = json.loads(Path(out.bundle).read_text("utf-8"))
    bundle["_html"] = Path(out.html).read_text("utf-8")
    return bundle


@pytest.fixture(scope="module")
def runs(tmp_path_factory) -> dict[str, dict]:
    cache: dict[str, dict] = {}

    def get(preset: str, spec: str = "current") -> dict:
        key = f"{preset}/{spec}"
        if key not in cache:
            cache[key] = _run(tmp_path_factory.mktemp(preset), preset, spec)
        return cache[key]

    return get


_TOKEN = re.compile(r"Counter-Offer|Approve|Decline|RFAI|\d[\d,]*(?:\.\d+)?")


def _tokens(text: str) -> set[str]:
    return {normalize(t) for t in _TOKEN.findall(text)}


def _aut_values(f: dict) -> set[str]:
    return {normalize(v) for v in [f["api"], *f["ui"].values()] if v is not None}


def _matches(f: dict, exp: dict) -> bool:
    if exp["requirement"] not in f["requirements"]:
        return False
    if f["classification"] != exp["classification"]:
        return False
    if normalize(f["oracle"] or "") not in _tokens(exp["oracle"]):
        return False
    if "aut" in exp and not _aut_values(f) & _tokens(exp["aut"]):
        return False
    if "ui" in exp and not {normalize(v) for v in f["ui"].values()} & _tokens(exp["ui"]):
        return False
    return "api" not in exp or normalize(f["api"] or "") in _tokens(exp["api"])


@pytest.mark.parametrize("preset", ["none", "demo-red", "flaky"])
def test_replayed_preset_gets_its_expected_verdict(runs, preset):
    bundle = runs(preset)
    assert bundle["verdict"]["proposed"] == EXPECTED[preset]["verdict"]
    # auto-approve: the verdict is reported but never final (NOT HUMAN SIGNED)
    assert bundle["verdict"]["final"] is None and bundle["verdict"]["status"] == "UNSIGNED"
    assert "NOT HUMAN SIGNED" in bundle["_html"]
    assert bundle["rtm"] and bundle["findings"] is not None


def test_none_is_green_with_complete_traceability(runs):
    bundle = runs("none")
    assert bundle["findings"] == [] and bundle["gate"]["hard_blockers"] == []
    rows = {r["requirement"]: r for r in bundle["rtm"]["rows"]}
    assert bundle["rtm"]["orphan_requirements"] == []
    assert bundle["rtm"]["orphan_scenarios"] == []
    for rid in ("BR-04", "BR-06", "NEG-11", "NEG-17"):  # unreachable, not a UI coverage gap
        assert rows[rid]["status"] == "UNREACHABLE_BY_DESIGN"
        assert {"ENGINE_UNIT", "UNREACHABLE_BY_DESIGN"} <= set(rows[rid]["evidence"])
    nfr04 = rows["NFR-04"]
    assert nfr04["status"] == "ATTESTED" and nfr04["evidence"] == ["ATTESTATION"]
    assert nfr04["attestation"]["attested_by"] == "Todd Lemmonds"
    assert rows["FR-O1"]["status"] == "OUT_OF_SCOPE" and "D14" in rows["FR-O1"]["scope_reason"]
    assert rows["AC-02"]["evidence"] == ["API", "UI"] and rows["AC-02"]["kane"] == "pass"
    assert rows["AC-02"]["critical"] is True


def test_demo_red_surfaces_the_real_defects_on_their_requirements(runs):
    bundle = runs("demo-red")
    findings = bundle["findings"]
    assert "oracle_mismatch_classified_PRODUCT_DEFECT" in bundle["gate"]["hard_blockers"]
    for exp in EXPECTED["demo-red"]["findings"]:
        hits = [f for f in findings if _matches(f, exp)]
        assert hits, f"no finding for {exp}"
        if "ui_equals_api" in exp:
            # B08's property: UI equals API, both wrong (a UI-to-API reconcile alone misses
            # it). NEG-38's own scenario is API-only, so the property is checked on any
            # defect with the same oracle and AUT values.
            same = [
                f
                for f in findings
                if f["classification"] == "PRODUCT_DEFECT"
                and normalize(f["oracle"] or "") in _tokens(exp["oracle"])
                and _aut_values(f) & _tokens(exp["aut"] if "aut" in exp else exp["ui"])
                and f["ui_equals_api"] is not None
            ]
            assert same and all(f["ui_equals_api"] is exp["ui_equals_api"] for f in same), exp
    assert not [f for f in findings if f["classification"] == "SPEC_OR_ORACLE_DISCREPANCY"]
    rows = {r["requirement"]: r for r in bundle["rtm"]["rows"]}
    assert rows["NEG-03"]["classification"] == "PRODUCT_DEFECT"
    assert "SC-134" in rows["NEG-03"]["scenarios"] and rows["AC-04"]["kane"] == "fail"


def test_defects_are_drafted_never_filed(runs):
    bundle = runs("demo-red")
    drafts = bundle["defect_drafts"]
    defects = {f["id"] for f in bundle["findings"] if f["classification"] == "PRODUCT_DEFECT"}
    assert {d["finding_id"] for d in drafts} == defects
    assert {d["status"] for d in drafts} == {"draft - not filed"}


def test_flaky_is_yellow_for_stability_with_no_product_defect(runs):
    bundle = runs("flaky")
    exp = EXPECTED["flaky"]
    gate = bundle["gate"]
    assert gate["hard_blockers"] == []
    assert any(exp["reason_contains"] in r for r in gate["reasons"])
    classes = [f["classification"] for f in bundle["findings"]]
    assert classes.count("PRODUCT_DEFECT") == exp["product_defects"]
    flaky = [f for f in bundle["findings"] if f["classification"] == "FLAKY"]
    assert flaky and {f["source"] for f in flaky} == {"playwright:webkit"}
    assert "persistent_browser_failure" in gate["soft"]
    # D13 (1): the APR Kane misread is a disclosed gap the API tier covers -> YELLOW, not RED.
    gaps = [f for f in bundle["findings"] if f["classification"] == "EVIDENCE_GAP"]
    assert [(f["scenario_id"], f["field"]) for f in gaps] == [("SC-134", "apr")]


def test_pre_correction_is_a_spec_discrepancy_not_a_defect(runs):
    bundle = runs("none", "pre_correction")
    exp = EXPECTED["pre_correction"]
    assert bundle["verdict"]["proposed"] == exp["verdict"]
    assert bundle["gate"]["soft"] == ["spec_or_oracle_discrepancy"]
    for e in exp["findings"]:
        f = next(f for f in bundle["findings"] if e["requirement"] in f["requirements"])
        assert f["classification"] == e["classification"]
        assert (f["criterion"], f["oracle"], f["api"]) == (e["criterion"], e["oracle"], e["aut"])
        assert any("142.4206834" in line for line in f["derivation"])  # full precision shown
    assert not [f for f in bundle["findings"] if f["classification"] == "PRODUCT_DEFECT"]
    assert bundle["defect_drafts"] == []


def test_without_an_attestation_none_holds_at_yellow_until_a_human_attests(tmp_path):
    decisions = tmp_path / "decisions.yaml"
    raw = yaml.safe_load(DEMO_DECISIONS.read_text("utf-8"))
    raw.pop("attestations")
    decisions.write_text(yaml.safe_dump(raw), encoding="utf-8")

    auto = _run(tmp_path / "auto", "none", decisions=decisions)
    assert auto["verdict"]["proposed"] == "YELLOW"
    assert auto["gate"]["soft"] == ["attestation_pending"]
    assert auto["gate"]["attestation_required"] == ["NFR-04"]

    gate = ScriptedGate(
        review={"decision": "approve", "actor": HUMAN},
        signoff={
            "decision": "sign",
            "actor": HUMAN,
            "attestations": {"NFR-04": "Passwords are hashed; I checked the AUT source."},
        },
    )
    signed = _run(tmp_path / "human", "none", gate=gate, decisions=decisions)
    assert gate.seen[-1]["attestation_required"] == ["NFR-04"]
    assert signed["verdict"]["proposed"] == "GREEN" and signed["verdict"]["final"] == "GREEN"
    assert signed["verdict"]["status"] == "SIGNED" and signed["verdict"]["human_signed"]
    stored = DecisionStore(decisions).attestations()["NFR-04"]
    assert stored.attested_by == "Test Reviewer" and stored.source.startswith("hitl_2b run")
    assert DecisionStore(decisions).get("Q-FR-S8-payment-equals-interest")  # kept


def test_only_a_named_human_can_attest(tmp_path):
    decisions = tmp_path / "decisions.yaml"
    raw = yaml.safe_load(DEMO_DECISIONS.read_text("utf-8"))
    raw.pop("attestations")
    decisions.write_text(yaml.safe_dump(raw), encoding="utf-8")
    gate = ScriptedGate(
        review={"decision": "approve", "actor": HUMAN},
        signoff={
            "decision": "sign",
            "actor": "auto-approve (non-human)",
            "attestations": {"NFR-04": "trust me"},
        },
    )
    cfg = RunConfig(
        run_id="attest",
        mode="replay",
        fixture_set="none",
        decisions_path=str(decisions),
        registry_path=str(tmp_path / "reg.json"),
    )
    out = start(cfg, gate, runs_root=tmp_path / "runs")
    assert out.status == "failed_closed" and "named human" in out.halt_reason
