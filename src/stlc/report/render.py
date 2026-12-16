"""Render the self-contained HTML report FROM bundle.json and nothing else.

bundle.json is the single data source shared by the static report and the future web
console (D10). The page is one file with inline CSS and no external assets, sized for a
projector, and readable in light and dark mode. The AUT bug preset appears only in the
collapsed run-metadata footer, never in the findings.
"""

from __future__ import annotations

import contextlib
import html
import json
from collections import Counter
from pathlib import Path
from typing import Any

from stlc.defects import defect_ref
from stlc.report.pairs import CSS as PAIRS_CSS
from stlc.report.pairs import pair_grid

BUNDLE_SCHEMA_VERSION = 4

CSS = """
:root{--bg:#fbfbfa;--panel:#fff;--fg:#17191c;--muted:#5b6169;--line:#d9dcdf;
--green:#1f7a3d;--green-bg:#e3f4e8;--yellow:#8a5a00;--yellow-bg:#fff2cc;
--red:#b3261e;--red-bg:#fde7e5;--blue:#1d4f91;--blue-bg:#e5eefb;--chip:#eef0f2}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#121416;--panel:#1b1e21;
--fg:#eceef0;--muted:#a3a9b0;--line:#30353a;--green:#7fd69a;--green-bg:#173823;
--yellow:#f2c55c;--yellow-bg:#3a2f12;--red:#ff9a90;--red-bg:#43201d;--blue:#9cc2ff;
--blue-bg:#1a2c47;--chip:#2a2e33}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:18px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1320px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:28px;margin:0 0 4px}h2{font-size:24px;margin:40px 0 12px;
border-bottom:2px solid var(--line);padding-bottom:6px}h3{font-size:19px;margin:20px 0 8px}
a{color:var(--blue)}.muted{color:var(--muted)}
.card h3{margin-top:0}td:first-child{white-space:nowrap}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:15px}
.banner{border-radius:12px;padding:20px 24px;margin:16px 0;display:flex;flex-wrap:wrap;
gap:12px 32px;align-items:center;border:2px solid currentColor}
.banner .word{font-size:56px;font-weight:800;letter-spacing:.02em;line-height:1}
.GREEN{color:var(--green);background:var(--green-bg)}
.YELLOW{color:var(--yellow);background:var(--yellow-bg)}
.RED{color:var(--red);background:var(--red-bg)}
.NONE{color:var(--muted);background:var(--chip)}
.banner .who{color:var(--fg);font-size:18px}
.unsigned{display:inline-block;margin-top:6px;padding:4px 10px;border-radius:6px;
background:var(--red);color:var(--bg);font-weight:800;letter-spacing:.04em}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
.stat{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 16px}
.stat b{display:block;font-size:30px;font-variant-numeric:tabular-nums}
.stat span{color:var(--muted);font-size:15px}
.scroll{overflow-x:auto;background:var(--panel);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;font-size:16px}
th,td{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{position:sticky;top:0;background:var(--panel);font-size:14px;text-transform:uppercase;
letter-spacing:.04em;color:var(--muted)}
td.num{font-variant-numeric:tabular-nums;white-space:nowrap}
.chip{display:inline-block;padding:1px 8px;border-radius:999px;font-size:14px;
background:var(--chip);margin:1px 2px;white-space:nowrap}
.chip.pass,.chip.COVERED,.chip.ATTESTED,.chip.UNREACHABLE_BY_DESIGN,.chip.PASS{
color:var(--green);background:var(--green-bg)}
.chip.soft,.chip.FLAKY,.chip.EVIDENCE_GAP,.chip.SPEC_OR_ORACLE_DISCREPANCY,
.chip.ATTESTATION_PENDING,.chip.UNDETERMINED,.chip.missing{color:var(--yellow);
background:var(--yellow-bg)}
.chip.hard,.chip.fail,.chip.GAP,.chip.PRODUCT_DEFECT,.chip.MISSING_EVIDENCE,
.chip.TOOL_DISAGREEMENT{color:var(--red);background:var(--red-bg)}
.chip.crit{color:var(--blue);background:var(--blue-bg)}
.bad{color:var(--red);font-weight:700}.good{color:var(--green)}
details{margin:10px 0}summary{cursor:pointer;font-weight:600}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 18px;
margin:10px 0}
ul.reasons{margin:6px 0 0;padding-left:22px}
pre{white-space:pre-wrap;word-break:break-word;margin:6px 0}
@media (max-width:700px){body{font-size:16px}.banner .word{font-size:40px}}
@media print{th{position:static}details{display:block}}
"""


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _pct(rep: dict | None) -> str:
    if not rep:
        return ""
    total = rep.get("total", 0)
    return "100.0%" if not total else f"{100 * rep['covered'] / total:.1f}%"


def _chip(text: Any, cls: str = "") -> str:
    return f"<span class='chip {_e(cls or text)}'>{_e(text)}</span>"


def _table(head: list[str], rows: list[list[str]], num: set[int] = frozenset()) -> str:
    """``rows`` hold pre-escaped HTML cells."""
    th = "".join(f"<th>{_e(h)}</th>" for h in head)
    body = "".join(
        "<tr>"
        + "".join(f"<td{' class=num' if i in num else ''}>{c}</td>" for i, c in enumerate(r))
        + "</tr>"
        for r in rows
    )
    return (
        f"<div class=scroll><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>"
    )


def _details(summary: str, inner: str, open_: bool = False) -> str:
    return f"<details{' open' if open_ else ''}><summary>{summary}</summary>{inner}</details>"


# --- sections ----------------------------------------------------------------------------


def _verdict(bundle: dict) -> str:
    run, v = bundle["run"], bundle.get("verdict") or {}
    word = v.get("final") or v.get("proposed")
    cls = word if word in ("GREEN", "YELLOW", "RED") else "NONE"
    if v.get("final"):
        who = (
            f"Final verdict, signed by <b>{_e(str(v.get('signed_by')).removeprefix('human:'))}</b>"
            + (f". Override: {_e(v.get('override_reason'))}" if v.get("override_reason") else "")
        )
    elif word:
        who = (
            f"Proposed by the deterministic gate. Signed off by {_e(v.get('signed_by') or '-')}"
            "<br><span class=unsigned>NOT HUMAN SIGNED</span> This verdict is not final."
        )
    else:
        who = f"No verdict: run {_e(run['status'])}" + (
            f" ({_e(run.get('halt_reason'))})" if run.get("halt_reason") else ""
        )
        if not v.get("human_signed"):
            who += "<br><span class=unsigned>NOT HUMAN SIGNED</span>"
    return (
        f"<section class='banner {cls}'><div class=word>{_e(word or run['status'].upper())}</div>"
        f"<div class=who>{who}</div></section>"
    )


def _stats(bundle: dict) -> str:
    rows = (bundle.get("rtm") or {}).get("rows", [])
    in_scope = [r for r in rows if r["in_scope"]]
    covered = [
        r for r in in_scope if r["status"] in ("COVERED", "UNREACHABLE_BY_DESIGN", "ATTESTED")
    ]
    recs = Counter(r["status"] for r in bundle.get("reconciliation") or [])
    findings = Counter(f["classification"] for f in bundle.get("findings") or [])
    cov = bundle.get("coverage") or {}
    review = bundle.get("review") or {}
    items = [
        (f"{len(covered)}/{len(in_scope)}", "in-scope requirements with evidence"),
        (f"{recs.get('PASS', 0)}/{sum(recs.values())}", "scenarios passing"),
        (str(findings.get("PRODUCT_DEFECT", 0)), "product-defect findings"),
        *(
            (_pct(v.get("approved", v["after"])), f"{k} combinatorial coverage (approved set)")
            for k, v in sorted(cov.items())
        ),
        (
            f"{100 * (review.get('edit_rate_cases') or 0):.0f}%",
            "human edit rate at HITL-2a",
        ),
    ]
    return (
        "<div class=stats>"
        + "".join(f"<div class=stat><b>{_e(a)}</b><span>{_e(b)}</span></div>" for a, b in items)
        + "</div>"
    )


def _gate(bundle: dict) -> str:
    gate = bundle.get("gate") or {}
    if not gate:
        return "<p class=muted>The gate did not run.</p>"
    rows = [
        [
            _e(d["name"].replace("_", " ")),
            _chip(d["status"]),
            " ".join(_chip(t, d["status"]) for t in d["triggers"])
            or "<span class=muted>none</span>",
            "<br>".join(_e(r) for r in d["reasons"]) or "<span class=muted>clears</span>",
        ]
        for d in gate.get("dimensions", [])
    ]
    head = (
        f"<p>Hard blockers (RED): <b>{_e(', '.join(gate.get('hard_blockers', [])) or 'none')}</b>"
        f" · Soft thresholds (YELLOW): <b>{_e(', '.join(gate.get('soft', [])) or 'none')}</b>"
        "</p>"
    )
    return head + _table(["dimension", "status", "triggers", "reasons"], rows)


def _bugs(ids: list[int | str]) -> str:
    return ", ".join(defect_ref(i) for i in ids)


def _open_defects(bundle: dict) -> str:
    d = bundle.get("defects") or {}
    snap, an = d.get("snapshot"), d.get("analysis")
    if not snap:
        return "<p class=muted>No open-defect check ran (this run predates D24).</p>"
    if snap["status"] == "not_checked":
        return (
            f"<p>{_chip('not checked', 'soft')} <b>Open defects were not checked</b> "
            f"({_e(snap['source'])}: {_e(snap['reason'])}). A defect that blocks testing "
            "cannot be ruled out; this is never read as 'no open defects'.</p>"
        )
    defects = snap.get("defects") or []
    head = (
        f"<p>{len(defects)} open defect(s) in {_e(snap['source'])} at {_e(snap['taken_at'])} "
        f"(open states: {_e(', '.join(snap.get('open_states', [])))}). Severity "
        f"{_e(an['blocker_max_severity'])} or worse blocks testability; a defect with no "
        "severity counts as a blocker. Mapping and impact are computed, never drafted by an "
        "LLM.</p>"
    )
    if not defects:
        return head
    impact = {i["defect"]: i for i in an["impacts"]}
    labels = an.get("path_labels", {})
    rows = []
    for x in defects:
        i = impact.get(x["id"], {})
        what = []
        if i.get("blocker") and i.get("paths"):
            what += [f"<b>blocks</b> {_e(labels.get(p, p))}" for p in i["paths"]]
        if i.get("requirements"):
            what.append("known defect on " + " ".join(_chip(r) for r in i["requirements"]))
        if i.get("unmapped"):
            what.append("<b>unmapped</b>: a human must map it")
        rows.append(
            [
                _e(defect_ref(x["id"])),
                _e(x["title"]),
                _chip(x.get("severity") or "no severity", "hard" if i.get("blocker") else "soft"),
                _e(x["state"]),
                (" ".join(_chip(r) for r in x["requirements"]) or "<span class=muted>-</span>")
                + (
                    f"<br><span class=muted>via {_e(', '.join(x['mapped_from']))}</span>"
                    if x.get("mapped_from")
                    else ""
                ),
                "<br>".join(what) or "<span class=muted>none in scope</span>",
            ]
        )
    return head + _table(["bug", "title", "severity", "state", "maps to", "impact"], rows)


def _readiness(bundle: dict) -> str:
    r = bundle.get("readiness") or {}
    plan, approved = r.get("plan"), r.get("approved")
    if not (plan or approved):
        return (
            "<p class=muted>No readiness check ran (this run predates D21 or stopped earlier).</p>"
        )
    shown = approved or plan
    head = (
        "<p>The confidence gate's rules, applied to the plan before anything ran. Each verdict "
        "is a ceiling: the best the run could get. Proposed set "
        + (_chip(plan["verdict"]) if plan else "<span class=muted>-</span>")
        + " · approved set "
        + (_chip(approved["verdict"]) if approved else "<span class=muted>not reached</span>")
        + (f" · sent back to HITL-2a {_e(r['returns'])} time(s)" if r.get("returns") else "")
        + "</p>"
    )
    rows = [
        [
            _e(d["name"].replace("_", " ")),
            _chip(d["status"]),
            "<br>".join(_e(x) for x in d["reasons"]) or "<span class=muted>clears</span>",
        ]
        for d in shown.get("dimensions", [])
    ]
    after = ", ".join(n.replace("_", " ") for n in shown.get("not_judged", []))
    return (
        head
        + _table(["dimension", "status", "reasons"], rows)
        + (f"<p class=muted>Judged only after execution: {_e(after)}.</p>" if after else "")
    )


def _ui_cell(ui: dict[str, str], oracle: str | None) -> str:
    def norm(v: str) -> str:
        return v.replace("$", "").replace(",", "").replace("%", "").strip()

    out = []
    for k, v in ui.items():
        bad = oracle is not None and norm(v) != norm(oracle)
        with contextlib.suppress(ValueError):
            bad = bad and float(norm(v)) != float(norm(oracle or ""))
        out.append(
            f"<span class={'bad' if bad else 'good'}>{_e(k)} {_e(v or '(not shown)')}</span>"
        )
    return "<br>".join(out)


def _findings(bundle: dict) -> str:
    findings = bundle.get("findings") or []
    if not findings:
        return (
            "<p class=good><b>No findings.</b> Every executed scenario matches the oracle on "
            "every tier and source.</p>"
        )
    by: dict[str, list[dict]] = {}
    for f in findings:
        by.setdefault(f["classification"], []).append(f)
    parts = ["<p>" + " ".join(f"{_chip(k)} {len(v)}" for k, v in by.items()) + "</p>"]

    defects = by.get("PRODUCT_DEFECT", [])
    if defects:
        rows = [
            [
                _e(f["scenario_id"]),
                " ".join(_chip(r, "crit" if f["critical"] else "") for r in f["requirements"]),
                _e(f["field"]),
                f"<b>{_e(f['oracle'])}</b>",
                f"<span class={'bad' if f['api'] != f['oracle'] else 'good'}>{_e(f['api'])}</span>"
                if f["api"] is not None
                else "<span class=muted>-</span>",
                _ui_cell(f["ui"], f["oracle"]) or "<span class=muted>-</span>",
                {True: "yes", False: "<b>no</b>", None: "-"}[f["ui_equals_api"]],
                _e(_bugs(f.get("known_defects") or [])) or "<span class=muted>new</span>",
            ]
            for f in defects
        ]
        reqs = sorted({r for f in defects for r in f["requirements"]})
        parts.append(
            f"<h3>Product defects ({len(defects)}) on {len(reqs)} requirement(s)</h3>"
            "<p class=muted>Expected values come from the spec-derived oracle. "
            "UI = API flags the case a UI-to-API reconcile alone would miss.</p>"
        )
        table = _table(
            ["scenario", "requirements", "field", "oracle", "API", "UI", "UI = API", "open bug"],
            rows,
        )
        parts.append(table if len(rows) <= 12 else _details(f"Show all {len(rows)}", table, True))

    for f in by.get("SPEC_OR_ORACLE_DISCREPANCY", []):
        parts.append(
            "<h3>Spec issue routed to a human</h3><div class=card>"
            f"<p><b>{_e(', '.join(f['requirements']))}</b> states <b>{_e(f['criterion'])}</b>; "
            f"the oracle computes <b>{_e(f['oracle'])}</b>; the AUT shows "
            f"<b>{_e(f['api'] or ', '.join(f['ui'].values()))}</b>. "
            "No defect is filed: the criterion and the oracle disagree, so a human decides "
            "which is wrong.</p>"
            + (
                "<p class=muted>Full-precision computation:</p><pre class=mono>"
                + "\n".join(_e(x) for x in f["derivation"])
                + "</pre>"
                if f["derivation"]
                else ""
            )
            + "</div>"
        )

    other = [
        f
        for c in ("MISSING_EVIDENCE", "TOOL_DISAGREEMENT", "FLAKY", "EVIDENCE_GAP", "UNDETERMINED")
        for f in by.get(c, [])
    ]
    if other:
        rows = [
            [
                _e(f["scenario_id"]),
                _chip(f["classification"]),
                " ".join(_chip(r) for r in f["requirements"]),
                _e(f["reason"])
                + (
                    f" <b>(explained by open {_e(_bugs(f['known_defects']))})</b>"
                    if f.get("known_defects")
                    else ""
                ),
            ]
            for f in other
        ]
        parts.append("<h3>Evidence and stability</h3>")
        parts.append(_table(["scenario", "classification", "requirements", "reason"], rows))

    drafts = bundle.get("defect_drafts") or []
    if drafts:
        inner = "".join(
            f"<div class=card><b>{_e(d['title'])}</b> {_chip(d['status'], 'soft')}"
            f"<p>{_e(d['summary'])}</p><ol>"
            + "".join(f"<li>{_e(s)}</li>" for s in d["steps"])
            + "</ol></div>"
            for d in drafts
        )
        parts.append(_details(f"Defect drafts ({len(drafts)}), drafted, never filed", inner))
    return "".join(parts)


def _rtm(bundle: dict) -> str:
    rtm = bundle.get("rtm") or {}
    rows = rtm.get("rows", [])
    if not rows:
        return "<p class=muted>No RTM: the run stopped before build_rtm.</p>"
    order = {
        "GAP": 0,
        "ATTESTATION_PENDING": 1,
        "COVERED": 2,
        "ATTESTED": 3,
        "UNREACHABLE_BY_DESIGN": 4,
    }

    def cells(r: dict) -> list[str]:
        st = r.get("stability") or {}
        bad_sources = [k for k, v in (st.get("sources") or {}).items() if v != "ok"]
        comb = r.get("combinatorial") or {}
        scen = r["scenarios"]
        return [
            f"<b>{_e(r['requirement'])}</b>"
            + (" " + _chip("critical", "crit") if r["critical"] else ""),
            _chip(r["status"], r["status"] if r["classification"] == "PASS" else "plain"),
            " ".join(_chip(e) for e in r["evidence"]) or "<span class=muted>none</span>",
            _e(f"{len(scen)}: " + ", ".join(scen[:4]) + (" …" if len(scen) > 4 else ""))
            if scen
            else "<span class=muted>-</span>",
            _e(" · ".join(f"{k} {100 * v:.0f}%" for k, v in sorted(comb.items()))) or "-",
            _chip(r["kane"], r["kane"]) if r["kane"] != "n/a" else "<span class=muted>n/a</span>",
            _chip(r["api"], r["api"]) if r["api"] != "n/a" else "<span class=muted>n/a</span>",
            _e(
                f"{st.get('retries', 0)} retr."
                + (" · flaky" if st.get("flaky") else "")
                + (f" · not ok: {', '.join(bad_sources)}" if bad_sources else "")
            ),
            _e(r.get("review") or "-"),
            _chip(r["classification"]),
            _e("; ".join(r["reasons"])),
        ]

    head = [
        "requirement",
        "status",
        "evidence",
        "scenarios",
        "combinatorial",
        "Kane",
        "API",
        "stability",
        "review",
        "classification",
        "notes",
    ]
    in_scope = sorted(
        (r for r in rows if r["in_scope"]),
        key=lambda r: (order.get(r["status"], 9), r["classification"] == "PASS"),
    )
    out_scope = [r for r in rows if not r["in_scope"]]
    integrity = []
    if rtm.get("orphan_requirements"):
        integrity.append(f"Orphan requirements: {', '.join(rtm['orphan_requirements'])}")
    if rtm.get("orphan_scenarios"):
        integrity.append(f"Orphan scenarios: {', '.join(rtm['orphan_scenarios'])}")
    by_reason: dict[str, list[str]] = {}
    for r in out_scope:
        by_reason.setdefault(r["scope_reason"] or "out of scope", []).append(r["requirement"])
    oos = "".join(
        f"<div class=card><p>{_e(reason)}</p><p class=mono>{_e(', '.join(ids))}</p></div>"
        for reason, ids in by_reason.items()
    )
    return (
        "<p class=muted>One row per BRD requirement: the per-requirement confidence breakdown. "
        "Flagged rows first. UNREACHABLE_BY_DESIGN rows are satisfied by the engine's "
        "reachability proof and are not UI coverage gaps.</p>"
        + (
            "<p class=bad>" + "<br>".join(_e(x) for x in integrity) + "</p>"
            if integrity
            else "<p class=good>Integrity: no orphan requirements, no orphan scenarios.</p>"
        )
        + _table(head, [cells(r) for r in in_scope])
        + _details(f"Declared out of scope ({len(out_scope)})", oos)
    )


def _coverage(bundle: dict) -> str:
    cov = bundle.get("coverage") or {}
    if not cov:
        return "<p class=muted>No coverage analysis.</p>"
    rows, parts = [], []
    for _, v in sorted(cov.items()):
        b, a, ap = v["before"], v["after"], v.get("approved")
        rows.append(
            [
                _e(f"t = {b['strength']}"),
                _e(f"{_pct(b)} ({b['covered']}/{b['total']})"),
                _e(f"{_pct(a)} ({a['covered']}/{a['total']})"),
                _e(f"{_pct(ap)} ({ap['covered']}/{ap['total']})") if ap else "-",
                _e((ap or a)["num_cases"]),
                _e(len((ap or a)["uncovered"])),
            ]
        )
        tuples = b["uncovered"]
        if tuples:
            listing = "".join(
                "<span class=chip>" + _e(" · ".join(f"{p}={val}" for p, val in t)) + "</span>"
                for t in tuples
            )
            parts.append(
                _details(
                    f"t = {b['strength']}: {len(tuples)} tuple(s) the designed set left uncovered "
                    "(closed by gap-fill)",
                    f"<div class=card>{listing}</div>",
                )
            )
    model = next(iter(cov.values()))["before"]
    return (
        f"<p class=muted>Engine {_e(model['engine'])}, model {_e(model['model_name'])} "
        f"({_e(model['model_fingerprint'][:12])}).</p>"
        + _table(
            [
                "strength",
                "designed (before)",
                "after gap-fill",
                "approved at HITL-2a",
                "cases",
                "uncovered",
            ],
            rows,
            {1, 2, 3, 4, 5},
        )
        + pair_grid(bundle)
        + "".join(parts)
    )


def _humans(bundle: dict) -> str:
    cards = []
    c = bundle.get("clarification")
    if c:
        cards.append(
            "<div class=card><h3>HITL-1 · clarifying question</h3>"
            f"<p><b>{_e(c['question_id'])}</b>: {_e(c['statement'])}</p>"
            f"<p class=muted>Decided by {_e(c['decided_by'])} on {_e(c['decided_at'])} "
            f"({_e(c['source'])}). Applies {_e(json.dumps(c['applies']))}.</p></div>"
        )
    r = bundle.get("review")
    if r:
        cards.append(
            "<div class=card><h3>HITL-2a · test set and parameter model</h3>"
            f"<p>{_chip(r['decision'])} by <b>{_e(r['actor'])}</b> at {_e(r['at'])}"
            + ("" if r["human"] else " <span class=unsigned>NOT HUMAN</span>")
            + "</p>"
            f"<p class=muted>Edit rate: cases {_e(r.get('edit_rate_cases'))}, model "
            f"{_e(r.get('edit_rate_model'))}. Proposed and approved versions are stored "
            f"(hashes {_e(str(r.get('proposed_hash'))[:12])} / "
            f"{_e(str(r.get('approved_hash'))[:12])}).</p></div>"
        )
    s = bundle.get("signoff")
    if s:
        cards.append(
            "<div class=card><h3>HITL-2b · verdict sign-off</h3>"
            f"<p>{_chip(s['decision'])} by <b>{_e(s['actor'])}</b> at {_e(s['at'])}: proposed "
            f"{_e(s['proposed'])}, final {_e(s['final'] or 'none (not human signed)')}"
            + (f". Reason: {_e(s['reason'])}" if s.get("reason") else "")
            + "</p></div>"
        )
    att = [r for r in (bundle.get("rtm") or {}).get("rows", []) if r.get("attestation")]
    for row in att:
        a = row["attestation"]
        cards.append(
            f"<div class=card><h3>Attestation · {_e(row['requirement'])}</h3>"
            f"<p>{_e(a['statement'])}</p><p class=muted>Attested by {_e(a['attested_by'])} on "
            f"{_e(a['attested_at'])} ({_e(a['source'])}).</p></div>"
        )
    oq = bundle.get("open_questions") or []
    if oq:
        cards.append(
            _details(
                f"Ambiguities found by the analysis ({len(oq)})",
                "".join(
                    f"<div class=card>{_chip(q['severity'])} "
                    f"<b>{_e(', '.join(q['requirement_ids']))}</b>: {_e(q['question'])}"
                    f"<br><span class=muted>{_e(q['why'])}</span></div>"
                    for q in oq
                ),
            )
        )
    return "".join(cards) or "<p class=muted>No human checkpoints were reached.</p>"


def _execution(bundle: dict) -> str:
    obs = bundle.get("observations") or []
    if not obs:
        return "<p class=muted>No observations.</p>"
    groups: Counter = Counter()
    statuses: dict[tuple, Counter] = {}
    for o in obs:
        key = (o["tier"], o.get("engine") or "", o.get("browser") or "")
        groups[key] += 1
        statuses.setdefault(key, Counter())[o["status"]] += 1
    rows = [
        [
            _e(t),
            _e(e),
            _e(b or "-"),
            _e(n),
            " ".join(
                f"{_chip(s, 'pass' if s == 'ok' else 'hard')} {c}" for s, c in statuses[k].items()
            ),
        ]
        for k, n in sorted(groups.items())
        for t, e, b in [k]
    ]
    recs = Counter(r["status"] for r in bundle.get("reconciliation") or [])
    return (
        _table(["tier", "engine", "browser", "observations", "status"], rows, {3})
        + "<p>Reconciliation (UI = API = oracle, per scenario): "
        + " ".join(f"{_chip(k)} {v}" for k, v in sorted(recs.items()))
        + "</p>"
    )


def _audit(bundle: dict) -> str:
    events = bundle.get("audit_excerpt") or []
    rows = [
        [_e(e["seq"]), _e(e["ts"]), _e(e["event"]), _e(e["step"]), _e(e["actor"])] for e in events
    ]
    return _details(
        f"Last {len(events)} audit events (the full hash-chained log is audit.jsonl; "
        "check it with <code>stlc audit verify</code>)",
        _table(["seq", "time", "event", "step", "actor"], rows, {0}),
    )


def render_html(bundle: dict[str, Any]) -> str:
    run = bundle["run"]
    brd = run.get("brd") or {}
    title = f"Release confidence · {run['run_id']}"
    sections = [
        ("Gate", _gate(bundle)),
        ("Open defects", _open_defects(bundle)),
        ("Readiness before execution", _readiness(bundle)),
        ("Findings", _findings(bundle)),
        ("Requirements traceability", _rtm(bundle)),
        ("Combinatorial coverage", _coverage(bundle)),
        ("Human accountability", _humans(bundle)),
        ("Execution evidence", _execution(bundle)),
        ("Audit", _audit(bundle)),
    ]
    nav = " · ".join(f"<a href='#s{i}'>{_e(n)}</a>" for i, (n, _) in enumerate(sections))
    body = "".join(f"<h2 id='s{i}'>{_e(n)}</h2>{html_}" for i, (n, html_) in enumerate(sections))
    return "".join(
        [
            "<!doctype html><html lang=en><head><meta charset=utf-8>",
            "<meta name=viewport content='width=device-width,initial-scale=1'>",
            f"<title>{_e(title)}</title><style>{CSS}{PAIRS_CSS}</style></head><body><main>",
            "<h1>EverDemo Lending · release confidence</h1>",
            f"<p class=muted>Run <span class=mono>{_e(run['run_id'])}</span> · status "
            f"{_e(run['status'])} · BRD {_e(brd.get('version'))} ({_e(brd.get('spec_version'))}, "
            f"sha256 {_e(str(brd.get('sha256'))[:12])})"
            + (
                f" · rule overrides {_e(json.dumps(run['rules_overrides']))}"
                if run.get("rules_overrides")
                else ""
            )
            + "</p>",
            _verdict(bundle),
            _stats(bundle),
            f"<p class=muted>{nav}</p>",
            body,
            "<h2>Run metadata</h2>",
            _details(
                "Presenter-only metadata (never used by the pipeline)",
                f"<pre class=mono>{_e(json.dumps(run.get('metadata', {}), indent=2))}</pre>",
            ),
            "</main></body></html>",
        ]
    )


def render_file(bundle_path: Path) -> Path:
    """Read bundle.json, write report.html beside it."""
    bundle = json.loads(Path(bundle_path).read_text(encoding="utf-8"))
    out = Path(bundle_path).with_name("report.html")
    out.write_text(render_html(bundle), encoding="utf-8")
    return out
