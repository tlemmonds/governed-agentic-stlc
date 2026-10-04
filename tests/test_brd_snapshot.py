"""Versioned BRD snapshots (decision D5): new versions, immutability, derived variant, hashes."""

from __future__ import annotations

import shutil

import pytest

from stlc.brd.fetch import (
    SNAPSHOT_DIR,
    load_manifest,
    load_snapshot,
    make_pre_correction,
    resolve_version,
    snapshot,
)


@pytest.fixture
def snapdir(tmp_path):
    d = tmp_path / "brd"
    shutil.copytree(SNAPSHOT_DIR, d)
    return d


def _bumped(html: str) -> str:
    """A synthetic v1.0.2 of the current BRD (v1.0.1, which the AUT owner shipped)."""
    assert "Version <b>1.0.1</b>" in html
    return html.replace("Version <b>1.0.1</b>", "Version <b>1.0.2</b>")


def test_committed_manifest_is_consistent():
    manifest = load_manifest()
    assert manifest.current in manifest.versions
    pre = manifest.versions["pre_correction"]
    assert pre.derived_from == manifest.current
    assert make_pre_correction(load_snapshot(pre.derived_from)) == load_snapshot("pre_correction")


def test_new_version_becomes_current_and_rederives_variant(snapdir, tmp_path):
    src = tmp_path / "brd.html"
    src.write_text(_bumped(load_snapshot("v1.0.1", snapdir)), encoding="utf-8")
    entry = snapshot(str(src), directory=snapdir)

    assert entry.brd_version == "1.0.2" and entry.file == "brd_v1.0.2.html"
    manifest = load_manifest(snapdir)
    assert manifest.current == "v1.0.2"
    assert {"v1.0", "v1.0.1"} <= set(manifest.versions)  # old versions kept, not overwritten
    assert manifest.versions["pre_correction"].derived_from == "v1.0.2"
    assert resolve_version("current", snapdir) == "v1.0.2"
    variant = load_snapshot("pre_correction", snapdir)
    assert "draw (amount + 10% fee)" in variant and "$142.41" in variant


def test_versions_are_immutable(snapdir, tmp_path):
    src = tmp_path / "brd.html"
    src.write_text(load_snapshot("v1.0", snapdir).replace("Baseline", "Edited"), encoding="utf-8")
    with pytest.raises(ValueError, match="different hash"):
        snapshot(str(src), directory=snapdir)


def test_resnapshot_of_identical_content_is_idempotent(snapdir, tmp_path):
    src = tmp_path / "brd.html"
    src.write_text(load_snapshot("v1.0", snapdir), encoding="utf-8")
    before = load_manifest(snapdir).versions["v1.0"]
    assert snapshot(str(src), directory=snapdir) == before


def test_tampered_snapshot_is_detected(snapdir):
    path = snapdir / "brd_v1.0.html"
    path.write_text(path.read_text("utf-8") + "<!-- tampered -->", encoding="utf-8")
    with pytest.raises(ValueError, match="sha256"):
        load_snapshot("v1.0", snapdir)


def test_unknown_version_is_rejected():
    with pytest.raises(ValueError, match="unknown spec version"):
        resolve_version("v9.9")
