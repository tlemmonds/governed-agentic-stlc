"""Fetch the BRD and manage versioned local snapshots under ``fixtures/brd/``.

The pipeline always ingests from a snapshot, never from the live page, so every run is
reproducible and its input is identified by version and sha256 (recorded in the audit log).

``fixtures/brd/snapshot.json`` is the manifest::

    {"current": "v1.0",
     "versions": {"v1.0": {"file", "sha256", "source", "fetched_at", "brd_version",
                           "derived_from": null},
                  "pre_correction": {..., "derived_from": "v1.0", "derivation": "..."},
                  "ever-30": {..., "derived_from": "v1.0", "derivation": "..."}}}

``snapshot()`` adds a version (label defaults to ``v<BRD version>``), makes it current, and
re-derives ``pre_correction`` from it so the demo variant differs from current only in NEG-38.
``ever-30`` (proposed rules, D32) is re-derived the same way while the BRD still has the wording
it changes; after that the earlier derivation stays as it was.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import BaseModel

from stlc.config import REPO_ROOT

BRD_URL = "https://everdemo.onrender.com/brd.html"
SNAPSHOT_DIR = REPO_ROOT / "fixtures" / "brd"
MANIFEST = "snapshot.json"
PRE_CORRECTION = "pre_correction"
EVER_30 = "ever-30"

# NEG-38 as it read before the 2026-08-26 amendment (BRD §12c quotes the original wording).
_NEG38_ORIGINAL = (
    "Interest rounding on an odd balance (e.g. $9,499.99 → interest $142.4149 → $142.41) → "
    "Half-up to the cent matches API firstPayment.interest"
)
_DERIVATION = (
    "make_pre_correction(<derived_from>): NEG-38 restored to the original $142.41 wording "
    "and the §12c correction section removed"
)

# Story EVER-30, proposed (D32): (requirement, wording in the BRD, wording under the story).
_EVER_30_CHANGES = [
    (
        "FR-S6",
        "minimum $10; maximum such that",
        "whole dollars only; minimum $25; one cash advance per loan per calendar day; "
        "maximum such that",
    ),
    (
        "FR-S6",
        "the ceiling previously applied to the requested amount.</em>",
        "the ceiling previously applied to the requested amount. Whole dollars, the $25 minimum "
        "and the daily limit are proposed by EVER-30.</em>",
    ),
    (
        "AC-03",
        "An amount below $10, or whose draw (amount + 10% fee) exceeds available credit, is "
        "rejected",
        "An amount with cents, below $25, or whose draw (amount + 10% fee) exceeds available "
        "credit, or a second advance on the loan on the same calendar day, is rejected",
    ),
    ("NEG-27", "available credit + $0.01", "available credit + $1"),
    ("NEG-28", "Any amount ≥ $10 rejected", "Any amount ≥ $25 rejected"),
    (
        "NEG-30",
        "Fee rounding: advance $10.05 → fee $1.005 → $1.01 half-up; draw $11.06 (§8 rounding rule)",
        "Amount with cents: advance $25.50 → Rejected; balance unchanged (whole dollars only, so "
        "the fee is always a whole number of cents)",
    ),
    (
        "NEG-26",
        "Requested $2,272.73 is accepted (fee rounded to cents first: draw exactly $2,500.00, "
        "balance $12,000.00 = credit limit) and $2,272.74 is rejected (draw $2,500.01)",
        "Requested $2,272 is accepted (fee $227.20, draw $2,499.20, balance $11,999.20) and "
        "$2,273 is rejected (draw $2,500.30)",
    ),
]
_EVER_30_CALLOUT = ("The minimum ($10) is unchanged.", "EVER-30 proposes a $25 minimum.")
_EVER_30_DERIVATION = (
    "make_ever_30(<derived_from>): PROPOSED rules of story EVER-30 (whole dollars, $25 minimum, "
    "one advance per day) in FR-S6, AC-03, NEG-26, NEG-27, NEG-28 and NEG-30; hand-authored, "
    "owner approved 2026-12-16"
)


class SnapshotEntry(BaseModel):
    file: str
    sha256: str
    source: str
    fetched_at: str
    brd_version: str
    derived_from: str | None = None
    derivation: str | None = None


class Manifest(BaseModel):
    current: str
    versions: dict[str, SnapshotEntry]


def sha256_text(text: str) -> str:
    """Hex sha256 of UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def brd_version(html: str) -> str:
    """The BRD's self-declared version (``Version <b>1.0</b>`` in the header)."""
    m = re.search(r"Version\s*<b>\s*([\w.\-]+)\s*</b>", html) or re.search(r"BRD v([\d.]+)", html)
    return m.group(1) if m else "unknown"


def fetch_brd(url: str = BRD_URL, timeout: float = 90.0) -> str:
    """Fetch the BRD HTML (the Render instance may cold-start, hence the long timeout)."""
    resp = httpx.get(url, timeout=timeout, follow_redirects=True)
    resp.raise_for_status()
    return resp.text.replace("\r\n", "\n")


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


def make_ever_30(html: str) -> str:
    """Derive the BRD as story EVER-30 proposes it. Only the listed wording changes."""

    def swap(text: str, old: str, new: str, where: str) -> str:
        if text.count(old) != 1:
            raise ValueError(f"{where}: {old!r} not found exactly once in BRD html")
        return text.replace(old, new)

    for rid, old, new in _EVER_30_CHANGES:
        entry = re.search(rf"<dt>{rid}</dt><dd>.*?</dd>", html, re.S)
        if not entry:
            raise ValueError(f"{rid} not found in BRD html")
        html = html[: entry.start()] + swap(entry[0], old, new, rid) + html[entry.end() :]
    return swap(html, *_EVER_30_CALLOUT, "amendment callout")


def load_manifest(directory: Path = SNAPSHOT_DIR) -> Manifest:
    """Read the snapshot manifest."""
    return Manifest.model_validate_json((directory / MANIFEST).read_text(encoding="utf-8"))


def _write(directory: Path, name: str, text: str) -> None:
    (directory / name).write_text(text, encoding="utf-8", newline="\n")


def derive(
    manifest: Manifest,
    directory: Path,
    name: str,
    variant: str,
    derivation: str,
    derived_from: str,
    now: str,
) -> None:
    """Write a derived variant and its manifest entry."""
    manifest.versions[name] = SnapshotEntry(
        file=f"brd_{name}.html",
        sha256=sha256_text(variant),
        source=f"derived:{derived_from}",
        fetched_at=now,
        brd_version=manifest.versions[derived_from].brd_version,
        derived_from=derived_from,
        derivation=derivation.replace("<derived_from>", derived_from),
    )
    _write(directory, f"brd_{name}.html", variant)


def snapshot(
    source: str = BRD_URL,
    label: str | None = None,
    directory: Path = SNAPSHOT_DIR,
) -> SnapshotEntry:
    """Snapshot the BRD from a URL or a local file path and make it the current version.

    Refuses to overwrite an existing label whose content differs (versions are immutable).
    """
    if re.match(r"https?://", source):
        html = fetch_brd(source)
    else:
        html = Path(source).read_text(encoding="utf-8").replace("\r\n", "\n")
    directory.mkdir(parents=True, exist_ok=True)
    try:
        manifest = load_manifest(directory)
    except FileNotFoundError:
        manifest = Manifest(current="", versions={})

    label = label or f"v{brd_version(html)}"
    if label in (PRE_CORRECTION, EVER_30):
        raise ValueError(f"{label!r} is derived, not snapshotted")
    digest = sha256_text(html)
    existing = manifest.versions.get(label)
    if existing and existing.sha256 != digest:
        raise ValueError(
            f"snapshot {label} already exists with a different hash; "
            "bump the BRD version or pass a new --label"
        )
    now = datetime.now(UTC).isoformat(timespec="seconds")
    entry = existing or SnapshotEntry(
        file=f"brd_{label}.html",
        sha256=digest,
        source=source if re.match(r"https?://", source) else f"file:{Path(source).name}",
        fetched_at=now,
        brd_version=brd_version(html),
    )
    _write(directory, entry.file, html)
    manifest.versions[label] = entry

    derive(manifest, directory, PRE_CORRECTION, make_pre_correction(html), _DERIVATION, label, now)
    with contextlib.suppress(ValueError):  # the BRD moved on: keep the earlier derivation
        derive(manifest, directory, EVER_30, make_ever_30(html), _EVER_30_DERIVATION, label, now)
    manifest.current = label
    _write(directory, MANIFEST, manifest.model_dump_json(indent=2) + "\n")
    return entry


def resolve_version(spec_version: str = "current", directory: Path = SNAPSHOT_DIR) -> str:
    """Map ``current`` to the manifest's current label; validate any other label."""
    manifest = load_manifest(directory)
    label = manifest.current if spec_version == "current" else spec_version
    if label not in manifest.versions:
        raise ValueError(f"unknown spec version {spec_version!r}; have {sorted(manifest.versions)}")
    return label


def load_snapshot(spec_version: str = "current", directory: Path = SNAPSHOT_DIR) -> str:
    """Read a cached BRD snapshot by spec version label (or ``current``)."""
    manifest = load_manifest(directory)
    entry = manifest.versions[resolve_version(spec_version, directory)]
    html = (directory / entry.file).read_text(encoding="utf-8")
    if sha256_text(html) != entry.sha256:
        raise ValueError(f"snapshot {entry.file} does not match its recorded sha256")
    return html
