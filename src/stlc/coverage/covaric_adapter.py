"""Primary CoverageEngine: wraps Covaric (tlemmonds/covaric) without modifying it.

* measure -> ``covaric.coverage.measure`` (partial-assignment denominator; our models state
  every invalid pair explicitly, so it equals the exact denominator; asserted in tests).
* fill    -> ``covaric.engine.generate(sut, t, seeds=cases)``: IPOG builds around the seeds;
  the new cases are everything after ``seed_count``.
"""

from __future__ import annotations

from covaric.constraints import Condition as CvCondition
from covaric.constraints import ForbiddenCombination, IfThen
from covaric.coverage import measure as cv_measure
from covaric.engine import generate as cv_generate
from covaric.model import Parameter, SystemUnderTest

from stlc.coverage.engine import CoverageReport, check_cases
from stlc.coverage.model import Case, Condition, Constraint, ParameterModel


def _condition(c: Condition) -> CvCondition:
    if c.op == "=":
        return CvCondition.eq(c.param, c.values[0])
    if c.op == "<>":
        return CvCondition.ne(c.param, c.values[0])
    return CvCondition.in_(c.param, list(c.values))


def to_sut(model: ParameterModel, extra: list[Constraint] | None = None) -> SystemUnderTest:
    """Translate an engine-neutral model to a Covaric SystemUnderTest."""
    sut = SystemUnderTest(name=model.name)
    for name, values in model.parameters.items():
        sut.add_parameter(Parameter.of(name, list(values)))
    for c in (*model.constraints, *(extra or [])):
        if c.kind == "forbid":
            sut.add_constraint(ForbiddenCombination(dict(c.mapping)))
        else:
            sut.add_constraint(
                IfThen([_condition(x) for x in c.if_], [_condition(x) for x in c.then])
            )
    return sut


class CovaricEngine:
    """CoverageEngine backed by Covaric's IPOG generator and coverage measurement."""

    name = "covaric"

    def measure(self, model: ParameterModel, cases: list[Case], t: int) -> CoverageReport:
        check_cases(model, cases)
        report = cv_measure(to_sut(model), cases, t)
        names = report.parameter_names
        uncovered = tuple(
            tuple((names[i], v) for i, v in zip(idxs, values, strict=True))
            for idxs, values in report.missing
        )
        return CoverageReport(
            engine=self.name,
            model_name=model.name,
            model_fingerprint=model.fingerprint(),
            strength=t,
            total=report.total,
            covered=report.covered_count,
            num_cases=len(cases),
            uncovered=uncovered,
        )

    def fill(
        self,
        model: ParameterModel,
        cases: list[Case],
        t: int,
        constraints: list[Constraint] | None = None,
    ) -> list[Case]:
        check_cases(model, cases)
        testset = cv_generate(to_sut(model, constraints), t, seeds=[dict(c) for c in cases])
        return [dict(row) for row in testset.tests[testset.seed_count :]]
