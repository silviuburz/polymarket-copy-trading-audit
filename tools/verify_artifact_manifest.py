"""Verify relative artifact paths, byte counts, and SHA-256 hashes."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
from pathlib import Path, PurePosixPath


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalized_relative_path(value: object) -> PurePosixPath:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"artifact path must be a nonempty string: {value!r}")
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"artifact path must stay below the root: {value!r}")
    return path


def verify_manifest(manifest_path: Path, root: Path) -> dict:
    manifest_path = manifest_path.resolve()
    root = root.resolve()
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    rows = payload.get("artifacts")
    if not isinstance(rows, list) or not rows:
        raise ValueError("manifest artifacts must be a nonempty list")
    seen: set[str] = set()
    verified_bytes = 0
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("every artifact row must be an object")
        relative = normalized_relative_path(row.get("path"))
        key = relative.as_posix().lower()
        if key in seen:
            raise ValueError(f"duplicate artifact path: {relative.as_posix()}")
        seen.add(key)
        path = root.joinpath(*relative.parts)
        if not path.is_file():
            raise FileNotFoundError(f"missing artifact: {relative.as_posix()}")
        expected_bytes = row.get("bytes")
        if not isinstance(expected_bytes, int) or expected_bytes < 0:
            raise ValueError(f"invalid byte count for {relative.as_posix()}")
        actual_bytes = path.stat().st_size
        if actual_bytes != expected_bytes:
            raise ValueError(
                f"byte-count mismatch for {relative.as_posix()}: "
                f"{actual_bytes} != {expected_bytes}"
            )
        expected_hash = row.get("sha256")
        if not isinstance(expected_hash, str) or len(expected_hash) != 64:
            raise ValueError(f"invalid SHA-256 for {relative.as_posix()}")
        actual_hash = sha256_file(path)
        if actual_hash.lower() != expected_hash.lower():
            raise ValueError(f"SHA-256 mismatch for {relative.as_posix()}")
        verified_bytes += actual_bytes
    return {
        "manifest": manifest_path.name,
        "root": root.as_posix(),
        "verified_artifacts": len(rows),
        "verified_bytes": verified_bytes,
        "all_verified": True,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--log", type=Path)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if args.log:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(args.log, mode="w", encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)sZ %(levelname)s %(message)s",
        handlers=handlers,
        force=True,
    )
    logging.Formatter.converter = __import__("time").gmtime
    result = verify_manifest(args.manifest, args.root)
    logging.info(
        "Verified artifacts=%d bytes=%d",
        result["verified_artifacts"],
        result["verified_bytes"],
    )
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()