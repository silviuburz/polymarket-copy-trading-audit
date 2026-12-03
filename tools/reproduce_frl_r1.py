"""Recompute the numbers of the FRL revision checks offline from the frozen inputs.

    python tools/reproduce_frl_r1.py --data-root R1_DATA_DIR --v1-data-root V1_DATA_DIR --out reproduced_r1

R1_DATA_DIR is the extracted revision data folder (polymarket-copy-trading-r1-data, with
input_manifest.json). V1_DATA_DIR is the extracted frl-v1 data folder
(polymarket-copy-trading-data); it is needed by the steps that read first-release facts.

The runner checks every input file against its manifest, runs each step without network
access, writes each output under OUT/analysis/metrics_v2/frl_r1_book_check_20261202/, and
compares it with the reference copy in this checkout. Numbers must agree within 1e-8 (or within
the six-decimal precision of the stored value); text, booleans, empty values, and list lengths
must be equal. Only the run time stamp (created_utc) is ignored. Missing values are failures.
A run is complete only if every step ran and every comparison passed. Progress is logged with
UTC time stamps to OUT/reproduction.log; the result is in OUT/reproduction_report.json.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import fnmatch
import gzip
import importlib.metadata
import io
import json
import logging
import math
from pathlib import Path
import platform
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from reproduce_copy_trading import Bundle, InputContractError, invalid, offline, sha256, write_json  # noqa: E402

CONTRACT_PATH = Path(__file__).with_name("frl_r1_reproduction_contract.json")
V1_CONTRACT_PATH = Path(__file__).with_name("copy_trading_reproduction_contract.json")
LOG = logging.getLogger("frl_r1_reproduction")
NUMBER = (int, float)


def load(path: Path):
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


def leaves(value, pointer=""):
    """Every scalar of a JSON value by JSON pointer; lists also give their length ("/#len")."""
    if isinstance(value, dict):
        if not value:
            yield pointer, {}
        for key, child in value.items():
            yield from leaves(child, pointer + "/" + str(key).replace("~", "~0").replace("/", "~1"))
    elif isinstance(value, list):
        yield pointer + "/#len", len(value)
        for index, child in enumerate(value):
            yield from leaves(child, f"{pointer}/{index}")
    else:
        yield pointer, value


def same(reference, recomputed) -> tuple[bool, float | None]:
    if isinstance(reference, bool) or isinstance(recomputed, bool):
        return type(reference) is type(recomputed) and reference == recomputed, None
    if isinstance(reference, NUMBER) and isinstance(recomputed, NUMBER):
        if type(reference) is int and type(recomputed) is int:
            return reference == recomputed, 0
        tolerance = 1.000001e-6 if float(reference) == round(float(reference), 6) else 1e-8
        passed = math.isfinite(recomputed) and math.isclose(reference, recomputed, rel_tol=1e-10, abs_tol=tolerance)
        return passed, tolerance
    return type(reference) is type(recomputed) and reference == recomputed, None


def ignored_pointer(pointer: str, patterns) -> bool:
    """True if a JSON pointer equals or lies under an ignored pattern ("*" matches any text)."""
    return any(fnmatch.fnmatchcase(pointer, p) or fnmatch.fnmatchcase(pointer, p + "/*") for p in patterns)


def compare(reference, recomputed, ignored=()) -> dict:
    expected = {p: v for p, v in leaves(reference) if not ignored_pointer(p, ignored)}
    actual = {p: v for p, v in leaves(recomputed) if not ignored_pointer(p, ignored)}
    failures, checked = [], 0
    for pointer, value in expected.items():
        if pointer not in actual:
            failures.append({"pointer": pointer, "reference": value, "recomputed": "<missing>"})
            continue
        checked += 1
        passed, tolerance = same(value, actual[pointer])
        if not passed:
            failures.append({"pointer": pointer, "reference": value, "recomputed": actual[pointer],
                             "abs_tolerance": tolerance})
    return {"checked_values": checked, "failures": failures,
            "additional_recomputed_values": sorted(set(actual) - set(expected))}


class LogWriter(io.TextIOBase):
    """Sends text that a step prints to the run log as well."""

    def write(self, text):
        for line in text.rstrip().splitlines():
            if line.strip():
                LOG.info("| %s", line)
        return len(text)


class Run:
    def __init__(self, data_root: Path, v1_root: Path | None, out: Path):
        self.contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        self.bundle = Bundle(data_root, contract_path=CONTRACT_PATH)
        self.v1_root = v1_root
        self.v1 = None
        self.out = out
        self.reference = ROOT / self.contract["reference_dir"]
        self.metrics = out / self.contract["reference_dir"]

    def path(self, name: str) -> Path:
        return self.bundle.declared(name)

    def role(self, role: str) -> Path:
        return self.bundle.role(role)

    def output(self, name: str) -> Path:
        return self.metrics / name

    def v1_role(self, role: str) -> Path:
        return self.v1_bundle().role(role)

    def v1_bundle(self) -> Bundle:
        if self.v1 is None:
            if self.v1_root is None:
                invalid("this step reads first-release facts: pass --v1-data-root (the extracted frl-v1 data folder)")
            LOG.info("Checking the frl-v1 data folder %s against its manifest", self.v1_root)
            self.v1 = Bundle(self.v1_root, contract_path=V1_CONTRACT_PATH).validate([])
        return self.v1

    def scratch(self, name: str) -> Path:
        path = self.out / "scratch" / name
        path.mkdir(parents=True)
        return path

    def ledger_args(self) -> dict:
        return {"ledger": self.role("follow_ledger"), "evidence": self.role("candidate_evidence")}

    def check_folders(self, components: list[str]) -> None:
        """Every file in a component folder must be declared in the manifest (no stray inputs)."""
        for component in components:
            folder = self.bundle.root / component
            for path in folder.rglob("*"):
                if path.is_file() and path.relative_to(self.bundle.root).as_posix() not in self.bundle.files:
                    invalid(f"undeclared file in the input folder {component}/: {path.name}")


def step_ledger_numbers(run: Run) -> None:
    from analysis.studies.d1_rebuild import frl_r1_ledger_numbers
    args = run.ledger_args()
    frl_r1_ledger_numbers.main(["--ledger", str(args["ledger"]), "--evidence", str(args["evidence"]),
                                "--out", str(run.output("frl_r1_ledger_numbers.json"))])


def step_book_records(run: Run) -> None:
    from analysis.studies.d1_rebuild import frl_r1_book_check
    params = run.contract["parameters"]
    for name, folder, key in (("frl_r1_book_check_records.json.gz", "extract_30min", "book_records_30min"),
                              ("frl_r1_book_check_records_6h.json.gz", "extract_6h", "book_records_6h")):
        LOG.info("Rebuilding the order books from order_book/%s", folder)
        frl_r1_book_check.run(SimpleNamespace(
            **run.ledger_args(), extract_dir=run.bundle.root / "order_book" / folder, out=run.output(name),
            rules=",".join(params[key]["rules"]), lookback_minutes=params[key]["lookback_minutes"]))


def step_book_summary(run: Run) -> None:
    from analysis.studies.d1_rebuild import frl_r1_book_check
    first = load(run.output("frl_r1_book_check_records.json.gz"))
    second = load(run.output("frl_r1_book_check_records_6h.json.gz"))
    write_json(run.output("frl_r1_book_check_summary.json"), frl_r1_book_check.summarize(first))
    write_json(run.output("frl_r1_book_check_summary_6h.json"), frl_r1_book_check.summarize(second))
    write_json(run.output("frl_r1_book_check_consistency_6h.json"), frl_r1_book_check.consistency(
        first["records"], second["records"], sorted(first["records"][0]["results"])))


def step_midpoint(run: Run) -> None:
    from analysis.studies.d1_rebuild import frl_r1_midpoint_probe
    args = run.ledger_args()
    frl_r1_midpoint_probe.main([
        "--ledger", str(args["ledger"]), "--evidence", str(args["evidence"]),
        "--extract-dir", str(run.bundle.root / "order_book/extract_30min"),
        "--book-records", str(run.output("frl_r1_book_check_records.json.gz")),
        "--out", str(run.output("frl_r1_midpoint_probe.json"))])


def step_other_buyers(run: Run) -> None:
    from analysis.studies.d1_rebuild import frl_r1_other_buyers
    from frl_r1_replay import leader_addresses
    args = run.ledger_args()
    aliases = leader_addresses(args["ledger"], run.v1_role("follows_prospective"))
    LOG.info("Leader pseudonyms joined to frl-v1 follow facts: %d leaders", len(aliases))
    with tempfile.TemporaryDirectory() as scratch:
        alias_map = Path(scratch) / "leader_alias_map.json"
        alias_map.write_text(json.dumps(aliases), encoding="utf-8")
        frl_r1_other_buyers.run(SimpleNamespace(
            **args, feeds=run.bundle.root / "market_trades/markets", alias_map=alias_map,
            out=run.output("frl_r1_other_buyers_records.json.gz")))
    records = load(run.output("frl_r1_other_buyers_records.json.gz"))
    books = load(run.output("frl_r1_book_check_records.json.gz"))
    write_json(run.output("frl_r1_other_buyers_summary.json"), frl_r1_other_buyers.summarize(records, books))


def step_entry_timing(run: Run) -> None:
    from analysis.studies.d1_rebuild import frl_r1_entry_timing
    frl_r1_entry_timing.run_trades(SimpleNamespace(
        **run.ledger_args(), book_records=run.output("frl_r1_book_check_records.json.gz"),
        proposals=run.role("uma_proposals"), market_feeds=run.bundle.root / "market_trades/markets",
        out=run.output("frl_r1_entry_timing_records.json.gz")))
    records = load(run.output("frl_r1_entry_timing_records.json.gz"))
    write_json(run.output("frl_r1_entry_timing_summary.json"), frl_r1_entry_timing.summarize(records))
    books_6h = load(run.output("frl_r1_book_check_records_6h.json.gz"))["records"]
    write_json(run.output("frl_r1_open_status_r6.json"), frl_r1_entry_timing.reclassify_open(
        records["records"], books_6h, run.contract["parameters"]["open_status_variant"]))


def step_captures(run: Run) -> None:
    from frl_r1_replay import capture_result
    write_json(run.output("frl_r1_capture_check.json"), capture_result(run.path, "captures"))


def step_v1v2(run: Run) -> None:
    from frl_r1_replay import v1v2_results
    keys, bands = v1v2_results(run.path, "v1_v2")
    write_json(run.output("frl_r1_v1_v2_keys.json"), keys)
    write_json(run.output("frl_r1_v1_v2_bands.json"), bands)


def step_reruns(run: Run) -> None:
    from frl_r1_replay import V1Baseline, leaders_document, replay_rerun
    work = run.scratch("reruns")
    v1 = V1Baseline(run.v1_bundle(), work)
    accepted = {}
    for name, section, output in (("v2_inputs", "6.2", "frl_r1_v1_v2_rerun.json"),
                                  ("rebuild_taker", "5.1", "frl_r1_rebuild_taker_rerun.json"),
                                  ("rebuild_all_legs", "5.1", "frl_r1_rebuild_all_legs_rerun.json")):
        LOG.info("Replaying the published Brier case on fact set reruns/%s", name)
        document, accepted[name] = replay_rerun(run.path, name, v1, work, section)
        write_json(run.output(output), document)
    write_json(run.output("frl_r1_rerun_leaders.json"), leaders_document(
        v1, {name: accepted[name] for name in ("v2_inputs", "rebuild_taker")}))
    write_json(run.output("frl_r1_rerun_leaders_all_legs.json"), leaders_document(
        v1, {"rebuild_all_legs": accepted["rebuild_all_legs"]}))


def step_midrange(run: Run) -> None:
    from frl_r1_replay import midrange_document, replay_midrange_arm
    work = run.scratch("midrange")
    arms = {}
    for arm in ("prospective60", "historical", "prospective150"):
        LOG.info("Replaying the baseline and midrange Brier cases on arm %s", arm)
        arms[arm] = replay_midrange_arm(run.path, run.v1_bundle(), arm, work)
    write_json(run.output("frl_r1_midrange_summary.json"), midrange_document(arms))


def step_validation(run: Run) -> None:
    from frl_r1_replay import validation_results
    for output, document in validation_results(run.path, "book_validation").items():
        write_json(run.output(output), document)


def step_receipts(run: Run) -> None:
    from frl_r1_replay import leader_addresses, receipt_result
    args = run.ledger_args()
    receipt_result(run.path, args["ledger"], args["evidence"], run.bundle.root / "market_trades/markets",
                   leader_addresses(args["ledger"], run.v1_role("follows_prospective")),
                   run.output("frl_r1_book_check_records.json.gz"), run.output("frl_r1_receipt_check.json"))


def step_world_cup(run: Run) -> None:
    from frl_r1_replay import world_cup_result
    records = load(run.output("frl_r1_book_check_records.json.gz"))
    write_json(run.output("frl_r1_world_cup_cross_check.json"), world_cup_result(run.path, records, "world_cup"))


STEPS = {
    "ledger_numbers": step_ledger_numbers,
    "book_records": step_book_records,
    "book_summary": step_book_summary,
    "midpoint": step_midpoint,
    "other_buyers": step_other_buyers,
    "entry_timing": step_entry_timing,
    "captures": step_captures,
    "v1v2": step_v1v2,
    "reruns": step_reruns,
    "midrange": step_midrange,
    "validation": step_validation,
    "receipts": step_receipts,
    "world_cup": step_world_cup,
}


def step_order(requested: list[str], contract: dict) -> list[str]:
    order: list[str] = []

    def add(name: str) -> None:
        if name not in contract["steps"] or name not in STEPS:
            invalid(f"unknown step: {name}")
        for before in contract["steps"][name]["after"]:
            add(before)
        if name not in order:
            order.append(name)

    for name in requested:
        add(name)
    return order


def verify_step(run: Run, name: str) -> dict:
    step = run.contract["steps"][name]
    ignored = run.contract["ignored_fields"] + [row["pattern"] for row in step.get("ignored", [])]
    files, failures = [], 0
    for output in step["outputs"]:
        reference, recomputed = run.reference / output, run.output(output)
        if not recomputed.is_file():
            invalid(f"step {name} did not write its output {output}")
        result = compare(load(reference), load(recomputed), ignored)
        failures += len(result["failures"])
        files.append({"file": output, "reference_sha256": sha256(reference), "recomputed_sha256": sha256(recomputed),
                      "checked_values": result["checked_values"], "n_failures": len(result["failures"]),
                      "failures": result["failures"][:50],
                      "additional_recomputed_values": result["additional_recomputed_values"]})
        LOG.info("Compared %s: %d values, %d differences", output, result["checked_values"], len(result["failures"]))
    path = run.out / "verification" / f"{name}.json"
    write_json(path, {"step": name, "ignored_fields": ignored, "n_failures": failures, "files": files})
    if failures:
        first = next(f for f in files if f["n_failures"])
        invalid(f"step {name}: {failures} values differ from the reference; first in {first['file']} at "
                f"{first['failures'][0]['pointer']} (see {path.relative_to(run.out).as_posix()})")
    return {"checked_values": sum(f["checked_values"] for f in files), "report": path.relative_to(run.out).as_posix()}


def execute(data_root: Path, v1_root: Path | None, out: Path, steps: list[str] | None = None) -> dict:
    out = Path(out).resolve()
    data_root = Path(data_root).resolve()
    if out.exists():
        invalid(f"--out must be a new folder: {out}")
    if out.is_relative_to(data_root) or data_root.is_relative_to(out):
        invalid("--out and --data-root must not contain each other")
    run = Run(data_root, Path(v1_root).resolve() if v1_root else None, out)
    contract = run.contract
    order = step_order(steps or list(contract["steps"]), contract)
    components = sorted({c for name in order for c in contract["steps"][name]["components"]})
    run.metrics.mkdir(parents=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)sZ %(levelname)s %(name)s %(message)s", force=True,
        handlers=[logging.StreamHandler(), logging.FileHandler(out / "reproduction.log", encoding="utf-8")])
    logging.Formatter.converter = time.gmtime
    report = {
        "schema_version": 1, "status": "running", "complete_reproduction": False,
        "computational_scope": contract["scope"], "command": sys.argv,
        "input_manifest_sha256": run.bundle.manifest_sha256, "contract_sha256": sha256(CONTRACT_PATH),
        "interpreter": platform.python_version(),
        "libraries": {name: importlib.metadata.version(name) for name in ("numpy", "scipy", "duckdb")},
        "runner_sha256": sha256(Path(__file__)), "steps_requested": order, "steps": {},
    }
    write_json(out / "reproduction_report.json", report)
    started = time.monotonic()
    try:
        LOG.info("Checking %d input files of %s against the manifest", len(run.bundle.files), data_root)
        run.bundle.validate(components)
        run.check_folders(components)
        with offline(), redirect_stdout(LogWriter()):
            for name in order:
                tick = time.monotonic()
                LOG.info("Starting step %s (%s)", name, contract["steps"][name]["paper"])
                STEPS[name](run)
                checked = verify_step(run, name)
                shutil.rmtree(run.out / "scratch", ignore_errors=True)
                report["steps"][name] = {"status": "recomputed and matched", "paper": contract["steps"][name]["paper"],
                                         "elapsed_seconds": round(time.monotonic() - tick, 1), **checked}
                LOG.info("Completed step %s in %.1f s", name, time.monotonic() - tick)
                write_json(out / "reproduction_report.json", report)
        run.bundle.unchanged()
        if run.v1 is not None:
            run.v1.unchanged()
            report["v1_input_manifest_sha256"] = run.v1.manifest_sha256
        report["producers"] = {
            Path(module.__file__).resolve().relative_to(ROOT).as_posix(): sha256(Path(module.__file__))
            for module in list(sys.modules.values())
            if getattr(module, "__file__", None) and Path(module.__file__).suffix == ".py"
            and Path(module.__file__).resolve().is_relative_to(ROOT)}
        report["producers"] = dict(sorted(report["producers"].items()))
        report["outputs"] = [{"path": path.relative_to(out).as_posix(), "bytes": path.stat().st_size,
                              "sha256": sha256(path)} for path in sorted(run.metrics.iterdir())]
        complete = set(order) == set(contract["steps"])
        report["status"] = "complete" if complete else "partial"
        report["complete_reproduction"] = complete
        LOG.info("Done: %d steps matched their references; complete_reproduction=%s", len(order), complete)
    except BaseException as error:
        report["status"] = "failed"
        report["error"] = f"{type(error).__name__}: {error}"
        LOG.exception("Reproduction failed")
        raise
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - started, 1)
        write_json(out / "reproduction_report.json", report)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-root", type=Path, required=True, help="extracted revision data folder")
    parser.add_argument("--v1-data-root", type=Path, help="extracted frl-v1 data folder")
    parser.add_argument("--out", type=Path, required=True, help="new output folder")
    parser.add_argument("--steps", help="comma-separated subset (a partial run is never complete)")
    args = parser.parse_args(argv)
    try:
        report = execute(args.data_root, args.v1_data_root, args.out, args.steps.split(",") if args.steps else None)
    except InputContractError as error:
        print(f"FAILED: {error}", file=sys.stderr)
        return 1
    print(json.dumps({key: report[key] for key in ("status", "complete_reproduction", "elapsed_seconds")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
