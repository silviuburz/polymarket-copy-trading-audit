"""Freeze baseline hashes and safely remove only explicitly authorized failed captures."""
from __future__ import annotations

import argparse
import logging
import shutil
from pathlib import Path

from methods_expansion_common import (
    ROOT, RUN_ID, atomic_json, file_record, read_json, setup_logging, utc_now,
)

logger = logging.getLogger("methods_preflight")
FROZEN = (
    "analysis/data/oos_capture/locked_pool.json",
    "analysis/data/condition_resolution_map_v2.sqlite",
    "analysis/data/condition_resolution_map_v2.json.gz",
    "analysis/data/historical_event_store_v2.sqlite",
    "analysis/data/oos_event_store_60d_v1.sqlite",
    "analysis/data/random_event_store_v2.sqlite",
)


def freeze(root: Path, archive_root: Path, workspace: Path) -> dict:
    output = workspace / "FROZEN_INPUTS_BEFORE.json"
    if output.exists():
        raise FileExistsError("baseline hash snapshot already exists; preserve it")
    paths = [root / name for name in FROZEN]
    paths.extend(path for path in (root / "analysis/metrics_v2").rglob("*")
                 if path.is_file() and RUN_ID not in path.parts
                 and (path.name.endswith(".json") or path.name.endswith(".json.gz")))
    tape = root / "analysis/data/oos_trade_tape_v2/2026-05-23_to_2026-07-21"
    paths.extend(path for path in tape.rglob("*") if path.is_file())
    unique = sorted(set(paths))
    records = []
    for index, path in enumerate(unique, 1):
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"protected baseline input missing or linked: {path}")
        records.append(file_record(path, root))
        if index % 100 == 0 or index == len(unique):
            logger.info("Protected baseline hashes=%d/%d", index, len(unique))
    archives = []
    for index, path in enumerate(sorted(archive_root.glob("*.tar.xz")), 1):
        record = file_record(path, archive_root)
        manifest_path = path.with_suffix("").with_suffix(".manifest.json")
        manifest = read_json(manifest_path)
        if record["sha256"] != manifest["archive"]["sha256"] or record["bytes"] != manifest["archive"]["bytes"]:
            raise ValueError(f"daily archive hash mismatch: {path.name}")
        record["manifest"] = file_record(manifest_path, archive_root)
        archives.append(record)
        logger.info("Daily archive hash verified=%d file=%s", index, path.name)
    if len(archives) != 166:
        raise ValueError(f"expected 166 daily archives, found {len(archives)}")
    result = {"schema_version": 1, "created_at": utc_now(), "sources": records,
              "archives": archives, "scope": "Baseline sources and all pre-existing result JSONs before expansion."}
    atomic_json(output, result)
    return result


def cleanup_failed(root: Path, workspace: Path) -> dict:
    captures = (root / "analysis/data/oos_capture").resolve()
    checked = []
    for number in range(3, 13):
        path = captures / f"2026-11-{number:02}"
        if not path.is_dir() or path.is_symlink() or path.resolve().parent != captures:
            raise ValueError(f"unexpected failed-capture cleanup path: {path}")
        if not (path / "CAPTURE_INCOMPLETE.flag").is_file():
            raise ValueError(f"missing explicit incomplete marker: {path}")
        summary = read_json(path / "_capture_summary.json")
        positions = summary["positions"]
        if positions["success"] != 0 or positions.get("skipped", 0) != 0:
            raise ValueError(f"capture contains successful or reused positions: {path}")
        if any((path / "positions").iterdir()):
            raise ValueError(f"position directory is not empty: {path}")
        checked.append({"day": path.name, "files": [
            file_record(member, root) for member in sorted(path.rglob("*")) if member.is_file()
        ]})
    record = {"schema_version": 1, "checked_at": utc_now(), "authorized_paths": checked,
              "deleted": False, "scope": "Only ten empty flagged failed captures; locked_pool.json and valid archives excluded."}
    atomic_json(workspace / "FAILED_CAPTURE_CLEANUP.json", record)
    for number in range(3, 13):
        path = captures / f"2026-11-{number:02}"
        shutil.rmtree(path)
        logger.info("Deleted authorized empty failed capture=%s", path.name)
    record["deleted"] = True
    record["completed_at"] = utc_now()
    atomic_json(workspace / "FAILED_CAPTURE_CLEANUP.json", record)
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--archive-root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--cleanup-failed", action="store_true")
    args = parser.parse_args()
    args.workspace.mkdir(parents=True, exist_ok=True)
    setup_logging(args.workspace / "preflight.log")
    freeze(args.root.resolve(), args.archive_root.resolve(), args.workspace.resolve())
    if args.cleanup_failed:
        cleanup_failed(args.root.resolve(), args.workspace.resolve())


if __name__ == "__main__":
    main()
