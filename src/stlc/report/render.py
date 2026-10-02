"""Render the self-contained HTML report FROM bundle.json and nothing else.

bundle.json is the single data source shared by the static report and the future web
console. Phase 3 renders a plain page; Phase 6 adds the full projector-ready layout.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

BUNDLE_SCHEMA_VERSION = 1


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _pct(report: dict) -> str:
    total = report.get("total", 0)
    return "100.00" if not total else f"{100 * report['covered'] / total:.2f}"


def _table(rows: list[dict], cols: list[str]) -> str:
    head = "".join(f"<th>{_e(c)}</th>" for c in cols)
    body = "".join(
        "<tr>" + "".join(f"<td>{_e(r.get(c))}</td>" for c in cols) + "</tr>" for r in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def render_html(bundle: dict[str, Any]) -> str:
    run, verdict = bundle["run"], bundle.get("verdict") or {}
    signed = verdict.get("signed_by") or "unsigned"
    banner = "" if verdict.get("human_signed") else "<p class=warn><b>NOT HUMAN SIGNED</b></p>"
    gate = bundle.get("gate") or {}
    cov_rows = [
        {
            "t": k,
            "before": _pct(v["before"]),
            "after": _pct(v["after"]),
            "approved": _pct(v["approved"]) if "approved" in v else "",
            "cases": v.get("approved", v["after"])["num_cases"],
            "uncovered_after": len(v["after"]["uncovered"]),
        }
        for k, v in (bundle.get("coverage") or {}).items()
    ]
    rec_rows = [
        {"scenario": r["scenario_id"], "status": r["status"], "missing": ", ".join(r["missing"])}
        for r in bundle.get("reconciliation") or []
    ]
    events = bundle.get("audit_excerpt") or []
    parts = [
        "<!doctype html><html lang=en><head><meta charset=utf-8>",
        "<meta name=viewport content='width=device-width,initial-scale=1'>",
        f"<title>STLC run {_e(run['run_id'])}</title><style>",
        ":root{--bg:#fff;--fg:#1b1b1b;--line:#ddd;--warn:#a40000}",
        "@media (prefers-color-scheme:dark){:root{--bg:#121212;--fg:#eee;--line:#333;",
        "--warn:#ff8a80}}",
        "body{background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif;",
        "margin:0 auto;max-width:1100px;padding:16px}table{border-collapse:collapse;width:100%}",
        "td,th{border:1px solid var(--line);padding:4px 8px;text-align:left}",
        ".warn{color:var(--warn)}",
        "</style></head><body>",
        f"<h1>Verdict: {_e(verdict.get('final') or verdict.get('proposed') or run['status'])}</h1>",
        banner,
        f"<p>Signed by: {_e(signed)}. Run {_e(run['run_id'])}, status {_e(run['status'])}"
        + (f" ({_e(run.get('halt_reason'))})" if run.get("halt_reason") else "")
        + "</p>",
        "<h2>Gate</h2><ul>"
        + "".join(f"<li>{_e(r)}</li>" for r in gate.get("reasons", []))
        + "</ul>",
        "<h2>Combinatorial coverage</h2>",
        _table(cov_rows, ["t", "before", "after", "approved", "cases", "uncovered_after"]),
        "<h2>Reconciliation</h2>",
        _table(rec_rows, ["scenario", "status", "missing"]),
        "<h2>Audit excerpt</h2>",
        _table(events, ["seq", "event", "step", "actor"]),
        "<details><summary>Run metadata</summary><pre>",
        _e(json.dumps(run.get("metadata", {}), indent=2)),
        "</pre></details></body></html>",
    ]
    return "".join(parts)


def render_file(bundle_path: Path) -> Path:
    """Read bundle.json, write report.html beside it."""
    bundle = json.loads(Path(bundle_path).read_text(encoding="utf-8"))
    out = Path(bundle_path).with_name("report.html")
    out.write_text(render_html(bundle), encoding="utf-8")
    return out
