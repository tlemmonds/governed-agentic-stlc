"""reconcile: assert UI = API = oracle per scenario, field by field. Deterministic.

Values are normalized before comparison (``$10,050.00`` -> ``10050.00``, ``17.99%`` ->
``17.99``). A scenario passes only if every expected field on every tier it runs on has
ok evidence equal to the oracle. Missing or errored evidence is never a pass.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import BaseModel, Field

from stlc.execution.backend import Observation
from stlc.scenarios import Scenario

Status = Literal["PASS", "MISMATCH", "MISSING_EVIDENCE", "UNDETERMINED", "FLAKY_PASS"]


def normalize(value: str) -> str:
    """Canonical comparison form: money/percent -> plain decimal; text -> stripped."""
    v = (value or "").strip()
    stripped = re.sub(r"[\s$,%]", "", v)
    if re.fullmatch(r"-?\d+(\.\d+)?", stripped):
        try:
            d = Decimal(stripped)
            return str(d.quantize(Decimal("0.01"))) if "." in stripped else str(d)
        except InvalidOperation:
            return v
    return v


def _eq(a: str, b: str) -> bool:
    na, nb = normalize(a), normalize(b)
    if na == nb:
        return True
    try:  # 20000 vs 20000.00
        return Decimal(na) == Decimal(nb)
    except InvalidOperation:
        return False


class FieldCheck(BaseModel):
    field: str
    oracle: str
    api: str | None = None
    ui: dict[str, str] = Field(default_factory=dict)  # "<engine>:<browser>" -> value
    oracle_match_api: bool | None = None
    oracle_match_ui: bool | None = None
    ui_equals_api: bool | None = None


class Reconciliation(BaseModel):
    scenario_id: str
    status: Status
    fields: list[FieldCheck] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)  # "api", "ui:webkit", ...
    retries: int = 0
    flaky: bool = False
    browsers: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


def source_label(o: Observation) -> str | None:
    """Evidence source within a tier: Kane's Chrome run and Playwright's Chrome run are
    different evidence (both must pass), so UI evidence is keyed by engine AND browser."""
    if o.tier == "api":
        return None
    return f"{o.engine or 'ui'}:{o.browser or 'default'}"


def _final(obs: list[Observation]) -> dict[str | None, Observation]:
    """Latest attempt per evidence source."""
    out: dict[str | None, Observation] = {}
    for o in sorted(obs, key=lambda o: o.attempt):
        out[source_label(o)] = o
    return out


def reconcile_one(s: Scenario, observations: list[Observation]) -> Reconciliation:
    if s.expected_status == "undetermined":
        return Reconciliation(
            scenario_id=s.id, status="UNDETERMINED", notes=[s.open_question or "spec silent"]
        )
    by_tier = {t: [o for o in observations if o.tier == t] for t in s.tiers}
    missing: list[str] = []
    retries = sum(max(o.attempt - 1, 0) for o in observations)
    flaky = False
    finals: dict[str, dict[str | None, Observation]] = {}
    for tier, obs in by_tier.items():
        finals[tier] = _final(obs)
        if not obs:
            missing.append(tier)
        for browser, o in finals[tier].items():
            if o.status != "ok":
                missing.append(f"{tier}:{browser}" if browser else tier)
        # a failure followed by a success on the same browser is flakiness, not a pass
        for label in {source_label(o) for o in obs}:
            attempts = sorted((o for o in obs if source_label(o) == label), key=lambda o: o.attempt)
            if (
                len(attempts) > 1
                and attempts[-1].status == "ok"
                and any(a.status != "ok" or a.values != attempts[-1].values for a in attempts[:-1])
            ):
                flaky = True

    checks: list[FieldCheck] = []
    mismatch = False
    for tier in s.tiers:
        for browser, o in finals.get(tier, {}).items():
            if o.status != "ok":
                continue
            for f in s.fields_for(tier):
                fc = next((c for c in checks if c.field == f), None)
                if fc is None:
                    fc = FieldCheck(field=f, oracle=s.expected[f])
                    checks.append(fc)
                got = o.values.get(f)
                if got is None:
                    missing.append(f"{tier}:{browser or ''}:{f}".replace("::", ":"))
                    continue
                if tier == "api":
                    fc.api = got
                    fc.oracle_match_api = _eq(got, fc.oracle)
                else:
                    fc.ui[browser or "ui:default"] = got
                    ok = _eq(got, fc.oracle)
                    fc.oracle_match_ui = (
                        ok if fc.oracle_match_ui is None else (fc.oracle_match_ui and ok)
                    )
    for fc in checks:
        if fc.api is not None and fc.ui:
            fc.ui_equals_api = all(_eq(v, fc.api) for v in fc.ui.values())
        if fc.oracle_match_api is False or fc.oracle_match_ui is False:
            mismatch = True

    browsers = sorted({b for t in finals.values() for b in t if b})
    if mismatch:
        status: Status = "MISMATCH"
    elif missing:
        status = "MISSING_EVIDENCE"
    elif flaky:
        status = "FLAKY_PASS"
    else:
        status = "PASS"
    return Reconciliation(
        scenario_id=s.id,
        status=status,
        fields=checks,
        missing=sorted(set(missing)),
        retries=retries,
        flaky=flaky,
        browsers=browsers,
    )


def reconcile(scenarios: list[Scenario], observations: list[Observation]) -> list[Reconciliation]:
    by_id: dict[str, list[Observation]] = {}
    for o in observations:
        by_id.setdefault(o.scenario_id, []).append(o)
    return [reconcile_one(s, by_id.get(s.id, [])) for s in scenarios]
