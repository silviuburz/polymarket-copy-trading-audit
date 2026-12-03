"""Rebuild the extended D1 baselines offline with empty case and quote lookups."""
from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.methods_expansion_common import (
    atomic_json, read_json, require_disk, setup_logging, sha256_file, utc_now,
)
from analysis.studies.d1_rebuild.methods_expansion_finish import run_logged

logger = logging.getLogger("methods_offline_replay")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    args = parser.parse_args()
    workspace, scratch = args.workspace.resolve(), args.scratch.resolve()
    if not workspace.is_dir() or not scratch.is_relative_to(workspace) or scratch.exists():
        raise ValueError("scratch must be a new directory inside the existing expansion workspace")
    setup_logging(workspace / "offline_baseline_replay.log")
    try:
        require_disk(workspace, minimum_free_gb=20)
        names = (
            "METHODS_EXPANSION_SPEC_20261112.json", "STRICT_CLOCK_RECONCILIATION.json",
            "ENTITY_EXCLUSIONS.json", "BUILD_ECONOMICS.json", "BUILD_CONDITIONS.json",
            "BUILD_APPEND.json", "MIGRATION_DATA_QUALITY.json",
        )
        inputs = [
            *(workspace / name for name in names),
            workspace / "derived/oos_event_store_150d_v1.sqlite",
            workspace / "derived/prospective_150d_economics.sqlite",
            args.root / "analysis/metrics_v2/oos_condition_map_sqlite_60d/complete_wallets_ledger.json.gz",
        ]
        before = {str(path): sha256_file(path) for path in inputs}
        scratch.mkdir()
        for name in names:
            (scratch / name).symlink_to(workspace / name)
        (scratch / "derived").symlink_to(workspace / "derived", target_is_directory=True)
        cache = scratch / "new_quote_cache/prospective150"
        cache.mkdir(parents=True)
        for name in ("price_history", "market_trades"):
            (cache / name).symlink_to(workspace / "new_quote_cache/prospective150" / name,
                                     target_is_directory=True)
        runner = Path(__file__).with_name("methods_expansion_runner.py")
        command = [
            sys.executable, "-u", str(runner), "--root", str(args.root),
            "--workspace", str(scratch), "--arm", "prospective150",
            "--deliverables", "D1", "--output", str(scratch / "summaries"), "--offline",
        ]
        run_logged(command, cwd=ROOT)
        reports, evidence = [], {}
        for arm in ("prospective120", "prospective150"):
            name = f"reports/D1_{arm}.json"
            expected, actual = workspace / name, scratch / name
            expected_hash, actual_hash = sha256_file(expected), sha256_file(actual)
            if expected_hash != actual_hash:
                raise ValueError(f"offline D1 report differs from the original: {arm}")
            reports.append({"arm": arm, "source_report": name, "sha256": actual_hash,
                            "byte_identical": True})
            document = read_json(actual)
            cases = [document["baseline"], *(row for row in document["windows"] if "case_id" in row)]
            for case in cases:
                path = scratch / "evidence/prospective150" / case["evidence_file"]
                if sha256_file(path) != case["evidence_sha256"]:
                    raise ValueError("offline replay evidence does not match the identical report")
                evidence[case["case_id"]] = case["evidence_sha256"]
        if before != {str(path): sha256_file(path) for path in inputs}:
            raise ValueError("offline replay mutated a linked source input")
        projection = scratch / "contexts/prospective150"
        if projection.is_symlink() or not projection.resolve().is_relative_to(scratch):
            raise ValueError("replay projection is not an owned temporary directory")
        shutil.rmtree(projection)
        manifest = scratch / "QUOTE_INPUTS_prospective150.json"
        atomic_json(workspace / "OFFLINE_BASELINE_REPLAY.json", {
            "status": "verified", "at": utc_now(), "producer_sha256": sha256_file(Path(__file__)),
            "runner_sha256": sha256_file(runner), "command": command,
            "input_sha256": before, "reports": reports, "evidence_sha256": evidence,
            "quote_input_manifest": str(manifest.relative_to(workspace)),
            "quote_input_manifest_sha256": sha256_file(manifest),
            "temporary_projection_removed_after_success": True,
            "scope": "Empty projection, case-evidence and quote-lookup databases. Existing response files are read through links; live queries are disabled. Both extended D1 arm reports and all their case evidence reproduce byte for byte.",
        })
        logger.info("Offline baseline replay passed reports=%d cases=%d; temporary projection removed",
                    len(reports), len(evidence))
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError):
        logger.exception("Offline baseline replay failed; diagnostic scratch files are retained")
        raise


if __name__ == "__main__":
    main()
