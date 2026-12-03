from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parent))

from verify_artifact_manifest import verify_manifest  # noqa: E402


def _write_manifest(path: Path, rows: list[dict]) -> Path:
    path.write_text(json.dumps({"schema_version": 1, "artifacts": rows}))
    return path


def _row(path: str, data: bytes) -> dict:
    return {
        "path": path,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def test_verify_manifest_accepts_matching_artifacts(tmp_path: Path):
    artifact = tmp_path / "data" / "result.json"
    artifact.parent.mkdir()
    data = b'{"result": 1}\n'
    artifact.write_bytes(data)
    manifest = _write_manifest(tmp_path / "manifest.json", [_row("data/result.json", data)])

    result = verify_manifest(manifest, tmp_path)

    assert result["verified_artifacts"] == 1
    assert result["verified_bytes"] == len(data)
    assert result["all_verified"] is True


def test_verify_manifest_rejects_missing_artifact(tmp_path: Path):
    manifest = _write_manifest(tmp_path / "manifest.json", [_row("missing.json", b"x")])

    with pytest.raises(FileNotFoundError, match="missing artifact"):
        verify_manifest(manifest, tmp_path)


def test_verify_manifest_rejects_hash_mismatch(tmp_path: Path):
    artifact = tmp_path / "result.json"
    artifact.write_bytes(b"actual")
    manifest = _write_manifest(tmp_path / "manifest.json", [_row("result.json", b"expected")])

    with pytest.raises(ValueError, match="byte-count mismatch|SHA-256 mismatch"):
        verify_manifest(manifest, tmp_path)


@pytest.mark.parametrize("path", ["../outside.json", "/absolute.json"])
def test_verify_manifest_rejects_unsafe_paths(tmp_path: Path, path: str):
    manifest = _write_manifest(tmp_path / "manifest.json", [_row(path, b"x")])

    with pytest.raises(ValueError, match="below the root"):
        verify_manifest(manifest, tmp_path)


def test_verify_manifest_rejects_duplicate_paths(tmp_path: Path):
    artifact = tmp_path / "result.json"
    artifact.write_bytes(b"x")
    row = _row("result.json", b"x")
    manifest = _write_manifest(tmp_path / "manifest.json", [row, row])

    with pytest.raises(ValueError, match="duplicate artifact"):
        verify_manifest(manifest, tmp_path)