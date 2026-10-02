"""Typed BRD records and the rule-constant -> requirement dependency map."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from stlc.config import Rules, Scope

Family = Literal["BR", "FR-O", "FR-S", "FR-A", "FR-C", "NFR", "AC", "NEG"]
_FAMILY_RE = re.compile(r"^(BR|FR-[OSAC]|NFR|AC|NEG)-?\d+$")
_MONEY_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)")


def family_of(req_id: str) -> Family:
    """Map a BRD ID such as ``FR-S6`` or ``NEG-38`` to its family."""
    m = _FAMILY_RE.match(req_id)
    if not m:
        raise ValueError(f"not a BRD requirement id: {req_id}")
    return m.group(1)  # type: ignore[return-value]


def stated_amounts(text: str) -> tuple[Decimal, ...]:
    """Dollar amounts stated in a criterion, in order of appearance (e.g. NEG-38's $142.42)."""
    return tuple(Decimal(m.group(1).replace(",", "")) for m in _MONEY_RE.finditer(text))


class Requirement(BaseModel):
    """One BRD requirement, keyed by the BRD's own ID."""

    model_config = ConfigDict(frozen=True)

    id: str
    family: Family
    section: str  # BRD <section id>, e.g. "decisioning"
    subsection: str | None = None  # nearest <h3> heading, e.g. "Cash advance"
    text: str
    stated_amounts: tuple[Decimal, ...] = ()
    decided: bool = False  # listed under "Decided ... (formerly open questions)"
    out_of_scope_reason: str | None = None

    @property
    def in_scope(self) -> bool:
        return self.out_of_scope_reason is None


class Persona(BaseModel):
    """A §3 golden-data persona and its documented expected outcome."""

    model_config = ConfigDict(frozen=True)

    name: str
    customer_id: str
    requested: Decimal | None
    annual_income: Decimal
    credit_score: int
    monthly_debt: Decimal
    bank_verified: bool
    expected: str  # raw BRD text, e.g. "Decline · DTI"
    expected_decision: Literal["Approve", "Decline", "Counter-Offer", "RFAI"] | None


class BrdDocument(BaseModel):
    """Parsed BRD: requirements, personas and the published constant tables."""

    model_config = ConfigDict(frozen=True)

    title: str
    version: str
    spec_version: str  # snapshot variant ingested ("v1.0" | "pre_correction")
    sha256: str
    requirements: dict[str, Requirement]
    personas: tuple[Persona, ...]
    thresholds: dict[str, Decimal]  # §4 threshold table, constant -> value
    tiers: tuple[dict[str, Decimal | str], ...]  # §4 pricing tier table
    declared_neg_count: int | None = None  # "· 46 criteria" dateline, for integrity checks
    dependency_map: dict[str, tuple[str, ...]] = Field(default_factory=dict)

    def ids(self, family: Family | None = None) -> list[str]:
        """Requirement IDs (optionally one family) in document order."""
        return [r.id for r in self.requirements.values() if family is None or r.family == family]


def apply_scope(reqs: dict[str, Requirement], scope: Scope) -> dict[str, Requirement]:
    """Stamp out-of-scope reasons onto requirements per ``scope.yaml``."""
    return {
        rid: r.model_copy(update={"out_of_scope_reason": scope.reason_for(rid)})
        for rid, r in reqs.items()
    }


def build_dependency_map(reqs: dict[str, Requirement], rules: Rules) -> dict[str, tuple[str, ...]]:
    """Rule constant -> requirement IDs whose text depends on it (regex + explicit links)."""
    out: dict[str, tuple[str, ...]] = {}
    for constant, dep in rules.dependencies.items():
        patterns = [re.compile(p, re.I) for p in dep.patterns]
        hits = [rid for rid, r in reqs.items() if any(p.search(r.text) for p in patterns)]
        for rid in rules.explicit_dependencies.get(constant, ()):
            if rid in reqs and rid not in hits:
                hits.append(rid)
        out[constant] = tuple(sorted(hits, key=list(reqs).index))
    return out


class Drift(BaseModel):
    """A rule constant whose configured value differs from the BRD's published value."""

    constant: str
    brd_value: str
    configured_value: str


def check_rules_against_brd(brd: BrdDocument, rules: Rules) -> list[Drift]:
    """Compare ``rules.yaml`` with the BRD's §4 tables. Empty list means no drift."""
    drift: list[Drift] = []
    for name, brd_value in brd.thresholds.items():
        try:
            configured = Decimal(str(rules.constant(name)))
        except KeyError:
            drift.append(
                Drift(constant=name, brd_value=str(brd_value), configured_value="<missing>")
            )
            continue
        if configured != brd_value:
            drift.append(
                Drift(constant=name, brd_value=str(brd_value), configured_value=str(configured))
            )
    cfg_tiers = {t.name: t for t in rules.underwriting.tiers}
    for row in brd.tiers:
        t = cfg_tiers.get(str(row["name"]))
        for field in ("min_score", "max_dti", "apr"):
            brd_v = Decimal(str(row[field]))
            cfg_v = Decimal(str(getattr(t, field))) if t else None
            if cfg_v != brd_v:
                drift.append(
                    Drift(
                        constant=f"tier {row['name']}.{field}",
                        brd_value=str(brd_v),
                        configured_value=str(cfg_v) if cfg_v is not None else "<missing>",
                    )
                )
    return drift
