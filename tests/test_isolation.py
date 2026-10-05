"""Isolation guarantees:

* only ``stlc.demo`` may touch the AUT bug-control API or import the bug-control client;
* pipeline code never reads the test-only expected findings.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from stlc.config import REPO_ROOT

SRC = REPO_ROOT / "src" / "stlc"
DEMO = SRC / "demo"
BUG_API = re.compile(r"/api/admin/bugs|bugs/preset|bugs/clear", re.I)


def _pipeline_files() -> list[Path]:
    return [p for p in SRC.rglob("*.py") if DEMO not in p.parents]


def test_no_pipeline_module_references_the_bug_control_api():
    offenders = [str(p) for p in _pipeline_files() if BUG_API.search(p.read_text("utf-8"))]
    assert offenders == []


def test_no_pipeline_module_imports_the_demo_package():
    offenders = []
    for path in _pipeline_files():
        if path.name == "cli.py" or SRC / "console" in path.parents:
            continue  # entry points (CLI, web console) dispatch runs through stlc.demo.launch
        for n in ast.walk(ast.parse(path.read_text("utf-8"))):
            names = []
            if isinstance(n, ast.Import):
                names = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.module:
                names = [n.module]
            if any(m == "stlc.demo" or m.startswith("stlc.demo.") for m in names):
                offenders.append(str(path))
    assert offenders == []


def test_pipeline_code_never_reads_expected_findings():
    offenders = [str(p) for p in SRC.rglob("*.py") if "expected_findings" in p.read_text("utf-8")]
    assert offenders == []
