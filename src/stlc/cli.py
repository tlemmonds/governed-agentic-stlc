"""``stlc`` command line. Phase 2 surface: BRD snapshots and coverage analysis."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from stlc.config import REPO_ROOT

app = typer.Typer(no_args_is_help=True, add_completion=False)
brd_app = typer.Typer(no_args_is_help=True, help="BRD snapshots and ingest.")
app.add_typer(brd_app, name="brd")
console = Console()

DEFAULT_SEED = REPO_ROOT / "fixtures" / "coverage" / "seed_boundary_design.json"


@brd_app.command("snapshot")
def brd_snapshot(
    source: str = typer.Option(
        "https://everdemo.onrender.com/brd.html", help="URL or local file path of the BRD."
    ),
    label: str | None = typer.Option(None, help="Version label (default: v<BRD version>)."),
) -> None:
    """Snapshot the BRD as a new immutable spec version and make it current."""
    from stlc.brd.fetch import snapshot

    entry = snapshot(source, label)
    console.print(f"[green]snapshot[/] {entry.file}  brd_version={entry.brd_version}")
    console.print(f"sha256 {entry.sha256}  source {entry.source}")


@brd_app.command("show")
def brd_show(spec_version: str = typer.Option("current", "--spec-version")) -> None:
    """Summarize an ingested spec version (IDs per family, scope, drift)."""
    from collections import Counter

    from stlc.brd import check_rules_against_brd, ingest
    from stlc.config import default_rules

    brd = ingest(spec_version)
    console.print(
        escape(f"{brd.title}  version {brd.version}  [{brd.spec_version}]  sha256 {brd.sha256}")
    )
    console.print(dict(Counter(r.family for r in brd.requirements.values())))
    console.print(f"out of scope: {[r.id for r in brd.requirements.values() if not r.in_scope]}")
    drift = check_rules_against_brd(brd, default_rules())
    console.print("rules drift: " + (", ".join(d.constant for d in drift) if drift else "none"))


@app.command("coverage")
def coverage(
    t: int = typer.Option(2, "--t", help="Interaction strength."),
    engine: str = typer.Option("covaric", help="covaric | fallback"),
    seed: Path = typer.Option(DEFAULT_SEED, help="JSON seed design ({cases:[{case:{...}}]})."),
    out: Path | None = typer.Option(None, help="Directory for coverage JSON artifacts."),
) -> None:
    """Measure a proposed case set, gap-fill (max 3 loops), report before/after."""
    from stlc.coverage import gap_fill, get_engine, load_model, write_coverage_artifacts

    model = load_model()
    raw = json.loads(seed.read_text(encoding="utf-8"))
    cases = [item["case"] for item in raw["cases"]]
    eng = get_engine(engine)
    result = gap_fill(eng, model, cases, t)

    table = Table(title=f"{model.name} coverage, t={t} ({eng.name})")
    for col in ("", "cases", "covered", "total", "%"):
        table.add_column(col, justify="right")
    for label, r in (("before", result.before), ("after gap-fill", result.after)):
        table.add_row(label, str(r.num_cases), str(r.covered), str(r.total), str(r.percent))
    console.print(table)
    console.print(f"{len(result.before.uncovered)} uncovered tuples before; first 10:")
    for line in result.before.uncovered_human()[:10]:
        console.print(f"  {line}")
    if out:
        console.print(f"wrote {write_coverage_artifacts(result, out)}")


audit_app = typer.Typer(no_args_is_help=True, help="Audit log tools.")
app.add_typer(audit_app, name="audit")
llm_app = typer.Typer(no_args_is_help=True, help="LLM gateway fixtures.")
app.add_typer(llm_app, name="llm")


def _gate(auto_approve: bool, interactive: bool):
    from stlc.hitl import AutoApproveGate, CLIHumanGate, ParkingGate

    if auto_approve:
        return AutoApproveGate()
    return CLIHumanGate() if interactive else ParkingGate()


def _print_outcome(outcome) -> None:
    color = {"GREEN": "green", "YELLOW": "yellow", "RED": "red"}.get(outcome.verdict or "", "white")
    console.print(f"run {outcome.run_id}: status [bold]{outcome.status}[/]")
    if outcome.verdict:
        console.print(f"verdict [bold {color}]{outcome.verdict}[/]")
        if outcome.final_verdict:
            console.print(f"final verdict {outcome.final_verdict}, signed by a named human")
        if not outcome.human_signed:
            console.print("[bold red]NOT HUMAN SIGNED[/] (the verdict is not final)")
    if outcome.halt_reason:
        console.print(escape(f"reason: {outcome.halt_reason}"))
    if outcome.html:
        console.print(f"report {outcome.html}")
    if outcome.status == "parked":
        console.print(f"resume with: stlc resume {outcome.run_id}")


@app.command("run")
def run(
    mode: str = typer.Option("replay", help="replay | live"),
    fixture_set: str = typer.Option("none", help="Replay fixture set (recorded per AUT preset)."),
    spec_version: str = typer.Option("current", "--spec-version"),
    auto_approve: bool = typer.Option(False, "--auto-approve", help="CI/replay only: NOT human."),
    interactive: bool = typer.Option(True, help="Ask checkpoints in the terminal; else park."),
    llm: str = typer.Option("replay", help="LLM provider: replay | anthropic | record"),
    decisions: Path | None = typer.Option(None, help="Human-decisions file to read/write."),
) -> None:
    """Run the governed pipeline end to end."""
    from stlc.hitl import DECISIONS_PATH
    from stlc.runner import RunConfig, new_run_id, start

    cfg = RunConfig(
        run_id=new_run_id(),
        mode=mode,
        spec_version=spec_version,
        auto_approve=auto_approve,
        fixture_set=fixture_set if mode == "replay" else None,
        llm_provider=llm,
        decisions_path=str(decisions or DECISIONS_PATH),
    )
    outcome = start(cfg, _gate(auto_approve, interactive))
    _print_outcome(outcome)
    if outcome.status not in ("complete", "parked"):
        raise typer.Exit(2)


demo_app = typer.Typer(no_args_is_help=True, help="Demo controller (AUT bug presets).")
app.add_typer(demo_app, name="demo")


def _load_dotenv() -> None:
    """Read .env (gitignored) into the environment without overriding what is already set."""
    import os

    from stlc.config import REPO_ROOT

    env = REPO_ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if v.strip():
                os.environ.setdefault(k.strip(), v.strip())


@demo_app.command("run")
def demo_run(
    bugs: str = typer.Option(..., "--bugs", help="AUT preset: none | demo-red | flaky | ..."),
    mode: str = typer.Option("replay", help="replay (recorded fixtures) | live"),
    spec_version: str = typer.Option("current", "--spec-version"),
    auto_approve: bool = typer.Option(False, "--auto-approve", help="CI only: NOT human."),
    api_runner: str = typer.Option("hyperexecute", help="live: hyperexecute | local"),
    ui: bool = typer.Option(True, help="live: run the Kane/Playwright UI tier"),
    force: bool = typer.Option(False, "--force", help="Clear flags this controller did not set."),
    decisions: Path | None = typer.Option(None, help="Human-decisions file to read/write."),
    llm: str = typer.Option("replay", help="LLM provider: replay | anthropic | record"),
) -> None:
    """Run the pipeline against the AUT with a bug preset (live) or its recording (replay)."""
    from stlc.hitl import DECISIONS_PATH
    from stlc.runner import RunConfig, new_run_id, start

    _load_dotenv()
    cfg = RunConfig(
        run_id=new_run_id(),
        mode=mode,
        spec_version=spec_version,
        auto_approve=auto_approve,
        fixture_set=bugs if mode == "replay" else None,
        llm_provider=llm,
        decisions_path=str(decisions or DECISIONS_PATH),
        api_runner=api_runner,
        ui=ui,
        metadata={"aut_bug_preset": bugs, "mode": mode},
    )
    gate = _gate(auto_approve, True)
    if mode == "replay":
        outcome = start(cfg, gate)
    else:
        from stlc.aut.client import aut_base_url
        from stlc.demo.controller import controlled_run

        base = aut_base_url()
        cfg.aut_base_url = base
        outcome = controlled_run(
            base,
            bugs,
            lambda: start(cfg, gate),
            force=force,
            log=lambda m: console.print(f"[dim]controller:[/] {escape(m)}"),
        )
    _print_outcome(outcome)


@demo_app.command("record")
def demo_record(
    bugs: str = typer.Option(..., "--bugs"),
    api_runner: str = typer.Option("hyperexecute", help="hyperexecute | local"),
    ui: bool = typer.Option(True),
    force: bool = typer.Option(False, "--force"),
    decisions: Path = typer.Option(
        Path("fixtures/decisions/demo_decisions.yaml"), help="Decisions used for the recording run."
    ),
) -> None:
    """Run LIVE under a preset (auto-approved) and save the evidence as replay fixtures."""
    from stlc.aut.client import aut_base_url
    from stlc.demo.controller import controlled_run
    from stlc.demo.record import save_fixtures
    from stlc.hitl import AutoApproveGate
    from stlc.runner import RunConfig, new_run_id, start

    _load_dotenv()
    base = aut_base_url()
    cfg = RunConfig(
        run_id=new_run_id(),
        mode="live",
        auto_approve=True,
        decisions_path=str(decisions),
        aut_base_url=base,
        api_runner=api_runner,
        ui=ui,
        metadata={"aut_bug_preset": bugs, "mode": "live", "purpose": "record"},
    )
    outcome = controlled_run(
        base,
        bugs,
        lambda: start(cfg, AutoApproveGate()),
        force=force,
        log=lambda m: console.print(f"[dim]controller:[/] {escape(m)}"),
    )
    _print_outcome(outcome)
    if not outcome.bundle:
        raise typer.Exit(2)
    dest = save_fixtures(
        Path(outcome.bundle),
        bugs,
        {"aut_base_url": base, "api_runner": api_runner, "ui": ui, "browsers": cfg.browsers},
    )
    console.print(f"[green]recorded[/] {dest}")


@app.command("resume")
def resume_cmd(
    run_id: str,
    auto_approve: bool = typer.Option(False, "--auto-approve"),
) -> None:
    """Resume a parked run from its persisted checkpoint."""
    from stlc.runner import resume

    _print_outcome(resume(run_id, _gate(auto_approve, True)))


def _latest_bundle() -> Path:
    from stlc.runner import RUNS_ROOT

    bundles = [
        b
        for b in RUNS_ROOT.glob("*/bundle.json")
        if json.loads(b.read_text(encoding="utf-8"))["run"]["status"] == "complete"
    ]
    if not bundles:
        raise typer.BadParameter("no completed run found; pass --run")
    return max(bundles, key=lambda b: b.stat().st_mtime)


@app.command("impact")
def impact_cmd(
    change: list[str] = typer.Option(
        ..., "--change", help="CONSTANT=value, e.g. INCOME_MULTIPLE_CAP=0.60 (repeatable)"
    ),
    run_id: str | None = typer.Option(
        None, "--run", help="run whose scenarios to analyse (default: the latest completed run)"
    ),
    out: Path | None = typer.Option(None, "--json", help="also write the report as JSON"),
    verbose: bool = typer.Option(False, "--verbose", help="list re-materialized inputs"),
) -> None:
    """Affected requirements, outcome flips and the incremental re-run set for a rule change."""
    from stlc.brd import ingest
    from stlc.config import default_rules
    from stlc.impact import impact, scenarios_from_bundle
    from stlc.runner import RUNS_ROOT
    from stlc.scenarios import ScenarioRegistry

    pairs = dict(c.split("=", 1) for c in change)
    bundle = RUNS_ROOT / run_id / "bundle.json" if run_id else _latest_bundle()
    spec_version, overrides, scenarios = scenarios_from_bundle(bundle)
    rules = default_rules().with_overrides(overrides)  # the run's human decisions (D6)
    rep = impact(pairs, scenarios, ingest(spec_version), rules, ScenarioRegistry())
    changes = ", ".join(f"{k} {rep.old_values[k]} -> {v}" for k, v in rep.change.items())
    console.print(f"[bold]Impact of {changes}[/] on {bundle.parent.name}")
    console.print(f"Affected requirements: {', '.join(rep.affected_requirements)}")
    console.print(f"Linked scenarios: {len(rep.linked_scenarios)}")
    if rep.outcome_changes:
        t = Table("scenario", "title", "field", "before", "after", title="Expected outcome flips")
        for c in rep.outcome_changes:
            t.add_row(c.scenario_id, c.title, c.field, c.before, c.after)
        console.print(t)
    if rep.replaced and not verbose:
        console.print(
            f"{len(rep.replaced)} boundary case(s) are defined by the constant and are "
            "re-materialized (new scenarios on the next run): "
            + ", ".join(r.scenario_id for r in rep.replaced)
            + " (--verbose for the inputs)"
        )
    elif rep.replaced:
        t = Table("retired", "case", "changed inputs", title="Inputs that change")
        for r in rep.replaced:
            new = {k: v for k, v in r.new_inputs.items() if r.old_inputs.get(k) != v}
            t.add_row(r.scenario_id, json.dumps(r.case), json.dumps(new))
        console.print(t)
    console.print(
        f"Incremental re-run set: {len(rep.rerun)} of {len(scenarios)} scenarios; "
        + "; ".join(f"{tier}: {', '.join(ids)}" for tier, ids in rep.rerun_tiers.items())
    )
    if out:
        out.write_text(rep.model_dump_json(indent=2) + "\n", encoding="utf-8")
        console.print(f"wrote {out}")


@audit_app.command("verify")
def audit_verify(
    target: str = typer.Argument(..., help="audit.jsonl path, run directory or run id"),
) -> None:
    """Validate the audit log's hash chain."""
    from stlc.audit import verify
    from stlc.runner import RUNS_ROOT

    path = Path(target)
    if not path.exists():
        path = RUNS_ROOT / target
    if path.is_dir():
        path = path / "audit.jsonl"
    result = verify(path)
    if result.ok:
        console.print(f"[green]OK[/] {result.records} records, hash chain intact ({path})")
        return
    console.print(f"[red]FAILED[/] {path}")
    for e in result.errors:
        console.print(f"  {e}")
    raise typer.Exit(1)


@llm_app.command("author-fixtures")
def llm_author_fixtures() -> None:
    """Write the hand-authored analyse/design replay fixtures for the current snapshots."""
    from stlc.agents.hand_authored import author_fixtures

    for path in author_fixtures():
        console.print(f"wrote {path}")


if __name__ == "__main__":
    app()
