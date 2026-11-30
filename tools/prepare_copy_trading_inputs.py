"""Explicit author-store adapter for an external normalized-fact bundle.

Run on the data custodian's machine only. This is input recovery, not an input
dependency of reproduce_copy_trading.py. Existing source stores and caches are
opened read-only. Source fingerprints and the adapter hash accompany the bundle.
No author-project Python module is imported.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import errno
import gzip
import hashlib
import json
import logging
import os
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import sys
import time

from reproduce_copy_trading import (
    Bundle, CONTRACT_PATH, InputContractError, canonical, invalid, json_lines, read_json, sha256, write_json,
)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "analysis/studies/d1_rebuild"))
LOG = logging.getLogger("prepare_copy_trading_inputs")


@contextmanager
def readonly(path):
    path = Path(path).resolve()
    if not path.is_file():
        invalid(f"source file missing: {path}")
    wal = Path(str(path) + "-wal")
    if wal.exists() and wal.stat().st_size:
        invalid(f"source has an uncheckpointed WAL; obtain a frozen snapshot first: {path}")
    connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    connection.execute("PRAGMA temp_store=MEMORY")
    try:
        yield connection
    finally:
        connection.close()


class Prepare:
    def __init__(self, source, public, output):
        self.source, self.public, self.output = source.resolve(), public.resolve(), output.resolve()
        if self.output.exists() or self.output.is_relative_to(self.public):
            invalid("bundle output must be new and outside the public source tree")
        # A new staging child under the custodian project is allowed; no original path is writable.
        if self.output == self.source or self.source.is_relative_to(self.output):
            invalid("bundle output cannot contain/replace the author project")
        self.output.mkdir(parents=True)
        self.sources, self.files = {}, []
        self.require_disk()
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s",
            handlers=[logging.StreamHandler(), logging.FileHandler(self.output.parent / "prepare.log", encoding="utf-8")],
            force=True,
        )
        logging.Formatter.converter = time.gmtime

    def require_disk(self):
        if shutil.disk_usage(self.output).free < 15 * 1024**3:
            invalid("input preparation reached the required 15 GiB free-space reserve")

    def source_file(self, path, role):
        path = Path(path).resolve()
        if not path.is_file():
            invalid(f"missing frozen {role}: {path}")
        if str(path) not in self.sources:
            LOG.info("Fingerprint source role=%s bytes=%d path=%s", role, path.stat().st_size, path)
            self.sources[str(path)] = {
                "path": str(path), "role": role, "bytes": path.stat().st_size, "sha256": sha256(path)}
        return path

    def register(self, path, role=None, schema=None):
        self.require_disk()
        record = {"path": path.relative_to(self.output).as_posix(),
                  "bytes": path.stat().st_size, "sha256": sha256(path)}
        if role:
            record["role"] = role
        if schema:
            record["schema"] = schema
        self.files.append(record)
        path.chmod(0o444)
        LOG.info("Frozen normalized file=%s bytes=%d sha256=%s",
                 record["path"], record["bytes"], record["sha256"])
        return record["path"]

    def json(self, name, value, role=None, schema=None):
        path = self.output / name
        write_json(path, value)
        return self.register(path, role, schema)

    def lines(self, name, rows, role=None):
        path = self.output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as raw:
            with gzip.GzipFile(fileobj=raw, filename="", mode="wb", mtime=0) as zipped:
                for index, row in enumerate(rows, 1):
                    zipped.write((canonical(row) + "\n").encode())
                    if index % 100000 == 0:
                        self.require_disk()
                        LOG.info("Normalize file=%s records=%d", name, index)
        return self.register(path, role)

    def copy(self, source, name, role):
        source = self.source_file(source, role)
        path = self.output / name
        if path.exists():
            invalid(f"refusing to overwrite an existing normalized input: {name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, path)
        return self.register(path, role)

    def adopt_files(self, root, records):
        root = Path(root).resolve()
        existing = {row["path"]: row for row in self.files}
        for row in records:
            name = row["path"]
            relative = PurePosixPath(name)
            if (not name or "\\" in name or ":" in name or relative.is_absolute()
                    or ".." in relative.parts):
                invalid("fragment contains an unsafe normalized-fact path")
            candidate = root.joinpath(*relative.parts)
            source = candidate.resolve()
            if candidate.is_symlink() or not source.is_relative_to(root):
                invalid("normalized-fact path escapes its declared source root")
            if not source.is_file() or source.stat().st_size != row["bytes"] or sha256(source) != row["sha256"]:
                invalid(f"normalized-fact fragment failed its size/hash gate: {name}")
            if name in existing:
                previous = existing[name]
                if any(previous.get(key) != row.get(key) for key in ("bytes", "sha256", "role")):
                    invalid(f"conflicting normalized-fact declarations: {name}")
                continue
            destination = self.output.joinpath(*relative.parts)
            if destination.exists():
                invalid(f"normalized-fact destination already exists: {name}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(source, destination)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                if shutil.disk_usage(self.output).free - row["bytes"] < 15 * 1024**3:
                    invalid("cross-filesystem fact copy would violate the disk reserve")
                shutil.copyfile(source, destination)
            self.register(destination, row.get("role"), row.get("schema"))
            existing[name] = self.files[-1]

    def adopt_base(self, root, contract):
        source = Bundle(root, contract_path=contract)
        if self.output.is_relative_to(source.root) or source.root.is_relative_to(self.output):
            invalid("base and new normalized bundles must be disjoint")
        source.validate(source.manifest["available_components"])
        self.source_file(source.root / "input_manifest.json", "previous frozen normalized corpus")
        self.source_file(Path(contract), "previous normalized-fact contract")
        records = []
        for row in source.files.values():
            if row["path"] == "source_lineage.json":
                self.source_file(source.declared(row["path"]), "previous source-lineage record")
            else:
                records.append(row)
        self.adopt_files(source.root, records)

    def adopt_fragment(self, path):
        path = self.source_file(Path(path), "validated normalized-fact export fragment")
        fragment = read_json(path)
        self.adopt_files(path.parent, fragment["files"])
        registered = {row.get("role"): row for row in self.files if row.get("role")}
        for role, expected in fragment.get("shared_inputs", {}).items():
            if role not in registered or any(
                    registered[role].get(key) != expected.get(key) for key in ("bytes", "sha256")):
                invalid(f"fragment shared input differs from the base bundle: {role}")
        provenance_name = "lineage/fragments/" + sha256(path) + ".json"
        if not any(row["path"] == provenance_name for row in self.files):
            self.copy(path, provenance_name, None)

    def follows(self):
        from analysis.studies.d1_rebuild.follow_cap_binding_audit import event_key
        for arm, folder, store_name, run_id in (
            ("historical", "historical_condition_map_sqlite", "historical_event_store_v2.sqlite", "complete_wallets"),
            ("prospective", "oos_condition_map_sqlite_60d", "oos_event_store_60d_v1.sqlite", "complete_wallets"),
            ("random_complete", "random_condition_map_sqlite", "random_event_store_v2.sqlite", "complete_wallets"),
            ("random_all", "random_condition_map_sqlite", "random_event_store_v2.sqlite", "all_wallets_sensitivity"),
        ):
            ledger = self.source_file(
                self.source / "analysis/metrics_v2" / folder / (run_id + "_ledger.json.gz"), "accepted-event identities")
            store = self.source_file(self.source / "analysis/data" / store_name, "unrounded frozen quote observations")
            original = read_json(ledger)
            with readonly(store) as db:
                metadata = dict(db.execute("SELECT key,value FROM metadata"))
                wallets = [{"unit": unit, "wallet": wallet, "complete": bool(complete)}
                           for unit, wallet, complete in db.execute(
                               "SELECT wallet_id,wallet,complete FROM source_wallets ORDER BY wallet_id")]
                precise = {}
                for mid, text in db.execute(
                        "SELECT follower_mid_price,row_json FROM follow_trades WHERE run_id=? ORDER BY sequence", (run_id,)):
                    row = json.loads(text)
                    precise[event_key(row)] = mid
            facts = []
            for row in original["trades"]:
                value = {key: item for key, item in row.items()
                         if key not in ("follower_return_pct", "follower_pnl", "follower_fill_price",
                                        "trade_brier", "oracle_lag_seconds")}
                if event_key(row) not in precise:
                    invalid(f"{arm}: source store lacks exact quote for frozen accepted event")
                mid = precise[event_key(row)]
                if round(mid, 6) != row["follower_mid_price"]:
                    invalid(f"{arm}: exact quote does not match frozen recorded quote")
                # This is a gate against an unintended source version, never a replay input.
                replay = round(100.0 * (100.0 / (mid + .01) * row["outcome"] - 100.0) / 100.0, 4)
                if abs(replay - row["follower_return_pct"]) > .000100000001:
                    invalid(f"{arm}: recovered observation does not reproduce the frozen event return")
                value["quote_mid_unrounded"] = mid
                facts.append(value)
            self.json(f"primary/{arm}.json", {
                "schema_version": 1, "rows": facts, "wallets": wallets,
                "window": {name: int(metadata[name]) for name in ("start_ts", "end_ts", "score_since_ts")},
            }, "follows_" + arm, "follow_facts")

    def persistence(self, condition_map):
        from analysis.studies.d1_rebuild import wi210_persistence_style_audit as method
        if condition_map is None:
            invalid("persistence requires an explicitly frozen --persistence-condition-map, not the current author map")
        condition = self.source_file(condition_map, "frozen persistence position-normalization map")
        projection = None
        if condition.name.endswith((".json", ".json.gz")):
            import ijson
            projection = self.output.parent / (self.output.name + "-condition-projection.sqlite")
            if projection.exists():
                invalid("normalization map projection must be new")
            db = sqlite3.connect(projection)
            db.execute("""CREATE TABLE condition_records(
                condition_id TEXT PRIMARY KEY,usable INTEGER,resolution_ts INTEGER,
                outcomes_json TEXT,outcomes_by_index_json TEXT)""")
            opener = gzip.open if condition.name.endswith(".gz") else open
            batch, count = [], 0
            with opener(condition, "rb") as handle:
                for condition_id, record in ijson.kvitems(handle, "conditions", use_float=True):
                    if (not isinstance(record, dict)
                            or type(record.get("usable_for_simulation")) is not bool
                            or not isinstance(record.get("outcomes"), dict)
                            or not isinstance(record.get("outcomes_by_index"), list)):
                        invalid("incompatible frozen JSON condition-map record")
                    batch.append((condition_id.lower(), int(record["usable_for_simulation"]),
                                  record["resolution_ts"], canonical(record["outcomes"]),
                                  canonical(record["outcomes_by_index"])))
                    count += 1
                    if len(batch) == 10000:
                        self.require_disk()
                        db.executemany("INSERT INTO condition_records VALUES (?,?,?,?,?)", batch)
                        db.commit()
                        batch.clear()
            db.executemany("INSERT INTO condition_records VALUES (?,?,?,?,?)", batch)
            db.commit()
            db.close()
            LOG.info("Streamed frozen map records=%d source_sha256=%s", count, sha256(condition))
            database = projection
        else:
            database = condition
        with readonly(database) as db:
            for pool, folder in (("leaderboard", "traders"), ("random", "traders_random")):
                directory = self.source / "analysis/data" / folder
                source_paths = method.source_paths(directory)
                if not source_paths:
                    invalid(f"persistence raw capture missing: {directory}")
                # Ordered file-level source records, including failed/unmapped positions.
                for path in source_paths:
                    self.source_file(path, f"persistence-{pool}")

                def rows():
                    for index, (wallet, positions) in enumerate(method.stream_condition_positions(directory), 1):
                        records = method.load_sqlite_condition_records(db, {
                            str(position["conditionId"]).lower() for position in positions})
                        values = [method.mapped_position_values(position, records) for position in positions]
                        yield {"wallet": wallet, "positions": values}
                        if index % 100 == 0:
                            LOG.info("Mapped persistence pool=%s wallets=%d/%d", pool, index, len(source_paths))
                self.lines(f"persistence/{pool}.jsonl.gz", rows(), "persistence_" + pool)
        if projection is not None:
            if projection.resolve().parent != self.output.parent:
                invalid("refusing to remove an unowned normalization projection")
            projection.unlink()

    def accounting(self):
        path = self.source_file(
            self.source / "analysis/metrics_v2/wi213_leaderboard_transfer_audit_60d.json",
            "frozen observed endpoint-component totals (raw endpoint captures not recovered)")
        original = read_json(path)
        rows = []
        fields = {
            "leaderboard_before": "leaderboard_pnl_before", "leaderboard_after": "leaderboard_pnl_after",
            "closed_realized_pnl": "closed_realized_pnl_usd", "open_cash_pnl": "open_cash_pnl_usd",
            "maker_rebate_usdc": "public_maker_rebate_usdc", "generic_reward_usdc": "public_generic_reward_usdc",
            "closed_complete": "closed_position_history_complete",
            "transfer_history_complete": "transfer_history_complete_within_public_500_row_limit",
        }
        for item in original["accounting"]["rows"]:
            rows.append({"alias": item["alias"],
                         "metadata": {key: item[key] for key in ("fresh_counts", "selection", "follow_count") if key in item},
                         "endpoint_components": {target: item["accounting"][source] for target, source in fields.items()}})
        self.json("accounting/endpoint_components.json", {"schema_version": 1, "rows": rows},
                  "accounting_endpoint_facts")

    def expansion(self):
        from analysis.studies.d1_rebuild.methods_expansion_evidence import candidate_records
        workspace = self.source / "artifacts/methods-expansion-20261112"
        entity_path = self.source_file(workspace / "ENTITY_EXCLUSIONS.json", "verified protocol entity exclusions")
        entity_digest = sha256(entity_path)
        excluded = set(read_json(entity_path)["excluded_wallets"])
        overlay_path = self.source_file(workspace / "STRICT_CLOCK_RECONCILIATION.json", "strict-clock normalization")
        for arm, store_path in (
            ("historical", self.source / "analysis/data/historical_event_store_v2.sqlite"),
            ("prospective60", self.source / "analysis/data/oos_event_store_60d_v1.sqlite"),
            ("prospective150", workspace / "derived/oos_event_store_150d_v1.sqlite"),
        ):
            context_path = self.source_file(
                workspace / f"contexts/{arm}/simulation_context.sqlite", "strict-clock normalized source facts")
            store_path = self.source_file(store_path, "wallet identity and study-window metadata")
            quote_index = self.source_file(workspace / f"QUOTE_INPUTS_{arm}.json", "quote input lineage")
            quote_path = self.source_file(
                workspace / read_json(quote_index)["lookup_database_file"], "frozen exact-token quote lookups")
            with readonly(store_path) as store:
                metadata = dict(store.execute("SELECT key,value FROM metadata"))
                wallets = [(unit, wallet) for unit, wallet in store.execute(
                    "SELECT wallet_id,wallet FROM source_wallets WHERE complete=1 ORDER BY wallet_id") if wallet not in excluded]
            units = {unit for unit, _ in wallets}
            slots = set()
            for path in sorted((workspace / f"contexts/{arm}").glob("selection_*.json.gz")):
                selection = read_json(path)
                if selection.get("entity_exclusions_sha256") != entity_digest:
                    continue
                self.source_file(path, "candidate tape trimming support, independently reranked in replay")
                slots.update((row["day"], row["unit"]) for row in selection["slots"] if row["unit"] in units)
            if not slots:
                invalid(f"no current entity-clean selection support for {arm}")
            prefix = f"expansion/{arm}"
            supported = self.lines(prefix + "/supported_slots.jsonl.gz", sorted(slots))
            with readonly(context_path) as db:
                db.execute("CREATE TEMP TABLE allowed(unit INTEGER PRIMARY KEY)")
                db.executemany("INSERT INTO allowed VALUES (?)", ((unit,) for unit in sorted(units)))
                db.execute("CREATE TEMP TABLE supported(day INTEGER,unit INTEGER,PRIMARY KEY(day,unit)) WITHOUT ROWID")
                db.executemany("INSERT INTO supported VALUES (?,?)", sorted(slots))
                scores = self.lines(prefix + "/scores.jsonl.gz", db.execute("""
                    SELECT s.* FROM score_facts s JOIN allowed a USING(unit)
                    ORDER BY unit,ts,resolution_id"""))

                def buys():
                    for unit in sorted(units):
                        yield [unit, [row[0] for row in db.execute(
                            "SELECT ts FROM trades WHERE unit=? AND side='BUY' ORDER BY ts,event_id", (unit,))]]
                buy_path = self.lines(prefix + "/buys.jsonl.gz", buys())
                calendar = self.lines(prefix + "/calendar.jsonl.gz", db.execute(
                    "SELECT day,MIN(ts) FROM trades JOIN allowed USING(unit) GROUP BY day ORDER BY day"))
                sell_clause = "OR t.side='SELL'" if arm == "historical" else ""
                trades = self.lines(prefix + "/trades.jsonl.gz", db.execute(f"""
                    SELECT t.* FROM trades t JOIN allowed a USING(unit)
                    WHERE (t.side='BUY' AND EXISTS(
                        SELECT 1 FROM supported s WHERE s.day=t.day AND s.unit=t.unit)) {sell_clause}
                    ORDER BY t.event_id"""))
            with readonly(quote_path) as db:
                def quotes():
                    for asset, condition, target, secondary, status, payload in db.execute(
                            "SELECT asset,condition_id,target,secondary,status,payload FROM quotes ORDER BY asset,condition_id,target,secondary"):
                        if status not in ("available", "empty"):
                            invalid("unexpected frozen quote lookup status")
                        value = json.loads(payload)
                        yield [asset, condition, target, secondary, status, value.get("observation")]
                quotes_path = self.lines(prefix + "/quotes.jsonl.gz", quotes())
            self.json(prefix + "/index.json", {
                "schema_version": 1, "arm": arm, "wallets": wallets,
                "start": int(metadata["start_ts"]), "end": int(metadata["end_ts"]),
                "score_start": int(metadata["score_since_ts"]),
                "scores": scores, "buys": buy_path, "calendar": calendar,
                "trades": trades, "supported_slots": supported, "quotes": quotes_path,
                "normalization": {
                    "strict_clock_overlay_sha256": sha256(overlay_path),
                    "entity_exclusions_sha256": entity_digest,
                    "source_context_sha256": sha256(context_path),
                    "scope": "Frozen strict-clock normalization is an input, not independently re-ingested by this replay.",
                },
            }, "expansion_" + arm, "expansion")
        cases = {}

        def collect(value):
            if isinstance(value, dict):
                if all(key in value for key in ("case_id", "evidence_file", "first_exit")):
                    cases[value["case_id"]] = value
                for child in value.values():
                    collect(child)
            elif isinstance(value, list):
                for child in value:
                    collect(child)

        for path in sorted((workspace / "reports").glob("D[1-4]_*.json")):
            self.source_file(path, "recorded failure-file index; summary values are not replay inputs")
            collect(read_json(path))
        failures = []
        for case in cases.values():
            if not case["first_exit"].get("quote_request_unavailable", 0):
                continue
            arm = "prospective150" if case["arm"] == "prospective120" else case["arm"]
            path = self.source_file(workspace / "evidence" / arm / case["evidence_file"], "case-specific recorded failed requests")
            signature = {key: case[key] for key in ("selection", "execution", "start", "end", "carry_from", "arm")}
            for row in candidate_records(path):
                if row["first_exit"] == "quote_request_unavailable":
                    failures.append({
                        "case": signature, "asset": row["asset"], "conditionId": row["conditionId"],
                        "target": row["target_ts"], "event_id": row["event_id"],
                        "source_evidence_sha256": sha256(path),
                        "recorded_error_sha256": hashlib.sha256(row.get("quote_error", "").encode()).hexdigest(),
                    })
        failures.extend(self.sell_failures())
        self.lines("expansion/recorded_quote_failures.jsonl.gz", failures, "frozen_quote_failures")

    def sell_failures(self):
        workspace = self.source / "artifacts/methods-expansion-20261112"
        report_path = self.source_file(workspace / "reports/D4_historical.json", "historical sell-failure index")
        result = read_json(report_path)["historical_sell_mirroring"]
        path = self.source_file(
            workspace / "evidence/historical" / result["evidence_file"], "recorded historical exit-quote failures")
        document = read_json(path)
        groups, failures = {}, []
        for row in document["records"]:
            sell = row.get("leader_sell_ts")
            if sell is None or sell + 3600 >= row["resolution_ts"]:
                continue
            key = row["asset"], row["conditionId"], sell + 3600
            groups.setdefault(key, []).append("exit_quote_error" in row)
            if "exit_quote_error" in row:
                failures.append({
                    "case": {"kind": "historical_sell"}, "asset": key[0], "conditionId": key[1],
                    "target": key[2], "event_id": None, "source_event_id": row["event_id"],
                    "source_evidence_sha256": sha256(path),
                    "recorded_error_sha256": hashlib.sha256(row["exit_quote_error"].encode()).hexdigest(),
                })
        if any(any(values) and not all(values) for values in groups.values()):
            invalid("ambiguous sell failure lookup: event-specific exit inputs are required")
        return failures

    def extend_bundle(self, previous, components, persistence_condition_map=None):
        previous = Bundle(previous).validate(components)
        self.source_file(previous.root / "input_manifest.json", "previous frozen normalized corpus")
        failures_name = previous.roles["frozen_quote_failures"]
        for record in previous.files.values():
            replace_position_facts = (persistence_condition_map is not None
                                      and record.get("role") in ("persistence_leaderboard", "persistence_random"))
            if record["path"] in (failures_name, "source_lineage.json") or replace_position_facts:
                continue
            source = previous.declared(record["path"])
            path = self.output / record["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(source, path)
            except OSError:
                shutil.copyfile(source, path)
            self.register(path, record.get("role"), record.get("schema"))
        parent = previous.manifest_sha256
        self.copy(previous.root / "input_manifest.json", f"lineage/input_manifest_{parent}.json", None)
        self.copy(previous.declared("source_lineage.json"), f"lineage/source_lineage_{parent}.json", None)
        failures = list(json_lines(previous.role("frozen_quote_failures")))
        if not any(row["case"].get("kind") == "historical_sell" for row in failures):
            failures.extend(self.sell_failures())
        self.lines(failures_name, failures, "frozen_quote_failures")
        if persistence_condition_map is not None:
            self.persistence(persistence_condition_map)
        self.input_revision = {
            "parent_manifest_sha256": previous.manifest_sha256,
            "reason": (
                "Replace persistence mapped facts using the explicitly supplied frozen condition map. Whether this reproduces the original normalization state must be established by numerical comparison. All unrelated facts and recorded request failures are preserved."
                if persistence_condition_map is not None else
                "Add separately tagged historical exit-request failures without changing source data or other normalized facts."),
        }

    def finish(self, components):
        contract = read_json(CONTRACT_PATH)
        manifest = {
            "schema_version": 1, "bundle_format": contract["bundle_format"],
            "contract_sha256": sha256(CONTRACT_PATH), "adapter_sha256": sha256(Path(__file__)),
            "available_components": components, "files": self.files,
            "input_file_count": len(self.files), "input_total_bytes": sum(row["bytes"] for row in self.files),
            "computational_scope": contract["scope"],
            "source_files": list(self.sources.values()),
            "input_revision": getattr(self, "input_revision", None),
            "blocked_components": [],
        }
        for text, record in self.sources.items():
            path = Path(text)
            if path.stat().st_size != record["bytes"] or sha256(path) != record["sha256"]:
                invalid(f"source changed while preparing normalized bundle: {path}")
        self.json("source_lineage.json", {
            "schema_version": 1, "adapter_sha256": sha256(Path(__file__)), "sources": list(self.sources.values())})
        # register() appended lineage; compute counts only after this final input is present.
        manifest["input_file_count"] = len(self.files)
        manifest["input_total_bytes"] = sum(row["bytes"] for row in self.files)
        write_json(self.output / "input_manifest.json", manifest)
        (self.output / "input_manifest.json").chmod(0o444)
        Bundle(self.output).validate(components)
        LOG.info("Bundle frozen files=%d bytes=%d manifest_sha256=%s",
                 len(self.files), manifest["input_total_bytes"], sha256(self.output / "input_manifest.json"))

    def study_declarations(self):
        roles = {row.get("role") for row in self.files}
        required = {"study_protocol", "capture_metadata", "entity_exclusions"}
        if required.issubset(roles):
            return
        if required & roles:
            invalid("cannot combine a partial old study declaration with newly captured declarations")
        self.copy(
            self.public / "analysis/metrics_v2/policy_freeze_20260522.json",
            "declarations/study_protocol.json", "study_protocol",
        )
        expansion = self.source / "artifacts/methods-expansion-20261112"
        self.copy(expansion / "ENTITY_EXCLUSIONS.json",
                  "declarations/entity_exclusions.json", "entity_exclusions")
        path = self.source_file(
            expansion / "MIGRATION_DATA_QUALITY.json", "recorded extension acquisition metadata")
        original = read_json(path)
        self.json("declarations/capture_metadata.json", {
            "schema_version": 1,
            "extension_first_observed_at": original["first_wallet_capture_at"],
            "source_capture_record_sha256": sha256(path),
        }, "capture_metadata")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--author-root", type=Path, required=True)
    parser.add_argument("--public-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--components", help="Comma-separated export scope; default is every declared component.")
    parser.add_argument("--base-bundle", type=Path,
                        help="Adopt an already frozen normalized corpus into a new bundle.")
    parser.add_argument("--base-contract", type=Path,
                        help="Exact prior contract needed to validate --base-bundle.")
    parser.add_argument("--clocks-fragment", type=Path)
    parser.add_argument("--audits-fragment", type=Path)
    parser.add_argument("--extend-bundle", type=Path,
                        help="Recover the separately tagged sell failures into a NEW revision of an existing frozen bundle.")
    parser.add_argument("--persistence-condition-map", type=Path,
                        help="Explicit immutable SQLite/JSON map for the original persistence audit; never inferred from the current author map.")
    args = parser.parse_args(argv)
    allowed = read_json(CONTRACT_PATH)["components"]
    components = args.components.split(",") if args.components else list(allowed)
    if any(name not in allowed for name in components):
        parser.error("unknown preparation component")
    if args.base_bundle:
        if args.base_contract is None:
            parser.error("--base-contract is required with --base-bundle")
        base, output = args.base_bundle.resolve(), args.out.resolve()
        if output.is_relative_to(base) or base.is_relative_to(output):
            parser.error("base and new normalized bundles must be disjoint")
    if ("persistence" in components and not args.base_bundle
            and not args.extend_bundle and args.persistence_condition_map is None):
        parser.error("--persistence-condition-map is required for persistence normalization")
    prep = Prepare(args.author_root, args.public_root, args.out)
    try:
        if args.base_bundle:
            prep.adopt_base(args.base_bundle, args.base_contract)
            for fragment in (args.clocks_fragment, args.audits_fragment):
                if fragment is not None:
                    prep.adopt_fragment(fragment)
            if "protocol" in components:
                prep.study_declarations()
            prep.finish(components)
            return 0
        if args.extend_bundle:
            prep.extend_bundle(args.extend_bundle, components, args.persistence_condition_map)
            prep.finish(components)
            return 0
        if "primary" in components:
            prep.follows()
        if "accounting" in components:
            prep.accounting()
        if "persistence" in components:
            prep.persistence(args.persistence_condition_map)
        if "scoring" in components:
            for arm in ("historical", "prospective"):
                name = f"scoring_source_inputs_{arm}_20261024.json.gz"
                prep.copy(prep.source / "artifacts/copy-revision-20261025/analysis/metrics_v2" / name,
                          "scoring/" + name, "scoring_" + arm)
        if "candidate" in components:
            prep.copy(prep.public / "analysis/metrics_v2/candidate_clock_20261025/candidate_clock_evidence_20261025.json.gz",
                      "candidate/original_candidate_facts.json.gz", "candidate_facts")
        if "churn" in components:
            path = prep.source_file(
                prep.source / "artifacts/methods-expansion-20261112/leaderboard_daily_derived.json", "normalized daily ranks")
            original = read_json(path)
            prep.json("churn/daily_ranks.json.gz", {
                "schema_version": 1,
                "snapshots": {day: {key: value for key, value in row.items()
                                    if key in ("tabs", "unavailable_prefixes")}
                              for day, row in original["snapshots"].items()},
            }, "daily_rank_facts")
        if "expansion" in components:
            prep.expansion()
        if "protocol" in components:
            prep.study_declarations()
        prep.finish(components)
    except BaseException:
        LOG.exception("Input preparation failed; new staging files retained for diagnosis")
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
