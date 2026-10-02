"""Built-in CoverageEngine: exact tuple coverage plus greedy t-way generation.

Used when Covaric is not importable. The denominator is exact: a t-way tuple counts only if
some constraint-valid FULL case contains it (enumerated; fine for demo-sized models).
Generation is greedy set cover over the valid cases: repeatedly take the valid case that
covers the most uncovered tuples, ties broken by enumeration order (deterministic).
"""

from __future__ import annotations

from itertools import combinations

from stlc.coverage.engine import CoverageReport, check_cases
from stlc.coverage.model import Case, Constraint, ParameterModel

Tuple_ = tuple[tuple[str, str], ...]


def _tuples(case: Case, names: list[str], t: int) -> set[Tuple_]:
    return {tuple((n, case[n]) for n in combo) for combo in combinations(names, t)}


def _targets(model: ParameterModel, t: int) -> set[Tuple_]:
    names = model.names
    if not 1 <= t <= len(names):
        raise ValueError(f"strength {t} must be between 1 and {len(names)}")
    out: set[Tuple_] = set()
    for case in model.valid_cases():
        out |= _tuples(case, names, t)
    return out


def _sort_key(tup: Tuple_, model: ParameterModel) -> tuple:
    order = {n: i for i, n in enumerate(model.names)}
    return tuple((order[p], model.parameters[p].index(v)) for p, v in tup)


class FallbackEngine:
    """Minimal deterministic engine (no third-party dependency)."""

    name = "builtin-fallback"

    def measure(self, model: ParameterModel, cases: list[Case], t: int) -> CoverageReport:
        check_cases(model, cases)
        targets = _targets(model, t)
        covered: set[Tuple_] = set()
        for case in cases:
            covered |= _tuples(case, model.names, t) & targets
        missing = sorted(targets - covered, key=lambda tup: _sort_key(tup, model))
        return CoverageReport(
            engine=self.name,
            model_name=model.name,
            model_fingerprint=model.fingerprint(),
            strength=t,
            total=len(targets),
            covered=len(covered),
            num_cases=len(cases),
            uncovered=tuple(missing),
        )

    def fill(
        self,
        model: ParameterModel,
        cases: list[Case],
        t: int,
        constraints: list[Constraint] | None = None,
    ) -> list[Case]:
        check_cases(model, cases)
        model = model.with_constraints(constraints or [])
        names = model.names
        targets = _targets(model, t)
        uncovered = set(targets)
        for case in cases:
            uncovered -= _tuples(case, names, t)

        candidates = [(c, _tuples(c, names, t)) for c in model.valid_cases()]
        added: list[Case] = []
        while uncovered:
            best, gain = None, 0
            for case, tuples in candidates:
                g = len(tuples & uncovered)
                if g > gain:
                    best, gain = (case, tuples), g
            if best is None:
                break
            added.append(best[0])
            uncovered -= best[1]
        return added
