from __future__ import annotations

import hashlib
import json

import pytest

from tools.materialize_candidate_clock_cache import materialize


def inputs(tmp_path):
    roots = [tmp_path / "original0", tmp_path / "original1"]
    for root in roots:
        (root / "analysis/data/price_history").mkdir(parents=True)
    data = b'[{"t":123,"p":0.5}]'
    path = roots[0] / "analysis/data/price_history/recorded.json"
    path.write_bytes(data)
    manifest = tmp_path / "inputs.json"
    manifest.write_text(json.dumps({"quote_caches": [{
        "root_role": 0, "path": "analysis/data/price_history/recorded.json",
        "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
    }]}), encoding="utf-8")
    return roots, manifest


def test_later_cache_files_do_not_change_the_frozen_snapshot(tmp_path):
    roots, manifest = inputs(tmp_path)
    (roots[0] / "analysis/data/price_history/later.json").write_text("[]", encoding="utf-8")
    destination = tmp_path / "snapshot"
    report = materialize(manifest, roots, destination)
    assert report["verified"]
    assert report["artifact_count"] == 1
    assert (destination / "root0/analysis/data/price_history/recorded.json").is_file()
    assert not (destination / "root0/analysis/data/price_history/later.json").exists()


def test_changed_recorded_source_is_an_explicit_failure(tmp_path):
    roots, manifest = inputs(tmp_path)
    (roots[0] / "analysis/data/price_history/recorded.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="bytes changed"):
        materialize(manifest, roots, tmp_path / "snapshot")


def test_existing_snapshot_cannot_be_overwritten(tmp_path):
    roots, manifest = inputs(tmp_path)
    destination = tmp_path / "snapshot"
    destination.mkdir()
    with pytest.raises(FileExistsError, match="overwrite"):
        materialize(manifest, roots, destination)


def test_recorded_path_cannot_traverse_outside_the_source_root(tmp_path):
    roots, manifest = inputs(tmp_path)
    payload = json.loads(manifest.read_text())
    payload["quote_caches"][0]["path"] = "../private.json"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="stay below"):
        materialize(manifest, roots, tmp_path / "snapshot")
