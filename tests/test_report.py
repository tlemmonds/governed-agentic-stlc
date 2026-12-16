"""The published report (kickoff spec §11): one self-contained HTML file rendered from
bundle.json alone, with the verdict and signer, gate reasons, findings, the RTM, coverage
before/after with uncovered tuples, edit rate and an audit excerpt."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from stlc.config import REPO_ROOT
from stlc.hitl import AutoApproveGate
from stlc.report.pairs import pair_grid
from stlc.report.render import render_html
from stlc.runner import RunConfig, start

DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"
REGISTRY = REPO_ROOT / "scenarios" / "registry.json"


@pytest.fixture(scope="module")
def reports(tmp_path_factory):
    out = {}
    for preset, spec in [("demo-red", "current"), ("none", "pre_correction")]:
        root = tmp_path_factory.mktemp(preset)
        shutil.copy(DEMO_DECISIONS, root / "decisions.yaml")
        shutil.copy(REGISTRY, root / "reg.json")
        cfg = RunConfig(
            run_id=f"report-{spec}",
            mode="replay",
            spec_version=spec,
            fixture_set=preset,
            decisions_path=str(root / "decisions.yaml"),
            registry_path=str(root / "reg.json"),
            auto_approve=True,
            metadata={"aut_bug_preset": preset},
        )
        res = start(cfg, AutoApproveGate(), runs_root=root / "runs")
        bundle = json.loads(Path(res.bundle).read_text("utf-8"))
        out[preset] = (bundle, Path(res.html).read_text("utf-8"))
    return out


def test_report_is_self_contained_and_rendered_from_the_bundle_alone(reports):
    bundle, html = reports["demo-red"]
    assert html == render_html(bundle)
    assert not re.search(r"""(src|href)=['"]?(https?:)?//""", html)  # no external assets
    assert "<script" not in html


def test_report_shows_verdict_signer_and_every_section(reports):
    _, html = reports["demo-red"]
    assert "class='banner RED'" in html and "NOT HUMAN SIGNED" in html
    assert "auto-approve (non-human)" in html
    for section in (
        "Gate",
        "Findings",
        "Requirements traceability",
        "Combinatorial coverage",
        "Human accountability",
        "Execution evidence",
        "Audit",
    ):
        assert f">{section}</h2>" in html
    assert "oracle_mismatch_classified_PRODUCT_DEFECT" in html
    assert "9,500.00" in html and "921.33" in html  # B09 UI value, B08 value
    assert "human edit rate at HITL-2a" in html
    assert "left uncovered" in html and "income=23999.99" in html  # tuples before gap-fill
    assert "Declared out of scope" in html and "UNREACHABLE_BY_DESIGN" in html


def test_bug_preset_appears_only_in_the_run_metadata_footer(reports):
    _, html = reports["demo-red"]
    body, footer = html.split(">Run metadata</h2>")
    assert "demo-red" not in body and "demo-red" in footer


def test_spec_issue_shows_the_full_precision_computation(reports):
    _, html = reports["none"]
    assert "Spec issue routed to a human" in html
    assert "142.4206834" in html and "No defect is filed" in html


def test_pairwise_grid_matches_the_engines_own_figures(reports):
    """D28: one cell per valid pair, before and after gap-fill, from the bundle alone."""
    bundle, _ = reports["demo-red"]
    html_ = pair_grid(bundle)
    designed, approved = re.findall(r"<div class='pane p-\d'>(.*?)</table>", html_, re.S)
    t2 = bundle["coverage"]["t2"]
    for pane, rep in ((designed, t2["before"]), (approved, t2["approved"])):
        gaps = len(re.findall(r"<td class=n0 ", pane))
        cells = len(re.findall(r"<td class=n\d ", pane))
        assert (cells, cells - gaps) == (rep["total"], rep["covered"])
    assert "cannot occur" in approved


def test_pairwise_grid_is_left_out_when_the_numbers_disagree(reports):
    bundle = json.loads(json.dumps(reports["demo-red"][0]))
    bundle["coverage"]["t2"]["approved"]["covered"] -= 1
    assert pair_grid(bundle) == ""
