"""Spec version "ever-30" (D32, proposed): its rules apply to it alone, its scenarios tell a
correct application from a wrong one, and its retries never spend the loan's one advance a day.

``StandIn`` is a small stand-in for the application, written from the agreed contract. Its
advance arithmetic is its own; the schedule, payments and decisions reuse the oracle, so this
file proves nothing about those (or about the real application)."""

from __future__ import annotations

import json
import shutil
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import httpx
import pytest

from stlc import runner
from stlc.aut.client import AutClient
from stlc.brd import ingest
from stlc.brd.fetch import (
    SNAPSHOT_DIR,
    load_manifest,
    load_snapshot,
    make_ever_30,
    snapshot,
)
from stlc.change import inventory
from stlc.config import REPO_ROOT, default_rules, rules_for
from stlc.execution import kane_adapter, live
from stlc.execution.api_runner import run_local
from stlc.execution.kane_adapter import objective
from stlc.findings import criteria_for, criterion_for
from stlc.hitl import AutoApproveGate
from stlc.oracle import Application, LoanState, amortize, apply_payment, cash_advance, underwrite
from stlc.scenarios import ScenarioRegistry, build_scenarios, load_catalog

BASE = "https://aut.example.invalid"
LOAN = LoanState.model_validate(load_catalog()["loan"])
DECIDED = {"PAYMENT_EQUAL_TO_INTEREST": "reject"}


class StandIn:
    """The contract: >0, whole dollars, minimum, daily limit, ceiling; every refusal is a 400."""

    def __init__(self, skip: str = "", minimum: int = 25):
        self.skip, self.minimum = skip, minimum
        self.apps: dict[str, dict] = {}
        self.calls: list[str] = []
        self.reset()

    def reset(self) -> None:
        self.balance, self.days_since = LOAN.current_balance, None

    def refusal(self, amount: Decimal) -> str | None:
        available = LOAN.credit_limit - self.balance
        checks = [
            ("positive", amount <= 0, "amount must be > 0"),
            ("whole", amount != int(amount), "Cash advances are in whole dollars."),
            (
                "minimum",
                amount < self.minimum,
                f"The minimum cash advance is ${self.minimum}.00.",
            ),
            (
                "daily",
                self.days_since == 0,
                "You can take one cash advance per day on this loan.",
            ),
            (
                "ceiling",
                self.draw(amount) > available,
                f"That exceeds your available credit of ${available}.",
            ),
        ]
        return next((msg for name, bad, msg in checks if bad and name != self.skip), None)

    @staticmethod
    def draw(amount: Decimal) -> Decimal:
        return (amount * Decimal("1.1")).quantize(Decimal("0.01"), ROUND_HALF_UP)

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content or b"{}")
        self.calls.append(f"{request.method} {path}")
        ok = lambda data, status=200: httpx.Response(status, json=data)  # noqa: E731
        if path == "/health":
            return ok({})
        if path.endswith("/reset"):
            self.reset()
            return ok({})
        if path.endswith("/last-advance"):
            self.days_since += body["daysAgo"]
            return ok({})
        if path.endswith("/cash-advance"):
            amount = Decimal(str(body["amount"]))
            if error := self.refusal(amount):
                return ok({"error": error}, 400)
            draw = self.draw(amount)
            plan = amortize(draw, LOAN.apr, LOAN.term_months, starting_balance=self.balance)
            self.balance, self.days_since = self.balance + draw, 0
            return ok(
                {
                    "fee": float(draw - amount),
                    "draw": float(draw),
                    "cashDelivered": float(amount),
                    "availableCreditAfter": float(LOAN.credit_limit - self.balance),
                    "firstPaymentAmount": float(plan.first_payment),
                }
            )
        loan = LOAN.model_copy(update={"current_balance": self.balance})
        if path.endswith("/payment"):
            o = apply_payment(loan, str(body["amount"]), default_rules().with_overrides(DECIDED))
            if o.status == "rejected":
                why = {"SUB_INTEREST": "does not cover accrued interest"}
                return ok({"error": why.get(o.rejection, "exceeds the payoff")}, 400)
            self.balance = o.new_balance
            return ok({"interestPaid": float(o.interest), "principalPaid": float(o.principal)})
        if path.startswith(("/api/loans/", "/api/admin/loans/")):
            if request.method == "PATCH":
                self.balance = Decimal(str(body["currentBalance"])).quantize(Decimal("0.01"))
            interest = float(loan.schedule().first_interest)
            return ok(
                {"currentBalance": float(self.balance), "firstPayment": {"interest": interest}}
            )
        return self.origination(request.method, path, body)

    def origination(self, method: str, path: str, body: dict) -> httpx.Response:
        if path == "/api/applications":
            guid = f"g{len(self.apps) + 1}"
            self.apps[guid] = body
            return httpx.Response(201, json={"guid": guid})
        if path == "/plaid/sandbox/link":
            self.apps[body["guid"]]["bankVerified"] = True
            return httpx.Response(200, json={})
        a = self.apps[path.split("/")[3]]
        num = lambda k: None if a.get(k) is None else Decimal(str(a[k]))  # noqa: E731
        score = a.get("creditScore")
        r = underwrite(
            Application(
                annual_income=num("annualIncome"),
                credit_score=None if score is None else int(score),
                monthly_debt=num("monthlyDebt"),
                bank_verified=a.get("bankVerified"),
                requested_amount=num("requestedAmount"),
            ),
            default_rules(),
        )
        text = {
            "MISSING_INPUT": "missing required data",
            "BANK_UNVERIFIED": "bank verification",
            "INCOME": "income",
            "CREDIT": "credit score",
            "DTI": "dti",
            "NO_TIER": "no eligible pricing tier",
            "BELOW_COUNTER_FLOOR": "counter-offer floor",
        }
        money = lambda v: None if v is None else str(v)  # noqa: E731
        return httpx.Response(
            200,
            json={
                "decision": r.decision,
                "tier": r.tier,
                "apr": money(r.apr),
                "approvedAmount": money(r.approved_amount),
                "counterOffer": {"amount": money(r.counter_offer_amount)},
                "reasons": [text[c] for c in r.reason_codes],
            },
        )


def _build(spec: str):
    rules = rules_for(spec).with_overrides(DECIDED)
    return build_scenarios([], ingest(spec), rules, ScenarioRegistry().scratch())


@pytest.fixture(scope="module")
def scenarios():
    return _build("ever-30")


def _wrong(app: StandIn, scenarios) -> set[str]:
    """Titles of the servicing scenarios whose observed values differ from the oracle's."""
    client = AutClient(BASE, transport=httpx.MockTransport(app.handler))
    servicing = [s for s in scenarios if s.kind in ("cash_advance", "payment", "interest")]
    by_id = {s.id: s for s in servicing}
    out = set()
    for o in run_local(client, servicing):
        assert o.status == "ok", o.error
        want = by_id[o.scenario_id].expected
        num = lambda v: Decimal(v) if v.replace(".", "", 1).isdigit() else v  # noqa: E731
        if {k: num(v) for k, v in o.values.items()} != {k: num(v) for k, v in want.items()}:
            out.add(by_id[o.scenario_id].title)
    return out


# --- rules and spec --------------------------------------------------------------------------


def test_only_ever_30_has_its_own_rules():
    for spec in ("current", "pre_correction", "v1.0", "v1.0.1"):
        assert rules_for(spec) is default_rules()
        assert criteria_for(spec) == criteria_for("current")
    today = default_rules().servicing
    assert (today.MIN_ADVANCE, today.WHOLE_DOLLAR_ADVANCES, today.ONE_ADVANCE_PER_DAY) == (
        10,
        False,
        False,
    )
    new = rules_for("ever-30")
    assert new.servicing.MIN_ADVANCE == 25
    assert new.servicing.WHOLE_DOLLAR_ADVANCES and new.servicing.ONE_ADVANCE_PER_DAY
    assert new.servicing.CASH_ADVANCE_FEE_PCT == default_rules().servicing.CASH_ADVANCE_FEE_PCT
    assert new.underwriting == default_rules().underwriting


def test_a_missing_overlay_never_falls_back_to_the_published_rules(tmp_path, monkeypatch):
    shutil.copy(REPO_ROOT / "config" / "rules.yaml", tmp_path)
    monkeypatch.setenv("STLC_CONFIG_DIR", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        rules_for("ever-30")


def test_the_proposed_brd_changes_only_the_affected_requirements():
    entry = load_manifest().versions["ever-30"]
    assert make_ever_30(load_snapshot(entry.derived_from)) == load_snapshot("ever-30")
    now, new = ingest("current"), ingest("ever-30")
    assert list(now.requirements) == list(new.requirements)  # no new or lost IDs
    changed = {r for r in now.requirements if now.requirements[r] != new.requirements[r]}
    assert changed == {"FR-S6", "AC-03", "NEG-26", "NEG-27", "NEG-28", "NEG-30"}
    assert set(new.dependency_map["MIN_ADVANCE"]) == {"FR-S6", "AC-03", "NEG-28"}
    assert set(new.dependency_map["ONE_ADVANCE_PER_DAY"]) == {"FR-S6", "AC-03"}


def test_a_brd_that_moved_on_keeps_the_earlier_derivation(tmp_path):
    d = tmp_path / "brd"
    shutil.copytree(SNAPSHOT_DIR, d)
    before = load_manifest(d).versions["ever-30"]
    src = tmp_path / "brd.html"
    html = load_snapshot("v1.0.1").replace("Version <b>1.0.1</b>", "Version <b>1.0.2</b>")
    src.write_text(html.replace("minimum $10;", "minimum $25;"), encoding="utf-8")
    snapshot(str(src), directory=d)
    assert load_manifest(d).versions["ever-30"] == before
    with pytest.raises(ValueError, match="derived"):
        snapshot(str(src), label="ever-30", directory=d)


# --- oracle ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "today", "rejection"),
    [
        ("0", True, "NON_POSITIVE"),
        ("10.05", True, "NOT_WHOLE_DOLLARS"),  # before the minimum
        ("24", True, "BELOW_MINIMUM"),  # before the daily limit
        ("9999", True, "DAILY_LIMIT"),  # before the ceiling
        ("9999", False, "EXCEEDS_AVAILABLE_CREDIT"),
        ("25", False, None),
    ],
)
def test_rejections_follow_the_agreed_order(amount, today, rejection):
    o = cash_advance(LOAN, amount, rules_for("ever-30"), advanced_today=today)
    assert o.rejection == rejection
    assert (o.new_balance == LOAN.current_balance) == bool(rejection)


def test_the_new_rejections_are_off_under_the_published_rules():
    assert cash_advance(LOAN, "10.05", advanced_today=True).status == "accepted"


# --- scenarios -------------------------------------------------------------------------------


def test_inventory_shows_the_new_tests_as_new_and_keeps_existing_ids(scenarios):
    registry = ScenarioRegistry()
    advances = {s.key for s in scenarios if s.kind.startswith("cash_advance")}
    rows = inventory([s for s in scenarios if s.key in advances], registry)["tests"]
    kept = {r["id"] for r in rows if r["id"]}
    assert kept == {"SC-006", "SC-007", "SC-013"}
    assert len(rows) - len(kept) == 10
    others = {s.key for s in scenarios} - advances
    assert others == {s.key for s in _build("current") if not s.kind.startswith("cash_advance")}


def test_every_bound_criterion_agrees_with_the_oracle(scenarios):
    brd, bindings = ingest("ever-30"), criteria_for("ever-30")
    bound = [
        (c, s.expected[f])
        for s in scenarios
        for f in s.expected
        if (c := criterion_for(s, f, brd, bindings))
    ]
    assert {c[0] for c, _ in bound} >= {"AC-02", "NEG-26"}
    assert all(Decimal(c[1]) == Decimal(value) for c, value in bound)


def test_a_correct_application_passes_every_servicing_scenario(scenarios):
    assert _wrong(StandIn(), scenarios) == set()


@pytest.mark.parametrize(
    ("app", "caught_by"),
    [
        (StandIn(skip="whole"), "Amount with cents rejected"),
        (StandIn(minimum=10), "$24, below the $25 minimum, rejected"),
        (StandIn(minimum=26), "Minimum advance of $25 accepted"),
        (StandIn(skip="daily"), "Second advance on the same day rejected"),
        (StandIn(skip="ceiling"), "One dollar more: draw over available credit"),
    ],
)
def test_each_missing_rule_is_caught(scenarios, app, caught_by):
    assert caught_by in _wrong(app, scenarios)


def test_a_refused_first_advance_is_an_error_not_a_result(scenarios):
    app = StandIn(minimum=200)
    client = AutClient(BASE, transport=httpx.MockTransport(app.handler))
    two = [s for s in scenarios if "prior_advance" in s.inputs]
    assert len(two) == 2
    assert [o.status for o in run_local(client, two)] == ["error", "error"]


# --- Kane ------------------------------------------------------------------------------------


def test_kane_types_whole_dollars_only_under_the_new_rules(scenarios):
    for s in scenarios:
        if s.kind.startswith("cash_advance") and "ui" in s.tiers:
            assert "Enter 500.00 in the field" in objective(s, BASE, {})
            assert "Enter 500 in the field" in objective(s, BASE, {}, whole_dollars=True)


@pytest.mark.parametrize("between", [False, True])
def test_failed_kane_attempts_reset_the_loan_only_under_the_new_rules(
    tmp_path, monkeypatch, scenarios, between
):
    monkeypatch.setattr(kane_adapter, "_run_tree", lambda *a, **k: ("", "", False))
    app = StandIn()
    kane = kane_adapter.KaneUI(tmp_path, BASE, reset_between_attempts=between)
    ui = [s for s in scenarios if s.kind == "cash_advance" and "ui" in s.tiers]
    kane.run(ui, AutClient(BASE, transport=httpx.MockTransport(app.handler)))
    resets = sum(c.endswith("/reset") for c in app.calls)
    assert resets == 2 + (kane_adapter.AUTHORING_RETRIES if between else 0)


def test_the_live_backend_takes_the_rules_of_the_runs_version():
    def backend(spec):
        cfg = runner.RunConfig(run_id="x", mode="live", spec_version=spec, aut_base_url=BASE)
        return runner._backend(cfg).servicing

    assert backend("ever-30").ONE_ADVANCE_PER_DAY and backend("ever-30").WHOLE_DOLLAR_ADVANCES
    assert not backend("current").ONE_ADVANCE_PER_DAY


# --- whole pipeline --------------------------------------------------------------------------


def _pipeline(tmp_path: Path, monkeypatch, app: StandIn) -> dict:
    """A live-mode run of the API tier against the stand-in: no browser, no cloud, no tracker."""
    monkeypatch.setattr(
        live, "AutClient", lambda url: AutClient(url, httpx.MockTransport(app.handler))
    )
    monkeypatch.setattr(runner, "_defects", lambda cfg: None)
    shutil.copy(REPO_ROOT / "fixtures/decisions/demo_decisions.yaml", tmp_path / "d.yaml")
    shutil.copy(REPO_ROOT / "scenarios/registry.json", tmp_path / "reg.json")
    cfg = runner.RunConfig(
        run_id="ever30",
        mode="live",
        spec_version="ever-30",
        aut_base_url=BASE,
        api_runner="local",
        ui=False,
        auto_approve=True,
        decisions_path=str(tmp_path / "d.yaml"),
        registry_path=str(tmp_path / "reg.json"),
    )
    out = runner.start(cfg, AutoApproveGate(), runs_root=tmp_path / "runs")
    assert out.status == "complete", out.halt_reason
    return json.loads(Path(out.bundle).read_text("utf-8"))


def _api_defects(bundle: dict) -> set[str]:
    titles = {s["id"]: s["title"] for s in bundle["scenarios"]}
    return {
        titles[f["scenario_id"]]
        for f in bundle["findings"]
        if f["classification"] in ("PRODUCT_DEFECT", "SPEC_OR_ORACLE_DISCREPANCY")
    }


def test_the_pipeline_runs_the_version_and_gives_new_tests_permanent_ids(tmp_path, monkeypatch):
    bundle = _pipeline(tmp_path, monkeypatch, StandIn())
    assert _api_defects(bundle) == set()
    before = json.loads((REPO_ROOT / "scenarios/registry.json").read_text("utf-8"))["ids"]
    after = json.loads((tmp_path / "reg.json").read_text("utf-8"))["ids"]
    assert before.items() <= after.items() and len(after) == len(before) + 10
    audit = (tmp_path / "runs/ever30/audit.jsonl").read_text("utf-8")
    assert '"spec_rules"' in audit and '"ONE_ADVANCE_PER_DAY"' in audit


def test_the_pipeline_reports_a_missing_daily_limit_as_a_product_defect(tmp_path, monkeypatch):
    bundle = _pipeline(tmp_path, monkeypatch, StandIn(skip="daily"))
    assert _api_defects(bundle) == {"Second advance on the same day rejected"}


# --- console ---------------------------------------------------------------------------------


def test_the_console_names_the_version_and_keeps_it_off_the_story_cards(tmp_path):
    from stlc.console.server import SPEC_LABELS, SPEC_VERSIONS, Console

    assert SPEC_VERSIONS[-1] == "ever-30"
    assert SPEC_LABELS == {"ever-30": "EVER-30 rules (proposed)"}
    runs = tmp_path / "runs"
    for run_id, spec in (("a", "v1.0.1"), ("b", "ever-30")):
        (runs / run_id).mkdir(parents=True)
        run = {"run_id": run_id, "status": "complete", "brd": {"spec_version": spec}}
        (runs / run_id / "bundle.json").write_text(json.dumps({"run": run}), encoding="utf-8")
        cfg = {
            "spec_version": spec if spec == "ever-30" else "current",
            "metadata": {"story": {"id": "EVER-30", "requirements": ["FR-S6"]}},
        }
        (runs / run_id / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
    console = Console(runs, registry_path=tmp_path / "reg.json", story_links={})
    assert console._latest_bundle()[0] == "a"  # the newer run is on proposed rules
    text = {r: console.focus(r)["requirements"][0]["text"] for r in ("a", "b")}
    assert "minimum $10;" in text["a"] and "minimum $25;" in text["b"]
