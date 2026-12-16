"""The pairwise grid of the report's "Combinatorial coverage" section (D28).

Every pair of input values is one cell holding the number of test cases that contain it: once
for the designed cases, once for the approved set. Like the rest of the report it is drawn from
bundle.json alone. The valid pairs are the ones the set covers plus the ones the coverage engine
lists as uncovered, so any other empty cell is a combination the model rules out. A grid whose
covered pairs do not add up to the engine's own figure is not drawn.
"""

from __future__ import annotations

import html
from collections import Counter
from itertools import combinations
from typing import Any

Pair = frozenset[tuple[str, str]]

# Display names, in display order. Anything unknown is shown as it is, after the known values.
PARAMETERS = {
    "income": "Income",
    "score": "Credit score",
    "dti_class": "Debt-to-income",
    "requested_vs_cap": "Amount vs. limit",
    "bank_verified": "Bank verified",
    "inputs_complete": "Inputs",
}
VALUES = {
    "dti_class": {
        "le_0.36": "≤36%",
        "0.36_to_0.45": "36–45%",
        "eq_0.45": "=45%",
        "gt_0.45": ">45%",
    },
    "requested_vs_cap": {"within": "under", "exactly_cap": "at", "cap_plus_0.01": "over"},
    "bank_verified": {"yes": "yes", "no": "no"},
    "inputs_complete": {"yes": "all", "one_missing": "missing"},
}
NA = "N/A"

CSS = """
.pairs{--p0:var(--red-bg);--p1:#d3eeda;--p2:#b2dfbe;--p3:#8bcd9d;--p4:#2f7d47;--p5:#1c5e32;
--pf:#12301b;--pd:#fff}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]) .pairs{--p1:#1d3f28;--p2:#245132;
--p3:#2b633c;--p4:#327547;--p5:#3a8551;--pf:#fff}}
.pairs>input{margin:0 6px 0 0}.pairs>label{margin-right:20px;cursor:pointer}
.pairs .pane{display:none;margin-top:10px}
.pairs>input:nth-of-type(1):checked~.pane.p-1,.pairs>input:nth-of-type(2):checked~.pane.p-2{
display:block}
.pairs table{width:auto;border-collapse:separate;border-spacing:2px;font-size:14px}
.pairs th,.pairs td{position:static;border:0;padding:4px 5px;text-align:center;
white-space:nowrap;font-variant-numeric:tabular-nums;text-transform:none;letter-spacing:0}
.pairs thead th[colspan],.pairs th.side{color:var(--fg);background:var(--chip)}
.pairs th.val{text-align:right}.pairs thead th.val{text-align:center}
.pairs td{min-width:34px;color:var(--pf);border-radius:3px}
.pairs td.n0{background:var(--p0);color:var(--red);font-weight:700}
.pairs td.n1{background:var(--p1)}.pairs td.n2{background:var(--p2)}
.pairs td.n3{background:var(--p3)}
.pairs td.n4{background:var(--p4);color:var(--pd)}.pairs td.n5{background:var(--p5);color:var(--pd)}
.pairs td.no{color:var(--muted);background:var(--chip)}
.pairs .key{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:15px;margin:8px 0}
.pairs .key i{display:inline-block;width:16px;height:16px;border-radius:3px;margin-right:6px;
vertical-align:-3px}
@media print{.pairs .pane{display:block}}
"""


def _e(v: Any) -> str:
    return html.escape(str(v), quote=True)


def _count(cases: list[dict[str, str]]) -> Counter[Pair]:
    return Counter(frozenset(p) for c in cases for p in combinations(c.items(), 2))


def _order(param: str, values: set[str]) -> list[str]:
    known = list(VALUES.get(param, {}))

    def key(v: str) -> tuple:
        if v == NA:
            return (3, 0, v)
        if v in known:
            return (0, known.index(v), v)
        try:
            return (1, float(v), v)
        except ValueError:
            return (2, 0, v)

    return sorted(values, key=key)


def _label(param: str, value: str) -> str:
    if value == NA:
        return "n/a"
    if param == "income":
        try:
            return f"${float(value):,.2f}".removesuffix(".00")
        except ValueError:
            return value
    return VALUES.get(param, {}).get(value, value)


def _shade(n: int) -> str:
    """0, 1, 2-3, 4-7, 8-15, 16 or more."""
    return f"n{min(n.bit_length(), 5)}"


def _grid(params: dict[str, list[str]], counts: Counter[Pair], valid: set[Pair]) -> str:
    names = list(params)
    cols = names[1:]
    head = "".join(f"<th colspan={len(params[c])}>{_e(PARAMETERS.get(c, c))}</th>" for c in cols)
    sub = "".join(f"<th class=val>{_e(_label(c, v))}</th>" for c in cols for v in params[c])
    body = []
    for i, r in enumerate(names[:-1]):
        for k, rv in enumerate(params[r]):
            row = (
                f"<th class=side rowspan={len(params[r])}>{_e(PARAMETERS.get(r, r))}</th>"
                if k == 0
                else ""
            )
            row += f"<th class=val>{_e(_label(r, rv))}</th>"
            skipped = sum(len(params[c]) for c in names[1 : i + 1])
            row += f"<th colspan={skipped} style='background:none'></th>" if skipped else ""
            for c in names[i + 1 :]:
                for cv in params[c]:
                    pair = frozenset({(r, rv), (c, cv)})
                    what = (
                        f"{PARAMETERS.get(r, r)} {_label(r, rv)} + "
                        f"{PARAMETERS.get(c, c)} {_label(c, cv)}"
                    )
                    if pair in valid:
                        n = counts[pair]
                        tip = f"{what}: {n} test case{'' if n == 1 else 's'}"
                        row += f"<td class={_shade(n)} title='{_e(tip)}'>{n}</td>"
                    else:
                        row += f"<td class=no title='{_e(what)}: cannot occur'>–</td>"
            body.append(f"<tr>{row}</tr>")
    return (
        f"<div class=scroll><table><thead><tr><th colspan=2 rowspan=2></th>{head}</tr>"
        f"<tr>{sub}</tr></thead><tbody>{''.join(body)}</tbody></table></div>"
    )


def pair_grid(bundle: dict[str, Any]) -> str:
    """The grid for the approved set and, when they are all still in it, the designed cases."""
    t2 = (bundle.get("coverage") or {}).get("t2")
    matrix = [s for s in bundle.get("scenarios") or [] if s.get("case")]
    if not t2 or not matrix:
        return ""
    before, final = t2["before"], t2.get("approved") or t2["after"]
    counts = _count([s["case"] for s in matrix])
    valid = set(counts) | {frozenset(map(tuple, t)) for t in final["uncovered"]}
    if len(counts) != final["covered"] or len(valid) != final["total"]:
        return ""
    designed_cases = [s["case"] for s in matrix if s.get("origin") == "design"]
    designed = _count(designed_cases)

    seen: dict[str, set[str]] = {name: set() for name in matrix[0]["case"]}
    for pair in valid:
        for name, value in pair:
            seen.setdefault(name, set()).add(value)
    order = [n for n in PARAMETERS if n in seen] + [n for n in seen if n not in PARAMETERS]
    params = {name: _order(name, seen[name]) for name in order}

    panes = [(f"All {len(matrix)} approved cases", final, counts, len(matrix))]
    if designed_cases and len(designed) == before["covered"] and len(valid) == before["total"]:
        n = len(designed_cases)
        panes.insert(0, (f"The {n} designed cases only", before, designed, n))
    last = len(panes)
    tabs = "".join(
        f"<input type=radio name=pairs id=pairs-{i}{' checked' if i == last else ''}>"
        f"<label for=pairs-{i}>{_e(label)}</label>"
        for i, (label, *_) in enumerate(panes, 1)
    )
    body = "".join(
        f"<div class='pane p-{i}'><p><b>{rep['covered']} of {rep['total']} pairs covered"
        f"</b> by {n} test cases"
        + (f", {rep['total'] - rep['covered']} gaps" if rep["covered"] < rep["total"] else "")
        + f".</p>{_grid(params, c, valid)}</div>"
        for i, (_, rep, c, n) in enumerate(panes, 1)
    )
    key = (
        "<div class=key><span><i style='background:var(--p0)'></i>0: no test has this pair</span>"
        "<span><i style='background:var(--p1)'></i>1 test</span>"
        "<span><i style='background:var(--p5)'></i>16 or more</span>"
        "<span><i style='background:var(--chip)'></i>– cannot occur together</span></div>"
    )
    return (
        "<h3>Pairs of input values</h3><p class=muted>Each cell is the number of test cases that "
        "combine the row's value with the column's value.</p>"
        f"<div class=pairs>{tabs}{key}{body}</div>"
    )
