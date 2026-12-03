"""Reproduce numerical results and figures from frozen normalized facts."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import gzip
import hashlib
import importlib.metadata
import json
import logging
import math
import os
from pathlib import Path, PurePosixPath
import platform
import shutil
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "analysis/studies/d1_rebuild"))
CONTRACT_PATH = Path(__file__).with_name("copy_trading_reproduction_contract.json")
LOG = logging.getLogger("copy_trading_reproduction")
REFERENCE_METRICS = ROOT / "analysis/metrics_v2"
REFERENCE_FILES = {
    "protocol": ["policy_freeze_20260522.json", "study_input_metadata.json"],
    "accounting": ["wi213_leaderboard_transfer_audit_60d.json"],
    "primary": [
        "historical_condition_map_sqlite/complete_wallets_summary.json",
        "oos_condition_map_sqlite_60d/complete_wallets_summary.json",
        "reviewer_revision_audit_20260726.json", "leader_inference_audit_60d.json",
    ],
    "matched": [
        "condition_map_matched_pool_contrast_complete_random.json",
        "condition_map_matched_pool_contrast_all_random.json",
        "leader_price_floor_primary_20261119.json",
    ],
    "persistence": [
        "persistence_reanalysis_20261114/wi210_persistence_style_audit.json",
        "persistence_reanalysis_20261114/wi210_persistence_style_audit_min10.json",
        "persistence_reanalysis_20261114/wi210_persistence_style_audit_split_2025-04-01_min10.json",
        "persistence_reanalysis_20261114/wi210_persistence_style_audit_split_2025-10-01_min10.json",
    ],
    "synthetic": ["wi207_breakeven_prevalence_grid.json", "wi207_breakeven_prevalence_grid_audit.json"],
    "scoring": ["scoring_source_semantics_20261024.json"],
    "candidate": [
        "candidate_clock_20261025/candidate_clock_audit_20261025.json",
        "schema_baseline_20261024.json", "protocol_validation_20261024.json",
    ],
    "expansion": [
        "methods_expansion_20261114/d1_cumulative_checkpoints.json",
        "methods_expansion_20261112/d1_extended_oos_120d_150d_summary.json",
        "methods_expansion_20261112/d2_leader_identification_funnel.json",
        "methods_expansion_20261112/d3_bounded_horizon_first_m_trades.json",
        "methods_expansion_20261112/d4_execution_stage_grid.json",
        "methods_expansion_20261112/QUOTE_COVERAGE_DIAGNOSTICS.json",
        "leader_price_floor_cases_20261119.json",
    ],
    "churn": ["methods_expansion_20261112/d5_daily_leaderboard_churn_166d.json"],
}
if __name__ == "__main__":
    # Keep one exception type when adapters import this CLI as a module.
    sys.modules["reproduce_copy_trading"] = sys.modules[__name__]


class InputContractError(Exception):
    """Fatal bundle defect, deliberately not a simulated quote-request error."""


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def read_json(path):
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as handle:
        return json.load(handle, parse_constant=lambda value: invalid(f"nonfinite JSON value: {value}"))


def invalid(message):
    raise InputContractError(message)


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(value, indent=2, allow_nan=False) + "\n").encode()
    if path.name.endswith(".gz"):
        with path.open("wb") as raw:
            with gzip.GzipFile(fileobj=raw, filename="", mode="wb", mtime=0) as zipped:
                zipped.write(payload)
    else:
        path.write_bytes(payload)


def json_lines(path):
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            try:
                yield json.loads(line, parse_constant=lambda value: invalid(f"nonfinite JSON: {value}"))
            except (ValueError, TypeError) as error:
                invalid(f"{Path(path).name}:{number}: invalid JSON record: {error}")


def metric_ref(path, metrics):
    return "analysis/metrics_v2/" + Path(path).resolve().relative_to(metrics.resolve()).as_posix()


def source_pair(path, metrics):
    return metric_ref(path, metrics), sha256(path)


class Bundle:
    def __init__(self, root, *, contract_path=CONTRACT_PATH):
        self.root = Path(root).resolve()
        self.contract_path = Path(contract_path)
        self.contract = read_json(self.contract_path)
        manifest_path = self.root / self.contract["manifest"]
        if not manifest_path.is_file():
            invalid(f"required input manifest missing: {manifest_path}")
        self.manifest = read_json(manifest_path)
        if (self.manifest.get("schema_version") != 1
                or self.manifest.get("bundle_format") != self.contract["bundle_format"]):
            invalid("unsupported input manifest schema_version or bundle_format")
        if self.manifest.get("contract_sha256") != sha256(self.contract_path):
            invalid("bundle was prepared for a different reproduction contract")
        self.files = {}
        self.roles = {}
        for record in self.manifest.get("files", []):
            name = record.get("path")
            if not isinstance(name, str) or name in self.files:
                invalid("manifest contains a duplicate or invalid path")
            self.path(name)
            if (type(record.get("bytes")) is not int or record["bytes"] < 0
                    or not isinstance(record.get("sha256"), str) or len(record["sha256"]) != 64):
                invalid(f"manifest file record lacks size/SHA-256: {name}")
            self.files[name] = record
            if record.get("role"):
                role = record["role"]
                if role in self.roles:
                    invalid(f"duplicate input role: {role}")
                self.roles[role] = name
        if not self.files:
            invalid("manifest contains no files")
        self.manifest_sha256 = sha256(manifest_path)

    def path(self, name):
        if not isinstance(name, str) or "\\" in name:
            invalid(f"input path is not a portable relative path: {name!r}")
        relative = PurePosixPath(name)
        if (relative.is_absolute() or ".." in relative.parts or ":" in name
                or name in ("", ".")):
            invalid(f"input path escapes bundle: {name!r}")
        result = self.root.joinpath(*relative.parts)
        if result.is_symlink() or not result.resolve().is_relative_to(self.root):
            invalid(f"input symlink escapes/aliases the frozen bundle: {name}")
        return result

    def declared(self, name):
        if name not in self.files:
            invalid(f"input index refers to an unhashed/undeclared file: {name}")
        return self.path(name)

    def role(self, role):
        if role not in self.roles:
            invalid(f"required input role missing: {role}")
        return self.declared(self.roles[role])

    def validate(self, components):
        allowed = self.contract["components"]
        for component in components:
            if component not in allowed:
                invalid(f"unsupported component: {component}")
            if component not in self.manifest.get("available_components", []):
                invalid(f"bundle does not declare support for component: {component}")
            for role in allowed[component].get("required_roles", []):
                self.role(role)
        for name, record in self.files.items():
            path = self.path(name)
            if not path.is_file():
                invalid(f"required frozen input missing: {name}")
            if path.stat().st_size != record["bytes"]:
                invalid(f"input size differs from manifest: {name}")
            if sha256(path) != record["sha256"]:
                invalid(f"input SHA-256 differs from manifest: {name}")
        return self

    def unchanged(self):
        if sha256(self.root / self.contract["manifest"]) != self.manifest_sha256:
            invalid("input manifest changed during reproduction")
        for name, record in self.files.items():
            path = self.path(name)
            if path.stat().st_size != record["bytes"] or sha256(path) != record["sha256"]:
                invalid(f"frozen input changed during reproduction: {name}")


@contextmanager
def offline():
    original_connect, original_connection = socket.socket.connect, socket.create_connection

    def refused(*args, **kwargs):
        invalid("network access is forbidden during numerical reproduction")

    socket.socket.connect = refused
    socket.create_connection = refused
    try:
        yield
    finally:
        socket.socket.connect = original_connect
        socket.create_connection = original_connection


def dependency_order(components, contract):
    result = []

    def add(component):
        if component not in contract["components"]:
            invalid(f"unknown component: {component}")
        for dependency in contract["components"][component].get("dependencies", []):
            add(dependency)
        if component not in result:
            result.append(component)

    for component in components:
        add(component)
    return result


def registered_components():
    from copy_trading_repro_numeric import RUNNERS
    from copy_trading_repro_clocks import RUNNERS as CLOCKS, REFERENCE_FILES as CLOCK_REFERENCES
    from copy_trading_repro_audits import RUNNERS as AUDITS, REFERENCE_FILES as AUDIT_REFERENCES
    return (
        {**RUNNERS, **CLOCKS, **AUDITS},
        {**REFERENCE_FILES, **CLOCK_REFERENCES, "source_audits": AUDIT_REFERENCES},
    )


def verify_component_outputs(component, metrics, out, frozen_hashes, reference_files):
    """Oracles are used only after estimation, never to calculate a result."""
    from verify_copy_trading_reproduction import compare
    files, failures, count = [], [], 0
    for name in reference_files[component]:
        reference, regenerated = REFERENCE_METRICS / name, metrics / name
        if not regenerated.is_file():
            invalid(f"component {component} did not produce its declared output: {name}")
        if sha256(reference) != frozen_hashes[name]:
            invalid(f"frozen companion verification artifact changed during reproduction: {name}")
        result = compare(read_json(reference), read_json(regenerated))
        count += len(result["checks"])
        failures.extend({"file": name, **row} for row in result["checks"] if not row["passed"])
        files.append({
            "file": name, "reference_sha256": frozen_hashes[name],
            "recomputed_sha256": sha256(regenerated), **result})
    path = out / "verification" / (component + "_frozen_reference.json")
    write_json(path, {
        "scope": "Frozen companion summaries are verification oracles only. Missing fields are recorded coverage gaps, not passes.",
        "numeric_checks": count, "n_failures": len(failures), "failures": failures, "files": files})
    if failures:
        first = failures[0]
        invalid(f"frozen numerical reference mismatch in {component}: {len(failures)} fields; "
                f"first={first['file']}{first['pointer']}. No figures may be generated.")
    return {"numeric_reference_checks": count,
            "numeric_reference_report": path.relative_to(out).as_posix()}


def execute(bundle, out, *, components=None, allow_partial=False, minimum_free_gib=15,
            make_figures=True):
    out = Path(out).resolve()
    if (out == bundle.root or out.is_relative_to(bundle.root)
            or bundle.root.is_relative_to(out)):
        invalid("--out and --data-root must be disjoint")
    if out.exists():
        invalid(f"--out must be a new directory (no stale-output reuse): {out}")
    components = dependency_order(
        components or bundle.manifest.get("available_components", []), bundle.contract)
    if not components:
        invalid("no reproducible components requested")
    runners, reference_files = registered_components()
    bundle.validate(components)
    frozen_reference_hashes = {}
    for component in components:
        if component not in runners:
            invalid(f"component has no public implementation: {component}")
        for name in reference_files[component]:
            reference = REFERENCE_METRICS / name
            if not reference.is_file():
                invalid(f"required companion verification artifact missing: {name}")
            frozen_reference_hashes[name] = sha256(reference)
    blockers_by_name = {
        component: {"component": component, "reason": "Required component was not requested."}
        for component in bundle.contract["components"] if component not in components
    }
    blockers_by_name.update({row["component"]: row for row in bundle.manifest.get("blocked_components", [])})
    blockers = list(blockers_by_name.values())
    if blockers and not allow_partial:
        names = "; ".join(row["component"] + ": " + row["reason"] for row in blockers)
        invalid("complete numerical reproduction is blocked. " + names
                + " Use --allow-partial only to request explicitly scoped available components.")
    probe = out.parent
    while not probe.exists():
        probe = probe.parent
    if shutil.disk_usage(probe).free < minimum_free_gib * 1024**3:
        invalid(f"disk reserve requires at least {minimum_free_gib:g} GiB free")
    out.mkdir(parents=True)
    metrics = out / "analysis/metrics_v2"
    metrics.mkdir(parents=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(out / "reproduction.log", encoding="utf-8")],
        force=True,
    )
    logging.Formatter.converter = time.gmtime
    report = {
        "schema_version": 1, "status": "running",
        "complete_reproduction": False,
        "computational_scope": bundle.contract["scope"],
        "input_manifest_sha256": bundle.manifest_sha256,
        "contract_sha256": sha256(bundle.contract_path),
        "command": sys.argv,
        "interpreter": platform.python_version(),
        "libraries": {name: importlib.metadata.version(name) for name in ("numpy", "scipy", "ijson")},
        "producer": {
            path.name: sha256(path)
            for path in sorted(Path(__file__).parent.glob("copy_trading_repro*.py"))
        } | {Path(__file__).name: sha256(Path(__file__))},
        "blocked_components": blockers, "components": {}, "outputs": [],
        "verification_references": {
            "scope": "Read only for post-estimation checks; never used to calculate results.",
            "files": frozen_reference_hashes,
        },
    }
    write_json(out / "reproduction_report.json", report)
    started = time.monotonic()
    try:
        with offline():
            for component in components:
                if shutil.disk_usage(out).free < minimum_free_gib * 1024**3:
                    invalid("15 GiB reserve reached; no further numerical work started")
                LOG.info("Starting component=%s", component)
                tick = time.monotonic()
                detail = runners[component](bundle, metrics, out)
                verified = verify_component_outputs(
                    component, metrics, out, frozen_reference_hashes, reference_files)
                report["components"][component] = {
                    "status": "recomputed",
                    "scope": bundle.contract["components"][component]["scope"],
                    "elapsed_seconds": time.monotonic() - tick,
                    **(detail or {}),
                    **verified,
                }
                LOG.info("Completed component=%s seconds=%.3f", component, time.monotonic() - tick)
                write_json(out / "reproduction_report.json", report)
        if make_figures:
            figure_command = [
                sys.executable,
                str(ROOT / "docs/research/paper_copy_trading/submission/figures/scripts/make_corrected_figures.py"),
                "--metrics-dir", str(metrics), "--out-dir", str(out / "figures"),
            ]
            LOG.info("Numerical outputs complete; invoking figures: %s", figure_command)
            subprocess.run(figure_command, check=True, cwd=ROOT)
            targets = {
                "fig_policy_timeline", "fig_methods_demonstration", "fig_protocol_diagnostics",
                "fig_corrected_persistence", "fig_corrected_breakeven_grid",
            }
            for suffix in ("pdf", "png", "sources.json"):
                actual = {path.name.removesuffix("." + suffix)
                          for path in (out / "figures").glob("*." + suffix)}
                if actual != targets:
                    invalid(f"figure output contract failed for {suffix}: {sorted(actual)}")
            report["figures"] = {
                "status": "generated", "command": figure_command,
                "files": [
                    {"path": path.relative_to(out).as_posix(), "bytes": path.stat().st_size,
                     "sha256": sha256(path)}
                    for path in sorted((out / "figures").glob("*")) if path.is_file()
                ],
            }
        else:
            report["figures"] = {"status": "explicitly_not_requested"}
        public_producers = {}
        for module in list(sys.modules.values()):
            filename = getattr(module, "__file__", None)
            if not filename:
                continue
            path = Path(filename).resolve()
            if path.suffix == ".py" and path.is_relative_to(ROOT / "analysis"):
                public_producers[path.relative_to(ROOT).as_posix()] = sha256(path)
        report["public_producers"] = dict(sorted(public_producers.items()))
        bundle.unchanged()
        report["status"] = "complete" if not blockers and make_figures else "partial"
        report["complete_reproduction"] = report["status"] == "complete"
        report["inputs_unchanged"] = True
        report["outputs"] = [
            {"path": path.relative_to(out).as_posix(), "bytes": path.stat().st_size, "sha256": sha256(path)}
            for path in sorted(metrics.rglob("*")) if path.is_file()
        ]
    except BaseException as error:
        report["status"] = "failed"
        report["error"] = f"{type(error).__name__}: {error}"
        LOG.exception("Numerical reproduction failed")
        raise
    finally:
        report["elapsed_seconds"] = time.monotonic() - started
        write_json(out / "reproduction_report.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--components", help="Comma-separated available components; dependencies are included.")
    parser.add_argument("--allow-partial", action="store_true",
                        help="Explicitly run a diagnostic subset; it cannot claim complete reproduction.")
    parser.add_argument("--skip-figures", action="store_true",
                        help="Numerical-only scoped diagnostic; the ordinary entry point also generates figures.")
    args = parser.parse_args(argv)
    try:
        bundle = Bundle(args.data_root)
        report = execute(bundle, args.out,
                         components=args.components.split(",") if args.components else None,
                         allow_partial=args.allow_partial, make_figures=not args.skip_figures)
    except (InputContractError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"NUMERICAL REPRODUCTION FAILED: {error}", file=sys.stderr)
        return 2
    print(f"Numerical reproduction: {report['status']}; components={len(report['components'])}; "
          f"outputs={len(report['outputs'])}; seconds={report['elapsed_seconds']:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
