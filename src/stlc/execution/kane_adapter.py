"""UI tier, step 1: KaneAI verification through the vendored ``kane_record`` stage.

Each UI scenario becomes a deterministic natural-language objective built from its INPUTS
(never from expected values). Kane authors the flow on the live AUT, stores on-screen values
by ``data-testid`` ("store ... as '<field>'"), and exports its own Playwright code, which
step 2 (HyperExecute) replays across browsers. Kane authors fresh on every live run so a
defect that changes the screen cannot be masked by a recording made against a clean AUT.

Credentials: kane-cli's stored login and a local headless browser (vendor patch 0001,
``KANE_AUTH_MODE=stored``), so no key appears on a command line or in a URL.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from stlc.aut.client import AutClient
from stlc.execution.backend import Observation
from stlc.redact import redact
from stlc.scenarios import UI_FIELDS, Scenario, load_catalog

TESTID = {  # field -> data-testid on the screen where Kane reads it
    "decision": "decision-value",
    "apr": "decision-apr",
    "amount": "approved-amount",
    "fee": "receipt-fee",
    "cash_delivered": "advance-cash-delivered",
    "new_balance": "new-balance",
    "first_payment": "first-payment-amount",
}
PAYMENT_TESTID = {
    "interest": "payment-interest",
    "principal": "payment-principal",
    "new_balance": "payment-new-balance",
}


def _store(field: str, testid: str) -> str:
    return (
        f"if an element with data-testid '{testid}' is visible, store its text as "
        f"'{field}', otherwise store 'none' as '{field}'"
    )


def objective(s: Scenario, base_url: str, persona_ids: dict[str, str]) -> str:
    """Deterministic Kane objective for a UI scenario (inputs only, no expected values)."""
    if s.kind in ("persona_flow", "underwriting"):
        if s.kind == "persona_flow":
            start = f"Go to {base_url}/apply?persona={persona_ids[s.inputs['customer_id']]}."
            edit = "Do not change any prefilled value."
        else:
            start = f"Go to {base_url}/apply?persona={persona_ids['C1001']}."
            edit = (
                f"Change the requested loan amount to {s.inputs['requested_amount']}, the annual "
                f"income to {s.inputs['annual_income']}, the credit score to "
                f"{s.inputs['credit_score']} and the monthly debt to "
                f"{s.inputs['monthly_debt']}; keep every other prefilled value."
            )
        stores = "; ".join(_store(f, TESTID[f]) for f in ("decision", "apr", "amount"))
        text = (
            f"{start} The persona prefills the application. {edit} Continue through every "
            "step of the application, accepting required consents and skipping bank linking "
            f"if it is offered, until the decision is shown. Then {stores}."
        )
        if s.kind == "persona_flow" and "decision_after_plaid" in s.expected:
            text += (
                " If more information is requested, link a bank account with the Plaid "
                "sandbox using username user_good and password pass_good, resubmit, and "
                f"{_store('decision_after_plaid', TESTID['decision'])}."
            )
        return text + " Verify that a decision outcome is displayed."
    portal = f"Go to {base_url}/portal and sign in as the prefilled servicing customer."
    if s.kind == "cash_advance":
        stores = "; ".join(_store(f, TESTID[f]) for f in UI_FIELDS["cash_advance"])
        return (
            f"{portal} Start a cash advance, enter {s.inputs['amount']} as the amount, continue "
            "to the review step and confirm the cash advance once. On the receipt, "
            f"{stores}. Verify the receipt is displayed."
        )
    if s.kind == "cash_advance_double_confirm":
        return (
            f"{portal} Start a cash advance, enter {s.inputs['amount']} as the amount and "
            "continue to the review step. Double-click the 'Confirm cash advance' button. "
            f"On the page that follows, {_store('new_balance', TESTID['new_balance'])}; then "
            "if a 'Confirm cash advance' button is still visible store 'present' as "
            "'confirm_control', otherwise store 'absent' as 'confirm_control'. Verify the "
            "receipt is displayed."
        )
    if s.kind == "payment":
        stores = "; ".join(_store(f, t) for f, t in PAYMENT_TESTID.items())
        return (
            f"{portal} Make a payment of {s.inputs['amount']}. On the payment result, {stores}. "
            "Verify the payment result is displayed."
        )
    raise ValueError(f"no UI objective for kind {s.kind}")


def ui_values(final_state: dict[str, Any], s: Scenario) -> dict[str, str]:
    """Observed UI values: the stored fields this scenario reconciles ('none' = not shown)."""
    out = {}
    for f in UI_FIELDS[s.kind]:
        if f in final_state:
            v = str(final_state[f]).strip()
            out[f] = "" if v.lower() == "none" else v
    return out


_DRIVER = """
import json, sys
sys.path.insert(0, "ci")
import kane_record
args = json.load(open(sys.argv[1], encoding="utf-8"))
from pathlib import Path
res = kane_record.record(args["objective"], sc_id=args["sc_id"], requirement_id=args["req"],
    description=args["title"], description_hash=args["key"], feature="governed-stlc",
    asset_path=Path(args["asset"]), build_name=args["build"], username="", access_key="",
    timeout_seconds=args["timeout"], code_export_dir=Path(args["export"]))
print("@@RESULT@@" + json.dumps(res, default=str))
"""


class KaneUI:
    """Runs Kane for each UI scenario; returns Observations plus Kane's code exports."""

    def __init__(
        self,
        workdir: Path,
        base_url: str,
        timeout_s: int = 300,
        workers: int = 3,
        build_name: str = "governed-stlc",
    ):
        self.workdir, self.base_url = Path(workdir), base_url
        self.timeout_s, self.workers, self.build_name = timeout_s, workers, build_name
        self.persona_ids = load_catalog().get("ui_persona_ids", {})
        self.exports: dict[str, Path] = {}  # scenario id -> exported test.py

    def _run_one(self, s: Scenario) -> Observation:
        sc_dir = self.workdir / "kane" / s.id
        sc_dir.mkdir(parents=True, exist_ok=True)
        args = {
            "objective": objective(s, self.base_url, self.persona_ids),
            "sc_id": s.id,
            "req": s.covers[0],
            "title": s.title,
            "key": s.key,
            "timeout": self.timeout_s,
            "asset": str(sc_dir / f"{s.id.lower()}_test.md"),
            "export": str(sc_dir / "export"),
            "build": self.build_name,
        }
        (sc_dir / "args.json").write_text(json.dumps(args, indent=2), encoding="utf-8")
        env = {**os.environ, "KANE_AUTH_MODE": "stored", "KANE_CLI_USER_AGENT": "governed-stlc"}
        started = time.time()
        proc = subprocess.run(
            [sys.executable, "-c", _DRIVER, str(sc_dir / "args.json")],
            cwd=self.workdir / "vendor",
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self.timeout_s + 120,
            check=False,
        )
        (sc_dir / "driver.log").write_text(
            redact(proc.stdout[-20000:] + proc.stderr[-5000:]), encoding="utf-8"
        )
        line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("@@RESULT@@")), None)
        result: dict[str, Any] = json.loads(line[len("@@RESULT@@") :]) if line else {}
        export = self._find_export(result, sc_dir)
        if export:
            self.exports[s.id] = export
        ok = result.get("status") == "passed"
        return Observation(
            scenario_id=s.id,
            scenario_key=s.key,
            tier="ui",
            browser="chrome",
            attempt=1,
            status="ok" if ok else "error",
            values=ui_values(result.get("final_state") or {}, s) if ok else {},
            error=None if ok else (result.get("summary") or proc.stderr[-300:] or "kane failed"),
            duration_ms=int((time.time() - started) * 1000),
            engine="kane",
            source="live",
            ref=result.get("test_url") or None,
            raw=redact(
                {
                    k: result.get(k)
                    for k in (
                        "status",
                        "one_liner",
                        "summary",
                        "final_state",
                        "duration",
                        "test_url",
                        "session_id",
                    )
                }
            ),
        )

    @staticmethod
    def _find_export(result: dict, sc_dir: Path) -> Path | None:
        for cand in (result.get("code_export_dir"), str(sc_dir / "export")):
            if cand and (Path(cand) / "test.py").exists():
                dest = sc_dir / "export"
                if Path(cand).resolve() != dest.resolve():
                    shutil.copytree(cand, dest, dirs_exist_ok=True)
                return dest / "test.py"
        return None

    def run(self, scenarios: list[Scenario], aut: AutClient) -> list[Observation]:
        """Personas in parallel; servicing flows share L2001, so they run in order with resets."""
        ui = [s for s in scenarios if "ui" in s.tiers and s.expected_status == "determined"]
        apply_flows = [s for s in ui if s.kind in ("persona_flow", "underwriting")]
        portal = [s for s in ui if s not in apply_flows]
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            out = list(pool.map(self._run_one, apply_flows))
        for s in portal:
            aut.reset_loan(s.inputs["loan_id"])
            try:
                out.append(self._run_one(s))
            finally:
                aut.reset_loan(s.inputs["loan_id"])
        return out
