"""HyperExecute task dispatcher (``testRunnerCommand``). One selection line = one task:

api <SC-ID>              one underwriting scenario over HTTP
ui <SC-ID> <browser>     Kane's export for one UI scenario on one browser engine
servicing                everything that touches the shared seed loan, strictly in order:
                         the API servicing matrix, then each UI servicing flow per browser
                         (loan reset before and after every attempt, retried in-task)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HE_DIR = Path("he")


def main(argv: list[str]) -> int:
    parts = " ".join(argv).split()
    if not parts:
        print("usage: he_task api <SC|servicing> | ui <SC> <browser>", file=sys.stderr)
        return 2
    if parts[0] == "api":
        from stlc.execution import api_runner

        return api_runner.main([str(HE_DIR / "scenarios.json"), parts[1]])
    if parts[0] == "ui":
        from stlc.execution import ui_harness

        sc_id, browser = parts[1], parts[2]
        meta = json.loads((HE_DIR / "ui_tasks.json").read_text("utf-8"))[sc_id]
        return ui_harness.main(
            [
                str(HE_DIR / "exports" / sc_id / "test.py"),
                sc_id,
                meta["key"],
                browser,
                ",".join(meta["fields"]),
            ]
        )
    if parts[0] == "servicing":
        return servicing()
    print(f"unknown task {parts!r}", file=sys.stderr)
    return 2


def servicing() -> int:
    """Serial servicing. Each UI attempt is a fresh process (the bindings keep module state);
    every attempt's evidence file is kept, so a retry that passes shows up as flaky."""
    from stlc.aut.client import AutClient
    from stlc.execution import api_runner

    plan = json.loads((HE_DIR / "servicing.json").read_text("utf-8"))
    code = api_runner.main([str(HE_DIR / "scenarios.json"), "servicing"])
    aut = AutClient(os.environ["AUT_BASE_URL"])
    for item in plan["ui"]:
        for browser in plan["browsers"]:
            for _ in range(1 + int(plan["max_retries"])):
                aut.reset_loan(item["loan_id"])
                try:
                    rc = subprocess.run(
                        [sys.executable, "-m", "stlc.execution.he_task", "ui", item["id"], browser],
                        check=False,
                    ).returncode
                finally:
                    aut.reset_loan(item["loan_id"])
                if rc == 0:
                    break
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
