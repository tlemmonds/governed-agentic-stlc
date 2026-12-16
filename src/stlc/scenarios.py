"""build_scenarios: immutable SC-### IDs and oracle-computed expected outcomes.

A scenario's identity is the hash of its kind and inputs. The registry maps that key to an
``SC-###`` ID once and forever (append-only), so the same scenario keeps its ID across runs.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from stlc.audit import sha256_json
from stlc.brd.requirements import BrdDocument, Persona
from stlc.config import REPO_ROOT, Rules, config_dir, spec_overlay
from stlc.coverage.materialize import materialize
from stlc.coverage.model import Case
from stlc.oracle import Application, LoanState, apply_payment, cash_advance, underwrite
from stlc.oracle.money import monthly_rate, period_interest, period_interest_raw
from stlc.oracle.underwriting import UnderwritingResult

REGISTRY_PATH = REPO_ROOT / "scenarios" / "registry.json"
Kind = Literal[
    "underwriting",
    "persona_flow",
    "cash_advance",
    "cash_advance_double_confirm",
    "payment",
    "interest",
]
Tier = Literal["api", "ui"]
Origin = Literal["design", "gap_fill", "human_edit", "persona", "catalog"]

# Which expected fields each tier can observe. Tier and draw have no UI anchor (decision D2.4).
UI_FIELDS = {
    "underwriting": ("decision", "apr", "amount"),
    "persona_flow": ("decision", "apr", "amount", "decision_after_plaid"),
    "cash_advance": ("fee", "cash_delivered", "new_balance", "first_payment"),
    "cash_advance_double_confirm": ("new_balance", "confirm_control"),
    "payment": ("interest", "principal", "new_balance"),
    "interest": (),
}


class Scenario(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    key: str
    kind: Kind
    title: str
    tiers: tuple[Tier, ...]
    covers: tuple[str, ...]
    origin: Origin
    inputs: dict[str, str]
    case: dict[str, str] | None = None  # abstract combinatorial case, if any
    expected_status: Literal["determined", "undetermined"] = "determined"
    expected: dict[str, str] = Field(default_factory=dict)
    open_question: str | None = None
    derivation: tuple[str, ...] = ()

    def fields_for(self, tier: Tier) -> tuple[str, ...]:
        """Expected fields observable on ``tier``."""
        if tier == "api":
            return tuple(self.expected)
        # A screen shows only populated values (a decline has no APR element), so empty
        # expectations are not observable on the UI tier.
        return tuple(f for f in UI_FIELDS[self.kind] if self.expected.get(f, "") != "")


class ScenarioRegistry:
    """Append-only key -> SC-### mapping persisted as JSON."""

    def __init__(self, path: Path = REGISTRY_PATH):
        self.path: Path | None = Path(path)
        self.ids: dict[str, str] = {}
        if self.path.exists():
            self.ids = json.loads(self.path.read_text(encoding="utf-8"))["ids"]

    def assign(self, key: str) -> str:
        if key not in self.ids:
            self.ids[key] = f"SC-{len(self.ids) + 1:03d}"
        return self.ids[key]

    def scratch(self) -> ScenarioRegistry:
        """A throwaway copy for previews (D21): new keys get IDs here, never in the
        append-only registry, so a case a human later deletes never takes an SC-### for good."""
        copy = ScenarioRegistry.__new__(ScenarioRegistry)
        copy.path, copy.ids = None, dict(self.ids)
        return copy

    def save(self) -> None:
        if self.path is None:
            raise RuntimeError("a scratch registry is never saved")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = {"note": "append-only; never edit or renumber", "ids": self.ids}
        self.path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")


def _s(v: Decimal | int | str | None) -> str:
    return "" if v is None else str(v)


def _uw_expected(r: UnderwritingResult) -> dict[str, str]:
    amount = r.approved_amount if r.decision == "Approve" else r.counter_offer_amount
    return {
        "decision": r.decision,
        "tier": _s(r.tier),
        "apr": _s(r.apr),
        "amount": _s(amount),
        "reasons": "|".join(r.reason_codes),
    }


def _app_inputs(app: Application) -> dict[str, str]:
    return {k: _s(v) for k, v in app.model_dump().items()}


def scenario_key(kind: str, inputs: dict[str, str]) -> str:
    return sha256_json({"kind": kind, "inputs": inputs})[:16]


def load_catalog(path: Path | None = None) -> dict:
    return yaml.safe_load((path or config_dir() / "scenarios.yaml").read_text(encoding="utf-8"))


def catalog_for(spec_version: str) -> dict:
    """The catalog a spec version is tested with: its overlay replaces the cash_advance
    scenarios and leaves the rest (D32)."""
    catalog = load_catalog()
    if overlay := spec_overlay(spec_version):
        kept = [i for i in catalog["servicing"] if i["kind"] != "cash_advance"]
        catalog["servicing"] = overlay["cash_advance"] + kept
    return catalog


def servicing_login_variables() -> dict[str, str]:
    """The AUT's demo servicing login, by Kane variable name (D26). Kane authors with these names
    and its export asks for them again on replay."""
    login = load_catalog()["ui_servicing_login"]
    return {"servicing_username": login["username"], "servicing_password": login["password"]}


def underwriting_scenarios(
    cases: list[tuple[Case, list[str], Origin]],
    rules: Rules,
    registry: ScenarioRegistry,
) -> list[Scenario]:
    out = []
    for case, covers, origin in cases:
        app = materialize(case, rules).application
        result = underwrite(app, rules)
        inputs = _app_inputs(app)
        key = scenario_key("underwriting", inputs)
        all_covers = tuple(dict.fromkeys([*covers, result.rule]))
        out.append(
            Scenario(
                id=registry.assign(key),
                key=key,
                kind="underwriting",
                title=f"Underwriting {result.rule}: "
                + ", ".join(f"{k}={v}" for k, v in case.items()),
                tiers=("api",),
                covers=all_covers,
                origin=origin,
                inputs=inputs,
                case=case,
                expected=_uw_expected(result),
                derivation=result.trace,
            )
        )
    return out


def persona_scenarios(
    personas: tuple[Persona, ...], rules: Rules, registry: ScenarioRegistry
) -> list[Scenario]:
    out = []
    for p in personas:
        if p.expected_decision is None or p.requested is None:
            continue  # servicing persona (C2001), covered by the servicing catalog
        app = Application(
            annual_income=p.annual_income,
            credit_score=p.credit_score,
            monthly_debt=p.monthly_debt,
            bank_verified=p.bank_verified,
            requested_amount=p.requested,
        )
        result = underwrite(app, rules)
        expected = _uw_expected(result)
        covers = ["AC-01", result.rule]
        trace = list(result.trace)
        if result.rule == "BR-02":  # RFAI -> Plaid sandbox link -> resubmit (NEG-22)
            after = underwrite(app.model_copy(update={"bank_verified": True}), rules)
            expected.update({f"{k}_after_plaid": v for k, v in _uw_expected(after).items()})
            covers += ["NEG-22", after.rule]
            trace += ["after Plaid verification:", *after.trace]
        inputs = {"customer_id": p.customer_id, **_app_inputs(app)}
        key = scenario_key("persona_flow", inputs)
        out.append(
            Scenario(
                id=registry.assign(key),
                key=key,
                kind="persona_flow",
                title=f"Persona {p.name} ({p.customer_id}): BRD expects {p.expected}",
                tiers=("api", "ui"),
                covers=tuple(dict.fromkeys(covers)),
                origin="persona",
                inputs=inputs,
                expected=expected,
                derivation=tuple(trace),
            )
        )
    return out


def ui_variant_scenarios(
    variants: list[dict], personas: tuple[Persona, ...], rules: Rules, registry: ScenarioRegistry
) -> list[Scenario]:
    """BRD personas with credit score / monthly debt edited on screen (catalog, D12)."""
    by_id = {p.customer_id: p for p in personas}
    out = []
    for v in variants:
        p = by_id[v["persona"]]
        app = Application(
            annual_income=p.annual_income,
            credit_score=v.get("credit_score", p.credit_score),
            monthly_debt=v.get("monthly_debt", p.monthly_debt),
            bank_verified=p.bank_verified,
            requested_amount=p.requested,
        )
        result = underwrite(app, rules)
        inputs = {**_app_inputs(app), "ui_persona": p.customer_id}
        key = scenario_key("underwriting", inputs)
        out.append(
            Scenario(
                id=registry.assign(key),
                key=key,
                kind="underwriting",
                title=v["title"],
                tiers=("api", "ui"),
                covers=tuple(dict.fromkeys([*v["covers"], result.rule])),
                origin="catalog",
                inputs=inputs,
                expected=_uw_expected(result),
                derivation=result.trace,
            )
        )
    return out


def servicing_scenarios(catalog: dict, rules: Rules, registry: ScenarioRegistry) -> list[Scenario]:
    seed = LoanState.model_validate(catalog["loan"])
    out = []
    for item in catalog["servicing"]:
        kind = item["kind"]
        loan = seed.model_copy(
            update={"current_balance": Decimal(item.get("balance", seed.current_balance))}
        )
        inputs = {"loan_id": loan.loan_id, "balance": str(loan.current_balance)}
        expected: dict[str, str] = {}
        status: Literal["determined", "undetermined"] = "determined"
        question = None
        derivation: tuple[str, ...] = ()
        if kind in ("cash_advance", "cash_advance_double_confirm"):
            inputs["amount"] = item["amount"]
            advanced_today = False
            if prior := item.get("prior_advance"):  # taken first, today or a day earlier (D32)
                first = cash_advance(loan, prior, rules)
                if first.status != "accepted":
                    raise ValueError(f"{item['title']}: the first advance is {first.rejection}")
                inputs |= {"prior_advance": prior, "prior_days_ago": item["prior_days_ago"]}
                advanced_today = item["prior_days_ago"] == "0"
                loan = loan.model_copy(update={"current_balance": first.new_balance})
                derivation = (
                    f"first advance {prior}: draw {first.draw}, balance {first.new_balance}",
                )
            o = cash_advance(loan, item["amount"], rules, advanced_today)
            if o.status == "accepted":
                expected = {
                    "status": "accepted",
                    "fee": str(o.fee),
                    "draw": str(o.draw),
                    "cash_delivered": str(o.cash_delivered),
                    "new_balance": str(o.new_balance),
                    "available_after": str(o.available_after),
                    "first_payment": str(o.first_payment),
                }
            else:
                expected = {
                    "status": "rejected",
                    "rejection": o.rejection,
                    "new_balance": str(o.new_balance),
                }
            if kind == "cash_advance_double_confirm":
                # FR-S4: the confirm control is removed once fired, so the advance applies once.
                expected = {"new_balance": expected["new_balance"], "confirm_control": "absent"}
        elif kind == "payment":
            inputs["amount"] = item["amount"]
            o = apply_payment(loan, item["amount"], rules)
            if o.status == "undetermined":
                status, question = "undetermined", o.open_question
            elif o.status == "accepted":
                expected = {
                    "status": "accepted",
                    "interest": str(o.interest),
                    "principal": str(o.principal),
                    "new_balance": str(o.new_balance),
                }
            else:
                expected = {
                    "status": "rejected",
                    "rejection": o.rejection,
                    "new_balance": str(o.new_balance),
                }
        elif kind == "interest":
            expected = {"first_interest": str(period_interest(loan.current_balance, loan.apr))}
            derivation = (
                f"r = {loan.apr} / 100 / 12 = {monthly_rate(loan.apr)} (full precision)",
                f"interest = {loan.current_balance} x r = "
                f"{period_interest_raw(loan.current_balance, loan.apr)}",
                f"rounded once, half-up at the cent = {expected['first_interest']}",
            )
        else:
            raise ValueError(f"unknown catalog kind {kind!r}")
        key = scenario_key(kind, inputs)
        out.append(
            Scenario(
                id=registry.assign(key),
                key=key,
                kind=kind,
                title=item["title"],
                tiers=tuple(item["tiers"]),
                covers=tuple(item["covers"]),
                origin="catalog",
                inputs=inputs,
                expected_status=status,
                expected=expected,
                open_question=question,
                derivation=derivation,
            )
        )
    return out


def build_scenarios(
    cases: list[tuple[Case, list[str], Origin]],
    brd: BrdDocument,
    rules: Rules,
    registry: ScenarioRegistry,
    catalog: dict | None = None,
) -> list[Scenario]:
    """All scenarios for a run, deduplicated by key, in a stable order."""
    catalog = catalog or catalog_for(brd.spec_version)
    all_s = (
        persona_scenarios(brd.personas, rules, registry)
        + ui_variant_scenarios(
            catalog.get("ui_persona_variants", []), brd.personas, rules, registry
        )
        + servicing_scenarios(catalog, rules, registry)
        + underwriting_scenarios(cases, rules, registry)
    )
    unique: dict[str, Scenario] = {}
    for s in all_s:
        if s.key in unique:  # same inputs proposed twice: merge coverage claims
            prev = unique[s.key]
            unique[s.key] = prev.model_copy(
                update={
                    "covers": tuple(dict.fromkeys(prev.covers + s.covers)),
                    "tiers": tuple(dict.fromkeys(prev.tiers + s.tiers)),
                }
            )
        else:
            unique[s.key] = s
    for s in unique.values():
        missing = [rid for rid in s.covers if rid not in brd.requirements]
        if missing:
            raise ValueError(f"{s.id} covers unknown requirement IDs {missing}")
    return sorted(unique.values(), key=lambda s: s.id)
