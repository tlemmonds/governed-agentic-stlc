"""Fetch the BRD and manage versioned local snapshots under ``fixtures/brd/``.

The pipeline always ingests from a snapshot, never from the live page, so every run is
reproducible and its input is identified by version and sha256 (recorded in the audit log).

``fixtures/brd/snapshot.json`` is the manifest::

    {"current": "v1.0",
     "versions": {"v1.0": {"file", "sha256", "source", "fetched_at", "brd_version",
                           "derived_from": null},
                  "pre_correction": {..., "derived_from": "v1.0", "derivation": "..."}}}

``snapshot()`` adds a version (label defaults to ``v<BRD version>``), makes it current, and
re-derives ``pre_correction`` from it so the demo variant differs from current only in NEG-38.
"""

from __future__ import annotations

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

# NEG-38 as it read before the 2026-08-26 amendment (BRD §12c quotes the original wording).
_NEG38_ORIGINAL = (
    "Interest rounding on an odd balance (e.g. $9,499.99 → interest $142.4149 → $142.41) → "
    "Half-up to the cent matches API firstPayment.interest"
)
_DERIVATION = (
    "make_pre_correction(<derived_from>): NEG-38 restored to the original $142.41 wording "
    "and the §12c correction section removed"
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


def load_manifest(directory: Path = SNAPSHOT_DIR) -> Manifest:
    """Read the snapshot manifest."""
    return Manifest.model_validate_json((directory / MANIFEST).read_text(encoding="utf-8"))


def _write(directory: Path, name: str, text: str) -> None:
    (directory / name).write_text(text, encoding="utf-8", newline="\n")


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
    if label == PRE_CORRECTION:
        raise ValueError(f"{PRE_CORRECTION!r} is derived, not snapshotted")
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

    variant = make_pre_correction(html)
    manifest.versions[PRE_CORRECTION] = SnapshotEntry(
        file=f"brd_{PRE_CORRECTION}.html",
        sha256=sha256_text(variant),
        source=f"derived:{label}",
        fetched_at=now,
        brd_version=entry.brd_version,
        derived_from=label,
        derivation=_DERIVATION.replace("<derived_from>", label),
    )
    _write(directory, f"brd_{PRE_CORRECTION}.html", variant)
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
