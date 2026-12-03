"""Copy only source-hashed quote inputs into a fresh candidate-audit cache."""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from verify_artifact_manifest import normalized_relative_path, sha256_file

logger = logging.getLogger("candidate_clock_cache")


def materialize(manifest: Path, roots: list[Path], destination: Path) -> dict:
    if len(roots) != 2 or any(not root.is_dir() for root in roots):
        raise ValueError("two existing source cache roots are required in recorded order")
    if destination.exists():
        raise FileExistsError(f"refusing to overwrite an existing cache snapshot: {destination}")
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    records = payload["quote_caches"]
    if not isinstance(records, list) or not records:
        raise ValueError("candidate input manifest has no recorded quote caches")
    destination.mkdir(parents=True)
    report_path = destination / "CACHE_SNAPSHOT_MANIFEST.json"
    report_path.write_text(json.dumps({"run_status": "in_progress", "verified": False}) + "\n",
                           encoding="utf-8")
    seen = set()
    copied = []
    for index, record in enumerate(records, 1):
        role = record["root_role"]
        if type(role) is not int or role not in (0, 1):
            raise ValueError("invalid recorded cache-root role")
        relative = normalized_relative_path(record["path"])
        if relative.parts[:3] not in (
            ("analysis", "data", "price_history"), ("analysis", "data", "market_trades"),
        ):
            raise ValueError("recorded cache path is outside the quote-cache directories")
        identity = role, relative.as_posix()
        if identity in seen:
            raise ValueError("duplicate recorded cache path")
        seen.add(identity)
        source = roots[role].joinpath(*relative.parts)
        if source.is_symlink() or not source.resolve().is_relative_to(roots[role].resolve()):
            raise ValueError("quote source escapes its declared root")
        if not source.is_file():
            raise FileNotFoundError(source)
        if source.stat().st_size != record["bytes"] or sha256_file(source) != record["sha256"]:
            raise ValueError(f"recorded quote-source bytes changed: {relative}")
        target = destination / f"root{role}" / Path(*relative.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        if sha256_file(target) != record["sha256"]:
            raise ValueError(f"copied quote-source bytes differ: {relative}")
        copied.append({
            "path": target.relative_to(destination).as_posix(),
            "bytes": target.stat().st_size, "sha256": record["sha256"],
        })
        if index % 1000 == 0 or index == len(records):
            logger.info("Materialized recorded quote inputs=%d/%d", index, len(records))
    for role in (0, 1):
        (destination / f"root{role}").mkdir(exist_ok=True)
    report = {
        "schema_version": 1, "run_status": "complete", "verified": True,
        "scope": "Only recorded cache objects are copied. Unrecorded later cache files remain absent.",
        "producer_sha256": sha256_file(Path(__file__)),
        "source_manifest_sha256": sha256_file(manifest),
        "artifacts": copied, "artifact_count": len(copied),
    }
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--cache-root", type=Path, action="append", required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    args = parser.parse_args()
    args.log.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(args.log, encoding="utf-8")],
    )
    result = materialize(args.manifest.resolve(), [root.resolve() for root in args.cache_root],
                         args.destination.resolve())
    logger.info("Frozen cache snapshot verified: artifacts=%d", result["artifact_count"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
