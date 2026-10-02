"""Fetch the BRD and manage local snapshots under ``fixtures/brd/``.

The pipeline always ingests from a snapshot, never from the live page, so a run is
reproducible and its input is hash-identified in the audit log. ``snapshot`` refreshes it.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import httpx

from stlc.config import REPO_ROOT

BRD_URL = "https://everdemo.onrender.com/brd.html"
SNAPSHOT_DIR = REPO_ROOT / "fixtures" / "brd"
SPEC_VERSIONS = {
    "v1.0": "brd_v1.0.html",
    "pre_correction": "brd_pre_correction.html",
}

# NEG-38 as it read before the 2026-08-26 amendment (BRD §12c quotes the original wording).
_NEG38_ORIGINAL = (
    "Interest rounding on an odd balance (e.g. $9,499.99 → interest $142.4149 → $142.41) → "
    "Half-up to the cent matches API firstPayment.interest"
)


def sha256_text(text: str) -> str:
    """Hex sha256 of UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fetch_brd(url: str = BRD_URL, timeout: float = 90.0) -> str:
    """Fetch the BRD HTML (the Render instance may cold-start, hence the long timeout)."""
    resp = httpx.get(url, timeout=timeout, follow_redirects=True)
    resp.raise_for_status()
    return resp.text.replace("\r\n", "\n")


def snapshot(url: str = BRD_URL, dest: Path = SNAPSHOT_DIR) -> Path:
    """Fetch the live BRD, write the v1.0 snapshot and the derived pre-correction variant."""
    html = fetch_brd(url)
    dest.mkdir(parents=True, exist_ok=True)
    main = dest / SPEC_VERSIONS["v1.0"]
    main.write_text(html, encoding="utf-8", newline="\n")
    variant = make_pre_correction(html)
    (dest / SPEC_VERSIONS["pre_correction"]).write_text(variant, encoding="utf-8", newline="\n")
    meta = {
        "source_url": url,
        "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "sha256": {
            "v1.0": sha256_text(html),
            "pre_correction": sha256_text(variant),
        },
        "pre_correction_derivation": "make_pre_correction(v1.0): NEG-38 restored to the "
        "original $142.41 wording and the §12c correction section removed",
    }
    (dest / "snapshot.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return main


def make_pre_correction(html: str) -> str:
    """Derive the pre-amendment BRD: NEG-38 states $142.41 and §12c does not exist yet."""
    neg38 = re.compile(r"(<dt>NEG-38</dt><dd>)(.*?)(</dd>)", re.S)
    if not neg38.search(html):
        raise ValueError("NEG-38 not found in BRD html")
    out = neg38.sub(lambda m: m.group(1) + _NEG38_ORIGINAL + m.group(3), html, count=1)
    out, n = re.subn(r'\s*<section id="neg38-correction">.*?</section>', "", out, flags=re.S)
    if n != 1:
        raise ValueError("§12c neg38-correction section not found exactly once")
    return out


def load_snapshot(spec_version: str = "v1.0", directory: Path = SNAPSHOT_DIR) -> str:
    """Read a cached BRD snapshot by spec version."""
    try:
        name = SPEC_VERSIONS[spec_version]
    except KeyError:
        raise ValueError(
            f"unknown spec version {spec_version!r}; use {list(SPEC_VERSIONS)}"
        ) from None
    return (directory / name).read_text(encoding="utf-8")
