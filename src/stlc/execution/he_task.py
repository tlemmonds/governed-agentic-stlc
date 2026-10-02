"""HyperExecute task dispatcher (``testRunnerCommand``). One selection line = one task:

api <SC-ID>              one underwriting scenario over HTTP
api servicing            every servicing scenario, in order (they share seed loan L2001)
ui <SC-ID> <browser>     Kane's export for one UI scenario on one browser engine
"""

from __future__ import annotations

import json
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
    print(f"unknown task {parts!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
