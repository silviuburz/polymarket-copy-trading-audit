"""Finish the fixed expansion stages on the VM with explicit prerequisite checks."""
from __future__ import annotations

import argparse
import logging
import os
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.methods_expansion_common import (
    atomic_json, read_json, setup_logging, sha256_file, utc_now,
)
from analysis.studies.d1_rebuild.methods_expansion_corpus import ready_capture

logger = logging.getLogger("methods_finish")
PREFIX = "copy-methods-"
TESTS = (
    "analysis/clients/tests/test_data_api_v2.py", "analysis/clients/tests/test_price_history_v2.py",
    "analysis/studies/d1_rebuild/test_methods_expansion_build.py",
    "analysis/studies/d1_rebuild/test_methods_expansion_churn.py",
    "analysis/studies/d1_rebuild/test_methods_expansion_simulator.py",
    "analysis/studies/d1_rebuild/test_verify_methods_expansion_20261112.py",
)


def wait_unit(unit, completion=None):
    while True:
        result = subprocess.run(
            ["systemctl", "--user", "show", unit, "--property=ActiveState",
             "--property=ExecMainStatus", "--property=LoadState"], check=True, text=True, capture_output=True)
        values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if values["LoadState"] == "not-found":
            if completion is not None and completion.is_file():
                logger.info("Transient unit unloaded; checking its completed output at final verification: %s", completion)
                return
            raise RuntimeError(f"required execution unit is missing: {unit}")
        if values["ActiveState"] == "failed" or values["ExecMainStatus"] != "0":
            raise RuntimeError(f"required execution failed: {unit}: {values}")
        if values["ActiveState"] == "inactive":
            logger.info("Prerequisite complete unit=%s", unit)
            return
        logger.info("Waiting for prerequisite unit=%s state=%s", unit, values["ActiveState"])
        time.sleep(60)


def run_logged(command, cwd=None):
    logger.info("Executing command=%s", subprocess.list2cmdline(command))
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=cwd) as process:
        for line in process.stdout:
            logger.info("%s", line.rstrip())
        code = process.wait()
    if code:
        raise subprocess.CalledProcessError(code, command)


def child_unit(name, source, python, script, arguments, memory="2500M"):
    run_logged([
        "systemd-run", "--user", "--wait", "--pipe", f"--unit={PREFIX}{name}-20261112-{os.getpid()}",
        f"--property=WorkingDirectory={source}", f"--property=MemoryMax={memory}",
        "--property=CPUQuota=100%", str(python), "-u", f"analysis/studies/d1_rebuild/{script}",
        *arguments,
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--archive-root", type=Path, required=True)
    args = parser.parse_args()
    setup_logging(args.workspace / "finish_controller.log")
    python, source = Path(sys.executable), args.workspace / "source"
    base = ["--root", str(args.root), "--workspace", str(args.workspace)]
    verify = [*base, "--output", str(args.output), "--archive-root", str(args.archive_root)]
    try:
        capture = ready_capture(args.workspace)
        logger.info("Capture ready: users=%d requested addresses=%d; protocol exclusions are explicit",
                    capture["completed_wallets"], capture["requested_wallets"])
        child_unit("migration-audit", source, python, "verify_methods_expansion_20261112.py",
                   [*verify, "--stage", "migration"])
        wait_unit(PREFIX + "log-index-20261112", args.workspace / "BUILD_LOG-INDEX.json")
        builder = source / "analysis/studies/d1_rebuild/methods_expansion_build.py"
        digest = sha256_file(builder)
        blob = args.workspace / "executed_source_snapshots" / f"{digest}.py"
        if not blob.exists():
            shutil.copyfile(builder, blob)
        shutil.copyfile(args.workspace / "validation_source/analysis/studies/d1_rebuild/methods_expansion_build.py", builder)
        child_unit("legacy-map-repair", source, python, "methods_expansion_reconcile.py",
                   [*base, "--apply-condition-map"])
        child_unit("condition-final", source, python, "methods_expansion_build.py",
                   [*base, "--stage", "conditions"])
        child_unit("append-final", source, python, "methods_expansion_build.py",
                   [*base, "--stage", "append"], memory="3500M")
        child_unit("prefix-verification", source, python, "verify_methods_expansion_20261112.py",
                   [*verify, "--stage", "prefix"])
        child_unit("prospective150-strict", source, python, "methods_expansion_runner.py",
                   [*base, "--arm", "prospective150", "--output", str(args.output)], memory="3500M")
        wait_unit(PREFIX + "historical-strict-20261112", args.workspace / "QUOTE_INPUTS_historical.json")
        wait_unit(PREFIX + "prospective60-strict-20261112", args.workspace / "QUOTE_INPUTS_prospective60.json")
        wait_unit(PREFIX + "economics-replay-20261112", args.workspace / "economics_replay/BUILD_ECONOMICS.json")
        child_unit("offline-baseline-replay", source, python, "methods_expansion_replay.py",
                   [*base, "--scratch", str(args.workspace / f"offline_baseline_replay_{os.getpid()}")],
                   memory="3500M")
        validation = args.workspace / "validation_source"
        junit = args.workspace / "pytest_methods_expansion.xml"
        run_logged([str(python), "-m", "pytest", "-q", *TESTS,
                    f"--junitxml={junit}"], cwd=validation)
        tree = ET.parse(junit).getroot()
        suites = list(tree) if tree.tag == "testsuites" else [tree]
        results = {key: sum(int(row.attrib[key]) for row in suites)
                   for key in ("tests", "failures", "errors", "skipped")}
        results["junit_sha256"] = sha256_file(junit)
        atomic_json(args.workspace / "TEST_RESULTS_VM.json", results)
        child_unit("verification-final", source, python, "verify_methods_expansion_20261112.py", verify)
        atomic_json(args.workspace / "PIPELINE_COMPLETION.json", {
            "status": "verified", "at": utc_now(), "producer_sha256": sha256_file(Path(__file__)),
            "verification_sha256": sha256_file(args.output / "VERIFICATION_SUMMARY.json"),
        })
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
        logger.exception("Expansion controller stopped; completed checkpoints are preserved")
        atomic_json(args.workspace / "PIPELINE_FAILURE.json", {
            "status": "failed", "error": f"{type(error).__name__}: {error}", "at": utc_now(),
            "producer_sha256": sha256_file(Path(__file__)),
        })
        raise


if __name__ == "__main__":
    main()
