"""Export the fact tables of the FRL revision checks from the collection machine's stores.

Run on the data custodian's machine only (stores, raw pulls, and capture archives stay there).
Each subcommand writes a new folder of fact files and an EXPORT.json that records the command,
the UTC start and end times, the size and SHA-256 of every source it read, the counts it wrote,
and a self-check: the revision output is recomputed from the new facts alone (with the code of
tools/frl_r1_replay.py, which the offline runner also uses) and compared with the reference
JSON. Every step is logged with a UTC time stamp. tools/prepare_frl_r1_inputs.py copies these
folders into the data bundle. FACTS is the folder that mirrors the bundle root.

    python tools/export_frl_r1_facts.py captures --store V1_STORE --economics ECON --archive DIR --out FACTS/captures
    python tools/export_frl_r1_facts.py v1v2 --v1-store V1_STORE --repull DIR --condition-db CDB --out FACTS/v1_v2
    python tools/export_frl_r1_facts.py reruns --r1-root R1_ROOT --workspace W --v1-data-root V1 --work SCRATCH --out FACTS/reruns
    python tools/export_frl_r1_facts.py midrange --r1-root R1_ROOT --workspace W --v1-data-root V1 --work SCRATCH --out FACTS/midrange
    python tools/export_frl_r1_facts.py validation --sums pmxt_v2_SHA256SUMS.txt --work SCRATCH --out FACTS/book_validation
    python tools/export_frl_r1_facts.py receipts --r1-root R1_ROOT --v1-data-root V1 --work SCRATCH --out FACTS/receipts
    python tools/export_frl_r1_facts.py world-cup --audit-dir analysis/metrics_v2/l2_entry_book_20261130 --out FACTS/world_cup
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import sys
import tarfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from reproduce_copy_trading import Bundle, canonical, invalid, json_lines, read_json, sha256, write_json  # noqa: E402

LOG = logging.getLogger("export_frl_r1_facts")
REFERENCE = ROOT / "analysis/metrics_v2/frl_r1_book_check_20261202"
V1_CONTRACT_PATH = Path(__file__).with_name("copy_trading_reproduction_contract.json")
RERUNS = {  # name: (section, folder under R1_ROOT, store, overlay, run folder, reference output)
    "v2_inputs": ("6.2", "v1v2", "v2_store.sqlite", "STRICT_CLOCK_RECONCILIATION_v2.json", "rerun_v2",
                  "frl_r1_v1_v2_rerun.json"),
    "rebuild_taker": ("5.1", "rebuild_taker", "rebuild_store.sqlite", "STRICT_CLOCK_RECONCILIATION_rebuild.json",
                      "rerun", "frl_r1_rebuild_taker_rerun.json"),
    "rebuild_all_legs": ("5.1", "rebuild_all_legs", "rebuild_store.sqlite", "STRICT_CLOCK_RECONCILIATION_rebuild.json",
                         "rerun", "frl_r1_rebuild_all_legs_rerun.json"),
}
LEADERS = {"frl_r1_rerun_leaders.json": ("v2_inputs", "rebuild_taker"),
           "frl_r1_rerun_leaders_all_legs.json": ("rebuild_all_legs",)}
MIDRANGE_ECONOMICS = {"historical": "derived/historical_economics.sqlite",
                      "prospective60": "derived/prospective_economics.sqlite",
                      "prospective150": "derived/prospective_150d_economics.sqlite"}
RERUN_IGNORED = ("/created_utc", "/case_id", "/build")
MIDRANGE_IGNORED = ("/updated_utc", "/arms/*/quote_dependency_sha256", "/arms/*/*/case_id",
                    "/arms/*/*/evidence_sha256")


@contextmanager
def readonly(path: Path):
    connection = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True)
    connection.execute("PRAGMA temp_store=MEMORY")
    try:
        yield connection
    finally:
        connection.close()


class Export:
    def __init__(self, command: str, out: Path):
        self.out = Path(out).resolve()
        if self.out.exists():
            invalid(f"--out must be a new folder: {self.out}")
        self.out.mkdir(parents=True)
        self.root = self.out.parent
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)sZ %(levelname)s %(name)s %(message)s", force=True,
            handlers=[logging.StreamHandler(), logging.FileHandler(self.out / "export.log", encoding="utf-8")])
        logging.Formatter.converter = time.gmtime
        self.record = {"schema_version": 1, "command": command, "argv": sys.argv,
                       "exporter_sha256": sha256(Path(__file__)),
                       "started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "sources": [], "files": [], "counts": {}}
        LOG.info("Export %s into %s", command, self.out)

    def resolve(self, name: str) -> Path:
        """A bundle-relative name inside the folder that mirrors the bundle root."""
        path = self.root / name
        if not path.is_file():
            invalid(f"fact file missing: {name}")
        return path

    def name(self, relative: str) -> str:
        return f"{self.out.name}/{relative}"

    def source(self, path: Path, role: str) -> Path:
        path = Path(path).resolve()
        if not path.is_file():
            invalid(f"missing source ({role}): {path}")
        entry = {"role": role, "path": str(path), "bytes": path.stat().st_size, "sha256": sha256(path)}
        wal = Path(str(path) + "-wal")
        if wal.exists() and wal.stat().st_size:
            entry["wal_bytes"], entry["wal_sha256"] = wal.stat().st_size, sha256(wal)
        self.record["sources"].append(entry)
        LOG.info("Source %s: %s (%d bytes)", role, path, entry["bytes"])
        return path

    def _written(self, relative: str, rows: int | None = None) -> Path:
        path = self.out / relative
        entry = {"path": relative, "bytes": path.stat().st_size}
        if rows is not None:
            entry["rows"] = rows
        self.record["files"].append(entry)
        LOG.info("Wrote %s: %s%d bytes", relative, "" if rows is None else f"{rows:,} rows, ", entry["bytes"])
        return path

    def parquet(self, relative: str, columns: dict) -> Path:
        import pyarrow as pa
        import pyarrow.parquet as pq
        table = pa.table(columns)
        (self.out / relative).parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(table, self.out / relative, compression="zstd", compression_level=9,
                       use_dictionary=True, write_statistics=False)
        return self._written(relative, table.num_rows)

    def lines(self, relative: str, rows) -> str:
        """Canonical JSON lines, gzip with a fixed time stamp (the first-release fact format)."""
        path = self.out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        count = 0
        with path.open("wb") as raw, gzip.GzipFile(fileobj=raw, filename="", mode="wb", mtime=0) as zipped:
            for row in rows:
                zipped.write((canonical(list(row) if isinstance(row, tuple) else row) + "\n").encode())
                count += 1
        self._written(relative, count)
        return self.name(relative)

    def json(self, relative: str, value) -> str:
        (self.out / relative).parent.mkdir(parents=True, exist_ok=True)
        write_json(self.out / relative, value)
        self._written(relative)
        return self.name(relative)

    def finish(self, checks: dict) -> None:
        for entry in self.record["sources"]:
            path = Path(entry["path"])
            if path.stat().st_size != entry["bytes"]:
                invalid(f"source changed during the export: {path}")
        passed = all(check["passed"] for check in checks.values())
        self.record["self_check"] = {"passed": passed, "checks": checks}
        self.record["finished_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for row in self.record["files"]:
            row["sha256"] = sha256(self.out / row["path"])
        write_json(self.out / "EXPORT.json", self.record)
        if not passed:
            invalid(f"self-check failed: {checks}")
        LOG.info("Export complete; self-check passed")


def self_check(name: str, recomputed: dict, ignored=("/created_utc",)) -> dict:
    from reproduce_frl_r1 import compare
    result = compare(read_json(REFERENCE / name), recomputed, ignored)
    LOG.info("Self-check against %s: %d values, %d differences", name, result["checked_values"], len(result["failures"]))
    return {"reference": name, "ignored": list(ignored), "checked_values": result["checked_values"],
            "n_failures": len(result["failures"]), "failures": result["failures"][:20],
            "passed": not result["failures"]}


def v1_bundle(path: Path) -> Bundle:
    return Bundle(path, contract_path=V1_CONTRACT_PATH)


# ----------------------------------------------------------------------------------- captures

def captures(args) -> None:
    import numpy as np
    from analysis.studies.d1_rebuild import frl_r1_ranking_timing as rt
    from frl_r1_replay import capture_result

    export = Export("captures", args.out)
    store_path = export.source(args.store, "frozen v1 event store (Days 1-60)")
    economics_path = export.source(args.economics, "economics companion (average price of each scoring row)")
    with readonly(store_path) as store:
        store.execute("ATTACH DATABASE ? AS econ", (economics_path.as_uri() + "?mode=ro",))
        times = rt.ranking_times(store)
        wallet_index: dict[str, int] = {}
        rows = {"resolution_ts": [], "unit": [], "brier": [], "key": [], "price": []}
        for wallet, resolution_ts, brier, condition, asset, average in store.execute(
                """SELECT w.wallet, r.resolution_ts, r.brier, e.condition_id, e.asset, e.average_price
                   FROM resolution_events r JOIN source_wallets w USING(wallet_id)
                   JOIN econ.score_economics e USING(resolution_id) WHERE w.complete=1"""):
            wallet = wallet.lower()
            rows["unit"].append(wallet_index.setdefault(wallet, len(wallet_index)))
            rows["resolution_ts"].append(resolution_ts)
            rows["brier"].append(brier)
            rows["key"].append(rt.position_key(wallet, condition, asset))
            rows["price"].append(average)
    LOG.info("ranking times %d; scoring rows %d; wallets %d", len(times), len(rows["unit"]), len(wallet_index))
    window = [times[0] - rt.LOOKBACK <= ts < times[-1] for ts in rows["resolution_ts"]]
    wanted = {key for key, inside in zip(rows["key"], window) if inside}
    last_day = datetime.fromtimestamp(times[-1], timezone.utc).date()
    archives, day = [], rt.FIRST_CAPTURE
    while day <= last_day:
        path = args.archive / f"{day.isoformat()}.tar.xz"
        if path.exists():
            archives.append(export.source(path, "daily /positions capture archive"))
        day += timedelta(days=1)
    captured = defaultdict(list)
    started = time.time()
    for index, path in enumerate(archives, 1):
        matched = 0
        with tarfile.open(path, "r:xz") as tar:
            for member in tar:
                if not member.name.startswith("positions/") or not member.isfile():
                    continue
                document = json.load(tar.extractfile(member))
                captured_at = int(datetime.fromisoformat(document["captured_at"].replace("Z", "+00:00")).timestamp())
                wallet = str(document["wallet"]).lower()
                for position in document.get("positions", []):
                    if position.get("avgPrice") is None or not position.get("conditionId"):
                        continue
                    key = rt.position_key(wallet, str(position["conditionId"]), str(position["asset"]))
                    if key in wanted:
                        captured[key].append((captured_at, float(position["avgPrice"])))
                        matched += 1
        elapsed = time.time() - started
        LOG.info("[%d/%d] %s matched %d; positions seen %d; %.1f min; ETA %.1f min", index, len(archives), path.name,
                 matched, len(captured), elapsed / 60, elapsed / index * (len(archives) - index) / 60)
    export.json("ranking_times.json", {"ranking_times": times})
    export.parquet("scoring_rows.parquet", {
        "resolution_ts": np.array(rows["resolution_ts"], dtype=np.int64),
        "unit": np.array(rows["unit"], dtype=np.int32), "brier": np.array(rows["brier"], dtype=np.float64),
        "position_key": np.array(rows["key"], dtype=np.int64), "average_price": np.array(rows["price"], dtype=np.float64)})
    keys, stamps, prices = [], [], []
    for key in sorted(captured):
        for captured_at, price in captured[key]:
            keys.append(key)
            stamps.append(captured_at)
            prices.append(price)
    export.parquet("captured_prices.parquet", {
        "position_key": np.array(keys, dtype=np.int64), "captured_at": np.array(stamps, dtype=np.int64),
        "avg_price": np.array(prices, dtype=np.float64)})
    export.json("archives.json", {"archives": [path.name for path in archives]})
    export.record["counts"] = {"ranking_times": len(times), "scoring_rows": len(rows["unit"]),
                               "scored_in_window": sum(window), "wallets": len(wallet_index),
                               "archives": len(archives), "positions_in_any_capture": len(captured),
                               "capture_rows": len(keys)}
    recomputed = capture_result(export.resolve, export.out.name)
    export.finish({"captures": self_check("frl_r1_capture_check.json", recomputed)})


# --------------------------------------------------------------------------------------- v1v2

V1V2_SCHEMA = [("wallet_index", "int16")] + [
    (f"{label}_{field}", kind) for label in ("v1", "v2")
    for field, kind in (("present", "bool"), ("avg_price", "float64"), ("total_bought", "float64"),
                        ("realized_pnl", "float64"), ("outcome", "string"), ("payout", "float64"))
] + [("v2_status", "string")]


def buy_keys(rows) -> dict[int, int]:
    """Strict -> loose trade key of the BUY trades on the v1 dates (frl_r1_v1_v2_compare.compare_trades)."""
    from analysis.studies.d1_rebuild import frl_r1_v1_v2_compare as vc
    keyed = {}
    for row in rows:
        if vc.V1_START <= int(row["timestamp"]) <= vc.V1_END and str(row["side"]).upper() == "BUY":
            keyed[vc.trade_key(row)] = vc.short_hash(str(row["transactionHash"]).lower(), str(row["asset"]),
                                                     int(row["timestamp"]))
    return keyed


def v1v2(args) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq
    from analysis.studies.d1_rebuild import frl_r1_v1_v2_compare as vc
    from analysis.studies.d1_rebuild.oos_sqlite_study import load_condition_records
    from analysis.studies.d1_rebuild.simulator_v2 import _condition_outcome
    from frl_r1_replay import v1v2_results

    export = Export("v1v2", args.out)
    store_path = export.source(args.v1_store, "frozen v1 event store (wallet list, complete flags, v1 artifacts)")
    condition_path = export.source(args.condition_db, "frozen condition-resolution map")
    artifacts = vc.v1_artifacts(store_path)
    with readonly(store_path) as v1:
        complete = {wallet.lower(): bool(flag) for wallet, flag in v1.execute("SELECT wallet, complete FROM source_wallets")}
    done = vc.complete_v2_wallets(args.repull)
    wallets = sorted(set(artifacts) & done)
    LOG.info("v1 wallets %d; v2 complete %d; compared %d", len(artifacts), len(done), len(wallets))
    condition_db = sqlite3.connect(f"file:{condition_path}?mode=ro", uri=True)
    types = {"bool": pa.bool_, "int16": pa.int16, "float64": pa.float64, "string": pa.string}
    schema = pa.schema([(name, types[kind]()) for name, kind in V1V2_SCHEMA])
    parquet_path = export.out / "scored_positions.parquet"
    writer = pq.ParquetWriter(parquet_path, schema, compression="zstd", compression_level=9,
                              use_dictionary=True, write_statistics=False)
    digest_rows, raw, total = [], [], 0
    columns = defaultdict(list)

    def flush():
        nonlocal total
        if columns["wallet_index"]:
            writer.write_table(pa.table({name: columns[name] for name, _ in V1V2_SCHEMA}, schema=schema))
            total += len(columns["wallet_index"])
            columns.clear()

    started = time.time()
    for index, wallet in enumerate(wallets, 1):
        s1, s2 = buy_keys(vc.stream(artifacts[wallet], "trades")), buy_keys(vc.v2_trades(args.repull, wallet))
        entry = {"index": index, "complete": bool(complete.get(wallet))}
        for label, keyed in (("v1", s1), ("v2", s2)):
            entry[f"{label}_buy_keys"] = len(keyed)
            entry[f"{label}_keys_sha256"] = hashlib.sha256(",".join(map(str, sorted(keyed))).encode()).hexdigest()
        if (entry["v1_keys_sha256"] == entry["v2_keys_sha256"]) != (s1.keys() == s2.keys()):
            invalid(f"wallet {index}: digest equality disagrees with the key comparison")
        loose1, loose2 = set(s1.values()), set(s2.values())
        entry["v1_only_near_match_in_v2"] = sum(s1[k] in loose2 for k in s1.keys() - s2.keys())
        entry["v2_only_near_match_in_v1"] = sum(s2[k] in loose1 for k in s2.keys() - s1.keys())
        digest_rows.append(entry)
        del s1, s2, loose1, loose2
        v1_pos = list(vc.stream(artifacts[wallet], "closed_positions"))
        v2_pos = vc.v2_positions(args.repull, wallet)
        raw.append({"index": index, "v1_artifact_sha256": sha256(artifacts[wallet]),
                    "v2_trades_sha256": sha256(args.repull / "taker_positions" / "trades_taker" / f"{wallet}.jsonl.gz"),
                    "v2_positions_sha256": sha256(args.repull / "taker_positions" / "positions" / f"{wallet}.json.gz")})
        conditions = {str(r.get("conditionId", "")).lower() for r in v1_pos + v2_pos if r.get("conditionId")}
        scored = vc.scored_condition_set(condition_path, conditions)
        k1, k2 = vc.keyed_positions(v1_pos, scored), vc.keyed_positions(v2_pos, scored)
        rows1 = {(str(r.get("conditionId", "")).lower(), str(r["asset"])): r for r in v1_pos
                 if r.get("avgPrice") is not None and str(r.get("conditionId", "")).lower() in scored}
        rows2 = {(str(r.get("conditionId", "")).lower(), str(r["asset"])): r for r in v2_pos
                 if r.get("avgPrice") is not None and str(r.get("conditionId", "")).lower() in scored}
        refs = load_condition_records(condition_db, {condition for condition, _ in k1.keys() | k2.keys()})
        payout = lambda r: (_condition_outcome(refs[str(r["conditionId"]).lower()], str(r.get("outcome", "")),
                                               r.get("outcomeIndex"))
                            if str(r["conditionId"]).lower() in refs else None)
        statuses = Counter(str(r.get("status")) for r in v2_pos if str(r.get("conditionId", "")).lower() in scored)
        entry["v2_scored_rows_by_status"] = dict(sorted(statuses.items()))
        for key in sorted(k1.keys() | k2.keys()):
            columns["wallet_index"].append(index)
            for label, fields, row in (("v1", k1.get(key), rows1.get(key)), ("v2", k2.get(key), rows2.get(key))):
                columns[f"{label}_present"].append(fields is not None)
                columns[f"{label}_avg_price"].append(fields["avgPrice"] if fields else None)
                columns[f"{label}_total_bought"].append(fields["totalBought"] if fields else None)
                columns[f"{label}_realized_pnl"].append(fields["realizedPnl"] if fields else None)
                columns[f"{label}_outcome"].append(fields["outcome"] if fields else None)
                value = payout(row) if row is not None else None
                columns[f"{label}_payout"].append(None if value is None else float(value))
            columns["v2_status"].append(rows2[key].get("status") if key in rows2 else None)
        del v1_pos, v2_pos, k1, k2, rows1, rows2
        if len(columns["wallet_index"]) >= 200_000:
            flush()
        if index % 50 == 0 or index == len(wallets):
            elapsed = time.time() - started
            LOG.info("[%d/%d] positions so far %d; %.1f min; ETA %.1f min", index, len(wallets),
                     total + len(columns["wallet_index"]), elapsed / 60, elapsed / index * (len(wallets) - index) / 60)
    flush()
    writer.close()
    export._written("scored_positions.parquet", total)
    condition_db.close()
    export.json("wallets.json", {
        "scope": "One record per compared wallet (by index; addresses are not exported): the BUY trade keys on the "
                 "v1 dates in each source (count and SHA-256 of the sorted key list) and the v2 scoring rows by status.",
        "v1_wallets": len(artifacts), "v2_complete_wallets": len(done), "wallets": digest_rows})
    export.json("raw_files.json", {"scope": "SHA-256 of the raw files read for each wallet (by index).", "wallets": raw})
    export.record["counts"] = {"compared_wallets": len(wallets), "scored_position_keys": total}
    keys_doc, bands_doc = v1v2_results(export.resolve, export.out.name)
    export.finish({"keys": self_check("frl_r1_v1_v2_keys.json", keys_doc, ("/created_utc", "/positions_all")),
                   "bands": self_check("frl_r1_v1_v2_bands.json", bands_doc)})


# -------------------------------------------------------------------------- reruns (S11)

def context_facts(export: Export, folder: str, context_path: Path, store_path: Path, selections: list[Path],
                  entity_path: Path, overlay_path: Path, lookups: Path, arm: str) -> str:
    """The first-release expansion fact layout (prepare_copy_trading_inputs.Prepare.expansion) for one context."""
    entity_digest = sha256(entity_path)
    excluded = set(read_json(entity_path)["excluded_wallets"])
    with readonly(store_path) as store:
        metadata = dict(store.execute("SELECT key,value FROM metadata"))
        wallets = [(unit, wallet) for unit, wallet in store.execute(
            "SELECT wallet_id,wallet FROM source_wallets WHERE complete=1 ORDER BY wallet_id") if wallet not in excluded]
    units = {unit for unit, _ in wallets}
    slots = set()
    for path in selections:
        selection = read_json(path)
        if selection.get("entity_exclusions_sha256") != entity_digest:
            continue
        export.source(path, f"{folder}: selection (candidate-trade support, recomputed in the replay)")
        slots.update((row["day"], row["unit"]) for row in selection["slots"] if row["unit"] in units)
    if not slots:
        invalid(f"{folder}: no selection with the current entity exclusions")
    supported = export.lines(f"{folder}/supported_slots.jsonl.gz", sorted(slots))
    with readonly(context_path) as db:
        db.execute("CREATE TEMP TABLE allowed(unit INTEGER PRIMARY KEY)")
        db.executemany("INSERT INTO allowed VALUES (?)", ((unit,) for unit in sorted(units)))
        db.execute("CREATE TEMP TABLE supported(day INTEGER,unit INTEGER,PRIMARY KEY(day,unit)) WITHOUT ROWID")
        db.executemany("INSERT INTO supported VALUES (?,?)", sorted(slots))
        scores = export.lines(f"{folder}/scores.jsonl.gz", db.execute(
            "SELECT s.* FROM score_facts s JOIN allowed a USING(unit) ORDER BY unit,ts,resolution_id"))

        def buys():
            for unit in sorted(units):
                yield [unit, [row[0] for row in db.execute(
                    "SELECT ts FROM trades WHERE unit=? AND side='BUY' ORDER BY ts,event_id", (unit,))]]
        buy_path = export.lines(f"{folder}/buys.jsonl.gz", buys())
        calendar = export.lines(f"{folder}/calendar.jsonl.gz", db.execute(
            "SELECT day,MIN(ts) FROM trades JOIN allowed USING(unit) GROUP BY day ORDER BY day"))
        trades = export.lines(f"{folder}/trades.jsonl.gz", db.execute("""
            SELECT t.* FROM trades t JOIN allowed a USING(unit)
            WHERE t.side='BUY' AND EXISTS(SELECT 1 FROM supported s WHERE s.day=t.day AND s.unit=t.unit)
            ORDER BY t.event_id"""))
    quotes = export.lines(f"{folder}/quotes.jsonl.gz", lookup_rows(lookups))
    return export.json(f"{folder}/index.json", {
        "schema_version": 1, "arm": arm, "wallets": wallets,
        "start": int(metadata["start_ts"]), "end": int(metadata["end_ts"]),
        "score_start": int(metadata["score_since_ts"]),
        "scores": scores, "buys": buy_path, "calendar": calendar, "trades": trades,
        "supported_slots": supported, "quotes": quotes,
        "normalization": {
            "strict_clock_overlay_sha256": sha256(overlay_path), "entity_exclusions_sha256": entity_digest,
            "source_context_sha256": sha256(context_path),
            "scope": "Frozen strict-clock normalization is an input, not independently re-ingested by this replay."},
    })


def lookup_rows(path: Path):
    with readonly(path) as db:
        for asset, condition, target, secondary, status, payload in db.execute(
                "SELECT asset,condition_id,target,secondary,status,payload FROM quotes "
                "ORDER BY asset,condition_id,target,secondary"):
            if status not in ("available", "empty"):
                invalid("unexpected recorded quote lookup status")
            yield [asset, condition, target, secondary, status, json.loads(payload).get("observation")]


def single(pattern_dir: Path, pattern: str) -> Path:
    found = sorted(pattern_dir.glob(pattern))
    if len(found) != 1:
        invalid(f"expected one {pattern} in {pattern_dir}, found {len(found)}")
    return found[0]


def reruns(args) -> None:
    from frl_r1_replay import V1Baseline, leaders_document, replay_rerun

    export = Export("reruns", args.out)
    entity = export.source(args.workspace / "ENTITY_EXCLUSIONS.json", "entity exclusions")
    for name, (section, folder, store, overlay, run, _) in RERUNS.items():
        base = args.r1_root / folder
        context_dir = base / run / "context"
        context = export.source(context_dir / "simulation_context.sqlite", f"{name}: simulation context of the rerun")
        store_path = export.source(base / store, f"{name}: event store of the rerun (wallet list and window)")
        overlay_path = export.source(base / overlay, f"{name}: strict-clock overlay of the rerun")
        lookups = export.source(single(base / run / "quote_cache", "quote_lookup_*.sqlite"),
                                f"{name}: quote lookups recorded by the rerun's price client")
        LOG.info("Exporting rerun facts %s", name)
        context_facts(export, name, context, store_path, sorted(context_dir.glob("selection_*.json.gz")),
                      entity, overlay_path, lookups, "prospective60")
        build = base / "rebuild_store_build.json" if folder.startswith("rebuild") else base / "v2_store_build.json"
        export.source(build, f"{name}: store build record (provenance; not a replay input)")
        export.json(f"{name}/store_build.json", read_json(build))
    rows = {entry["path"]: entry.get("rows") for entry in export.record["files"]}
    export.record["counts"] = {name: {kind: rows[f"{name}/{kind}.jsonl.gz"] for kind in
                                      ("scores", "trades", "quotes", "supported_slots")} for name in RERUNS}
    v1 = V1Baseline(v1_bundle(args.v1_data_root), args.work)
    checks, accepted = {}, {}
    for name, (section, *_, reference) in RERUNS.items():
        document, accepted[name] = replay_rerun(export.resolve, name, v1, args.work, section)
        checks[name] = self_check(reference, document, RERUN_IGNORED)
    for reference, names in LEADERS.items():
        checks[reference] = self_check(reference, leaders_document(v1, {n: accepted[n] for n in names}))
    export.finish(checks)


# ------------------------------------------------------------------------- midrange (S12)

def midrange(args) -> None:
    from frl_r1_replay import midrange_document, replay_midrange_arm

    export = Export("midrange", args.out)
    bundle = v1_bundle(args.v1_data_root)
    arms = {}
    for arm, economics_rel in MIDRANGE_ECONOMICS.items():
        LOG.info("Exporting midrange facts %s", arm)
        v1_index_path = bundle.role("expansion_" + arm)
        v1_index = read_json(v1_index_path)
        v1_slots = {tuple(row) for row in json_lines(bundle.declared(v1_index["supported_slots"]))}
        units = {unit for unit, _ in v1_index["wallets"]}
        economics = export.source(args.workspace / economics_rel, f"{arm}: economics companion (average prices)")
        identities = [row[0] for row in json_lines(bundle.declared(v1_index["scores"]))]
        with readonly(economics) as db:
            db.execute("CREATE TEMP TABLE wanted(resolution_id INTEGER PRIMARY KEY)")
            db.executemany("INSERT OR IGNORE INTO wanted VALUES (?)", ((i,) for i in identities))
            found = dict(db.execute("""SELECT w.resolution_id, e.average_price FROM wanted w
                                       JOIN score_economics e USING(resolution_id)"""))
            repeated = db.execute("""SELECT COUNT(*) FROM (SELECT resolution_id FROM score_economics
                                     WHERE resolution_id IN (SELECT resolution_id FROM wanted)
                                     GROUP BY resolution_id HAVING COUNT(*) > 1)""").fetchone()[0]
        if repeated:
            invalid(f"{arm}: a score row has two economics records")
        prices = export.lines(f"{arm}/average_prices.jsonl.gz", ([i, found.get(i)] for i in identities))
        slots = set()
        for path in sorted((args.r1_root / "midrange/contexts" / arm).glob("selection_*.json.gz")):
            export.source(path, f"{arm}: selection of the midrange run")
            slots.update((row["day"], row["unit"]) for row in read_json(path)["slots"] if row["unit"] in units)
        extra = sorted(slots - v1_slots)
        supported = export.lines(f"{arm}/supported_slots.jsonl.gz", extra)
        context = export.source(args.workspace / "contexts" / arm / "simulation_context.sqlite",
                                f"{arm}: frozen simulation context (source of the extra candidate trades)")
        with readonly(context) as db:
            db.execute("CREATE TEMP TABLE extra(day INTEGER,unit INTEGER,PRIMARY KEY(day,unit)) WITHOUT ROWID")
            db.executemany("INSERT INTO extra VALUES (?,?)", extra)
            trades = export.lines(f"{arm}/trades.jsonl.gz", db.execute("""
                SELECT t.* FROM trades t WHERE t.side='BUY'
                AND EXISTS(SELECT 1 FROM extra x WHERE x.day=t.day AND x.unit=t.unit) ORDER BY t.event_id"""))
        lookups = export.source(single(args.r1_root / "midrange/quote_cache" / arm, "quote_lookup_*.sqlite"),
                                f"{arm}: quote lookups recorded by the midrange run's price client")
        quotes = export.lines(f"{arm}/quotes.jsonl.gz", lookup_rows(lookups))
        export.json(f"{arm}/index.json", {
            "schema_version": 1, "arm": arm, "first_release_index": f"expansion/{arm}/index.json",
            "first_release_index_sha256": sha256(v1_index_path),
            "average_prices": prices, "supported_slots": supported, "trades": trades, "quotes": quotes,
            "scope": "Adds to the first-release facts of this arm: the average price of each score row "
                     "(by resolution_id), the unit-days that only the midrange rule selects with their buy trades, "
                     "and the quote lookups of the midrange run."})
        export.record["counts"][arm] = {"score_rows": len(identities), "without_average_price":
                                        sum(found.get(i) is None for i in identities), "extra_slots": len(extra)}
    for arm in MIDRANGE_ECONOMICS:
        arms[arm] = replay_midrange_arm(export.resolve, bundle, arm, args.work)
    export.finish({"midrange": self_check("frl_r1_midrange_summary.json", midrange_document(arms), MIDRANGE_IGNORED)})


# ------------------------------------------------------------- rebuild-accuracy check (S3)

def pair_rows(con, hour: str, paths: list[str], min_gap: int, max_gap: int) -> set[tuple[str, int]]:
    """(file, row number) of each snapshot pair S1, S2, as frl_r1_book_validation.validate_hour forms them."""
    books = con.execute(f"""
        SELECT asset_id, epoch_ms(timestamp_received) AS t_ms, filename, file_row_number
        FROM read_parquet({paths!r}, filename = true, file_row_number = true)
        WHERE event_type = 'book' ORDER BY asset_id, t_ms, filename, file_row_number""").fetchall()
    by_asset = defaultdict(list)
    for row in books:
        by_asset[str(row[0])].append(row)
    keep = set()
    for rows in by_asset.values():
        in_hour = [r for r in rows if r[2] == paths[-1]]
        if not in_hour:
            continue
        s2 = in_hour[-1]
        earlier = [r for r in rows if min_gap * 60_000 <= s2[1] - r[1] <= max_gap * 60_000]
        if earlier:
            keep |= {(earlier[-1][2], earlier[-1][3]), (s2[2], s2[3])}
    return keep


def validation(args) -> None:
    import duckdb
    import requests
    from analysis.studies.d1_rebuild import frl_r1_book_validation as bv
    from analysis.studies.d1_rebuild.frl_r1_book_extract import SUMS_SHA256, URL, download, file_name, load_sums
    from frl_r1_replay import VALIDATION_RUNS, hours_back, validation_records, validation_results

    export = Export("validation", args.out)
    sums_path = export.source(args.sums, "PMXT v2 SHA256SUMS list (as downloaded on 2026-12-02)")
    if sha256(sums_path) != SUMS_SHA256:
        invalid("the SHA256SUMS list differs from the pinned copy")
    sums = load_sums(sums_path)
    hours = bv.draw_hours(sums)
    runs = sorted(set(VALIDATION_RUNS.values()))
    LOG.info("drawn hours %s; runs %s", hours, runs)
    args.work.mkdir(parents=True)
    con, session = duckdb.connect(), requests.Session()
    raw, full_records = [], {run: [] for run in runs}
    (export.out / "hours").mkdir()
    for hour in hours:
        needed = hours_back(hour, max(previous for *_, previous in runs))
        local = {}
        for h in needed:
            if file_name(h) not in sums:
                LOG.warning("%s is not in the checksum list; skipped", h)
                continue
            path = args.work / file_name(h)
            status, digest, size = download(session, URL.format(name=file_name(h)), path)
            if status != 200 or digest != sums[file_name(h)]:
                invalid(f"download or checksum failed for {h}: HTTP {status}")
            raw.append({"hour": h, "url": URL.format(name=file_name(h)), "bytes": size, "sha256": digest})
            LOG.info("downloaded %s (%d bytes; SHA-256 equals the published value)", h, size)
            local[h] = str(path)
            time.sleep(1.0)
        keep, sampled = set(), set()
        for run in runs:
            min_gap, max_gap, previous = run
            paths = [local[h] for h in hours_back(hour, previous) if h in local]
            records = validation_records(con, hour, paths, min_gap, max_gap)
            full_records[run] += records
            sampled |= {r["asset_id"] for r in records}
            keep |= pair_rows(con, hour, paths, min_gap, max_gap)
        con.execute("CREATE OR REPLACE TEMP TABLE sampled(asset_id VARCHAR PRIMARY KEY)")
        con.executemany("INSERT INTO sampled VALUES (?)", [(a,) for a in sorted(sampled)])
        for h, path in local.items():
            con.execute("CREATE OR REPLACE TEMP TABLE pair_rows(file_row_number BIGINT PRIMARY KEY)")
            numbers = [(n,) for f, n in sorted(keep) if f == path]
            if numbers:
                con.executemany("INSERT INTO pair_rows VALUES (?)", numbers)
            target = export.out / "hours" / f"{h}.parquet"
            con.execute(f"""
                COPY (
                    SELECT asset_id, timestamp_received, event_type,
                           CASE WHEN s.asset_id IS NULL THEN NULL ELSE bids END AS bids,
                           CASE WHEN s.asset_id IS NULL THEN NULL ELSE asks END AS asks,
                           price, size, side
                    FROM read_parquet('{path}', file_row_number = true) r
                    LEFT JOIN sampled s USING(asset_id)
                    WHERE s.asset_id IS NOT NULL OR (r.event_type = 'book'
                          AND r.file_row_number IN (SELECT file_row_number FROM pair_rows))
                    ORDER BY r.file_row_number
                ) TO '{target}' (FORMAT PARQUET, COMPRESSION ZSTD)""")
            export._written(f"hours/{h}.parquet")
            Path(path).unlink()
        LOG.info("%s: sampled assets %d; pair rows %d", hour, len(sampled), len(keep))
    export.json("raw_hours.json", {"scope": "PMXT v2 hour files read for the drawn hours (deleted after the extract).",
                                   "hours": raw})
    export.record["counts"] = {"drawn_hours": hours, "hour_files": len(raw),
                               "records": {f"{a}-{b} min, {p} previous": len(full_records[(a, b, p)])
                                           for a, b, p in runs}}
    checks = {}
    resolve = lambda name: sums_path if name == "order_book/pmxt_v2_SHA256SUMS.txt" else export.resolve(name)
    offline = validation_results(resolve, export.out.name)
    for output, document in offline.items():
        run = VALIDATION_RUNS[output]
        full = {"records": full_records[run]}
        from reproduce_frl_r1 import compare
        same = compare(full, {"records": document["records"]})
        checks[f"{output} (extract equals full hours)"] = {"checked_values": same["checked_values"],
                                                         "n_failures": len(same["failures"]),
                                                         "failures": same["failures"][:20], "passed": not same["failures"]}
        checks[output] = self_check(output, document)
    export.finish(checks)


# --------------------------------------------------------------------------- receipt check (S6)

def receipts(args) -> None:
    import tempfile
    from types import SimpleNamespace
    from analysis.studies.d1_rebuild import frl_r1_entry_timing, frl_r1_other_buyers
    from frl_r1_replay import leader_addresses, receipt_result

    export = Export("receipts", args.out)
    ledger = export.source(args.r1_root / "inputs/complete_wallets_ledger.json.gz", "Days 1-60 follow ledger")
    evidence = export.source(args.r1_root / "inputs/candidate_clock_evidence_20261025.json.gz", "candidate evidence")
    books = export.source(REFERENCE / "frl_r1_book_check_records.json.gz", "R1 book-check records (30 minutes)")
    feeds = args.r1_root / "market_trades/markets"
    aliases = leader_addresses(ledger, v1_bundle(args.v1_data_root).role("follows_prospective"))
    replies = []
    original = frl_r1_entry_timing.RPC

    class RecordingRPC(original):
        def post(self, method, params):
            result = super().post(method, params)
            replies.append({"method": method, "params": params, "result": result})
            return result

    args.work.mkdir(parents=True)
    frl_r1_entry_timing.RPC = RecordingRPC
    try:
        with tempfile.TemporaryDirectory() as scratch:
            alias_map = Path(scratch) / "leader_alias_map.json"
            alias_map.write_text(json.dumps(aliases), encoding="utf-8")
            frl_r1_other_buyers.run_receipts(SimpleNamespace(
                ledger=ledger, evidence=evidence, feeds=feeds, alias_map=alias_map, book_records=books,
                out=args.work / "online.json"))
    finally:
        frl_r1_entry_timing.RPC = original
    export.json("rpc_replies.json", {
        "rpc": frl_r1_entry_timing.RPC_URL, "recorded_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scope": "Every Polygon JSON-RPC reply that the Section 3.2 receipt check read (transaction receipts, and "
                 "block headers where a receipt's logs did not give one block time).", "replies": replies})
    export.record["counts"] = {"rpc_replies": len(replies)}
    online = read_json(args.work / "online.json")
    offline = receipt_result(export.resolve, ledger, evidence, feeds, aliases, books, args.work / "offline.json",
                             export.out.name)
    export.finish({"online": self_check("frl_r1_receipt_check.json", online),
                   "offline": self_check("frl_r1_receipt_check.json", offline)})


# ------------------------------------------------------------------------ World Cup check (S13)

def world_cup(args) -> None:
    from frl_r1_replay import world_cup_result

    export = Export("world_cup", args.out)
    for name in ("l2_entry_book_audit_20261130_follows.json.gz", "l2_entry_book_audit_20261130.json"):
        source = export.source(args.audit_dir / name, "World Cup order-book audit output (2026-12-01)")
        (export.out / name).write_bytes(source.read_bytes())
        export._written(name)
    document = world_cup_result(export.resolve, read_json(REFERENCE / "frl_r1_book_check_records.json.gz"),
                                export.out.name)
    export.finish({"world_cup": self_check("frl_r1_world_cup_cross_check.json", document)})


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("captures")
    one.add_argument("--store", type=Path, required=True)
    one.add_argument("--economics", type=Path, required=True)
    one.add_argument("--archive", type=Path, required=True)
    two = sub.add_parser("v1v2")
    two.add_argument("--v1-store", type=Path, required=True)
    two.add_argument("--repull", type=Path, required=True)
    two.add_argument("--condition-db", type=Path, required=True)
    for name in ("reruns", "midrange"):
        command = sub.add_parser(name)
        command.add_argument("--r1-root", type=Path, required=True)
        command.add_argument("--workspace", type=Path, required=True)
        command.add_argument("--v1-data-root", type=Path, required=True)
        command.add_argument("--work", type=Path, required=True, help="new scratch folder for the self-check replay")
    three = sub.add_parser("validation")
    three.add_argument("--sums", type=Path, required=True)
    three.add_argument("--work", type=Path, required=True, help="new scratch folder for the downloaded hours")
    four = sub.add_parser("receipts")
    four.add_argument("--r1-root", type=Path, required=True)
    four.add_argument("--v1-data-root", type=Path, required=True)
    four.add_argument("--work", type=Path, required=True)
    five = sub.add_parser("world-cup")
    five.add_argument("--audit-dir", type=Path, required=True, help="analysis/metrics_v2/l2_entry_book_20261130")
    for command in sub.choices.values():
        command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    {"captures": captures, "v1v2": v1v2, "reruns": reruns, "midrange": midrange, "validation": validation,
     "receipts": receipts, "world-cup": world_cup}[args.command](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
