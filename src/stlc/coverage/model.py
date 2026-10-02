"""Engine-neutral combinatorial parameter model: parameters, constraints, cases.

A *case* is an abstract assignment ``{parameter: value}`` (all values are strings). The
materializer (:mod:`stlc.coverage.materialize`) turns a case into concrete oracle inputs.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from stlc.config import config_dir

Case = dict[str, str]
MAX_ENUMERATION = 1_000_000  # exact valid-case enumeration limit (fallback engine)


class Condition(BaseModel):
    """``param = v``, ``param <> v`` or ``param IN {v...}``."""

    model_config = ConfigDict(frozen=True)

    param: str
    op: Literal["=", "<>", "in"]
    values: tuple[str, ...]

    def evaluate(self, case: Case) -> bool | None:
        """True/False, or None when ``param`` is unassigned (three-valued)."""
        if self.param not in case:
            return None
        v = case[self.param]
        if self.op == "<>":
            return v != self.values[0]
        return v in self.values

    def __str__(self) -> str:
        if self.op == "in":
            return f"{self.param} in {{{', '.join(self.values)}}}"
        return f"{self.param} {self.op} {self.values[0]}"


def eq(param: str, value: str) -> Condition:
    return Condition(param=param, op="=", values=(value,))


def ne(param: str, value: str) -> Condition:
    return Condition(param=param, op="<>", values=(value,))


def in_(param: str, values: list[str] | tuple[str, ...]) -> Condition:
    return Condition(param=param, op="in", values=tuple(values))


class Constraint(BaseModel):
    """Either ``IF <all if_> THEN <all then>`` or a forbidden combination."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["ifthen", "forbid"]
    if_: tuple[Condition, ...] = ()
    then: tuple[Condition, ...] = ()
    mapping: tuple[tuple[str, str], ...] = ()  # forbid: ((param, value), ...)
    reason: str = ""

    def params(self) -> set[str]:
        if self.kind == "forbid":
            return {p for p, _ in self.mapping}
        return {c.param for c in (*self.if_, *self.then)}

    def is_violated(self, case: Case) -> bool:
        """Definitely violated by a (possibly partial) case."""
        if not self.params() <= case.keys():
            return False
        if self.kind == "forbid":
            return all(case[p] == v for p, v in self.mapping)
        return all(c.evaluate(case) for c in self.if_) and not all(
            c.evaluate(case) for c in self.then
        )

    def __str__(self) -> str:
        if self.kind == "forbid":
            return "FORBID " + " & ".join(f"{p}={v}" for p, v in self.mapping)
        return f"IF {' AND '.join(map(str, self.if_))} THEN {' AND '.join(map(str, self.then))}"


def ifthen(if_: list[Condition], then: list[Condition], reason: str = "") -> Constraint:
    return Constraint(kind="ifthen", if_=tuple(if_), then=tuple(then), reason=reason)


def forbid(mapping: dict[str, str], reason: str = "") -> Constraint:
    return Constraint(kind="forbid", mapping=tuple(mapping.items()), reason=reason)


class ParameterModel(BaseModel):
    """Ordered parameters with value lists plus constraints."""

    model_config = ConfigDict(frozen=True)

    name: str
    parameters: dict[str, tuple[str, ...]]
    constraints: tuple[Constraint, ...] = ()
    requirements: tuple[str, ...] = Field(default=(), description="BRD IDs this model covers")
    default_strength: int = 2

    @model_validator(mode="after")
    def _check(self) -> ParameterModel:
        for name, values in self.parameters.items():
            if not values or len(set(values)) != len(values):
                raise ValueError(f"parameter {name!r} needs distinct, non-empty values")
        for c in self.constraints:
            unknown = c.params() - self.parameters.keys()
            if unknown:
                raise ValueError(f"constraint {c} names unknown parameter(s) {unknown}")
        return self

    @property
    def names(self) -> list[str]:
        return list(self.parameters)

    @property
    def full_size(self) -> int:
        """Size of the unconstrained cartesian product."""
        n = 1
        for values in self.parameters.values():
            n *= len(values)
        return n

    def is_consistent(self, case: Case) -> bool:
        """No constraint is definitely violated by this (possibly partial) case."""
        return not any(c.is_violated(case) for c in self.constraints)

    def validate_case(self, case: Case) -> list[str]:
        """Problems that make ``case`` unusable as a full test case (empty list = valid)."""
        problems = []
        for name, values in self.parameters.items():
            if name not in case:
                problems.append(f"missing parameter {name}")
            elif case[name] not in values:
                problems.append(f"{name}={case[name]!r} is not a model value")
        problems += [f"unknown parameter {k}" for k in case.keys() - self.parameters.keys()]
        if not problems:
            problems += [f"violates {c}" for c in self.constraints if c.is_violated(case)]
        return problems

    def valid_cases(self) -> list[Case]:
        """Every constraint-valid full case, in deterministic product order."""
        if self.full_size > MAX_ENUMERATION:
            raise ValueError(f"model too large to enumerate ({self.full_size} combinations)")
        names = self.names
        out = []
        for values in itertools.product(*self.parameters.values()):
            case = dict(zip(names, values, strict=True))
            if self.is_consistent(case):
                out.append(case)
        return out

    def with_constraints(self, extra: list[Constraint] | tuple[Constraint, ...]) -> ParameterModel:
        return self.model_copy(update={"constraints": (*self.constraints, *extra)})

    def fingerprint(self) -> str:
        """Stable sha256 of parameters + constraints (for audit / HITL diffs)."""
        payload = json.dumps(self.model_dump(mode="json"), sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()


def gate_constraints(
    gated: list[str],
    na: str,
    inputs_param: str,
    inputs_open: str,
    bank_param: str,
    bank_open: str,
) -> list[Constraint]:
    """RFAI dominance as explicit pairwise constraints.

    States: inputs open + bank open -> gated params are real values; inputs open + bank not
    open -> gated params N/A (BR-02); inputs not open -> bank N/A and gated params N/A (BR-01).
    Every invalid pair is directly forbidden so partial-assignment checks are exact.
    """
    why_01 = "BR-01 dominates: missing input makes every other parameter irrelevant"
    why_02 = "BR-02 dominates: unverified bank makes underwriting parameters irrelevant"
    out = [
        ifthen([ne(inputs_param, inputs_open)], [eq(bank_param, na)], why_01),
        ifthen([eq(inputs_param, inputs_open)], [ne(bank_param, na)], why_01),
    ]
    for g in gated:
        out += [
            ifthen([ne(inputs_param, inputs_open)], [eq(g, na)], why_01),
            ifthen([eq(bank_param, bank_open)], [ne(g, na)], why_02),
            ifthen([ne(bank_param, bank_open)], [eq(g, na)], why_02),
        ]
        out += [
            ifthen([eq(g, na)], [eq(h, na)], "N/A is all-or-nothing across gated parameters")
            for h in gated
            if h != g
        ]
    return out


def load_model(path: Path | None = None) -> ParameterModel:
    """Load ``model.yaml``, expanding the RFAI gate into N/A values and constraints."""
    path = path or config_dir() / "model.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    params = {k: tuple(str(v) for v in vs) for k, vs in raw["parameters"].items()}
    constraints: list[Constraint] = []

    gate = raw.get("gate")
    if gate:
        na = gate["na_value"]
        for g in gate["gated"]:
            params[g] = (*params[g], na)
        bank = gate["bank_param"]
        params[bank] = (*params[bank], na)
        constraints += gate_constraints(
            gate["gated"], na, gate["inputs_param"], gate["inputs_open"], bank, gate["bank_open"]
        )
    for mapping in raw.get("forbidden") or []:
        constraints.append(forbid({k: str(v) for k, v in mapping.items()}, "not materializable"))

    return ParameterModel(
        name=raw["name"],
        parameters=params,
        constraints=tuple(constraints),
        requirements=tuple(raw.get("requirements") or ()),
        default_strength=int(raw.get("default_strength", 2)),
    )
