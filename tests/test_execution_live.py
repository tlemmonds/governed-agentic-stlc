"""Phase 4 execution layer, offline: controller, API runner, Kane objectives, HyperExecute
rendering and artifacts, vendor patches, missing-evidence fill. HTTP is mocked."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest

from stlc.aut.client import AutClient
from stlc.brd import ingest
from stlc.config import default_rules
from stlc.demo.controller import ForeignFlags, LockHeld, RunLock, controlled_run
from stlc.execution.api_runner import decision_values, observe
from stlc.execution.hyperexecute_adapter import parse_artifacts, render_yaml, selection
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
    assert uw.inputs["credit_score"] in text and "apply?persona=ava-approve-clean" in text
    ravi = next(s for s in scenarios if s.inputs.get("customer_id") == "C1005")
    assert "user_good" in objective(ravi, BASE, persona_ids)


def test_ui_values_treat_none_as_not_shown(scenarios):
    persona = next(s for s in scenarios if s.kind == "persona_flow")
    vals = ui_values({"decision": "Decline", "apr": "none", "amount": "None", "url": "x"}, persona)
    assert vals == {"decision": "Decline", "apr": "", "amount": ""}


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


def test_selection_runs_servicing_as_one_task(scenarios):
    api = [s for s in scenarios if "api" in s.tiers]
    ui = [s for s in scenarios if "ui" in s.tiers][:2]
    lines = selection(api, ui, ["chrome", "webkit"])
    assert lines.count("api servicing") == 1
    assert sum(ln.startswith("ui ") for ln in lines) == 4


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


def test_patches_apply_and_remove_credentials_from_command_lines(tmp_path):
    d = stage_vendor(tmp_path / "v")
    replay = (d / "ci" / "kane_replay.py").read_text("utf-8")
    record = (d / "ci" / "kane_record.py").read_text("utf-8")
    agent = (d / "ci" / "agent.py").read_text("utf-8")
    assert "KANE_AUTH_MODE" in replay and "KANE_AUTH_MODE" in record
    assert "HE_AUTH_MODE" in agent and 'cmd = [cli, "--config", "hyperexecute.yaml"]' in agent
    for f in ("kane_replay.py", "kane_record.py", "agent.py"):
        subprocess.run(["python", "-m", "py_compile", str(d / "ci" / f)], check=True)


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
