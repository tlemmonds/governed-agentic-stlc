"""``stlc`` command line. Phase 2 surface: BRD snapshots and coverage analysis."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from stlc.config import REPO_ROOT

DEMO_DECISIONS = REPO_ROOT / "fixtures" / "decisions" / "demo_decisions.yaml"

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
    from stlc.config import rules_for

    brd = ingest(spec_version)
    console.print(
        escape(f"{brd.title}  version {brd.version}  [{brd.spec_version}]  sha256 {brd.sha256}")
    )
    console.print(dict(Counter(r.family for r in brd.requirements.values())))
    console.print(f"out of scope: {[r.id for r in brd.requirements.values() if not r.in_scope]}")
    drift = check_rules_against_brd(brd, rules_for(brd.spec_version))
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


def _unquote(value: str) -> str:
    """``"Pat Example"`` -> ``Pat Example``: one matching pair of quotes is .env syntax."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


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
                os.environ.setdefault(k.strip(), _unquote(v.strip()))


@demo_app.command("run")
def demo_run(
    bugs: str = typer.Option("none", "--bugs", help="AUT preset: none | demo-red | flaky | ..."),
    mode: str = typer.Option("replay", help="replay (recorded fixtures) | live"),
    spec_version: str = typer.Option("current", "--spec-version"),
    auto_approve: bool = typer.Option(False, "--auto-approve", help="CI only: NOT human."),
    api_runner: str = typer.Option("hyperexecute", help="live: hyperexecute | local"),
    ui: bool = typer.Option(True, help="live: run the Kane/Playwright UI tier"),
    force: bool = typer.Option(False, "--force", help="Clear flags this controller did not set."),
    decisions: Path | None = typer.Option(
        None,
        help="Human-decisions file to read/write. Default: the owner's recorded demo decisions "
        "in replay, decisions/human_decisions.yaml live (so HITL-1 is asked on stage).",
    ),
    llm: str = typer.Option("replay", help="LLM provider: replay | anthropic | record"),
) -> None:
    """Run the pipeline against the AUT with a bug preset (live) or its recording (replay).

    Without --auto-approve the human checkpoints are asked in this terminal and the verdict
    is signed by a named human (STLC_APPROVER or a prompt)."""
    from stlc.hitl import DECISIONS_PATH
    from stlc.runner import RunConfig, new_run_id

    _load_dotenv()
    cfg = RunConfig(
        run_id=new_run_id(),
        mode=mode,
        spec_version=spec_version,
        auto_approve=auto_approve,
        fixture_set=bugs if mode == "replay" else None,
        llm_provider=llm,
        decisions_path=str(decisions or (DEMO_DECISIONS if mode == "replay" else DECISIONS_PATH)),
        api_runner=api_runner,
        ui=ui,
        metadata={"aut_bug_preset": bugs, "mode": mode},
    )
    from stlc.demo.launch import launch

    outcome = launch(
        cfg,
        _gate(auto_approve, True),
        force=force,
        log=lambda m: console.print(f"[dim]controller:[/] {escape(m)}"),
    )
    _print_outcome(outcome)


@demo_app.command("suite")
def demo_suite(
    approver: str | None = typer.Option(
        None, help="Sign each verdict as this named human (asks at each checkpoint)."
    ),
) -> None:
    """Replay the four demo scenarios (kickoff spec §12) back to back, then the impact demo.

    The rehearsal / backup demo: offline, from the recorded fixtures. Auto-approved unless
    --approver is given, so each verdict is reported NOT HUMAN SIGNED."""
    from stlc.hitl import AutoApproveGate, CLIHumanGate
    from stlc.runner import RunConfig, new_run_id, start

    plan = [
        ("fix not deployed", "demo-red", "current"),
        ("fix deployed", "none", "current"),
        ("unstable browser", "flaky", "current"),
        ("uncorrected spec", "none", "pre_correction"),
    ]
    table = Table("scenario", "--bugs", "--spec-version", "verdict", "why", "report")
    baseline = None
    for label, bugs, spec in plan:
        cfg = RunConfig(
            run_id=new_run_id(),
            mode="replay",
            spec_version=spec,
            auto_approve=approver is None,
            fixture_set=bugs,
            decisions_path=str(DEMO_DECISIONS),
            metadata={"aut_bug_preset": bugs, "mode": "replay", "purpose": "suite"},
        )
        gate = CLIHumanGate(approver) if approver else AutoApproveGate()
        out = start(cfg, gate)
        if (bugs, spec) == ("none", "current"):
            baseline = out.run_id
        why = ""
        if out.bundle:
            g = json.loads(Path(out.bundle).read_text(encoding="utf-8"))["gate"] or {}
            why = ", ".join(g.get("hard_blockers", []) + g.get("soft", [])) or "all clear"
        color = {"GREEN": "green", "YELLOW": "yellow", "RED": "red"}.get(out.verdict or "", "")
        table.add_row(
            label, bugs, spec, f"[bold {color}]{out.verdict}[/]", why, out.html or out.status
        )
    console.print(table)
    if approver is None:
        console.print("[bold red]NOT HUMAN SIGNED[/] (auto-approved replay; no verdict is final)")
    console.print()
    console.print("Impact demo:")
    impact_cmd(change=["INCOME_MULTIPLE_CAP=0.75"], run_id=baseline, out=None, verbose=False)


@demo_app.command("record")
def demo_record(
    bugs: str = typer.Option(..., "--bugs"),
    api_runner: str = typer.Option("hyperexecute", help="hyperexecute | local"),
    ui: bool = typer.Option(True),
    force: bool = typer.Option(False, "--force"),
    decisions: Path = typer.Option(DEMO_DECISIONS, help="Decisions used for the recording run."),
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


@demo_app.command("seed-defects")
def demo_seed_defects() -> None:
    """Create the synthetic [SYNTHETIC] Bugs in Azure DevOps that the D24 demo analyses."""
    import os

    from stlc.demo.seed_defects import seed
    from stlc.stories import tracker
    from stlc.stories.ado import AdoStories, StoryError

    _load_dotenv()
    if tracker.kind() != "ado":
        console.print("[red]seed-defects only writes to Azure DevOps (TRACKER=ado)[/]")
        raise typer.Exit(2)
    try:
        for line in seed(AdoStories.from_env(), os.environ.get("ADO_ORG_URL", "")):
            console.print(escape(line))
    except StoryError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(2) from exc


@app.command("resume")
def resume_cmd(
    run_id: str,
    auto_approve: bool = typer.Option(False, "--auto-approve"),
) -> None:
    """Resume a parked run from its persisted checkpoint (a live run re-applies its preset
    under the demo controller first)."""
    from stlc.demo.launch import relaunch

    log = lambda m: console.print(f"[dim]controller:[/] {escape(m)}")  # noqa: E731
    _print_outcome(relaunch(run_id, _gate(auto_approve, True), log=log))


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
    from collections import Counter

    from stlc.brd import ingest
    from stlc.config import rules_for
    from stlc.impact import impact, scenarios_from_bundle
    from stlc.runner import RUNS_ROOT
    from stlc.scenarios import ScenarioRegistry

    pairs = dict(c.split("=", 1) for c in change)
    bundle = RUNS_ROOT / run_id / "bundle.json" if run_id else _latest_bundle()
    spec_version, overrides, scenarios = scenarios_from_bundle(bundle)
    rules = rules_for(spec_version).with_overrides(overrides)  # the run's human decisions (D6)
    rep = impact(pairs, scenarios, ingest(spec_version), rules, ScenarioRegistry())
    changes = ", ".join(f"{k} {rep.old_values[k]} -> {v}" for k, v in rep.change.items())
    console.print(f"[bold]Impact of {changes}[/] on {bundle.parent.name}")
    console.print(f"Affected requirements: {', '.join(rep.affected_requirements)}")
    console.print(f"Linked scenarios: {len(rep.linked_scenarios)}")
    shown = [c for c in rep.outcome_changes if verbose or not c.matrix]
    if shown:
        t = Table("scenario", "title", "field", "before", "after", title="Expected outcome flips")
        for c in shown:
            t.add_row(c.scenario_id, c.title, c.field, c.before, c.after)
        console.print(t)
    hidden = [c for c in rep.outcome_changes if c not in shown]
    if hidden:
        kinds = Counter(f"{c.field} {c.before or '-'} -> {c.after or '-'}" for c in hidden)
        console.print(
            f"{len({c.scenario_id for c in hidden})} matrix case(s) flip: "
            + "; ".join(f"{k} x{n}" for k, n in kinds.items())
            + " (--verbose to list)"
        )
    if rep.replaced and not verbose:
        console.print(
            f"{len(rep.replaced)} boundary case(s) are defined by the constant and are "
            "re-materialized as new scenarios on the next run (--verbose to list)"
        )
    elif rep.replaced:
        t = Table("retired", "case", "changed inputs", title="Inputs that change")
        for r in rep.replaced:
            new = {k: v for k, v in r.new_inputs.items() if r.old_inputs.get(k) != v}
            t.add_row(r.scenario_id, json.dumps(r.case), json.dumps(new))
        console.print(t)
    console.print(
        f"[bold]Incremental re-run set: {len(rep.rerun)} of {len(scenarios)} scenarios[/] "
        f"({rep.unchanged} keep their evidence): "
        + "; ".join(
            f"{tier} {len(ids)}" + (f" ({', '.join(ids)})" if verbose or len(ids) <= 6 else "")
            for tier, ids in rep.rerun_tiers.items()
        )
    )
    if out:
        out.write_text(rep.model_dump_json(indent=2) + "\n", encoding="utf-8")
        console.print(f"wrote {out}")


@app.command("console")
def console_cmd(
    host: str = typer.Option("127.0.0.1", help="Bind address (keep it local: demo SSO only)."),
    port: int = typer.Option(8765),
    allow_live: bool = typer.Option(
        False, "--allow-live", help="Allow starting live runs (Kane + HyperExecute, AUT flags)."
    ),
    wait_minutes: int = typer.Option(
        90, help="How long a run waits at a checkpoint before it parks (resumable)."
    ),
) -> None:
    """Web console: start runs, follow the event stream, answer checkpoints, read reports."""
    from stlc.console.server import Console, serve

    _load_dotenv()
    if host not in ("127.0.0.1", "localhost", "::1"):
        console.print(
            "[bold red]WARNING[/] demo SSO signs everyone in as the configured login; "
            "binding beyond localhost exposes the human checkpoints."
        )
    gate = Console(allow_live=allow_live, wait_timeout_s=wait_minutes * 60)
    who = gate.identity.current()
    httpd = serve(gate, host, port)
    console.print(f"GATE console on http://{host}:{httpd.server_port}/ (Ctrl+C to stop)")
    console.print(
        f"signed in as {who.login} ({who.provider}, not verified)"
        if who
        else "[yellow]nobody signed in[/]: set GATE_DEMO_USER in .env; GATE is read-only until then"
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        console.print("stopped; runs waiting at a checkpoint park and can be resumed")
    finally:
        httpd.server_close()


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
