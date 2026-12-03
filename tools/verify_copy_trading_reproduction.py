"""Compare regenerated numeric leaves with frozen records without copying them.

Missing fields are coverage gaps, not passes. The numerical entry point uses
reference summaries only for post-calculation checks, never as estimator inputs.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys

from reproduce_copy_trading import read_json, sha256, write_json


def numeric_leaves(value, pointer=""):
    result = {}
    if isinstance(value, dict):
        for key, child in value.items():
            escaped = str(key).replace("~", "~0").replace("/", "~1")
            result.update(numeric_leaves(child, pointer + "/" + escaped))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            result.update(numeric_leaves(child, pointer + "/" + str(index)))
    elif type(value) in (float, int):
        result[pointer] = value
    return result


def compare(reference, regenerated):
    expected, actual = numeric_leaves(reference), numeric_leaves(regenerated)
    checks = []
    for pointer in sorted(expected.keys() & actual.keys()):
        left, right = expected[pointer], actual[pointer]
        # Six-place legacy summaries are compared at their serialization
        # precision; expansion calculations retain the stricter existing gate.
        tolerance = 1e-8
        if type(left) is float and left == round(left, 6):
            tolerance = 1.000001e-6
        passed = left == right if type(left) is int else (
            math.isfinite(right) and math.isclose(left, right, rel_tol=1e-10, abs_tol=tolerance))
        checks.append({"pointer": pointer, "reference": left, "recomputed": right,
                       "abs_tolerance": 0 if type(left) is int else tolerance, "passed": passed})
    return {
        "checks": checks,
        "missing_reference_numeric_fields": sorted(expected.keys() - actual.keys()),
        "additional_recomputed_numeric_fields": sorted(actual.keys() - expected.keys()),
    }


def verify(reference_metrics, out):
    metrics = out / "analysis/metrics_v2"
    records = []
    for path in sorted(metrics.rglob("*.json")):
        relative = path.relative_to(metrics)
        reference = reference_metrics / relative
        if not reference.is_file():
            records.append({"file": relative.as_posix(), "status": "no_frozen_reference",
                            "recomputed_sha256": sha256(path)})
            continue
        result = compare(read_json(reference), read_json(path))
        records.append({
            "file": relative.as_posix(), "status": "compared",
            "reference_sha256": sha256(reference), "recomputed_sha256": sha256(path), **result})
    failures = [
        {"file": record["file"], **check}
        for record in records for check in record.get("checks", []) if not check["passed"]]
    return {
        "schema_version": 1,
        "status": "numeric_mismatches" if failures else "verified_covered_fields_not_complete",
        "scope": "Only numeric leaves present in both outputs are compared. Missing reference fields and absent files are explicitly not reproduced.",
        "reproduction_report_sha256": sha256(out / "reproduction_report.json"),
        "verified_numeric_fields": sum(len(record.get("checks", [])) for record in records),
        "missing_numeric_fields_in_present_files": sum(
            len(record.get("missing_reference_numeric_fields", [])) for record in records),
        "frozen_json_files_not_regenerated": sorted(
            path.relative_to(reference_metrics).as_posix()
            for path in reference_metrics.rglob("*.json")
            if not (metrics / path.relative_to(reference_metrics)).is_file()),
        "n_failures": len(failures), "failures": failures, "files": records,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference-metrics", type=Path, required=True)
    parser.add_argument("--out-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    report = verify(args.reference_metrics.resolve(), args.out_root.resolve())
    write_json(args.out, report)
    print(json.dumps({key: report[key] for key in (
        "status", "verified_numeric_fields", "missing_numeric_fields_in_present_files", "n_failures")}))
    for failure in report["failures"][:20]:
        print(json.dumps(failure))
    return 1 if report["n_failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
