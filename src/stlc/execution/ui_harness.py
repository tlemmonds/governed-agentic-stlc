"""UI tier, step 2 harness: run ONE Kane code export, unmodified, on ONE browser.

Kane's export is generated code and is never edited. The harness imports it, removes the
authoring-time seed values of the reconciled variables (so a skipped step cannot report a
stale value), runs the original test function with the bindings' own session (local
Chromium, or the LambdaTest grid with ``LT_BROWSER`` for WebKit and other engines), reads the
values Kane's code stored, and writes one Observation per attempt.

Timing is Kane's: the export keeps the waits Kane authored, so a browser that renders a result
markedly later than the authoring browser fails, or passes only on retry, on that browser only.
"""

from __future__ import annotations

import json
import os
import runpy
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ENGINES = {"chrome": "chromium", "chromium": "chromium", "webkit": "webkit", "firefox": "firefox"}


def _use_local_engine(engine: str) -> None:
    """Make the bindings launch Playwright's ``engine`` locally instead of only Chromium.

    The bindings' local path hard-codes ``chromium.launch``; their cloud path goes through a
    relay proxy that does not connect from every host. Replacing only the page factory keeps
    Kane's exported code and every step helper untouched.
    """
    from testmu import _session
    from testmu._reporter import reporter

    async def create_page():
        from playwright.async_api import async_playwright

        pw = await async_playwright().start()
        _session.state.pw = pw
        headless = os.getenv("TESTMU_HEADLESS", "true").lower() == "true"
        browser = await getattr(pw, engine).launch(headless=headless)
        _session._export_smart_env_from_session(browser, {})
        context = await browser.new_context(
            viewport=None if engine == "chromium" else {"width": 1920, "height": 1080}
        )
        page = await context.new_page()
        _session._apply_page_timeouts(page)
        rep = reporter()
        if hasattr(rep, "set_page"):
            rep.set_page(page)
        return pw, browser, context, page

    _session._create_page = create_page


def _read_stored_branch_values() -> None:
    """Interop shim: kane-cli 0.8.16 exports a branch condition's observed value under
    ``stored_value``; bindings 0.1.42-0.1.44 read only ``extracted_value``, so every exported
    branch resolves "" against its expected value and takes the false path. Supply the missing
    key from the one Kane wrote; nothing else about the check changes. Reported upstream."""
    from testmu._helpers import assertion

    if getattr(assertion, "_stlc_shim", False):
        return
    original = assertion._resolve_sub_checks

    async def resolve(sub_checks):
        fixed = [
            {**sc, "extracted_value": sc["stored_value"]}
            if not sc.get("extracted_value") and sc.get("stored_value")
            else sc
            for sc in sub_checks
        ]
        return await original(fixed)

    assertion._resolve_sub_checks = resolve
    assertion._stlc_shim = True


def _supply_login_variables() -> None:
    """Kane's export reads the servicing login as ``{{global.<name>}}``. With no TestMu credentials
    on the VM the bindings take it from ``TESTMU_VAR_<name>`` (D26)."""
    from stlc.scenarios import servicing_login_variables

    for name, value in servicing_login_variables().items():
        os.environ.setdefault(f"TESTMU_VAR_{name}", value)


def run_export(test_py: Path, browser: str, fields: list[str]) -> dict:
    os.environ.setdefault("TESTMU_HEADLESS", "true")
    os.environ["TESTMU_RUN_TARGET"] = "local"
    started = time.time()
    status, error, values = "ok", None, {}
    # The bindings read positional argv as browser/version/platform overrides; give the export
    # a clean argv so only LT_BROWSER selects the browser.
    sys.argv = [str(test_py)]
    try:
        _supply_login_variables()
        ns = runpy.run_path(str(test_py), run_name="kane_export")  # runs testmu.configure()
        import testmu
        from testmu import _test_state, _vars

        _use_local_engine(ENGINES[browser.lower()])
        _read_stored_branch_values()
        names = dict(f.split("=", 1) if "=" in f else (f, f) for f in fields)
        for var_name in names.values():
            _vars._variable_store.pop(var_name, None)  # drop authoring-time seeds
        original = ns["test"].__wrapped__
        verdict: dict = {}

        async def harness_test(page):
            _test_state.reset()
            await original(page)
            v = _test_state.get_verdict()
            verdict.update(failed=v.failed, error=str(getattr(v, "first_error", "") or ""))

        testmu.run(harness_test)
        if verdict.get("failed"):
            status, error = "error", f"step failed: {verdict.get('error')}"[:500]
        from stlc.execution.backend import ANCHOR_FIELDS, ui_value

        store = _vars._variable_store
        values = {f: ui_value(f, store[v]) for f, v in names.items() if v in store}
        unobserved = [f for f in names if not values.get(f)]
        anchors = [f for f in unobserved if f in ANCHOR_FIELDS]
        if status == "ok" and anchors:
            # The result screen did not render in time: a failed attempt, so the retry history
            # shows a browser that renders results late (stability, never a pass).
            status, error = "error", f"not observed: {', '.join(anchors)}"
        elif status == "ok":
            # The screen rendered without these elements. The export's presence check is a DOM
            # read (vision on planned fields is rejected at authoring), so this is an observed
            # absence ("not shown"), compared like any other value.
            values.update({f: "" for f in unobserved})
    except BaseException as exc:  # noqa: BLE001 - a crash is evidence
        status, error = "error", f"{type(exc).__name__}: {exc}"[:500]
    return {
        "status": status,
        "error": error,
        "values": values,
        "duration_ms": int((time.time() - started) * 1000),
    }


def main(argv: list[str]) -> int:
    """``python -m stlc.execution.ui_harness <test.py> <SC-id> <key> <browser> <f=var,...>``"""
    test_py, sc_id, key, browser, fields = argv
    result = run_export(Path(test_py), browser, [f for f in fields.split(",") if f])
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    obs = {
        "scenario_id": sc_id,
        "scenario_key": key,
        "tier": "ui",
        "browser": browser.lower(),
        "status": result["status"],
        "values": result["values"],
        "error": result["error"],
        "duration_ms": result["duration_ms"],
        "engine": "playwright",
        "source": "live",
        "ref": f"hyperexecute:{os.environ.get('HE_TASK_ID', '')}",
        "started": stamp,
    }
    out = Path("reports")
    out.mkdir(exist_ok=True)
    (out / f"obs_ui_{sc_id}_{browser.lower()}_{stamp}.json").write_text(json.dumps(obs), "utf-8")
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
