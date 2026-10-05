"""Start or resume a run, under the demo controller when it touches the live AUT.

Entry points (the CLI, the web console) go through here so a live run never executes without
its preset applied and the AUT lock held. That includes resuming a run that parked at a human
checkpoint before execution: the controller re-applies the preset recorded in the run's
presenter-only metadata. Replay runs never touch the AUT and go straight to the runner.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from stlc.hitl import HumanGate
from stlc.runner import RUNS_ROOT, RunConfig, RunOutcome, resume, start


def _live_preset(cfg: RunConfig) -> str:
    preset = cfg.metadata.get("aut_bug_preset")
    if not preset:
        raise ValueError("a live run needs aut_bug_preset in its run metadata")
    return str(preset)


def launch(
    cfg: RunConfig,
    gate: HumanGate,
    runs_root: Path = RUNS_ROOT,
    *,
    force: bool = False,
    log: Callable[[str], None] = print,
) -> RunOutcome:
    if cfg.mode == "replay":
        return start(cfg, gate, runs_root=runs_root)
    from stlc.aut.client import aut_base_url
    from stlc.demo.controller import controlled_run

    cfg.aut_base_url = cfg.aut_base_url or aut_base_url()
    return controlled_run(
        cfg.aut_base_url,
        _live_preset(cfg),
        lambda: start(cfg, gate, runs_root=runs_root),
        force=force,
        log=log,
    )


def relaunch(
    run_id: str,
    gate: HumanGate,
    runs_root: Path = RUNS_ROOT,
    *,
    force: bool = False,
    log: Callable[[str], None] = print,
) -> RunOutcome:
    cfg = RunConfig.model_validate_json((runs_root / run_id / "run.json").read_text("utf-8"))
    if cfg.mode == "replay":
        return resume(run_id, gate, runs_root=runs_root)
    from stlc.aut.client import aut_base_url
    from stlc.demo.controller import controlled_run

    log(f"resuming live run {run_id}: re-applying its preset first")
    return controlled_run(
        cfg.aut_base_url or aut_base_url(),
        _live_preset(cfg),
        lambda: resume(run_id, gate, runs_root=runs_root),
        force=force,
        log=log,
    )
