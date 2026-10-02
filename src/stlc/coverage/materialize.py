"""Turn abstract underwriting cases into concrete oracle inputs.

``dti_class`` is a derived parameter: the materializer picks ``monthlyDebt`` (whole cents)
consistent with the income and the class, and verifies the class with the oracle's own DTI.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel, ConfigDict

from stlc.config import Rules, default_rules
from stlc.coverage.model import Case
from stlc.oracle import Application, underwrite
from stlc.oracle.underwriting import compute_dti, max_eligible

NA = "N/A"
CENT = Decimal("0.01")
# Interior targets for open DTI classes; eq_0.45 must be hit exactly.
DTI_TARGET = {
    "le_0.36": Decimal("0.30"),
    "0.36_to_0.45": Decimal("0.40"),
    "eq_0.45": Decimal("0.45"),
    "gt_0.45": Decimal("0.50"),
}
# Clean inputs used for parameters that are N/A because the RFAI gate is closed.
GATE_BASELINE = {
    "annual_income": Decimal("48000"),
    "credit_score": 700,
    "monthly_debt": Decimal("1200"),
    "requested_amount": Decimal("10000"),
}


class NotMaterializable(ValueError):
    """The abstract case has no concrete representation (e.g. exact DTI not in whole cents)."""


class MaterializedCase(BaseModel):
    model_config = ConfigDict(frozen=True)

    case: Case
    application: Application
    notes: tuple[str, ...] = ()


def _dti_class_of(dti: Decimal, rules: Rules) -> str:
    ceiling = rules.underwriting.DTI_HARD_CEILING
    a_max = rules.underwriting.tiers[0].max_dti
    if dti <= a_max:
        return "le_0.36"
    if dti < ceiling:
        return "0.36_to_0.45"
    if dti == ceiling:
        return "eq_0.45"
    return "gt_0.45"


def debt_for(income: Decimal, dti_class: str, rules: Rules | None = None) -> Decimal:
    """Monthly debt in whole cents that puts ``income`` in ``dti_class``."""
    rules = rules or default_rules()
    raw = DTI_TARGET[dti_class] * income / 12
    if dti_class == "eq_0.45":
        if raw != raw.quantize(CENT):
            raise NotMaterializable(f"DTI exactly 0.45 at income {income} needs debt {raw}")
        debt = raw.quantize(CENT)
    else:
        debt = raw.quantize(CENT, rounding=ROUND_HALF_UP)
    got = _dti_class_of(compute_dti(income, debt), rules)
    if got != dti_class:
        raise NotMaterializable(f"debt {debt} at income {income} lands in {got}, not {dti_class}")
    return debt


def requested_for(income: Decimal, position: str, rules: Rules | None = None) -> Decimal:
    """Requested amount relative to the eligibility cap ``⌊income × cap⌋``."""
    cap = max_eligible(income, rules)
    if position == "within":
        return Decimal(int(cap // 2))
    if position == "exactly_cap":
        return cap
    if position == "cap_plus_0.01":
        return cap + CENT
    raise NotMaterializable(f"unknown requested_vs_cap {position!r}")


def materialize(case: Case, rules: Rules | None = None) -> MaterializedCase:
    """Concrete :class:`Application` for an abstract underwriting case."""
    rules = rules or default_rules()
    if case["inputs_complete"] != "yes":
        app = Application(**GATE_BASELINE, bank_verified=True).model_copy(
            update={"monthly_debt": None}
        )
        return MaterializedCase(case=case, application=app, notes=("monthly_debt omitted",))
    if case["bank_verified"] != "yes":
        app = Application(**GATE_BASELINE, bank_verified=False)
        return MaterializedCase(case=case, application=app, notes=("bank not verified",))

    income = Decimal(case["income"])
    app = Application(
        annual_income=income,
        credit_score=int(case["score"]),
        monthly_debt=debt_for(income, case["dti_class"], rules),
        bank_verified=True,
        requested_amount=requested_for(income, case["requested_vs_cap"], rules),
    )
    return MaterializedCase(case=case, application=app)


def outcome_profile(cases: list[Case], rules: Rules | None = None) -> dict[str, list[int]]:
    """BRD rule fired -> indexes of the cases that fire it (oracle-evaluated).

    Under the published constants no case can fire BR-04 or BR-06 (see :func:`reachability`),
    so the spec's "exclude combinations that only produce unreachable outcomes" is empty by
    proof; this profile makes that visible and shows which rules a case set exercises.
    """
    rules = rules or default_rules()
    out: dict[str, list[int]] = {}
    for i, case in enumerate(cases):
        rule = underwrite(materialize(case, rules).application, rules).rule
        out.setdefault(rule, []).append(i)
    return dict(sorted(out.items()))
