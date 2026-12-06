"""Resumable v2 extension capture and explicit overlap-field reconciliation."""
from __future__ import annotations

import argparse
import gzip
import io
import json
import logging
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import ijson
import requests

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.clients.data_api_v2 import APIContractError, DataAPIv2
from analysis.studies.d1_rebuild.methods_expansion_common import (
    atomic_json, canonical_hash, file_record, read_json, readonly, require_disk,
    setup_logging, sha256_file, utc_now,
)
from analysis.studies.d1_rebuild.methods_expansion_evidence import capture_header

logger = logging.getLogger("methods_collection")
START, END, BASELINE_END = 1784678400, 1792454399, 1784678399


def write_capture(path: Path, payload: dict):
    temporary = path.with_name(path.name + f".tmp.{os.getpid()}")
    try:
        with temporary.open("wb") as raw:
            with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as compressed:
                with io.TextIOWrapper(compressed, encoding="utf-8", newline="\n") as handle:
                    json.dump(payload, handle, separators=(",", ":"), allow_nan=False)
                    handle.write("\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def collect_one(wallet: str, workspace: Path, capture_id: str, expected_hash: str | None = None) -> dict:
    directory = workspace / "raw_v2" / capture_id
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{wallet}.json.gz"
    if target.is_file():
        digest = sha256_file(target)
        if expected_hash is not None and digest != expected_hash:
            raise ValueError(f"prior captured bytes changed: {target.name}")
        if expected_hash is None:
            with gzip.open(target, "rb") as handle:
                for _ in iter(lambda: handle.read(4 * 1024 * 1024), b""):
                    pass
        existing = capture_header(target)
        if (existing.get("wallet") != wallet or existing.get("window") != [START, END]
                or not existing.get("complete")):
            raise ValueError(f"unusable prior checkpoint: {target.name}")
        return {"wallet": wallet, "path": str(target), "reused": True,
                "sha256": digest, "bytes": target.stat().st_size,
                "seconds": existing["elapsed_seconds"], "trades": existing["trade_collection"]["rows"],
                "positions": existing["position_collection"]["unique_positions"], "requests": existing["requests"]}
    require_disk(workspace)
    response_records = []

    def sink(request: dict, response: dict):
        response_records.append({**request, "payload_sha256": canonical_hash(response)})

    client = DataAPIv2(response_sink=sink)
    started = time.monotonic()
    trades, trade_meta = client.trades(user=wallet, start=START, end=END)
    positions, position_meta = client.positions(wallet)
    payload = {
        "schema_version": 1, "wallet": wallet, "window": [START, END],
        "captured_at": utc_now(), "elapsed_seconds": time.monotonic() - started,
        "complete": True, "requests": client.calls,
        "producer_sha256": sha256_file(Path(__file__)),
        "client_sha256": sha256_file(ROOT / "analysis/clients/data_api_v2.py"),
        "supporting_source_sha256": sha256_file(ROOT / "analysis/studies/d1_rebuild/methods_expansion_evidence.py"),
        "trade_collection": trade_meta, "position_collection": position_meta,
        "response_records": response_records, "trades": trades, "positions": positions,
        "capture_semantics": "Current public v2 histories captured after study end; not proof of first historical API availability.",
    }
    write_capture(target, payload)
    return {"wallet": wallet, "path": str(target), "reused": False,
            "sha256": sha256_file(target), "bytes": target.stat().st_size,
            "seconds": payload["elapsed_seconds"], "trades": len(trades),
            "positions": len(positions), "requests": client.calls}


def overlap_audit(root: Path, records: list[dict], workspace: Path) -> dict:
    output = {"wallets": [], "scope": "Overlap reconciliation, not an assertion that current v2 position economics equal earlier v1 captures."}
    with readonly(root / "analysis/data/oos_event_store_60d_v1.sqlite") as db:
        paths = dict(db.execute("SELECT wallet,artifact FROM source_wallets"))
    with readonly(root / "analysis/data/condition_resolution_map_v2.sqlite") as conditions:
        for record in records[:10]:
            wallet = record["wallet"]
            payload = read_json(Path(record["path"]))
            current = {(row["conditionId"], row["asset"]): row for row in payload["positions"]}
            counts = {"old_rows": 0, "mapped_overlap": 0, "missing_in_v2": 0,
                      "brier_same": 0, "won_same": 0, "legacy_return_same": 0,
                      "average_price_changed": 0, "realized_pnl_changed": 0}
            examples = []
            with gzip.open(paths[wallet], "rb") as handle:
                for old in ijson.items(handle, "closed_positions.item", use_float=True):
                    counts["old_rows"] += 1
                    key = str(old["conditionId"]).lower(), str(old["asset"])
                    now = current.get(key)
                    if now is None:
                        counts["missing_in_v2"] += 1
                        continue
                    result = conditions.execute(
                        "SELECT resolution_ts,outcomes_by_index_json FROM condition_records WHERE condition_id=? AND usable=1",
                        (key[0],),
                    ).fetchone()
                    if result is None or result[0] is None or result[0] > BASELINE_END:
                        continue
                    index = old.get("outcomeIndex")
                    if index not in (0, 1):
                        continue
                    payout = json.loads(result[1])[index]
                    counts["mapped_overlap"] += 1
                    old_avg, new_avg = float(old["avgPrice"]), now["avgPrice"]
                    old_pnl = float(old.get("realizedPnl", 0) or 0)
                    old_den = float(old.get("totalBought", 0) or 0)
                    old_win = 1.0 if old_pnl > 0 else 0.0 if old_pnl < 0 else payout
                    new_pnl = now["totalPnl"]
                    new_win = 1.0 if new_pnl > 0 else 0.0 if new_pnl < 0 else payout
                    old_return = old_pnl / old_den if old_den > 0 else 0.0
                    new_return = new_pnl / now["totalBought"] if now["totalBought"] > 0 else 0.0
                    same_brier = abs((old_avg - payout) ** 2 - (new_avg - payout) ** 2) <= 1e-8
                    counts["brier_same"] += same_brier
                    counts["won_same"] += old_win == new_win
                    counts["legacy_return_same"] += abs(old_return - new_return) <= 1e-8
                    counts["average_price_changed"] += abs(old_avg - new_avg) > 1e-8
                    counts["realized_pnl_changed"] += abs(old_pnl - now["realizedPnl"]) > 1e-6
                    if not same_brier and len(examples) < 3:
                        examples.append({"condition_sha256": canonical_hash(key[0]), "old_average": old_avg,
                                         "new_average": new_avg, "old_bought": old_den,
                                         "new_total_shares": now["totalBought"]})
            output["wallets"].append({"wallet_sha256": canonical_hash(wallet), "counts": counts, "examples": examples})
            logger.info("Position overlap wallet=%d mapped=%d brier_same=%d",
                        len(output["wallets"]), counts["mapped_overlap"], counts["brier_same"])
    output["exact_field_parity"] = all(
        row["counts"]["mapped_overlap"] > 0
        and all(row["counts"][key] == row["counts"]["mapped_overlap"]
                for key in ("brier_same", "won_same", "legacy_return_same"))
        for row in output["wallets"]
    )
    output["decision"] = "Preserve frozen pre-July-22 scoring rows; append later common resolutions only. Current-v2 changes are measured and never retrofitted."
    atomic_json(workspace / "V2_POSITION_OVERLAP.json", output)
    return output


def run(root: Path, workspace: Path, limit: int | None, workers: int, capture_id: str) -> dict:
    with readonly(root / "analysis/data/oos_event_store_60d_v1.sqlite") as connection:
        wallets = [row[0] for row in connection.execute("SELECT wallet FROM source_wallets ORDER BY wallet")]
    if limit is not None:
        wallets = wallets[:limit]
    started = time.monotonic()
    records, failures = [], []
    prior_path = workspace / f"COLLECTION_{capture_id}.json"
    prior = read_json(prior_path) if prior_path.exists() else {"records": []}
    expected_hashes = {row["wallet"]: row["sha256"] for row in prior["records"] if "sha256" in row}
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(collect_one, wallet, workspace, capture_id, expected_hashes.get(wallet)): wallet
                   for wallet in wallets}
        for future in as_completed(futures):
            wallet = futures[future]
            try:
                record = future.result()
            except (requests.RequestException, APIContractError, ValueError, OSError, EOFError) as error:
                logger.error("Wallet capture failed wallet_suffix=%s error=%s", wallet[-8:], error)
                failures.append({"wallet": wallet, "error_type": type(error).__name__, "error": str(error)})
            else:
                records.append(record)
                logger.info("Wallet capture=%d/%d trades=%d positions=%d seconds=%.2f reused=%s",
                            len(records), len(wallets), record["trades"], record["positions"],
                            record["seconds"], record["reused"])
            atomic_json(workspace / f"COLLECTION_{capture_id}.json", {
                "status": "running", "records": records, "failures": failures,
                "requested_wallets": len(wallets), "updated_at": utc_now(),
            })
    records.sort(key=lambda row: row["wallet"])
    result = {
        "schema_version": 1, "status": "complete" if not failures else "incomplete",
        "requested_wallets": len(wallets), "completed_wallets": len(records),
        "failures": failures, "elapsed_seconds": time.monotonic() - started,
        "workers": workers, "requests": sum(row["requests"] for row in records),
        "trades": sum(row["trades"] for row in records),
        "positions": sum(row["positions"] for row in records),
        "raw_bytes": sum(Path(row["path"]).stat().st_size for row in records),
        "records": records, "finished_at": utc_now(),
    }
    atomic_json(workspace / f"COLLECTION_{capture_id}.json", result)
    if limit is not None and records:
        overlap_audit(root, records, workspace)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--capture-id", default="extension")
    args = parser.parse_args()
    setup_logging(args.workspace / f"collection_{args.capture_id}.log")
    result = run(args.root.resolve(), args.workspace.resolve(), args.limit, args.workers, args.capture_id)
    logger.info("Collection finished status=%s wallets=%d requests=%d seconds=%.2f",
                result["status"], result["completed_wallets"], result["requests"], result["elapsed_seconds"])
    if result["failures"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
