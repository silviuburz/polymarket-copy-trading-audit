"""Build the frozen input bundle of the FRL revision checks (data custodian's machine only).

The builder copies, byte for byte, every input that the revision runs read into a new folder.
It records the size and SHA-256 of every source file it reads (source_lineage.json) and of
every raw file that is not redistributed (raw_sources.json). It writes input_manifest.json with
the role, size, and SHA-256 of each file and the provenance record of each folder
(tools/frl_r1_provenance.json plus counts computed here). Sources are only read; outputs are
made read-only. Every step is logged with a UTC time stamp.

    python tools/prepare_frl_r1_inputs.py --r1-root R1_ROOT --facts-root FACTS --out BUNDLE_DIR [--zip ZIP]

R1_ROOT is the revision work folder of the collection machine (inputs/, book_check/,
market_trades/, entry_timing/); FACTS holds the folders written by tools/export_frl_r1_facts.py.
This is input recovery, not a step of the reproduction.
"""
from __future__ import annotations

import argparse
import difflib
import gzip
import hashlib
import json
import logging
import shutil
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reproduce_copy_trading import Bundle, invalid, read_json, sha256, write_json  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = Path(__file__).with_name("frl_r1_reproduction_contract.json")
PROVENANCE_PATH = Path(__file__).with_name("frl_r1_provenance.json")
LOG = logging.getLogger("prepare_frl_r1_inputs")
EXTRACTS = {"extract_30min": ("book_check/extract", "book_manifest_30min"),
            "extract_6h": ("book_check/extract_6h", "book_manifest_6h")}
LOGS = {
    "book_check/extract/extract.log": "logs/order_book_extract_30min.log",
    "book_check/extract_6h/extract.log": "logs/order_book_extract_6h.log",
    "market_trades/market_trades.log": "logs/market_trades.log",
    "entry_timing/frl_r1_uma_proposals.log": "logs/uma_proposals_scan.log",
}
COLLECTORS = ("analysis/studies/d1_rebuild/frl_r1_book_extract.py",
              "analysis/studies/d1_rebuild/frl_r1_market_trades.py",
              "analysis/studies/d1_rebuild/frl_r1_entry_timing.py",
              "analysis/clients/polygon_resolution.py",
              "analysis/clients/data_api_v2.py")
FACT_ROLES = {
    "captures/ranking_times.json": "capture_ranking_times",
    "captures/scoring_rows.parquet": "capture_scoring_rows",
    "captures/captured_prices.parquet": "capture_prices",
    "captures/archives.json": "capture_archives",
    "v1_v2/wallets.json": "v1v2_wallets",
    "v1_v2/scored_positions.parquet": "v1v2_scored_positions",
    "reruns/v2_inputs/index.json": "rerun_index_v2_inputs",
    "reruns/rebuild_taker/index.json": "rerun_index_rebuild_taker",
    "reruns/rebuild_all_legs/index.json": "rerun_index_rebuild_all_legs",
    "midrange/historical/index.json": "midrange_index_historical",
    "midrange/prospective60/index.json": "midrange_index_prospective60",
    "midrange/prospective150/index.json": "midrange_index_prospective150",
    "book_validation/raw_hours.json": "validation_raw_hours",
    "receipts/rpc_replies.json": "receipt_rpc_replies",
    "world_cup/l2_entry_book_audit_20261130_follows.json.gz": "world_cup_rows",
}


def lf_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


class Prepare:
    def __init__(self, r1_root: Path, output: Path, facts_root: Path | None = None):
        self.r1, self.output = Path(r1_root).resolve(), Path(output).resolve()
        self.facts_root = Path(facts_root).resolve() if facts_root else None
        if self.output.exists():
            invalid(f"bundle output must be a new folder: {self.output}")
        read_folders = [self.r1 / name for name in ("inputs", "book_check", "market_trades", "entry_timing", "code")]
        if self.facts_root is not None:
            read_folders.append(self.facts_root)
        if self.output.is_relative_to(ROOT) or any(
                self.output.is_relative_to(folder) or folder.is_relative_to(self.output) for folder in read_folders):
            invalid("bundle output must be outside the source folders and the code checkout")
        self.output.mkdir(parents=True)
        self.files, self.sources, self.raw, self.counts = [], {}, {}, {}
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s", force=True,
            handlers=[logging.StreamHandler(), logging.FileHandler(
                self.output.parent / f"{self.output.name}.prepare.log", encoding="utf-8")])
        logging.Formatter.converter = time.gmtime
        LOG.info("Building %s from %s", self.output, self.r1)

    def source(self, path: Path, role: str) -> Path:
        path = Path(path).resolve()
        if not path.is_file():
            invalid(f"missing source ({role}): {path}")
        if str(path) not in self.sources:
            self.sources[str(path)] = {"path": str(path), "role": role, "bytes": path.stat().st_size,
                                       "sha256": sha256(path)}
        return path

    def register(self, path: Path, role: str | None = None) -> str:
        record = {"path": path.relative_to(self.output).as_posix(), "bytes": path.stat().st_size,
                  "sha256": sha256(path)}
        if role:
            record["role"] = role
        self.files.append(record)
        path.chmod(0o444)
        return record["path"]

    def copy(self, source: Path, name: str, role: str | None = None, source_role: str | None = None) -> str:
        source = self.source(source, source_role or role or name)
        target = self.output / name
        if target.exists():
            invalid(f"refusing to overwrite {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        if sha256(target) != self.sources[str(source)]["sha256"]:
            invalid(f"copy differs from its source: {name}")
        return self.register(target, role)

    def inputs(self) -> None:
        self.copy(self.r1 / "inputs/complete_wallets_ledger.json.gz",
                  "inputs/complete_wallets_ledger.json.gz", "follow_ledger")
        self.copy(self.r1 / "inputs/candidate_clock_evidence_20261025.json.gz",
                  "inputs/candidate_clock_evidence_20261025.json.gz", "candidate_evidence")
        ledger = read_json(self.output / "inputs/complete_wallets_ledger.json.gz")
        self.counts["inputs"] = {"ledger_rows": len(ledger["trades"])}

    def order_book(self) -> None:
        self.copy(self.r1 / "book_check/pmxt_v2_SHA256SUMS.txt", "order_book/pmxt_v2_SHA256SUMS.txt",
                  "pmxt_sha256sums")
        counts = {}
        for name, (folder, role) in EXTRACTS.items():
            source = self.r1 / folder
            manifest = [json.loads(line) for line in
                        (source / "manifest.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
            hours = {record["hour"]: record for record in manifest}
            if len(hours) != len(manifest):
                invalid(f"{folder}/manifest.jsonl repeats an hour")
            ok = sorted(hour for hour, record in hours.items() if record["status"] == "ok")
            rows = sorted(path.stem for path in (source / "rows").glob("*.parquet"))
            if rows != ok:
                invalid(f"{folder}: row files differ from the hours with status ok")
            for record in manifest:
                if record["status"] == "ok" and record["sha256_computed"] != record["sha256_published"]:
                    invalid(f"{folder}: hour {record['hour']} has status ok but a checksum mismatch")
            self.copy(source / "manifest.jsonl", f"order_book/{name}/manifest.jsonl", role)
            for hour in ok:
                self.copy(source / "rows" / f"{hour}.parquet", f"order_book/{name}/rows/{hour}.parquet",
                          source_role=f"PMXT rows {name}")
            self.raw[f"order_book/{name}"] = [
                {key: record.get(key) for key in ("hour", "url", "status", "http_status", "bytes",
                                                   "sha256_computed", "sha256_published", "rows_kept")}
                for record in sorted(manifest, key=lambda r: r["hour"])]
            counts[name] = {"hours": len(manifest), "hours_ok": len(ok),
                            "hours_by_status": dict(sorted(Counter(r["status"] for r in manifest).items())),
                            "rows_kept": sum(r.get("rows_kept") or 0 for r in manifest),
                            "raw_hour_bytes": sum(r.get("bytes") or 0 for r in manifest)}
            LOG.info("order_book/%s: %s", name, counts[name])
        self.counts["order_book"] = counts

    def market_trades(self) -> None:
        legs, taker, complete = 0, 0, Counter()
        for path in sorted((self.r1 / "market_trades/markets").glob("*.json.gz")):
            self.copy(path, f"market_trades/markets/{path.name}", source_role="Data API v2 market feed")
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                feed = json.load(handle)
            legs += len(feed["all_legs"])
            taker += len(feed["taker_only"])
            complete[(bool(feed["all_legs_meta"].get("complete")), bool(feed["taker_only_meta"].get("complete")))] += 1
        self.counts["market_trades"] = {
            "markets": sum(complete.values()), "all_legs_rows": legs, "taker_only_rows": taker,
            "markets_complete_both_feeds": complete[(True, True)]}
        LOG.info("market_trades: %s", self.counts["market_trades"])

    def oracle(self) -> None:
        self.copy(self.r1 / "entry_timing/frl_r1_uma_proposals.json", "oracle/frl_r1_uma_proposals.json",
                  "uma_proposals")
        self.copy(self.r1 / "entry_timing/frl_r1_condition_resolutions_onchain.json",
                  "oracle/frl_r1_condition_resolutions_onchain.json", "condition_resolutions")
        proposals = read_json(self.output / "oracle/frl_r1_uma_proposals.json")
        conditions = proposals["conditions"].values()
        self.counts["oracle"] = {
            "conditions": len(proposals["conditions"]),
            "conditions_by_group": dict(sorted(Counter(c["group"] for c in conditions).items())),
            "conditions_with_proposal": sum(c["n_proposals"] > 0 for c in conditions),
            "proposal_logs_scanned": proposals["proposal_logs_scanned"], "rpc_calls": proposals["rpc_calls"],
            "blocks": proposals["blocks"]}
        LOG.info("oracle: %s", self.counts["oracle"])

    def logs(self) -> None:
        for source, name in LOGS.items():
            self.copy(self.r1 / source, name, source_role="collection run log")

    def facts(self, component: str) -> None:
        """Copy one exported fact folder (tools/export_frl_r1_facts.py) after checking its export record."""
        if self.facts_root is None:
            invalid(f"component {component} needs --facts-root")
        folder = self.facts_root / component
        record = read_json(folder / "EXPORT.json")
        if not record.get("self_check", {}).get("passed"):
            invalid(f"{component}: the export's self-check did not pass")
        for row in record["files"]:
            if sha256(folder / row["path"]) != row["sha256"]:
                invalid(f"{component}: {row['path']} changed after its export")
        for path in sorted(p for p in folder.rglob("*") if p.is_file()):
            name = path.relative_to(self.facts_root).as_posix()
            self.copy(path, name, FACT_ROLES.get(name), source_role=f"exported {component} facts")
        self.counts[component] = record["counts"]
        self.raw[component] = {"export_record": f"{component}/EXPORT.json", "sources": record["sources"]}
        LOG.info("%s: %d files; counts %s", component, sum(1 for p in folder.rglob("*") if p.is_file()),
                 record["counts"])

    def captures(self) -> None:
        self.facts("captures")

    def v1_v2(self) -> None:
        self.facts("v1_v2")

    def reruns(self) -> None:
        self.facts("reruns")

    def midrange(self) -> None:
        self.facts("midrange")

    def book_validation(self) -> None:
        self.facts("book_validation")

    def receipts(self) -> None:
        self.facts("receipts")

    def world_cup(self) -> None:
        self.facts("world_cup")

    def collectors(self) -> dict:
        """Collector scripts on the collection machine versus this checkout (LF line endings).

        A release copy that only adds lines keeps every line that ran during collection.
        """
        out = {}
        for relative in COLLECTORS:
            used, here = self.r1 / "code" / relative, ROOT / relative
            record = {"collection_machine_sha256": lf_sha256(used) if used.is_file() else None,
                      "release_sha256": lf_sha256(here) if here.is_file() else None}
            record["identical"] = record["collection_machine_sha256"] == record["release_sha256"]
            if not record["identical"] and used.is_file() and here.is_file():
                before = used.read_text(encoding="utf-8").splitlines()
                after = here.read_text(encoding="utf-8").splitlines()
                opcodes = difflib.SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes()
                record["release_added_lines"] = sum(j2 - j1 for tag, _, _, j1, j2 in opcodes if tag == "insert")
                record["collection_lines_changed_or_removed"] = sum(
                    i2 - i1 for tag, i1, i2, _, _ in opcodes if tag in ("replace", "delete"))
            out[relative] = record
            LOG.info("collector %s: %s", relative, record)
        return out

    def finish(self, components: list[str]) -> None:
        contract = read_json(CONTRACT_PATH)
        provenance = read_json(PROVENANCE_PATH)["folders"]
        collectors = self.collectors()
        folders = {}
        for folder in [*components, "logs"]:
            record = dict(provenance[folder])
            record["counts"] = self.counts.get(folder, {})
            record["collector"] = [{**item, **collectors.get(item["script"], {})} for item in record["collector"]]
            prefix = folder + "/"
            members = [row for row in self.files if row["path"].startswith(prefix)]
            record["fact_files"] = {"files": len(members), "bytes": sum(row["bytes"] for row in members)}
            folders[folder] = record
        self.json("raw_sources.json", {
            "schema_version": 1,
            "scope": "Raw files that the inputs were built from and that are not redistributed, with the size and "
                     "SHA-256 recorded when they were read.",
            "sources": self.raw})
        self.json("source_lineage.json", {
            "schema_version": 1, "adapter_sha256": sha256(Path(__file__)),
            "sources": sorted(self.sources.values(), key=lambda row: row["path"])})
        for text, record in self.sources.items():
            path = Path(text)
            if path.stat().st_size != record["bytes"] or sha256(path) != record["sha256"]:
                invalid(f"source changed while the bundle was built: {path}")
        manifest = {
            "schema_version": 1, "bundle_format": contract["bundle_format"],
            "contract_sha256": sha256(CONTRACT_PATH), "adapter_sha256": sha256(Path(__file__)),
            "provenance_sha256": sha256(PROVENANCE_PATH),
            "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "available_components": components, "blocked_components": [],
            "computational_scope": contract["scope"],
            "input_file_count": len(self.files), "input_total_bytes": sum(row["bytes"] for row in self.files),
            "provenance": folders, "files": self.files,
        }
        write_json(self.output / "input_manifest.json", manifest)
        (self.output / "input_manifest.json").chmod(0o444)
        Bundle(self.output, contract_path=CONTRACT_PATH).validate(components)
        LOG.info("Bundle frozen: files=%d bytes=%d manifest_sha256=%s", len(self.files),
                 manifest["input_total_bytes"], sha256(self.output / "input_manifest.json"))

    def json(self, name: str, value) -> str:
        path = self.output / name
        write_json(path, value)
        return self.register(path)


def write_zip(bundle: Path, archive: Path, folder_name: str) -> dict:
    """One ZIP with the bundle under ``folder_name/``: entries sorted and stored (the facts are already compressed)."""
    import zipfile
    if archive.exists():
        invalid(f"refusing to overwrite {archive}")
    paths = sorted(p for p in bundle.rglob("*") if p.is_file())
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED, allowZip64=True) as handle:
        for path in paths:
            handle.write(path, f"{folder_name}/{path.relative_to(bundle).as_posix()}")
    with zipfile.ZipFile(archive) as handle:
        if handle.testzip() is not None or len(handle.infolist()) != len(paths):
            invalid("the ZIP does not read back completely")
    record = {"archive": archive.name, "bytes": archive.stat().st_size, "sha256": sha256(archive),
              "entries": len(paths), "manifest_sha256": sha256(bundle / "input_manifest.json")}
    LOG.info("ZIP written: %s", record)
    (archive.parent / f"{archive.name}.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--r1-root", type=Path, required=True, help="revision work folder of the collection machine")
    parser.add_argument("--facts-root", type=Path, help="folder of exported fact folders (tools/export_frl_r1_facts.py)")
    parser.add_argument("--out", type=Path, required=True, help="new folder for the bundle")
    parser.add_argument("--components", help="comma-separated subset (default: every component of the contract)")
    parser.add_argument("--zip", type=Path, help="also write this ZIP of the bundle (root folder polymarket-copy-trading-r1-data)")
    args = parser.parse_args(argv)
    allowed = list(read_json(CONTRACT_PATH)["components"])
    components = args.components.split(",") if args.components else allowed
    if any(name not in allowed for name in components):
        parser.error(f"unknown component; allowed: {allowed}")
    prepare = Prepare(args.r1_root, args.out, args.facts_root)
    for name in components:
        LOG.info("Component %s", name)
        getattr(prepare, name)()
    prepare.logs()
    prepare.finish(components)
    if args.zip:
        write_zip(prepare.output, args.zip.resolve(), "polymarket-copy-trading-r1-data")
    return 0


if __name__ == "__main__":
    sys.exit(main())
