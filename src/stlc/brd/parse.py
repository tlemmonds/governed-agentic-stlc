"""Parse the BRD HTML into typed records keyed by the BRD's own IDs."""

from __future__ import annotations

import re
from decimal import Decimal

from bs4 import BeautifulSoup, Tag

from stlc.brd.fetch import load_snapshot, sha256_text
from stlc.brd.requirements import (
    BrdDocument,
    Persona,
    Requirement,
    apply_scope,
    build_dependency_map,
    family_of,
    stated_amounts,
)
from stlc.config import Rules, Scope, default_rules, load_scope

_DECISIONS = ("Counter-Offer", "Approve", "Decline", "RFAI")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _num(text: str) -> Decimal | None:
    t = text.strip().replace(",", "").replace("$", "").replace("%", "")
    return Decimal(t) if re.fullmatch(r"-?\d+(\.\d+)?", t) else None


def _subsection_of(dl: Tag) -> str | None:
    h3 = dl.find_previous_sibling("h3")
    return _clean(h3.get_text()) if h3 else None


def _parse_requirements(soup: BeautifulSoup) -> dict[str, Requirement]:
    reqs: dict[str, Requirement] = {}
    for dl in soup.select("dl.reqs"):
        section = dl.find_parent("section")
        section_id = section.get("id", "") if section else ""
        subsection = _subsection_of(dl)
        decided = bool(subsection and subsection.lower().startswith("decided"))
        for dt in dl.find_all("dt"):
            rid = _clean(dt.get_text())
            dd = dt.find_next_sibling("dd")
            text = _clean(dd.get_text(" ")) if dd else ""
            text = re.sub(r"\s+([.,;:)])", r"\1", text)
            if rid in reqs:
                raise ValueError(f"duplicate requirement id in BRD: {rid}")
            reqs[rid] = Requirement(
                id=rid,
                family=family_of(rid),
                section=section_id,
                subsection=subsection,
                text=text,
                stated_amounts=stated_amounts(text),
                decided=decided,
            )
    return reqs


def _table_after(soup: BeautifulSoup, section_id: str, heading: str | None = None) -> Tag:
    section = soup.find("section", id=section_id)
    if section is None:
        raise ValueError(f"BRD section {section_id!r} not found")
    anchor = section
    if heading:
        anchor = next(h for h in section.find_all("h3") if heading.lower() in h.get_text().lower())
    table = anchor.find_next("table")
    if table is None:
        raise ValueError(f"no table in section {section_id!r} / {heading!r}")
    return table


def _rows(table: Tag) -> list[list[str]]:
    body = table.find("tbody") or table
    return [[_clean(td.get_text(" ")) for td in tr.find_all("td")] for tr in body.find_all("tr")]


def _parse_personas(soup: BeautifulSoup) -> tuple[Persona, ...]:
    personas = []
    for cells in _rows(_table_after(soup, "users")):
        name, cid, requested, income, score, debt, bank, expected = cells
        decision = next((d for d in _DECISIONS if expected.startswith(d)), None)
        personas.append(
            Persona(
                name=name,
                customer_id=cid,
                requested=_num(requested),
                annual_income=_num(income),
                credit_score=int(_num(score)),
                monthly_debt=_num(debt),
                bank_verified=bank == "✓",
                expected=expected,
                expected_decision=decision,
            )
        )
    return tuple(personas)


def _parse_thresholds(soup: BeautifulSoup) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for cells in _rows(_table_after(soup, "decisioning", "Thresholds")):
        _rule, constant, value = cells[0], cells[1], cells[2]
        parsed = _num(value.split()[0])
        if parsed is None:
            raise ValueError(f"unparseable threshold {constant}={value!r}")
        out[constant] = parsed
    return out


def _parse_tiers(soup: BeautifulSoup) -> tuple[dict[str, Decimal | str], ...]:
    tiers = []
    for name, min_score, max_dti, apr in _rows(_table_after(soup, "decisioning", "Pricing tiers")):
        tiers.append(
            {"name": name, "min_score": _num(min_score), "max_dti": _num(max_dti), "apr": _num(apr)}
        )
    return tuple(tiers)


def parse_brd(
    html: str,
    spec_version: str = "v1.0",
    rules: Rules | None = None,
    scope: Scope | None = None,
) -> BrdDocument:
    """Parse BRD HTML into a :class:`BrdDocument` with scope and dependency map applied."""
    rules = rules or default_rules()
    scope = scope or load_scope()
    soup = BeautifulSoup(html, "html.parser")

    reqs = apply_scope(_parse_requirements(soup), scope)
    title = _clean(soup.title.get_text()) if soup.title else "BRD"
    version_match = re.search(r"Version\s*</?\w*[^>]*>?\s*([\d.]+)", html) or re.search(
        r"BRD v([\d.]+)", html
    )
    neg_count = re.search(r"·\s*(\d+)\s*criteria", html)

    return BrdDocument(
        title=title,
        version=version_match.group(1) if version_match else "unknown",
        spec_version=spec_version,
        sha256=sha256_text(html),
        requirements=reqs,
        personas=_parse_personas(soup),
        thresholds=_parse_thresholds(soup),
        tiers=_parse_tiers(soup),
        declared_neg_count=int(neg_count.group(1)) if neg_count else None,
        dependency_map=build_dependency_map(reqs, rules),
    )


def ingest(spec_version: str = "v1.0", rules: Rules | None = None) -> BrdDocument:
    """Load the cached snapshot for ``spec_version`` and parse it."""
    return parse_brd(load_snapshot(spec_version), spec_version=spec_version, rules=rules)
