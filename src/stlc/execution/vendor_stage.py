"""Stage the vendored base-repo scripts into a per-run working directory and apply patches.

The vendored tree stays byte-identical to the pinned upstream commit; tracked patches
(``vendor/patches/*.patch``, listed in PROVENANCE.md) are applied to the COPY. The base
repo's scripts use cwd-relative paths and module-level env reads, so every run gets its own
isolated workdir.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from stlc.config import REPO_ROOT

VENDOR_DIR = REPO_ROOT / "vendor" / "agentic_stlc"
PATCH_DIR = REPO_ROOT / "vendor" / "patches"


def stage_vendor(dest: Path) -> Path:
    """Copy the vendored tree to ``dest`` and apply every patch in order. Returns ``dest``."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(VENDOR_DIR, dest)
    for patch in sorted(PATCH_DIR.glob("*.patch")):
        result = subprocess.run(
            ["git", "apply", "-p1", "--whitespace=nowarn", str(patch)],
            cwd=dest,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"vendor patch {patch.name} failed to apply: {result.stderr.strip()}"
            )
    (dest / "reports").mkdir(exist_ok=True)
    return dest
