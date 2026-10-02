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


if __name__ == "__main__":
    app()
