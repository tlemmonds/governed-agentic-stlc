"""HyperExecute: run the API matrix and Kane's exports across browsers, in parallel.

Wraps the vendored Stage 5/6 code (``agent.run_hyperexecute`` with patch 0002, and
``fetch_he_artifacts.py``) inside a staged workdir. Our job definition replaces the base
repo's static YAML with one rendered from ``config/hyperexecute.template.yaml`` (D2.1).
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path, PurePath

from stlc.config import REPO_ROOT, config_dir
from stlc.execution.backend import Observation
from stlc.execution.vendor_stage import stage_vendor
from stlc.redact import redact_text
from stlc.scenarios import Scenario

HE_REQUIREMENTS = [
    "httpx>=0.27",
    "pydantic>=2.6",
    "pyyaml>=6.0",
    "beautifulsoup4>=4.12",
    "testmuai-playwright-bindings==0.1.66",
    "playwright==1.57.0",
]
SERVICING_KINDS = {"cash_advance", "payment", "interest"}
# UI flows that mutate the shared seed loan. They never run as parallel tasks: the one
# ``servicing`` task runs them after the API servicing matrix, one at a time, with resets.
UI_SERVICING_KINDS = {"cash_advance", "cash_advance_double_confirm", "payment"}


def find_binary() -> Path:
    """HyperExecute CLI: ``HYPEREXECUTE_BIN``, else ``~/.stlc/hyperexecute[.exe]``."""
    name = "hyperexecute.exe" if sys.platform == "win32" else "hyperexecute"
    for cand in (os.environ.get("HYPEREXECUTE_BIN"), str(Path.home() / ".stlc" / name)):
        if cand and Path(cand).is_file():
            return Path(cand)
    raise FileNotFoundError(
        "HyperExecute CLI not found: set HYPEREXECUTE_BIN or place it at ~/.stlc/" + name
    )


def render_yaml(
    *,
    aut_base_url: str,
    concurrency: int,
    engines: list[str],
    max_retries: int,
    ui_action_timeout_ms: int,
    job_label: str,
) -> str:
    template = (config_dir() / "hyperexecute.template.yaml").read_text(encoding="utf-8")
    return template.format(
        aut_base_url=aut_base_url,
        concurrency=concurrency,
        engines=" ".join(engines),
        max_retries=max_retries,
        ui_action_timeout_ms=ui_action_timeout_ms,
        job_label=job_label,
    )


def selection(api: list[Scenario], ui: list[Scenario], browsers: list[str]) -> list[str]:
    lines = [f"api {s.id}" for s in api if s.kind not in SERVICING_KINDS]
    lines += [f"ui {s.id} {b}" for s in ui if s.kind not in UI_SERVICING_KINDS for b in browsers]
    if any(s.kind in SERVICING_KINDS for s in api) or any(s.kind in UI_SERVICING_KINDS for s in ui):
        lines.append("servicing")
    return lines


class HyperExecuteRunner:
    def __init__(
        self,
        workdir: Path,
        base_url: str,
        browsers: list[str],
        concurrency: int = 10,
        max_retries: int = 1,
        ui_action_timeout_ms: int = 15000,
    ):
        self.workdir, self.base_url, self.browsers = Path(workdir), base_url, browsers
        self.concurrency, self.max_retries = concurrency, max_retries
        self.ui_action_timeout_ms = ui_action_timeout_ms
        self.job_id = ""

    def stage(
        self,
        api: list[Scenario],
        ui: list[Scenario],
        exports: dict[str, Path],
        ui_fields: dict[str, list[str]],
    ) -> Path:
        d = stage_vendor(self.workdir)
        shutil.copytree(
            REPO_ROOT / "src" / "stlc",
            d / "src" / "stlc",
            ignore=shutil.ignore_patterns("__pycache__", "demo"),
        )
        shutil.copytree(REPO_ROOT / "config", d / "config")
        he = d / "he"
        (he / "exports").mkdir(parents=True)
        (he / "scenarios.json").write_text(
            json.dumps([s.model_dump(mode="json") for s in api]), encoding="utf-8"
        )
        ui = [s for s in ui if s.id in exports]
        for s in ui:
            shutil.copytree(exports[s.id].parent, he / "exports" / s.id)
        (he / "ui_tasks.json").write_text(
            json.dumps({s.id: {"key": s.key, "fields": ui_fields[s.id]} for s in ui}),
            encoding="utf-8",
        )
        portal = [s for s in ui if s.kind in UI_SERVICING_KINDS]
        (he / "servicing.json").write_text(
            json.dumps(
                {
                    "browsers": self.browsers,
                    "max_retries": self.max_retries,
                    "ui": [{"id": s.id, "loan_id": s.inputs["loan_id"]} for s in portal],
                }
            ),
            encoding="utf-8",
        )
        (d / "requirements.txt").write_text("\n".join(HE_REQUIREMENTS) + "\n", encoding="utf-8")
        engines = sorted({"chromium" if b == "chrome" else b for b in self.browsers})
        (d / "hyperexecute.yaml").write_text(
            render_yaml(
                aut_base_url=self.base_url,
                concurrency=self.concurrency,
                engines=engines,
                max_retries=self.max_retries,
                ui_action_timeout_ms=self.ui_action_timeout_ms,
                job_label=self.workdir.parent.name,
            ),
            encoding="utf-8",
        )
        (d / "reports" / "pytest_selection.txt").write_text(
            "\n".join(selection(api, ui, self.browsers)) + "\n", encoding="utf-8"
        )
        binary = find_binary()
        shutil.copy2(binary, d / binary.name)
        return d

    def submit(self) -> str:
        env = {**os.environ, "HE_AUTH_MODE": "env"}
        code = (
            "import sys; sys.path.insert(0, 'ci'); import agent; "
            "print('@@JOB@@' + agent.run_hyperexecute())"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=self.workdir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2400,
            check=False,
        )
        (self.workdir / "reports" / "submit.log").write_text(
            redact_text(proc.stdout + proc.stderr), encoding="utf-8"
        )
        line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("@@JOB@@")), "@@JOB@@")
        self.job_id = line[len("@@JOB@@") :].strip()
        return self.job_id

    def fetch(self, attempts: int = 15, wait_s: int = 20) -> list[Observation]:
        """Download the merged ``TestReports`` artefact with the vendored Stage 6b helper
        (basic-auth header; no key in a URL) and unpack every ``obs_*.json``. The vendored
        placement step is not used: it keeps only the base repo's own result file names."""
        if not self.job_id:
            return []
        dest = self.workdir / "reports" / "he_artifacts" / self.job_id
        fetcher = _load_vendored(self.workdir / "ci", "fetch_he_artifacts")
        user, key = os.environ["LT_USERNAME"], os.environ["LT_ACCESS_KEY"]
        log: list[str] = []
        blob = None
        for i in range(attempts):
            try:
                blob = fetcher._download(self.job_id, "TestReports", user, key)
                break
            except Exception as exc:  # noqa: BLE001 - artefact not ready yet
                log.append(f"attempt {i + 1}: {type(exc).__name__}")
                time.sleep(wait_s)
        if blob is None:
            log.append("artefact never became available")
        else:
            dest.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                names = [m for m in z.namelist() if PurePath(m).name.startswith("obs_")]
                for m in names:
                    (dest / PurePath(m).name).write_bytes(z.read(m))
                log.append(f"members {len(z.namelist())}, observations {len(names)}")
        (self.workdir / "reports" / "fetch.log").write_text(
            redact_text(chr(10).join(log)), encoding="utf-8"
        )
        return parse_artifacts(dest, self.job_id)


def _load_vendored(ci_dir: Path, name: str):
    """Import a vendored Stage module from a staged copy (its siblings on sys.path)."""
    sys.path.insert(0, str(ci_dir))
    try:
        spec = importlib.util.spec_from_file_location(f"_vendored_{name}", ci_dir / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(ci_dir))


def parse_artifacts(extract_dir: Path, job_id: str) -> list[Observation]:
    """Every obs_*.json in the merged artefact; UI retries become numbered attempts."""
    if not extract_dir.is_dir():
        return []
    raw = [json.loads(p.read_text("utf-8")) for p in sorted(extract_dir.rglob("obs_*.json"))]
    out: list[Observation] = []
    ui_groups: dict[tuple[str, str], list[dict]] = {}
    for d in raw:
        if d.get("tier") == "ui":
            ui_groups.setdefault((d["scenario_id"], d.get("browser", "")), []).append(d)
        else:
            o = Observation.model_validate(d)
            out.append(o.model_copy(update={"ref": f"hyperexecute:{job_id}"}))
    for group in ui_groups.values():
        for attempt, d in enumerate(sorted(group, key=lambda x: x.get("started", "")), start=1):
            d = {k: v for k, v in d.items() if k != "started"}
            out.append(
                Observation.model_validate(
                    {**d, "attempt": attempt, "ref": f"hyperexecute:{job_id}"}
                )
            )
    return out
