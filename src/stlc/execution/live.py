"""Live backend: real TestMu AI tooling against the deployed AUT.

Order per run: warm-up and reset the AUT -> Kane verifies every UI scenario (Chrome, local)
and exports its Playwright code -> one HyperExecute job runs the API matrix in parallel and
Kane's exports on every configured browser engine -> observations from both are returned.
``api_runner="local"`` runs the API tier in-process instead of on HyperExecute (no cloud).
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from stlc.aut.client import AutClient
from stlc.config import ServicingRules, default_rules
from stlc.execution.api_runner import run_local
from stlc.execution.backend import Observation, missing
from stlc.execution.hyperexecute_adapter import HyperExecuteRunner
from stlc.execution.kane_adapter import KaneUI
from stlc.execution.vendor_stage import stage_vendor
from stlc.scenarios import Scenario


class LiveBackend:
    mode = "live"

    def __init__(
        self,
        base_url: str,
        api_runner: Literal["hyperexecute", "local"] = "hyperexecute",
        ui: bool = True,
        browsers: tuple[str, ...] = ("chrome", "webkit"),
        concurrency: int = 10,
        ui_action_timeout_ms: int = 15000,
        kane_workers: int = 1,  # local kane-cli runs share one browser (D12)
        servicing: ServicingRules | None = None,  # the spec version's rules; None: published
    ):
        self.name = f"live:{api_runner}" + ("+kane" if ui else "")
        self.base_url, self.api_runner, self.ui, self.browsers = (
            base_url,
            api_runner,
            ui,
            list(browsers),
        )
        self.concurrency, self.ui_action_timeout_ms = concurrency, ui_action_timeout_ms
        self.kane_workers = kane_workers
        self.servicing = servicing or default_rules().servicing
        self.job_id = ""

    def execute(self, scenarios: list[Scenario], run_dir: Path) -> list[Observation]:
        work = Path(run_dir) / "work"
        aut = AutClient(self.base_url)
        try:
            aut.warm_up()
            aut.reset()
            run = [s for s in scenarios if s.expected_status == "determined"]
            api = [s for s in run if "api" in s.tiers]
            ui = [s for s in run if "ui" in s.tiers]
            obs: list[Observation] = []
            exports: dict[str, Path] = {}
            if self.ui and ui:
                kane = KaneUI(
                    work,
                    self.base_url,
                    workers=self.kane_workers,
                    whole_dollars=self.servicing.WHOLE_DOLLAR_ADVANCES,
                    reset_between_attempts=self.servicing.ONE_ADVANCE_PER_DAY,
                )
                stage_vendor(work / "vendor")
                obs += kane.run(ui, aut)
                exports = kane.exports
            if self.api_runner == "local":
                obs += run_local(aut, api)
                he_ui: list[Scenario] = []
            else:
                he_ui = [s for s in ui if s.id in exports]
            if self.api_runner == "hyperexecute" or he_ui:
                he = HyperExecuteRunner(
                    work / "he",
                    self.base_url,
                    self.browsers,
                    concurrency=self.concurrency,
                    ui_action_timeout_ms=self.ui_action_timeout_ms,
                )
                fields = {s.id: kane.harness_fields(s) for s in he_ui}
                he.stage(api if self.api_runner == "hyperexecute" else [], he_ui, exports, fields)
                he.submit()
                self.job_id = he.job_id
                obs += he.fetch()
        finally:
            aut.close()
        return _fill_missing(scenarios, obs, self.browsers if self.ui else [])


def _fill_missing(
    scenarios: list[Scenario], obs: list[Observation], browsers: list[str]
) -> list[Observation]:
    """Every (scenario, tier[, engine/browser]) the run was meant to observe has an observation."""
    seen = {(o.scenario_id, o.tier, o.engine, o.browser) for o in obs}
    out = list(obs)
    for s in scenarios:
        if s.expected_status != "determined":
            continue
        if "api" in s.tiers and not any(k[0] == s.id and k[1] == "api" for k in seen):
            out.append(missing(s, "api", "live", "no API observation returned"))
        if "ui" in s.tiers and browsers:
            if (s.id, "ui", "kane", "chrome") not in seen:
                out.append(_missing_ui(s, "kane", "chrome", "Kane produced no observation"))
            for b in browsers:
                if (s.id, "ui", "playwright", b) not in seen:
                    out.append(
                        _missing_ui(s, "playwright", b, "no HyperExecute result for browser")
                    )
    return out


def _missing_ui(s: Scenario, engine: str, browser: str, reason: str) -> Observation:
    return missing(s, "ui", "live", reason).model_copy(
        update={"engine": engine, "browser": browser}
    )
