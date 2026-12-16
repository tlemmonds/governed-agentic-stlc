"""Phase 4 execution layer, offline: controller, API runner, Kane objectives, HyperExecute
rendering and artifacts, vendor patches, missing-evidence fill. HTTP is mocked."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from stlc.aut.client import AutClient
from stlc.brd import ingest
from stlc.config import default_rules
from stlc.demo.controller import ForeignFlags, LockHeld, RunLock, controlled_run
from stlc.demo.record import save_fixtures
from stlc.execution.api_runner import decision_values, observe
from stlc.execution.hyperexecute_adapter import (
    UI_SERVICING_KINDS,
    parse_artifacts,
    render_yaml,
    selection,
)
from stlc.execution.kane_adapter import objective, ui_values
from stlc.execution.live import _fill_missing
from stlc.execution.vendor_stage import stage_vendor
from stlc.scenarios import ScenarioRegistry, build_scenarios, load_catalog

BASE = "https://aut.example.invalid"
UW = {
    "income": "48000",
    "score": "580",
    "dti_class": "le_0.36",
    "requested_vs_cap": "within",
    "bank_verified": "yes",
    "inputs_complete": "yes",
}


@pytest.fixture(scope="module")
def scenarios(tmp_path_factory):
    reg = ScenarioRegistry(tmp_path_factory.mktemp("r") / "r.json")
    rules = default_rules().with_overrides({"PAYMENT_EQUAL_TO_INTEREST": "reject"})
    return build_scenarios([(UW, ["NEG-03"], "design")], ingest(), rules, reg)


def _pick(scenarios, kind, **inputs):
    return next(
        s
        for s in scenarios
        if s.kind == kind and all(s.inputs.get(k) == v for k, v in inputs.items())
    )


# --- fake AUT --------------------------------------------------------------------------------


class FakeAut:
    """Minimal in-memory AUT: bug API + the endpoints the runner and controller call."""

    def __init__(self, enabled=()):
        self.enabled = set(enabled)
        self.presets = {"none": [], "demo-red": ["B01", "B08", "B09"], "flaky": ["B15"]}
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append(f"{method} {path}")
        if path == "/health":
            return httpx.Response(200, json={"ok": True})
        if path == "/api/admin/bugs" and method == "GET":
            bugs = [{"id": b, "enabled": b in self.enabled} for b in ("B01", "B08", "B09", "B15")]
            return httpx.Response(200, json={"bugs": bugs, "presets": self.presets})
        if path == "/api/admin/bugs/clear":
            self.enabled.clear()
            return httpx.Response(200, json={"ok": True})
        if path.startswith("/api/admin/bugs/preset/"):
            self.enabled = set(self.presets[path.rsplit("/", 1)[1]])
            return httpx.Response(200, json={"ok": True})
        if path == "/api/admin/reset" or path.endswith("/reset"):
            return httpx.Response(200, json={"ok": True})
        if path == "/api/applications" and method == "POST":
            return httpx.Response(201, json={"guid": "g1"})
        if path.endswith("/submit"):
            return httpx.Response(
                200,
                json={
                    "decision": "Approve",
                    "tier": "C",
                    "apr": 24.99,
                    "approvedAmount": 12000,
                    "counterOffer": None,
                    "reasons": ["Approved at $12000"],
                },
            )
        if path == "/api/loans/L2001/cash-advance":
            amount = json.loads(request.content)["amount"]
            if amount < 10:
                return httpx.Response(400, json={"error": "The minimum cash advance is $10.00."})
            return httpx.Response(
                200,
                json={
                    "fee": 50,
                    "draw": 550,
                    "cashDelivered": 500,
                    "availableCreditAfter": 1950,
                    "firstPaymentAmount": 921.34,
                },
            )
        if path == "/api/loans/L2001":
            return httpx.Response(
                200, json={"currentBalance": 9500, "firstPayment": {"interest": 142.42}}
            )
        return httpx.Response(404, json={"error": f"unhandled {method} {path}"})


@pytest.fixture
def aut():
    return FakeAut()


# --- controller --------------------------------------------------------------------------------


def test_controlled_run_applies_preset_and_always_clears(aut, tmp_path):
    seen = {}

    def run():
        seen["flags_during_run"] = set(aut.enabled)
        return "ok"

    result = controlled_run(
        BASE,
        "demo-red",
        run,
        transport=httpx.MockTransport(aut.handler),
        log=lambda m: None,
        lock_path=tmp_path / "l",
        state_path=tmp_path / "s",
    )
    assert result == "ok"
    assert seen["flags_during_run"] == {"B01", "B08", "B09"}
    assert aut.enabled == set()
    order = [c for c in aut.calls if "bugs" in c or "reset" in c]
    assert order.index("POST /api/admin/reset") < order.index("POST /api/admin/bugs/clear")
    assert not (tmp_path / "l").exists() and not (tmp_path / "s").exists()


def test_flags_are_cleared_even_when_the_run_fails(aut, tmp_path):
    def boom():
        raise RuntimeError("pipeline crashed")

    with pytest.raises(RuntimeError, match="crashed"):
        controlled_run(
            BASE,
            "flaky",
            boom,
            transport=httpx.MockTransport(aut.handler),
            log=lambda m: None,
            lock_path=tmp_path / "l",
            state_path=tmp_path / "s",
        )
    assert aut.enabled == set() and not (tmp_path / "l").exists()


def test_foreign_flags_refuse_without_force(tmp_path):
    aut = FakeAut(enabled={"B15"})  # someone else (e.g. verify-bugs) turned this on
    kw = dict(
        transport=httpx.MockTransport(aut.handler),
        log=lambda m: None,
        lock_path=tmp_path / "l",
        state_path=tmp_path / "s",
    )
    with pytest.raises(ForeignFlags, match="B15"):
        controlled_run(BASE, "none", lambda: "ran", **kw)
    assert controlled_run(BASE, "none", lambda: "ran", force=True, **kw) == "ran"


def test_flags_left_by_our_own_crashed_run_are_not_foreign(tmp_path):
    aut = FakeAut(enabled={"B01", "B08", "B09"})
    (tmp_path / "s").write_text(json.dumps({"flags": ["B01", "B08", "B09"]}), encoding="utf-8")
    out = controlled_run(
        BASE,
        "none",
        lambda: "ran",
        transport=httpx.MockTransport(aut.handler),
        log=lambda m: None,
        lock_path=tmp_path / "l",
        state_path=tmp_path / "s",
    )
    assert out == "ran" and aut.enabled == set()


def test_lock_is_exclusive_and_stale_aware(tmp_path):
    lock = RunLock(tmp_path / "lock")
    lock.acquire()
    with pytest.raises(LockHeld):
        RunLock(tmp_path / "lock").acquire()
    lock.release()
    # a lock left by a dead process on this host is stale and is taken over
    import socket

    (tmp_path / "lock").write_text(
        json.dumps({"pid": 999999, "host": socket.gethostname(), "epoch": 0, "started": "x"}),
        encoding="utf-8",
    )
    with RunLock(tmp_path / "lock"):
        pass
    assert not (tmp_path / "lock").exists()


# --- API tier mapping ------------------------------------------------------------------------


def test_decline_reasons_map_to_spec_codes():
    vals = decision_values(
        {
            "decision": "Decline",
            "tier": None,
            "apr": None,
            "reasons": ["Annual income below minimum ($24000)", "Credit score below floor (580)"],
        }
    )
    assert vals["reasons"] == "INCOME|CREDIT" and vals["tier"] == "" and vals["amount"] == ""


def test_unmapped_reason_text_surfaces_as_a_difference():
    vals = decision_values({"decision": "Decline", "reasons": ["Application declined"]})
    assert vals["reasons"].startswith("UNMAPPED:")


def test_api_observation_for_underwriting_and_rejected_advance(aut, scenarios):
    client = AutClient(BASE, transport=httpx.MockTransport(aut.handler))
    uw = next(s for s in scenarios if s.kind == "underwriting")
    o = observe(client, uw)
    assert o.status == "ok" and o.values["decision"] == "Approve" and o.engine == "http"
    below = _pick(scenarios, "cash_advance", amount="9.99")
    o2 = observe(client, below)
    assert o2.values == {"status": "rejected", "rejection": "BELOW_MINIMUM", "new_balance": "9500"}
    created = next(c for c in aut.calls if c == "POST /api/applications")
    assert created  # and the bug API was never called by the runner
    assert not any("bugs" in c for c in aut.calls)


def test_runner_errors_become_error_evidence_not_crashes(scenarios):
    client = AutClient(BASE, transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    o = observe(client, next(s for s in scenarios if s.kind == "underwriting"))
    assert o.status == "error" and o.values == {}


# --- Kane objectives ---------------------------------------------------------------------------


def test_objectives_never_contain_expected_values(scenarios):
    persona_ids = load_catalog()["ui_persona_ids"]
    for s in scenarios:
        if "ui" not in s.tiers:
            continue
        text = objective(s, BASE, persona_ids)
        inputs = set(s.inputs.values())
        for field, value in s.expected.items():
            vocab = {"present", "absent", "none"}  # answer options offered for both outcomes
            if value and len(value) > 3 and value not in inputs and value not in vocab:
                assert value not in text, (s.id, field, value)
        assert "Verify" in text  # every flow ends in a terminal check


def test_objective_uses_scenario_inputs_and_persona_prefill(scenarios):
    persona_ids = load_catalog()["ui_persona_ids"]
    uw = next(s for s in scenarios if s.kind == "underwriting" and "ui" in s.tiers)
    text = objective(uw, BASE, persona_ids)
    assert uw.inputs["credit_score"] == "580" and "'in-creditScore' to 580" in text
    assert "apply?persona=ava-approve-clean" in text and "'bank-continue'" in text
    ravi = next(s for s in scenarios if s.inputs.get("customer_id") == "C1005")
    ravi_text = objective(ravi, BASE, persona_ids)
    assert "'skip-bank'" in ravi_text and "'bank-continue'" in ravi_text  # unverified, then link


def test_ui_values_treat_none_as_not_shown(scenarios):
    persona = next(s for s in scenarios if s.kind == "persona_flow")
    stored = {"decision_value": "Decline", "decision_apr": "none", "approved_amount": "None"}
    vals = ui_values({**stored, "decision": "WRONG", "url": "x"}, persona)  # Kane's names only
    assert vals == {"decision": "Decline", "apr": "", "amount": ""}


def test_confirm_control_visibility_is_normalized(scenarios):
    dc = next(s for s in scenarios if s.kind == "cash_advance_double_confirm")

    def cc(raw):
        return ui_values({"confirm_button_count": raw}, dc)["confirm_control"]

    assert ui_values({"confirm_button_count": "0", "new_balance": "$1.00"}, dc) == {
        "confirm_control": "absent",
        "new_balance": "$1.00",
    }
    assert (cc("2"), cc("false"), cc("True")) == ("present", "absent", "present")


def test_kane_variables_are_named_after_the_element(scenarios):
    from stlc.execution.kane_adapter import harness_fields, kane_var

    payment = next(s for s in scenarios if s.kind == "payment" and "ui" in s.tiers)
    assert kane_var("payment", "principal") == "payment_principal"
    assert "principal=payment_principal" in harness_fields(payment)
    persona_ids = load_catalog()["ui_persona_ids"]
    assert "as 'payment_principal'" in objective(payment, BASE, persona_ids)
    assert kane_var("persona_flow", "decision_after_plaid") == "decision_value_after_plaid"


def test_every_ui_flow_ends_on_a_testid_check_not_a_visual_one(scenarios):
    persona_ids = load_catalog()["ui_persona_ids"]
    for s in (s for s in scenarios if "ui" in s.tiers):
        last = objective(s, BASE, persona_ids).rsplit("Verify", 1)[1]
        assert "data-testid" in last, s.id


def test_objectives_never_ask_kane_for_a_fallback_branch(scenarios):
    """An untaken fallback ("otherwise store ...") is exported as a runtime Kane call."""
    persona_ids = load_catalog()["ui_persona_ids"]
    for s in (s for s in scenarios if "ui" in s.tiers):
        text = objective(s, BASE, persona_ids).lower()
        assert "otherwise" not in text and "store 'none'" not in text, s.id
        if s.kind in ("persona_flow", "underwriting"):
            assert "stop there" in text and "do not accept the offer" in text


# --- HyperExecute ------------------------------------------------------------------------------


def test_rendered_yaml_carries_no_credentials():
    y = render_yaml(
        aut_base_url=BASE,
        concurrency=7,
        engines=["chromium", "webkit"],
        max_retries=1,
        ui_action_timeout_ms=3000,
        job_label="run-x",
    )
    assert "concurrency: 7" in y and "chromium webkit" in y and BASE in y
    assert "${LT_ACCESS_KEY}" not in y and "LT_ACCESS_KEY:" not in y and "--key" not in y
    assert "{{ checksum" in y


def test_selection_runs_everything_on_the_shared_loan_as_one_task(scenarios):
    api = [s for s in scenarios if "api" in s.tiers]
    ui = [s for s in scenarios if "ui" in s.tiers]
    lines = selection(api, ui, ["chrome", "webkit"])
    portal = {s.id for s in ui if s.kind in UI_SERVICING_KINDS}
    apply_flows = [s for s in ui if s.id not in portal]
    assert portal and lines.count("servicing") == 1
    assert not any(ln.split()[1] in portal for ln in lines if ln.startswith("ui "))
    assert sum(ln.startswith("ui ") for ln in lines) == 2 * len(apply_flows)
    assert not any(ln == "api servicing" for ln in lines)


def test_retried_ui_tasks_become_numbered_attempts(tmp_path):
    def write(name, **kw):
        (tmp_path / name).write_text(
            json.dumps(
                {
                    "scenario_id": "SC-001",
                    "scenario_key": "k",
                    "tier": "ui",
                    "browser": "webkit",
                    "status": "ok",
                    "values": {},
                    "error": None,
                    "duration_ms": 1,
                    "engine": "playwright",
                    "source": "live",
                    "ref": None,
                    **kw,
                }
            ),
            encoding="utf-8",
        )

    write("obs_ui_SC-001_webkit_2.json", started="20261002T2", status="ok")
    write("obs_ui_SC-001_webkit_1.json", started="20261002T1", status="error")
    obs = parse_artifacts(tmp_path, "job-1")
    assert [(o.attempt, o.status) for o in obs] == [(1, "error"), (2, "ok")]
    assert all(o.ref == "hyperexecute:job-1" for o in obs)


def test_every_planned_observation_exists_even_if_nothing_returned(scenarios):
    out = _fill_missing(scenarios, [], ["chrome", "webkit"])
    ac02 = next(s for s in scenarios if "AC-02 headline" in s.title)
    mine = [(o.tier, o.engine, o.browser) for o in out if o.scenario_id == ac02.id]
    assert ("api", None, None) in mine
    assert {
        ("ui", "kane", "chrome"),
        ("ui", "playwright", "chrome"),
        ("ui", "playwright", "webkit"),
    } <= set(mine)
    assert all(o.status == "missing" for o in out)


# --- vendor patches ----------------------------------------------------------------------------


@pytest.fixture
def in_repo_dir():
    """A staging dir INSIDE this git repo (like runs/<id>/work), where a naive `git apply`
    silently skips files."""
    import shutil
    import uuid

    from stlc.config import REPO_ROOT

    d = REPO_ROOT / "runs" / f"_test_stage_{uuid.uuid4().hex[:8]}"
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.mark.parametrize("where", ["outside_repo", "inside_repo"])
def test_patches_apply_and_remove_credentials_from_command_lines(tmp_path, in_repo_dir, where):
    d = stage_vendor(tmp_path / "v" if where == "outside_repo" else in_repo_dir)
    replay = (d / "ci" / "kane_replay.py").read_text("utf-8")
    record = (d / "ci" / "kane_record.py").read_text("utf-8")
    agent = (d / "ci" / "agent.py").read_text("utf-8")
    assert "KANE_AUTH_MODE" in replay and "KANE_AUTH_MODE" in record
    assert "HE_AUTH_MODE" in agent and 'cmd = [cli, "--config", "hyperexecute.yaml"]' in agent
    for f in ("kane_replay.py", "kane_record.py", "agent.py"):
        subprocess.run([sys.executable, "-m", "py_compile", str(d / "ci" / f)], check=True)


def test_vendored_tree_itself_is_unpatched():
    from stlc.execution.vendor_stage import VENDOR_DIR

    assert "KANE_AUTH_MODE" not in (VENDOR_DIR / "ci" / "kane_record.py").read_text("utf-8")
    assert "HE_AUTH_MODE" not in (VENDOR_DIR / "ci" / "agent.py").read_text("utf-8")


def test_he_workdir_never_ships_the_demo_package(tmp_path, scenarios, monkeypatch):
    from stlc.execution import hyperexecute_adapter as hx

    fake_bin = tmp_path / "hyperexecute.exe"
    fake_bin.write_bytes(b"")
    monkeypatch.setenv("HYPEREXECUTE_BIN", str(fake_bin))
    runner = hx.HyperExecuteRunner(tmp_path / "run" / "he", BASE, ["chrome"])
    d = runner.stage([s for s in scenarios if "api" in s.tiers], [], {}, {})
    assert (d / "src" / "stlc" / "execution" / "api_runner.py").exists()
    assert not (d / "src" / "stlc" / "demo").exists()
    assert Path(d / "reports" / "pytest_selection.txt").read_text("utf-8").strip()


def test_fetch_unpacks_observations_and_retries_until_ready(tmp_path, monkeypatch):
    import io
    import types
    import zipfile

    from stlc.execution import hyperexecute_adapter as hx

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        obs = {
            "scenario_id": "SC-001",
            "scenario_key": "k",
            "tier": "api",
            "status": "ok",
            "values": {"decision": "Approve"},
            "engine": "http",
            "source": "live",
        }
        z.writestr("TestReports/HYPL-1/reports/obs_api_SC-001.json", json.dumps(obs))
        z.writestr("TestReports/HYPL-1/reports/junk.log", "ignored")
    calls = {"n": 0}

    def download(job, name, user, key):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("404 not ready")
        assert (job, name) == ("job-9", "TestReports")
        return buf.getvalue()

    monkeypatch.setattr(
        hx, "_load_vendored", lambda d, n: types.SimpleNamespace(_download=download)
    )
    monkeypatch.setenv("LT_USERNAME", "u")
    monkeypatch.setenv("LT_ACCESS_KEY", "secret-key-value")
    runner = hx.HyperExecuteRunner(tmp_path, BASE, ["chrome"])
    (tmp_path / "reports").mkdir()
    runner.job_id = "job-9"
    out = runner.fetch(attempts=3, wait_s=0)
    assert calls["n"] == 2
    assert [(o.scenario_id, o.status, o.ref) for o in out] == [
        ("SC-001", "ok", "hyperexecute:job-9")
    ]
    assert "secret-key-value" not in (tmp_path / "reports" / "fetch.log").read_text("utf-8")


# --- recording ---------------------------------------------------------------------------------


def _bundle(tmp_path, obs):
    b = {
        "run": {"run_id": "run-x", "brd": {"version": "1.0"}},
        "observations": obs,
        "reconciliation": [],
    }
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(b), encoding="utf-8")
    return path


def _o(sc, status, browser="chrome", attempt=1):
    return {
        "scenario_id": sc,
        "tier": "ui",
        "engine": "playwright",
        "browser": browser,
        "attempt": attempt,
        "status": status,
        "source": "live",
        "values": {},
    }


def test_clean_baseline_refuses_a_source_that_never_passed(tmp_path):
    path = _bundle(
        tmp_path, [_o("SC-1", "ok"), _o("SC-2", "error"), _o("SC-2", "error", attempt=2)]
    )
    with pytest.raises(RuntimeError, match="SC-2 ui:playwright:chrome"):
        save_fixtures(path, "none", {}, root=tmp_path / "replay")
    assert not (tmp_path / "replay" / "none").exists()


def test_retry_that_passes_is_recorded_and_bug_presets_keep_errors(tmp_path):
    flaky = [_o("SC-1", "error", "webkit"), _o("SC-1", "ok", "webkit", attempt=2)]
    assert save_fixtures(_bundle(tmp_path, flaky), "none", {}, root=tmp_path / "r").is_dir()
    broken = [_o("SC-1", "ok"), _o("SC-2", "error", "webkit")]
    dest = save_fixtures(_bundle(tmp_path, broken), "flaky", {}, root=tmp_path / "r")
    assert len((dest / "observations.jsonl").read_text("utf-8").splitlines()) == 2


def test_servicing_task_is_serial_resets_around_attempts_and_retries(tmp_path, monkeypatch):
    from stlc.execution import api_runner, he_task

    (tmp_path / "he").mkdir()
    (tmp_path / "he" / "servicing.json").write_text(
        json.dumps(
            {
                "browsers": ["chrome", "webkit"],
                "max_retries": 1,
                "ui": [{"id": "SC-6", "loan_id": "L1"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AUT_BASE_URL", BASE)
    calls: list[str] = []
    monkeypatch.setattr(api_runner, "main", lambda argv: calls.append("api " + argv[1]) or 0)

    class FakeAut:
        def __init__(self, url):
            pass

        def reset_loan(self, loan):
            calls.append("reset " + loan)

    monkeypatch.setattr("stlc.aut.client.AutClient", FakeAut)
    codes = iter([0, 1, 0])  # chrome passes; webkit fails once, passes on retry

    def fake_run(cmd, check):
        calls.append(" ".join(cmd[-3:]))
        return subprocess.CompletedProcess(cmd, next(codes))

    monkeypatch.setattr(he_task.subprocess, "run", fake_run)
    assert he_task.main(["servicing"]) == 0
    assert calls == [
        "api servicing",
        "reset L1",
        "ui SC-6 chrome",
        "reset L1",
        "reset L1",
        "ui SC-6 webkit",
        "reset L1",
        "reset L1",
        "ui SC-6 webkit",
        "reset L1",
    ]


def test_hung_tool_with_lingering_child_is_killed_on_time(tmp_path):
    """A wedged kane-cli leaves children holding its output; the wait must still return."""
    import sys
    import time

    from stlc.execution.kane_adapter import _run_tree

    child = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        "print('started', flush=True); time.sleep(60)"
    )
    t0 = time.time()
    out, _, timed_out = _run_tree([sys.executable, "-c", child], tmp_path, None, 3, tmp_path)
    assert timed_out and "started" in out and time.time() - t0 < 30


def test_kane_values_come_from_the_resolved_branch_only():
    from stlc.execution.kane_adapter import session_values

    def op(name, value, status="success"):
        return {
            "operations": [
                {"query_variable_name": name, "query_variable_value": value, "status": status}
            ]
        }

    execution = {
        "instructions": [
            {
                "children": [
                    {
                        "content_type": "conditional_block",
                        "resolved_branch_index": 0,
                        "branches": [{"passed": True, "children": [op("decision", "Approve")]}],
                    },
                    {
                        "content_type": "conditional_block",
                        "resolved_branch_index": 1,
                        "branches": [
                            {"passed": True, "children": [op("apr", "WRONG")]},
                            {"passed": True, "children": [op("amount", "$1.00")]},
                        ],
                    },
                    {
                        "content_type": "conditional_block",
                        "resolved_branch_index": 0,
                        "branches": [{"passed": False, "children": [op("tier", "X")]}],
                    },
                    op("failed_read", "x", status="error"),
                ]
            }
        ]
    }
    assert session_values(execution) == {"decision": "Approve", "amount": "$1.00"}


def test_branch_shim_supplies_kanes_stored_value(monkeypatch):
    from testmu._helpers import assertion

    from stlc.execution import ui_harness

    seen = []

    async def original(sub_checks):
        seen.extend(sub_checks)
        return sub_checks

    monkeypatch.setattr(assertion, "_resolve_sub_checks", original)
    monkeypatch.setattr(assertion, "_stlc_shim", False, raising=False)
    ui_harness._read_stored_branch_values()
    checks = [
        {"stored_value": "{{cp_1}}", "expected_value": "true"},
        {"stored_value": "{{a}}", "extracted_value": "{{b}}"},
    ]
    with pytest.raises(StopIteration):  # no event loop: it never awaits anything real
        assertion._resolve_sub_checks(checks).send(None)
    assert seen[0]["extracted_value"] == "{{cp_1}}"
    assert seen[1]["extracted_value"] == "{{b}}"  # an explicit extracted_value is never replaced


def test_only_a_complete_replayable_authoring_is_replayed(tmp_path, scenarios, monkeypatch):
    from stlc.execution import kane_adapter

    persona = next(s for s in scenarios if s.kind == "persona_flow")
    full = {kane_adapter.kane_var(persona.kind, f): "x" for f in persona.fields_for("ui")}
    reads = {
        kane_adapter.kane_var(persona.kind, f): kane_adapter.testid_for(persona.kind, f)
        for f in persona.fields_for("ui")
    }

    def read(var, testid):
        loc = f'[data-testid="{testid}"]'
        return f"set_var('{var}', await testmu.textual_analyzer(page, locators=['{loc}']))"

    nl = chr(10)
    good = nl.join(read(v, tid) for v, tid in reads.items()) + nl
    wrong_anchor = nl.join(read(v, "decision-apr") for v in reads) + nl
    vision_on_decision = good + "await testmu.vision_query(page, 'decision-value shown', '')" + nl
    vision_on_other = "await testmu.vision_query(page, 'chat-panel shown', '')" + nl
    (tmp_path / "vendor").mkdir()
    cases = [
        ("failed", full, "await page.click('a')", False),  # failed run: partial export
        ("passed", {}, "await page.click('a')", False),  # nothing stored
        ("passed", full, vision_on_decision, False),  # a planned field checked by vision
        ("passed", full, wrong_anchor, False),  # everything, incl. the anchor, misread
        ("passed", full, good, True),
        # a defect removed the APR and amount: the absence is the finding, not a failure
        ("passed", {"decision_value": "Decline"}, good, True),
        ("passed", full, good + vision_on_other, True),  # vision on an unplanned element
    ]
    for i, (status, stored, code, replayed) in enumerate(cases):
        export = tmp_path / f"export{i}"
        export.mkdir()
        (export / "test.py").write_text(code, encoding="utf-8")
        result = {
            "status": status,
            "summary": "x",
            "code_export_dir": str(export),
            "final_state": stored,
        }
        monkeypatch.setattr(
            kane_adapter,
            "_run_tree",
            lambda *a, r=result, **k: ("@@RESULT@@" + json.dumps(r), "", False),
        )
        kane = kane_adapter.KaneUI(tmp_path / f"w{i}", BASE)
        (tmp_path / f"w{i}" / "vendor").mkdir(parents=True)
        obs = kane._run_one(persona)
        assert (persona.id in kane.exports) is replayed, i
        assert obs.status == ("ok" if replayed else "error"), i
        attempts = 1 + kane_adapter.AUTHORING_RETRIES
        assert len(obs.raw["authoring_retries"]) == (0 if replayed else attempts), i


def test_a_retry_is_judged_on_its_own_export_from_a_reset_loan(tmp_path, scenarios, monkeypatch):
    """run-20261216T164420Z-9b78: SC-007's third attempt was good, but GATE judged the first
    attempt's export (Kane does not replace one), on a loan holding three advances."""
    from types import SimpleNamespace

    from stlc.execution import kane_adapter

    s = next(x for x in scenarios if x.kind == "cash_advance_double_confirm")
    bad = "set_var('confirm_button_count', await testmu.vision_query(page, 'Confirm cash advance'))"
    good = (
        "set_var('new_balance', read('[data-testid=\"new-balance\"]'))\n"
        "set_var('confirm_button_count', count('Confirm cash advance'))"
    )
    loan = {"balance": 9500, "attempts": 0}

    def reset(loan_id):
        loan["balance"] = 9500

    def kane(cmd, **k):
        loan["attempts"] += 1
        loan["balance"] += 550
        export = tmp_path / "kane" / s.id / "export"
        if not export.exists():  # as Kane behaves
            export.mkdir()
            (export / "test.py").write_text(bad if loan["attempts"] == 1 else good)
        stored = {"new_balance": f"${loan['balance']:,}.00", "confirm_button_count": "0"}
        result = {"status": "passed", "code_export_dir": str(export), "final_state": stored}
        return "@@RESULT@@" + json.dumps(result), "", False

    monkeypatch.setattr(kane_adapter, "_run_tree", kane)
    (tmp_path / "vendor").mkdir()
    ui = kane_adapter.KaneUI(tmp_path, BASE)
    (obs,) = ui.run([s], SimpleNamespace(reset_loan=reset))
    assert obs.status == "ok" and loan["attempts"] == 2
    assert obs.values["new_balance"] == "$10,050.00"
    assert ui.exports[s.id].read_text() == good


def test_a_misread_non_anchor_field_is_dropped_not_replayed(tmp_path, scenarios, monkeypatch):
    from stlc.execution import kane_adapter

    persona = next(s for s in scenarios if s.kind == "persona_flow" and "amount" in s.expected)
    nl = chr(10)
    source = (
        "set_var('decision_value', x(locators=['[data-testid=\"decision-value\"]']))"
        + nl
        + "set_var('decision_apr', x(locators=['[data-testid=\"decision-value\"]']))"
        + nl
    )  # APR misread from the decision; amount never stored (absent on screen)
    assert kane_adapter.misanchored_fields(source, persona) == ["apr"]
    export = tmp_path / "export"
    export.mkdir()
    (export / "test.py").write_text(source, encoding="utf-8")
    result = {
        "status": "passed",
        "code_export_dir": str(export),
        "final_state": {"decision_value": "Approve", "decision_apr": "Approve"},
    }
    monkeypatch.setattr(
        kane_adapter, "_run_tree", lambda *a, **k: ("@@RESULT@@" + json.dumps(result), "", False)
    )
    (tmp_path / "vendor").mkdir()
    kane = kane_adapter.KaneUI(tmp_path, BASE)
    obs = kane._run_one(persona)
    assert obs.status == "ok" and obs.values == {"decision": "Approve"}
    assert obs.raw["dropped_fields"] == ["apr"]
    assert not any(p.startswith("apr=") for p in kane.harness_fields(persona))


def test_label_anchored_first_payment_is_accepted(scenarios):
    from stlc.execution.kane_adapter import misanchored_fields

    adv = next(s for s in scenarios if s.kind == "cash_advance" and "ui" in s.tiers)
    line = (
        "set_var('first_payment_amount', x(locators=['internal:text=\"First payment $921.33\"']))"
    )
    assert "first_payment" not in misanchored_fields(line, adv)


def test_decision_read_through_its_container_is_reduced_to_the_decision_word(scenarios):
    from stlc.execution.backend import ui_value
    from stlc.execution.kane_adapter import misanchored_fields

    assert ui_value("decision", "DECISION Counter-Offer") == "Counter-Offer"
    assert ui_value("decision_after_plaid", "Decision: RFAI") == "RFAI"
    assert ui_value("decision", "Approve or Decline") == "Approve or Decline"  # ambiguous
    assert ui_value("apr", "DECISION Approve") == "DECISION Approve"  # only decision fields
    persona = next(s for s in scenarios if s.kind == "persona_flow")
    loc = 'internal:testid=[data-testid="decision-outcome"s]'
    line = f"set_var('decision_value', x(locators=['{loc}']))"
    assert "decision" not in misanchored_fields(line, persona)


def test_flags_changed_during_the_run_discard_its_evidence(aut, tmp_path):
    """Another process cleared our preset mid-run (it happened on 2026-10-04): the evidence
    no longer belongs to the preset, so the controller raises and the caller records nothing."""
    from stlc.demo.controller import PresetDrift

    def run():
        aut.enabled.clear()  # someone else's cleanup hits the shared AUT
        return "evidence"

    with pytest.raises(PresetDrift, match="expected \['B01', 'B08', 'B09'\], found \[\]"):
        controlled_run(
            BASE,
            "demo-red",
            run,
            transport=httpx.MockTransport(aut.handler),
            log=lambda m: None,
            lock_path=tmp_path / "l",
            state_path=tmp_path / "s",
        )
    assert aut.enabled == set()  # still cleared on the way out


def test_a_run_never_deletes_a_lock_it_no_longer_holds(tmp_path):
    path = tmp_path / "lock"
    first = RunLock(path)
    first.acquire()
    path.unlink()  # removed by hand while the first run was still going
    second = RunLock(path)
    second.acquire()
    first.release()
    assert path.exists() and second.holder()["token"] == second.token
    second.release()
    assert not path.exists()


def test_servicing_objectives_type_the_login_not_rely_on_a_prefilled_form(scenarios):
    """D26: the AUT's portal form is empty; a flow that assumes a prefill never signs in."""
    catalog = load_catalog()
    login = catalog["ui_servicing_login"]
    portal = [
        s
        for s in scenarios
        if "ui" in s.tiers and s.kind in ("cash_advance", "cash_advance_double_confirm", "payment")
    ]
    assert portal
    for s in portal:
        text = objective(s, BASE, catalog["ui_persona_ids"])
        assert "Enter {{servicing_username}} in the field with data-testid 'in-username'" in text
        assert "{{servicing_password}} in the field with data-testid 'in-password'" in text
        assert "prefilled" not in text
        # Passed as Kane variables: in the text, it makes TestMu refuse to save the recording.
        assert login["username"] not in text and login["password"] not in text
        assert text.index("in-password") < text.index("'login'")


def test_kane_gets_the_servicing_login_as_variables(tmp_path):
    from stlc.execution import kane_adapter

    kane = kane_adapter.KaneUI(tmp_path, BASE)
    kane._write_login_variables()
    written = json.loads(
        (tmp_path / "vendor/.testmuai/variables/servicing_login.json").read_text("utf-8")
    )
    login = load_catalog()["ui_servicing_login"]
    assert written == {
        "servicing_username": {"value": login["username"]},
        "servicing_password": {"value": login["password"]},
    }


def test_replay_supplies_the_login_variables_kanes_export_asks_for(monkeypatch):
    from stlc.execution import ui_harness

    login = load_catalog()["ui_servicing_login"]
    monkeypatch.setenv("TESTMU_VAR_servicing_username", "someone.else")  # an override wins
    monkeypatch.setenv("TESTMU_VAR_servicing_password", "x")
    monkeypatch.delenv("TESTMU_VAR_servicing_password")
    ui_harness._supply_login_variables()
    assert os.environ["TESTMU_VAR_servicing_username"] == "someone.else"  # noqa: SIM112
    assert os.environ["TESTMU_VAR_servicing_password"] == login["password"]  # noqa: SIM112


def test_a_flow_that_applies_twice_gets_more_kane_time_and_steps(scenarios, tmp_path):
    from stlc.execution import kane_adapter

    kane = kane_adapter.KaneUI(tmp_path, BASE)
    ui = [s for s in scenarios if "ui" in s.tiers]
    twice = {s.id for s in ui if "decision_after_plaid" in s.expected}
    assert twice
    assert {s.id for s in ui if kane.timeout_for(s) == 3 * kane.timeout_s} == twice
    assert {s.id for s in ui if kane.max_steps_for(s) == 2 * kane_adapter.MAX_STEPS} == twice


def test_the_staged_recorder_passes_the_step_budget_to_kane(tmp_path, monkeypatch):
    import importlib.util

    d = stage_vendor(tmp_path / "v")
    monkeypatch.syspath_prepend(str(d / "ci"))
    spec = importlib.util.spec_from_file_location("staged_record", d / "ci" / "kane_record.py")
    rec = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rec)
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(rec, "_kane_exe", lambda: "kane-cli")
    monkeypatch.setattr(rec.subprocess, "run", fake_run)
    monkeypatch.setenv("KANE_AUTH_MODE", "stored")
    monkeypatch.setenv("KANE_RECORD_MAX_STEPS", "120")
    rec.record(
        "x",
        sc_id="SC-005",
        requirement_id="r",
        description="d",
        description_hash="h",
        feature="f",
        asset_path=tmp_path / "a_test.md",
        build_name="b",
        username="",
        access_key="",
    )
    assert seen[0][seen[0].index("--max-steps") + 1] == "120"
