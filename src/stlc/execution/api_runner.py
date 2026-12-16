"""API tier: execute scenarios over HTTP and turn responses into Observations.

Used two ways with identical logic: in-process (``run_local``) and inside the generated
HyperExecute suite (``python -m stlc.execution.api_runner``), so the parallel cloud run and the
local run cannot drift. Servicing scenarios share seed loan L2001 and therefore run
sequentially, each starting from a loan reset.
"""

from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from stlc.aut.client import AutClient, AutError
from stlc.execution.backend import Observation
from stlc.scenarios import Scenario

# Documented AUT messages -> rejection / reason codes (spec terms, not AUT internals).
_REJECTIONS = [
    ("minimum cash advance", "BELOW_MINIMUM"),
    ("exceeds your available credit", "EXCEEDS_AVAILABLE_CREDIT"),
    ("whole dollar", "NOT_WHOLE_DOLLARS"),  # EVER-30
    ("already taken a cash advance", "DAILY_LIMIT"),  # EVER-30
    ("does not cover accrued interest", "SUB_INTEREST"),
    ("exceeds the payoff", "OVERPAYMENT"),
    ("already paid off", "LOAN_RETIRED"),
    ("must be > 0", "NON_POSITIVE"),
]
_REASONS = [
    ("missing required data", "MISSING_INPUT"),
    ("bank verification", "BANK_UNVERIFIED"),
    ("income", "INCOME"),
    ("credit score", "CREDIT"),
    ("dti", "DTI"),
    ("no eligible pricing tier", "NO_TIER"),
    ("counter-offer floor", "BELOW_COUNTER_FLOOR"),
]
SERVICING_KINDS = {"cash_advance", "payment", "interest"}


def _code(text: str, table: list[tuple[str, str]]) -> str:
    low = (text or "").lower()
    return next((code for needle, code in table if needle in low), f"UNMAPPED:{text}")


def _s(v: Any) -> str:
    return "" if v is None else str(v)


def decision_values(d: dict[str, Any], suffix: str = "") -> dict[str, str]:
    decision = d.get("decision") or ""
    amount = (
        d.get("approvedAmount")
        if decision == "Approve"
        else (d.get("counterOffer") or {}).get("amount")
    )
    reasons = []
    if decision in ("Decline", "RFAI"):
        reasons = [_code(r, _REASONS) for r in d.get("reasons") or []]
    vals = {
        "decision": decision,
        "tier": _s(d.get("tier")),
        "apr": _s(d.get("apr")),
        "amount": _s(amount),
        "reasons": "|".join(reasons),
    }
    return {f"{k}{suffix}": v for k, v in vals.items()}


def _application_fields(inputs: dict[str, str], name: str) -> dict[str, Any]:
    fields: dict[str, Any] = {"name": name, "email": "synthetic@example.invalid"}
    mapping = {
        "annual_income": "annualIncome",
        "credit_score": "creditScore",
        "monthly_debt": "monthlyDebt",
        "requested_amount": "requestedAmount",
    }
    for ours, theirs in mapping.items():
        if inputs.get(ours):  # empty string = missing input: omit the field entirely
            fields[theirs] = float(inputs[ours])
    if inputs.get("bank_verified"):
        fields["bankVerified"] = inputs["bank_verified"] == "True"
    if inputs.get("customer_id"):
        fields["customerId"] = inputs["customer_id"]
    return fields


def run_underwriting(client: AutClient, s: Scenario) -> tuple[dict[str, str], dict[str, Any]]:
    guid = client.create_application(_application_fields(s.inputs, f"Synthetic {s.id}"))
    first = client.submit(guid)
    values = decision_values(first)
    raw: dict[str, Any] = {"guid": guid, "submit": first}
    if s.kind == "persona_flow" and "decision_after_plaid" in s.expected:
        raw["plaid"] = client.plaid_link(guid)
        after = client.submit(guid)
        raw["submit_after_plaid"] = after
        values.update(decision_values(after, "_after_plaid"))
    return values, raw


def _prior_advance(client: AutClient, s: Scenario) -> dict[str, Any]:
    """Take the scenario's first advance, if it has one, and move it back in time (EVER-30).
    A refused first advance is an execution error, not a result of the advance under test."""
    if "prior_advance" not in s.inputs:
        return {}
    loan_id = s.inputs["loan_id"]
    status, body = client.cash_advance(loan_id, s.inputs["prior_advance"])
    if status != 200:
        raise AutError(f"first advance refused: {status} {body}")
    if days := int(s.inputs["prior_days_ago"]):
        client.age_last_advance(loan_id, days)
    return {"prior": {"status": status, "body": body, "days_ago": days}}


def run_servicing(client: AutClient, s: Scenario) -> tuple[dict[str, str], dict[str, Any]]:
    loan_id = s.inputs["loan_id"]
    client.reset_loan(loan_id)
    if s.inputs["balance"] != "9500.00":
        client.set_balance(loan_id, s.inputs["balance"])
    try:
        if s.kind == "interest":
            loan = client.get_loan(loan_id)
            return {"first_interest": _s(loan["firstPayment"]["interest"])}, {"loan": loan}
        if s.kind == "cash_advance":
            prior = _prior_advance(client, s)
            status, body = client.cash_advance(loan_id, s.inputs["amount"])
            balance = client.get_loan(loan_id)["currentBalance"]
            if status == 200:
                return {
                    "status": "accepted",
                    "fee": _s(body["fee"]),
                    "draw": _s(body["draw"]),
                    "cash_delivered": _s(body["cashDelivered"]),
                    "new_balance": _s(balance),
                    "available_after": _s(body["availableCreditAfter"]),
                    "first_payment": _s(body["firstPaymentAmount"]),
                }, {"status": status, "body": body, **prior}
            return {
                "status": "rejected",
                "rejection": _code(body.get("error", ""), _REJECTIONS),
                "new_balance": _s(balance),
            }, {"status": status, "body": body, **prior}
        if s.kind == "payment":
            status, body = client.payment(loan_id, s.inputs["amount"])
            balance = client.get_loan(loan_id)["currentBalance"]
            if status == 200:
                return {
                    "status": "accepted",
                    "interest": _s(body["interestPaid"]),
                    "principal": _s(body["principalPaid"]),
                    "new_balance": _s(balance),
                }, {"status": status, "body": body}
            return {
                "status": "rejected",
                "rejection": _code(body.get("error", ""), _REJECTIONS),
                "new_balance": _s(balance),
            }, {"status": status, "body": body}
        raise ValueError(f"no API runner for kind {s.kind}")
    finally:
        client.reset_loan(loan_id)


def observe(
    client: AutClient, s: Scenario, source: str = "live", ref: str | None = None
) -> Observation:
    started = time.time()
    try:
        if s.kind in SERVICING_KINDS:
            values, raw = run_servicing(client, s)
        else:
            values, raw = run_underwriting(client, s)
        status, error = "ok", None
    except Exception as exc:  # noqa: BLE001 - an execution failure is evidence, not a crash
        values, raw, status, error = {}, {}, "error", f"{type(exc).__name__}: {exc}"
    return Observation(
        scenario_id=s.id,
        scenario_key=s.key,
        tier="api",
        status=status,
        values=values,
        error=error,
        duration_ms=int((time.time() - started) * 1000),
        engine="http",
        source=source,
        ref=ref,
        raw=raw,
    )


def run_local(client: AutClient, scenarios: list[Scenario], workers: int = 4) -> list[Observation]:
    """API tier in-process: underwriting in parallel, servicing sequentially."""
    api = [s for s in scenarios if "api" in s.tiers and s.expected_status == "determined"]
    uw = [s for s in api if s.kind not in SERVICING_KINDS]
    sv = [s for s in api if s.kind in SERVICING_KINDS]
    with ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        out = list(pool.map(lambda s: observe(client, s, ref="local"), uw))
    out += [observe(client, s, ref="local") for s in sv]
    return out


def main(argv: list[str]) -> int:
    """HyperExecute entry: ``python -m stlc.execution.api_runner <scenarios.json> <SC>``."""
    import os

    scenarios = [Scenario.model_validate(x) for x in json.loads(Path(argv[0]).read_text("utf-8"))]
    target = argv[1]
    picked = (
        [s for s in scenarios if s.kind in SERVICING_KINDS]
        if target == "servicing"
        else [s for s in scenarios if s.id == target]
    )
    client = AutClient(os.environ["AUT_BASE_URL"])
    out_dir = Path("reports")
    out_dir.mkdir(exist_ok=True)
    failed = False
    for s in picked:
        obs = observe(client, s, ref=f"hyperexecute:{os.environ.get('HE_TASK_ID', '')}")
        (out_dir / f"obs_api_{s.id}.json").write_text(obs.model_dump_json(), encoding="utf-8")
        failed |= obs.status != "ok"
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
