"""CoverageEngine interface, coverage reports, and the measure -> gap-fill loop."""

from __future__ import annotations

import json
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from stlc.coverage.model import Case, Constraint, ParameterModel

MAX_GAP_FILL_LOOPS = 3


class CoverageReport(BaseModel):
    """t-way coverage of a case set against a model's constraint-valid interaction space."""

    model_config = ConfigDict(frozen=True)

    engine: str
    model_name: str
    model_fingerprint: str
    strength: int
    total: int
    covered: int
    num_cases: int
    uncovered: tuple[tuple[tuple[str, str], ...], ...]  # each: ((param, value), ...)

    @property
    def ratio(self) -> Decimal:
        """Covered fraction (1 when the space is empty), exact."""
        return Decimal(1) if self.total == 0 else Decimal(self.covered) / Decimal(self.total)

    @property
    def percent(self) -> Decimal:
        """Coverage percentage truncated (never rounded up) to 2 dp, so 99.999% shows 99.99."""
        return (self.ratio * 100).quantize(Decimal("0.01"), rounding=ROUND_DOWN)

    @property
    def complete(self) -> bool:
        return self.covered == self.total

    def uncovered_human(self) -> list[str]:
        return [" & ".join(f"{p}={v}" for p, v in tup) for tup in self.uncovered]


@runtime_checkable
class CoverageEngine(Protocol):
    """Measure and close t-way coverage gaps. Implementations must be deterministic."""

    name: str

    def measure(self, model: ParameterModel, cases: list[Case], t: int) -> CoverageReport:
        """Coverage of ``cases`` at strength ``t``, listing uncovered tuples."""
        ...

    def fill(
        self,
        model: ParameterModel,
        cases: list[Case],
        t: int,
        constraints: list[Constraint] | None = None,
    ) -> list[Case]:
        """New cases (only the additions) that close t-way gaps left by ``cases``."""
        ...


def get_engine(prefer: str = "covaric") -> CoverageEngine:
    """Covaric when importable (primary), else the built-in fallback."""
    from stlc.coverage.fallback import FallbackEngine

    if prefer == "covaric":
        try:
            from stlc.coverage.covaric_adapter import CovaricEngine

            return CovaricEngine()
        except ImportError:
            pass
    return FallbackEngine()


def check_cases(model: ParameterModel, cases: list[Case]) -> None:
    """Raise ValueError naming every invalid case (engines never silently drop input)."""
    bad = {i: p for i, case in enumerate(cases) if (p := model.validate_case(case))}
    if bad:
        detail = "; ".join(f"case {i}: {', '.join(p)}" for i, p in bad.items())
        raise ValueError(f"invalid cases for model {model.name}: {detail}")


class GapFillResult(BaseModel):
    """Before/after coverage around the gap-fill loop (a demo centerpiece)."""

    model_config = ConfigDict(frozen=True)

    before: CoverageReport
    after: CoverageReport
    added: tuple[dict[str, str], ...]
    loops: int

    def summary(self) -> str:
        b, a = self.before, self.after
        lines = [
            f"{a.engine} t={a.strength} on {a.model_name}: "
            f"{b.percent}% ({b.covered}/{b.total}, {b.num_cases} cases) -> "
            f"{a.percent}% ({a.covered}/{a.total}, {a.num_cases} cases); "
            f"+{len(self.added)} cases in {self.loops} loop(s)",
        ]
        if a.uncovered:
            lines.append(f"still uncovered ({len(a.uncovered)}):")
            lines += [f"  {u}" for u in a.uncovered_human()[:20]]
        return "\n".join(lines)


def gap_fill(
    engine: CoverageEngine,
    model: ParameterModel,
    cases: list[Case],
    t: int,
    max_loops: int = MAX_GAP_FILL_LOOPS,
) -> GapFillResult:
    """coverage_analysis <-> gap_fill: measure, fill, re-measure; at most ``max_loops`` fills.

    Stops early at full coverage or when a fill adds nothing.
    """
    before = engine.measure(model, cases, t)
    current, added, loops = list(cases), [], 0
    report = before
    while not report.complete and loops < max_loops:
        new = engine.fill(model, current, t)
        loops += 1
        if not new:
            break
        current += new
        added += new
        report = engine.measure(model, current, t)
    return GapFillResult(before=before, after=report, added=tuple(added), loops=loops)


def write_coverage_artifacts(result: GapFillResult, directory: Path) -> Path:
    """Persist before/after reports (with uncovered tuples) and added cases as JSON."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"coverage_t{result.after.strength}.json"
    payload = {
        "before": {
            **result.before.model_dump(mode="json"),
            "percent": str(result.before.percent),
            "uncovered_human": result.before.uncovered_human(),
        },
        "after": {
            **result.after.model_dump(mode="json"),
            "percent": str(result.after.percent),
            "uncovered_human": result.after.uncovered_human(),
        },
        "added": list(result.added),
        "loops": result.loops,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path
