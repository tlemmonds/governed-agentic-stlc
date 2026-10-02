"""BRD ingest: ID coverage, tables, personas, snapshot variants, dependency map."""

from __future__ import annotations

from decimal import Decimal

from stlc.brd import check_rules_against_brd, ingest
from stlc.brd.fetch import load_snapshot, make_pre_correction

M = Decimal


def _expect(prefix: str, numbers) -> set[str]:
    return {f"{prefix}{n}" for n in numbers}


def test_all_brd_id_families_are_parsed():
    brd = ingest()
    ids = set(brd.requirements)
    assert _expect("BR-0", range(1, 8)) <= ids
    assert _expect("FR-O", range(1, 11)) <= ids
    assert _expect("FR-S", range(1, 10)) <= ids
    assert _expect("FR-A", range(1, 4)) <= ids
    assert _expect("NFR-0", range(1, 6)) <= ids
    assert {f"AC-{n:02d}" for n in range(1, 12)} <= ids


def test_neg_count_matches_the_brd_dateline():
    brd = ingest()
    negs = brd.ids("NEG")
    assert brd.declared_neg_count == 46
    assert len(negs) == 46
    assert {"NEG-01", "NEG-11", "NEG-17", "NEG-26", "NEG-38", "NEG-56"} <= set(negs)
    assert "NEG-07" not in negs  # the BRD numbering is non-contiguous


def test_rules_yaml_matches_published_constants(rules):
    assert check_rules_against_brd(ingest(), rules) == []


def test_drift_is_detected_when_a_constant_changes(rules):
    drift = check_rules_against_brd(ingest(), rules.with_overrides({"INCOME_MULTIPLE_CAP": "0.60"}))
    assert [d.constant for d in drift] == ["INCOME_MULTIPLE_CAP"]


def test_personas_parsed_from_section_3():
    by_id = {p.customer_id: p for p in ingest().personas}
    assert by_id["C1002"].requested == M("30000") and by_id["C1002"].annual_income == M("40000")
    assert by_id["C1005"].bank_verified is False
    assert by_id["C1003"].expected == "Decline · DTI"
    assert by_id["C2001"].expected_decision is None  # servicing hero, not an underwriting case


def test_neg38_states_the_corrected_value():
    neg38 = ingest().requirements["NEG-38"]
    assert neg38.stated_amounts[-1] == M("142.42")
    assert neg38.subsection == "Payment"


def test_pre_correction_variant_states_142_41_and_has_no_12c():
    brd = ingest("pre_correction")
    assert brd.requirements["NEG-38"].stated_amounts[-1] == M("142.41")
    assert 'id="neg38-correction"' not in load_snapshot("pre_correction")
    # Everything else is unchanged.
    v1 = ingest()
    assert set(brd.requirements) == set(v1.requirements)
    changed = [r for r in brd.requirements if brd.requirements[r].text != v1.requirements[r].text]
    assert changed == ["NEG-38"]


def test_pre_correction_fixture_is_derived_from_the_v1_snapshot():
    assert make_pre_correction(load_snapshot("v1.0")) == load_snapshot("pre_correction")


def test_decided_criteria_are_flagged():
    brd = ingest()
    assert {r.id for r in brd.requirements.values() if r.decided} == {
        "NEG-11",
        "NEG-17",
        "NEG-26",
        "NEG-36",
        "NEG-42",
    }


def test_out_of_scope_requirements_are_marked_with_reason():
    reqs = ingest().requirements
    assert not reqs["AC-09"].in_scope and "chat" in reqs["AC-09"].out_of_scope_reason.lower()
    assert not reqs["AC-07"].in_scope
    assert reqs["AC-02"].in_scope and reqs["BR-05"].in_scope


def test_dependency_map_for_income_multiple_cap():
    deps = set(ingest().dependency_map["INCOME_MULTIPLE_CAP"])
    # Kickoff spec §12 impact list (the persona C1002 comes from oracle re-evaluation, Phase 5).
    assert {"BR-05", "BR-07", "AC-06", "NEG-09", "NEG-10"} <= deps
    assert "AC-02" not in deps


def test_dependency_map_for_fee():
    deps = set(ingest().dependency_map["CASH_ADVANCE_FEE_PCT"])
    assert {"FR-S5", "FR-S6", "AC-02", "AC-03", "NEG-26", "NEG-30"} <= deps
    assert "BR-05" not in deps
