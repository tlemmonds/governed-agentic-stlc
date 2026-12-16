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

import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

from stlc.aut.client import AutClient
from stlc.execution.backend import ANCHOR_FIELDS, Observation, ui_value
from stlc.redact import redact
from stlc.scenarios import UI_FIELDS, Scenario, load_catalog, servicing_login_variables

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


def testid_for(kind: str, field: str) -> str:
    if kind == "payment":
        return PAYMENT_TESTID[field]
    return TESTID[field.removesuffix("_after_plaid")]


def kane_var(kind: str, field: str) -> str:
    """The name Kane stores a field under: the element's data-testid, never our field name.

    A semantic name misleads Kane: asked to store 'principal', it read the loan's original
    principal from the summary instead of the payment-principal element."""
    if field == "confirm_control":
        return "confirm_button_count"
    suffix = "_after_plaid" if field.endswith("_after_plaid") else ""
    return testid_for(kind, field).replace("-", "_") + suffix


def _stores(kind: str, fields) -> str:
    """Numbered, one per element: a run-on list let Kane read one field from another's
    element (Marcus's APR from decision-value, three attempts in a row)."""
    return " ".join(f"({i}) {_store(kind, f)}." for i, f in enumerate(fields, start=1))


def _store(kind: str, field: str) -> str:
    # Kane exports this as a presence check plus a text read. There is deliberately no
    # "otherwise store 'none'" branch: Kane exports such a fallback as a runtime Kane call, which
    # replay must never make. An absent element simply leaves the field unobserved (fail closed).
    testid = testid_for(kind, field)
    return (
        f"if the page's DOM has an element with data-testid '{testid}' (check the DOM, not the "
        f"screenshot), store the text of exactly that element as '{kane_var(kind, field)}'"
    )


# Calls that ask a cloud vision model at replay time. HyperExecute VMs carry no credentials, so
# there they return nothing: a vision check can only make a branch false and lose a value, never
# invent one. An export is rejected when vision touches a PLANNED field's element (that value
# would never be observed, and an LLM must not decide evidence anyway, D12). Vision guarding a
# field the screen does not show (APR on a decline) is harmless. ``execute_kane_cli`` appears
# only in branches Kane did not take while authoring; reaching it means the replay diverged from
# the authored screen, and it then fails closed.
VISION = ("vision_query", "get_vision_coordinates")


def vision_on_planned(source: str, s: Scenario) -> list[str]:
    anchors = {
        f: ("Confirm cash advance" if f == "confirm_control" else testid_for(s.kind, f))
        for f in s.fields_for("ui")
    }
    lines = [ln for ln in source.splitlines() if any(f"testmu.{c}(" in ln for c in VISION)]
    return [f for f, a in anchors.items() if any(a in ln for ln in lines)]


# On-screen labels Kane may anchor a read on instead of the test id. A label locator that also
# bakes in the authoring-time value ("First payment $921.33 · Total") can only miss on replay,
# never read a different field.
FIELD_LABELS = {"first_payment": "First payment", "confirm_control": "Confirm cash advance"}
# Containers that wrap exactly one field's element: Kane often reads the decision through
# decision-outcome (its last child). ``ui_value`` reduces such a read to the decision word.
CONTAINER_TESTIDS = {"decision": "decision-outcome", "decision_after_plaid": "decision-outcome"}


def misanchored_fields(source: str, s: Scenario) -> list[str]:
    """Planned fields whose stored value is not read from the element we asked for.

    Kane has stored 'decision_apr' from the decision-value element; replaying that export
    would report a false mismatch on every browser. Each ``set_var('<var>', ...)`` statement
    must name its field's own data-testid, or the field's on-screen label (the confirm count,
    its button name). A field never stored is not misanchored: it is simply unobserved."""
    bad = []
    for f in s.fields_for("ui"):
        var = kane_var(s.kind, f)
        lines = [ln for ln in source.splitlines() if f"set_var('{var}'," in ln]
        tid = testid_for(s.kind, f) if f != "confirm_control" else None
        anchors = [FIELD_LABELS[f]] if f in FIELD_LABELS else []
        for t_id in [tid, CONTAINER_TESTIDS.get(f)]:
            if t_id:
                anchors += [f'data-testid=\\"{t_id}\\"', f'data-testid="{t_id}"']
        if lines and not all(any(a in ln for a in anchors) for ln in lines):
            bad.append(f)
    return bad


def harness_fields(s: Scenario) -> list[str]:
    """``field=kane_var`` pairs the replay harness reads back from Kane's variable store."""
    return [f"{f}={kane_var(s.kind, f)}" for f in s.fields_for("ui")]


def _wizard(bank_testid: str, income_edit: str = "") -> str:
    """The apply wizard, step by step (D12). Prescriptive on purpose: a loose objective lets
    Kane explore, and its exploration is exported as steps that do not replay. The waits also
    keep clear of an observed AUT race (docs/AUT_OBSERVATIONS.md, OBS-02)."""
    return (
        "On every page, wait 2 seconds for it to finish loading before acting. Click the element "
        "with data-testid 'to-review'. On the review page click 'confirm-correct', "
        "'consent-edisclosure' and 'consent-obtain', then click 'review-continue'. On the "
        "pre-qualification page click 'prequal-continue'. On the bank page click "
        f"'{bank_testid}'. On the income page {income_edit}wait 2 seconds, then click "
        "'submit-income'. Wait until the element with data-testid 'decision-value' is shown, "
        "then stop there: do not accept the offer, set up an account or open any later step. "
        "Any decision (approval, counter-offer, decline, or a request for more information or "
        "bank verification) is an acceptable outcome: you are recording it, not judging it."
    )


# The servicing login reaches Kane as variables, its documented way to pass a login (D26). Written
# into the objective text, it made TestMu's firewall refuse to save the recording (403).
LOGIN_TEXT = (
    "Enter {{servicing_username}} in the field with data-testid 'in-username' and "
    "{{servicing_password}} in the field with data-testid 'in-password', then click the element "
    "with data-testid 'login' and wait 2 seconds for the dashboard to load."
)


def objective(
    s: Scenario, base_url: str, persona_ids: dict[str, str], whole_dollars: bool = False
) -> str:
    """Deterministic Kane objective for a UI scenario (inputs only, no expected values).

    ``whole_dollars``: the advance field takes no cents (EVER-30), so 500.00 is typed as 500."""
    if s.kind in ("persona_flow", "underwriting"):
        persona = persona_ids[s.inputs.get("customer_id") or s.inputs["ui_persona"]]
        bank = "bank-continue" if s.inputs["bank_verified"] == "True" else "skip-bank"
        edit = ""
        if s.kind == "underwriting":
            edit = (
                f"set the field with data-testid 'in-creditScore' to {s.inputs['credit_score']} "
                f"and the field with data-testid 'in-monthlyDebt' to {s.inputs['monthly_debt']}, "
                "keeping every other prefilled value; "
            )
        stores = _stores(s.kind, ("decision", "apr", "amount"))
        text = (
            f"Go to {base_url}/apply?persona={persona}. The persona prefills the application; "
            f"do not change any prefilled value unless told to. {_wizard(bank, edit)} "
            f"Then {stores}."
        )
        if s.kind == "persona_flow" and "decision_after_plaid" in s.expected:
            text += (
                f" Next, start a fresh application: go to {base_url}/apply?persona={persona} "
                "again, do not change any prefilled value, and follow these steps (clicking "
                "'bank-continue' links the prefilled Plaid sandbox account). "
                f"{_wizard('bank-continue')} Then "
                f"{_store(s.kind, 'decision_after_plaid')}."
            )
        return text + " Verify that the element with data-testid 'decision-value' is displayed."
    portal = f"Go to {base_url}/portal and wait 2 seconds. {LOGIN_TEXT}"
    advance = s.inputs.get("amount", "")
    if whole_dollars:
        advance = advance.removesuffix(".00")
    if s.kind == "cash_advance":
        stores = _stores(s.kind, UI_FIELDS["cash_advance"])
        return (
            f"{portal} Enter {advance} in the field with data-testid 'in-advance', "
            "click 'advance-continue', wait 2 seconds, then click the 'Confirm cash advance' "
            "button once and wait 2 seconds. On the receipt, "
            f"{stores}. Verify that the element with data-testid 'new-balance' is displayed."
        )
    if s.kind == "cash_advance_double_confirm":
        return (
            f"{portal} Enter {advance} in the field with data-testid 'in-advance', "
            "click 'advance-continue' and wait 2 seconds. Double-click the 'Confirm cash "
            "advance' button and wait 2 seconds. "
            f"On the page that follows, {_store(s.kind, 'new_balance')}; then "
            # The confirm button has no data-testid (NFR-03's deliberate churn spot): count it
            # by accessible name, a DOM read, so replay never needs a cloud vision query.
            "count, with a query of the page's DOM (not from the screenshot), the button "
            "elements whose text is exactly 'Confirm cash advance', and store that number as "
            "'confirm_button_count'. Verify that the element with data-testid 'new-balance' is "
            "displayed."
        )
    if s.kind == "payment":
        stores = _stores(s.kind, PAYMENT_TESTID)
        return (
            f"{portal} Enter {s.inputs['amount']} in the field with data-testid 'in-payment', "
            "click 'make-payment' and wait 2 seconds. On the payment result, "
            f"{stores}. "
            "Verify that the element with data-testid 'payment-new-balance' is displayed."
        )
    raise ValueError(f"no UI objective for kind {s.kind}")


def session_values(execution: dict[str, Any]) -> dict[str, str]:
    """Values Kane stored, read from its session record (``execution.json``).

    kane-cli's ``run_end.final_state`` omits values stored inside an if-branch (observed with
    kane-cli 0.8.16), so the session record is the source. Only the branch Kane resolved is
    read, and only successful operations count.
    """
    out: dict[str, str] = {}

    def walk(nodes: list) -> None:
        for n in nodes or []:
            if n.get("content_type") == "conditional_block":
                i = n.get("resolved_branch_index")
                branches = n.get("branches") or []
                if isinstance(i, int) and 0 <= i < len(branches) and branches[i].get("passed"):
                    walk(branches[i].get("children"))
                continue
            for op in n.get("operations") or []:
                name = op.get("query_variable_name")
                if name and op.get("status") == "success":
                    out[name] = str(op.get("query_variable_value", ""))
            walk(n.get("children"))

    walk(execution.get("instructions"))
    return out


def ui_values(final_state: dict[str, Any], s: Scenario) -> dict[str, str]:
    """Observed UI values: the stored fields this scenario reconciles."""
    names = {f: kane_var(s.kind, f) for f in UI_FIELDS[s.kind]}
    return {f: ui_value(f, final_state[v]) for f, v in names.items() if v in final_state}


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


# Kane authoring is test construction, retried once whatever went wrong (crash, hang, or a
# failed verdict); every earlier attempt is disclosed on the observation. Product stability is
# measured where it belongs, on the cross-browser replays and their retries. A genuinely broken
# screen fails the retry too and stays error evidence.
AUTHORING_RETRIES = 2
# Kane's step budget for one pass through a flow. The vendored 30 was too tight: one pass of the
# application alone takes about 23 steps, and SC-005 (two passes) hit it three times (D26).
MAX_STEPS = 60
# SC-005 took 349, 454 and about 515 s of its first 600 s limit, so its second
# pass counts double: 900 s in all. A retry costs more time than a longer wait (D26).
SECOND_PASS_TIME = 2


def _run_tree(
    cmd: list[str], cwd: Path, env: dict, timeout: float, log_dir: Path
) -> tuple[str, str, bool]:
    """Run ``cmd`` with output to files (not pipes) and kill its whole process tree on timeout.

    kane-cli spawns a runner and a browser; on Windows those children keep an inherited pipe
    open after the parent is killed, so a pipe-based wait can hang past every timeout.
    """
    out_p, err_p = log_dir / "driver.stdout", log_dir / "driver.stderr"
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    with open(out_p, "wb") as out, open(err_p, "wb") as err:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdout=out,
            stderr=err,
            creationflags=flags,
            start_new_session=sys.platform != "win32",
        )
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
    read = lambda p: p.read_bytes().decode("utf-8", errors="replace")  # noqa: E731
    stdout, stderr = read(out_p), read(err_p)
    out_p.unlink(missing_ok=True)
    err_p.unlink(missing_ok=True)
    return stdout, stderr, timed_out


def _kill_tree(proc: subprocess.Popen) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False
        )
    else:
        import signal

        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=30)


class KaneUI:
    """Runs Kane for each UI scenario; returns Observations plus Kane's code exports."""

    def __init__(
        self,
        workdir: Path,
        base_url: str,
        timeout_s: int = 300,
        workers: int = 1,
        build_name: str = "governed-stlc",
        whole_dollars: bool = False,
    ):
        self.workdir, self.base_url = Path(workdir), base_url
        self.timeout_s, self.workers, self.build_name = timeout_s, workers, build_name
        self.whole_dollars = whole_dollars
        self.persona_ids = load_catalog().get("ui_persona_ids", {})
        self.login_variables = servicing_login_variables()
        self.exports: dict[str, Path] = {}  # scenario id -> exported test.py
        self.dropped: dict[str, list[str]] = {}  # scenario id -> misanchored, never replayed

    def _write_login_variables(self) -> None:
        """Kane reads ``.testmuai/variables/*.json`` from its working directory. Not marked
        secret: it is the AUT's synthetic demo login."""
        path = self.workdir / "vendor" / ".testmuai" / "variables" / "servicing_login.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        values = {name: {"value": value} for name, value in self.login_variables.items()}
        path.write_text(json.dumps(values, indent=2), encoding="utf-8")

    def _run_one(self, s: Scenario, reset: Callable[[], None] | None = None) -> Observation:
        try:
            return self._author(s, reset)
        except Exception as exc:  # noqa: BLE001 - one broken flow is evidence, not a crash
            return Observation(
                scenario_id=s.id,
                scenario_key=s.key,
                tier="ui",
                browser="chrome",
                attempt=1,
                status="error",
                values={},
                error=f"{type(exc).__name__}: {exc}"[:500],
                duration_ms=0,
                engine="kane",
                source="live",
            )

    @staticmethod
    def _passes(s: Scenario) -> int:
        """How many times the flow goes through the application (SC-005: twice)."""
        return 2 if "decision_after_plaid" in s.expected else 1

    def timeout_for(self, s: Scenario) -> int:
        """SC-005 was cut off seconds before finishing (D26): its second pass gets extra time."""
        return self.timeout_s * (1 + SECOND_PASS_TIME * (self._passes(s) - 1))

    def max_steps_for(self, s: Scenario) -> int:
        return MAX_STEPS * self._passes(s)

    def _author(self, s: Scenario, reset: Callable[[], None] | None = None) -> Observation:
        sc_dir = self.workdir / "kane" / s.id
        sc_dir.mkdir(parents=True, exist_ok=True)
        timeout_s = self.timeout_for(s)
        args = {
            "objective": objective(s, self.base_url, self.persona_ids, self.whole_dollars),
            "sc_id": s.id,
            "req": s.covers[0],
            "title": s.title,
            "key": s.key,
            "timeout": timeout_s,
            "asset": str(sc_dir / f"{s.id.lower()}_test.md"),
            "export": str(sc_dir / "export"),
            "build": self.build_name,
        }
        (sc_dir / "args.json").write_text(json.dumps(args, indent=2), encoding="utf-8")
        started = time.time()
        infra: list[str] = []
        for attempt in range(1 + AUTHORING_RETRIES):
            # Each attempt stands alone. Kane leaves an existing export folder as it is, so a
            # retry was judged on the first attempt's code; and a servicing flow moves money,
            # so a retry without a reset would read a balance that includes earlier attempts.
            shutil.rmtree(sc_dir / "export", ignore_errors=True)
            if attempt and reset:
                reset()
            stdout, stderr, timed_out = _run_tree(
                [sys.executable, "-c", _DRIVER, str(sc_dir / "args.json")],
                cwd=self.workdir / "vendor",
                env={
                    **os.environ,
                    "KANE_AUTH_MODE": "stored",
                    "KANE_CLI_USER_AGENT": "governed-stlc",
                    "KANE_RECORD_MAX_STEPS": str(self.max_steps_for(s)),
                },
                timeout=timeout_s + 120,
                log_dir=sc_dir,
            )
            (sc_dir / "driver.log").write_text(
                redact(stdout[-20000:] + stderr[-5000:]), encoding="utf-8"
            )
            line = next((ln for ln in stdout.splitlines() if ln.startswith("@@RESULT@@")), None)
            result: dict[str, Any] = json.loads(line[len("@@RESULT@@") :]) if line else {}
            ok, reason, export, values = self._accept(result, s, sc_dir)
            if ok:
                break
            infra.append("timeout" if timed_out else reason)
        proc_stderr = stderr
        if export:
            self.exports[s.id] = export
        return Observation(
            scenario_id=s.id,
            scenario_key=s.key,
            tier="ui",
            browser="chrome",
            attempt=1,
            status="ok" if ok else "error",
            values=values if ok else {},
            error=None if ok else (infra[-1] if infra else proc_stderr[-300:] or "kane failed"),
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
                | {"authoring_retries": infra, "dropped_fields": self.dropped.get(s.id, [])}
            ),
        )

    def _accept(
        self, result: dict, s: Scenario, sc_dir: Path
    ) -> tuple[bool, str, Path | None, dict[str, str]]:
        """An authoring counts only if Kane passed, every planned field was stored, and the
        export can replay offline. A failed authoring exports the steps it took before failing,
        so it is never replayed (the scenario then has no Playwright evidence: fail closed)."""
        if result.get("status") != "passed":
            summary = str(result.get("summary") or "")[:200]
            return False, f"kane {result.get('status') or 'crashed'}: {summary}", None, {}
        stored = {**(result.get("final_state") or {}), **self._session_store(result)}
        values = ui_values(stored, s)
        # Only an anchor (always on a result screen) is required: a defect can legitimately
        # remove an APR or an amount, and that absence is the finding, not a failed authoring.
        unobserved = [f for f in s.fields_for("ui") if f in ANCHOR_FIELDS and not values.get(f)]
        if unobserved:
            return False, f"kane stored no value for {', '.join(unobserved)}", None, values
        export = self._find_export(result, sc_dir)
        if export is None:
            return False, "kane produced no code export", None, values
        source = export.read_text("utf-8")
        by_vision = vision_on_planned(source, s)
        if by_vision:
            return False, f"export checks {', '.join(by_vision)} by vision", None, values
        wrong = misanchored_fields(source, s)
        if any(f in ANCHOR_FIELDS for f in wrong):
            return False, f"export reads {', '.join(wrong)} from the wrong element", None, values
        # A non-anchor field read from the wrong element is dropped (never replayed, never
        # Kane evidence) and disclosed; the rest of the authoring stands.
        self.dropped[s.id] = wrong
        return True, "", export, {k: v for k, v in values.items() if k not in wrong}

    def harness_fields(self, s: Scenario) -> list[str]:
        dropped = set(self.dropped.get(s.id, []))
        return [pair for pair in harness_fields(s) if pair.split("=", 1)[0] not in dropped]

    @staticmethod
    def _session_store(result: dict) -> dict[str, str]:
        session = result.get("session_id") or ""
        path = Path.home() / ".testmuai" / "kaneai" / "sessions" / session / "execution.json"
        if not session or not path.is_file():
            return {}
        return session_values(json.loads(path.read_text("utf-8")))

    @staticmethod
    def _find_export(result: dict, sc_dir: Path) -> Path | None:
        session = result.get("session_id") or ""
        session_dir = Path.home() / ".testmuai" / "kaneai" / "sessions" / session
        cands = [result.get("code_export_dir"), str(sc_dir / "export")]
        if session:
            cands.append(str(session_dir / "code-export"))
        for cand in cands:
            if cand and (Path(cand) / "test.py").exists():
                dest = sc_dir / "export"
                if Path(cand).resolve() != dest.resolve():
                    shutil.copytree(cand, dest, dirs_exist_ok=True)
                return dest / "test.py"
        return None

    def run(self, scenarios: list[Scenario], aut: AutClient) -> list[Observation]:
        """One flow at a time by default: concurrent local kane-cli runs drive one shared browser
        and read each other's tabs (D12). Servicing flows also share L2001: reset around each."""
        ui = [s for s in scenarios if "ui" in s.tiers and s.expected_status == "determined"]
        apply_flows = [s for s in ui if s.kind in ("persona_flow", "underwriting")]
        portal = [s for s in ui if s not in apply_flows]
        if portal:
            self._write_login_variables()
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            out = list(pool.map(self._run_one, apply_flows))
        for s in portal:
            aut.reset_loan(s.inputs["loan_id"])
            try:
                out.append(self._run_one(s, partial(aut.reset_loan, s.inputs["loan_id"])))
            finally:
                aut.reset_loan(s.inputs["loan_id"])
        return out
