"""classify_failures: deterministic classification of every reconciliation problem.

No LLM decides anything here. Each finding is one scenario field or one evidence source,
classified by fixed rules over the evidence (docs/DECISIONS.md D13):

* ``PRODUCT_DEFECT`` - an AUT value (API or any UI source) disagrees with the oracle, and the
  BRD criterion bound to that field (if any) agrees with the oracle.
* ``SPEC_OR_ORACLE_DISCREPANCY`` - a criterion's stated amount disagrees with the oracle. The
  human decides which is wrong; it is never filed as a defect. An AUT value matching neither
  is additionally a product defect.
* ``FLAKY`` - stability: a pass that needed a retry after a failure, or a UI source that never
  showed an anchor field on any attempt while every other source matches the oracle (B15).
* ``EVIDENCE_GAP`` - a UI field dropped at Kane authoring (disclosed) whose API value matches
  the oracle: the requirement keeps evidence on another tier.
* ``MISSING_EVIDENCE`` - anything else not observed. Never a pass.
* ``TOOL_DISAGREEMENT`` - Kane and Playwright read different values for the same field.
* ``UNDETERMINED`` - the spec gives no expected value (open question).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from stlc.brd.requirements import BrdDocument
from stlc.config import config_dir, spec_overlay
from stlc.execution.backend import ANCHOR_FIELDS, Observation
from stlc.execution.kane_adapter import testid_for
from stlc.execution.reconcile import Reconciliation, _eq, source_label
from stlc.scenarios import Scenario

Classification = Literal[
    "PRODUCT_DEFECT",
    "SPEC_OR_ORACLE_DISCREPANCY",
    "FLAKY",
    "EVIDENCE_GAP",
    "MISSING_EVIDENCE",
    "TOOL_DISAGREEMENT",
    "UNDETERMINED",
]
# Worst first: a scenario's (or requirement's) classification is its worst finding.
SEVERITY: tuple[str, ...] = (
    "PRODUCT_DEFECT",
    "MISSING_EVIDENCE",
    "TOOL_DISAGREEMENT",
    "SPEC_OR_ORACLE_DISCREPANCY",
    "UNDETERMINED",
    "EVIDENCE_GAP",
    "FLAKY",
)


class CriterionBinding(BaseModel):
    requirement: str
    kind: str
    inputs: dict[str, str]
    field: str
    amount: int  # index into the requirement's stated amounts


def load_criteria(path: Path | None = None) -> list[CriterionBinding]:
    raw = yaml.safe_load((path or config_dir() / "criteria.yaml").read_text(encoding="utf-8"))
    return [CriterionBinding.model_validate(b) for b in raw.get("bindings", [])]


def criteria_for(spec_version: str) -> list[CriterionBinding]:
    """The bindings of a spec version: its overlay replaces those of the requirements it names."""
    changed = spec_overlay(spec_version).get("criteria", {})
    kept = [b for b in load_criteria() if b.requirement not in changed]
    return kept + [CriterionBinding.model_validate(b) for bs in changed.values() for b in bs]


def criterion_for(
    s: Scenario, field: str, brd: BrdDocument, bindings: list[CriterionBinding]
) -> tuple[str, str] | None:
    """(requirement, stated value) of the criterion bound to this scenario field, if any."""
    for b in bindings:
        if (
            b.kind == s.kind
            and b.field == field
            and b.requirement in s.covers
            and all(s.inputs.get(k) == v for k, v in b.inputs.items())
        ):
            amounts = brd.requirements[b.requirement].stated_amounts
            try:
                return b.requirement, str(amounts[b.amount])
            except IndexError:
                return b.requirement, "<not stated>"
    return None


class Finding(BaseModel):
    id: str
    scenario_id: str
    requirements: list[str]
    classification: Classification
    field: str | None = None
    source: str | None = None  # "api", "ui:playwright:webkit", ...
    oracle: str | None = None
    criterion: str | None = None
    api: str | None = None
    ui: dict[str, str] = Field(default_factory=dict)
    ui_equals_api: bool | None = None
    critical: bool = False
    reason: str
    known_defects: list[int | str] = Field(default_factory=list)  # open defects on it (D24)
    derivation: list[str] = Field(default_factory=list)


def _parse_missing(item: str) -> tuple[str, str | None, str | None]:
    """reconcile's missing labels -> (tier, source, field)."""
    parts = item.split(":")
    if parts[0] == "api":
        return "api", "api", parts[1] if len(parts) > 1 else None
    if len(parts) == 1:
        return "ui", None, None
    source = ":".join(parts[1:3])
    return "ui", source, parts[3] if len(parts) > 3 else None


_DISPLAYED = re.compile(r"data-testid '([\w-]+)' is displayed")


def _anchor_never_rendered(attempts: list[Observation], kind: str) -> str | None:
    """The anchor field a UI source never showed on any attempt, if that is all that failed:
    either the harness did not observe it, or the flow's closing check that the anchor's
    element is displayed (D12) failed."""
    by_testid = {testid_for(kind, f): f for f in ANCHOR_FIELDS if _has_testid(kind, f)}
    fields: set[str] = set()
    for o in attempts:
        err = o.error or ""
        shown = _DISPLAYED.search(err)
        if o.status == "ok":
            return None
        if err.startswith("not observed:"):
            fields |= {f.strip() for f in err.removeprefix("not observed:").split(",")}
        elif shown and shown.group(1) in by_testid:
            fields.add(by_testid[shown.group(1)])
        else:
            return None
    return ", ".join(sorted(fields)) if fields and fields <= ANCHOR_FIELDS else None


def _has_testid(kind: str, field: str) -> bool:
    try:
        testid_for(kind, field)
    except KeyError:
        return False
    return True


def classify(
    scenarios: list[Scenario],
    recs: list[Reconciliation],
    observations: list[Observation],
    brd: BrdDocument,
    critical: set[str],
    max_retries: int,
    bindings: list[CriterionBinding] | None = None,
) -> list[Finding]:
    bindings = criteria_for(brd.spec_version) if bindings is None else bindings
    by_id = {s.id: s for s in scenarios}
    obs_by: dict[str, list[Observation]] = {}
    for o in observations:
        obs_by.setdefault(o.scenario_id, []).append(o)
    out: list[Finding] = []

    def add(s: Scenario, cls: Classification, reason: str, **kw) -> None:
        reqs = kw.pop("requirements", list(s.covers))
        out.append(
            Finding(
                id=f"F-{len(out) + 1:03d}",
                scenario_id=s.id,
                requirements=reqs,
                classification=cls,
                critical=bool(critical & set(reqs)),
                reason=reason,
                derivation=list(s.derivation),
                **kw,
            )
        )

    for r in recs:
        s = by_id[r.scenario_id]
        obs = obs_by.get(s.id, [])
        if r.status == "UNDETERMINED":
            add(s, "UNDETERMINED", f"the spec gives no expected value: {'; '.join(r.notes)}")
            continue
        checks = {fc.field: fc for fc in r.fields}

        # Spec vs oracle: checked on the expectation itself, whatever the AUT did.
        for field in s.expected:
            crit = criterion_for(s, field, brd, bindings)
            if crit is None or _eq(crit[1], s.expected[field]):
                continue
            fc = checks.get(field)
            aut = ([fc.api] if fc.api else []) + list(fc.ui.values()) if fc else []
            add(
                s,
                "SPEC_OR_ORACLE_DISCREPANCY",
                f"{crit[0]} states {crit[1]} for {field}; the oracle computes "
                f"{s.expected[field]}" + (f"; the AUT shows {', '.join(aut)}" if aut else ""),
                requirements=[crit[0]],
                field=field,
                oracle=s.expected[field],
                criterion=crit[1],
                api=fc.api if fc else None,
                ui=dict(fc.ui) if fc else {},
                ui_equals_api=fc.ui_equals_api if fc else None,
            )
            if fc and any(not _eq(v, s.expected[field]) and not _eq(v, crit[1]) for v in aut):
                add(
                    s,
                    "PRODUCT_DEFECT",
                    f"{field}: the AUT shows {', '.join(aut)}, matching neither the oracle "
                    f"({s.expected[field]}) nor {crit[0]} ({crit[1]})",
                    field=field,
                    oracle=s.expected[field],
                    criterion=crit[1],
                    api=fc.api,
                    ui=dict(fc.ui),
                    ui_equals_api=fc.ui_equals_api,
                )
            checks.pop(field, None)  # classified above; not a plain oracle mismatch

        # AUT vs oracle.
        for fc in checks.values():
            if fc.oracle_match_api is not False and fc.oracle_match_ui is not False:
                continue
            wrong = (["api"] if fc.oracle_match_api is False else []) + [
                k for k, v in fc.ui.items() if not _eq(v, fc.oracle)
            ]
            add(
                s,
                "PRODUCT_DEFECT",
                f"{fc.field}: oracle {fc.oracle}; "
                + ", ".join(f"{k} {_shown(fc.api if k == 'api' else fc.ui[k])}" for k in wrong)
                + (
                    " (UI equals API, both disagree with the oracle)"
                    if fc.ui_equals_api and fc.oracle_match_api is False
                    else ""
                ),
                field=fc.field,
                source=", ".join(wrong),
                oracle=fc.oracle,
                api=fc.api,
                ui=dict(fc.ui),
                ui_equals_api=fc.ui_equals_api,
            )

        # Kane vs Playwright on the same field.
        for fc in r.fields:
            kane = {k: v for k, v in fc.ui.items() if k.startswith("kane:")}
            pw = {k: v for k, v in fc.ui.items() if k.startswith("playwright:")}
            if kane and pw and any(not _eq(a, b) for a in kane.values() for b in pw.values()):
                add(
                    s,
                    "TOOL_DISAGREEMENT",
                    f"{fc.field}: Kane read "
                    + ", ".join(f"{k} {v}" for k, v in kane.items())
                    + "; Playwright read "
                    + ", ".join(f"{k} {v}" for k, v in pw.items()),
                    field=fc.field,
                    oracle=fc.oracle,
                    ui=dict(fc.ui),
                )

        # Missing evidence: stability, a covered gap, or a plain gap.
        dropped = {
            f for o in obs if o.engine == "kane" for f in o.raw.get("dropped_fields", []) or []
        }
        gap_fields: set[str] = set()
        defects = [f for f in out if f.classification == "PRODUCT_DEFECT" and f.scenario_id == s.id]
        clean = not defects
        absent: list[str] = []
        for item in r.missing:
            tier, source, field = _parse_missing(item)
            if tier == "ui" and field and field in dropped:
                if field in gap_fields:
                    continue
                gap_fields.add(field)
                fc = next((c for c in r.fields if c.field == field), None)
                if fc is not None and fc.oracle_match_api:
                    add(
                        s,
                        "EVIDENCE_GAP",
                        f"{field}: dropped at Kane authoring (misread, disclosed), so no UI "
                        f"source shows it; the API shows {fc.api}, matching the oracle",
                        field=field,
                        source="ui",
                        oracle=fc.oracle,
                        api=fc.api,
                    )
                else:
                    add(
                        s,
                        "MISSING_EVIDENCE",
                        f"{field}: dropped at Kane authoring and no other tier shows it "
                        "matching the oracle",
                        field=field,
                        source="ui",
                    )
                continue
            if tier == "ui" and source and field is None:
                attempts = [o for o in obs if o.tier == "ui" and source_label(o) == source]
                anchor = _anchor_never_rendered(attempts, s.kind)
                others_ok = any(
                    source_label(o) != source and o.status == "ok" for o in obs if o.tier == "ui"
                )
                if anchor and others_ok and clean:
                    add(
                        s,
                        "FLAKY",
                        f"stability: {source} never showed {anchor} in {len(attempts)} "
                        "attempt(s) while every other source matches the oracle",
                        source=source,
                        field=anchor,
                    )
                    continue
            if field and defects:
                # The AUT took another branch (a decline has no APR): part of the defect.
                absent.append(item)
                continue
            add(
                s,
                "MISSING_EVIDENCE",
                f"no usable evidence from {item}",
                source=source or tier,
                field=field,
            )
        if absent:
            defects[
                0
            ].reason += f"; also absent, as the AUT took another branch: {', '.join(absent)}"

        if r.flaky or r.retries > max_retries:
            add(
                s,
                "FLAKY",
                "stability: "
                + ("a source failed, then passed on retry; " if r.flaky else "")
                + f"{r.retries} retr{'y' if r.retries == 1 else 'ies'} in total",
            )
    return out


def _shown(v: str | None) -> str:
    return v if v else "(not shown)"


def worst(classes: list[str]) -> str:
    """The most severe classification in ``classes``; PASS when there is none."""
    for c in SEVERITY:
        if c in classes:
            return c
    return "PASS"
