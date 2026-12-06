"""Verify sampled OOS outcomes against raw outcome indices and payout vectors."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import ijson
import json
import logging
import os
import random
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_LEDGER = (
    ROOT
    / "analysis"
    / "metrics_v2"
    / "oos_condition_map_sqlite"
    / "complete_wallets_ledger.json.gz"
)
DEFAULT_TAPE_SUMMARY = (
    ROOT
    / "analysis"
    / "data"
    / "oos_trade_tape_v2"
    / "2026-05-23_to_2026-07-10"
    / "summary.json"
)
DEFAULT_CONDITION_DB = (
    ROOT / "analysis" / "data" / "condition_resolution_map_v2.sqlite"
)
DEFAULT_OUT = (
    ROOT
    / "analysis"
    / "metrics_v2"
    / "oos_condition_map_sqlite"
    / "raw_outcome_index_audit.json"
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path: Path) -> dict:
    if path.name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as file:
            return json.load(file)
    return json.loads(path.read_text(encoding="utf-8"))


def artifact_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def raw_indices_for_sample(
    tape_summary: dict,
    sample: list[dict],
) -> dict[tuple[str, int, str, str], set[int]]:
    artifacts = {
        str(row["wallet"]).lower(): artifact_path(str(row["artifact"]))
        for row in tape_summary["wallets"]
    }
    targets: dict[str, set[tuple[int, str, str]]] = {}
    for trade in sample:
        wallet = str(trade["leader_wallet"]).lower()
        targets.setdefault(wallet, set()).add((
            int(trade["trade_ts"]),
            str(trade["conditionId"]).lower(),
            str(trade["outcome_side"]),
        ))

    found: dict[tuple[str, int, str, str], set[int]] = {}
    for wallet, wanted in targets.items():
        path = artifacts[wallet]
        opener = gzip.open if path.name.endswith(".gz") else open
        with opener(path, "rb") as file:
            for row in ijson.items(file, "trades.item", use_float=True):
                raw_key = (
                    int(row.get("timestamp", 0) or 0),
                    str(row.get("conditionId", "")).lower(),
                    str(row.get("outcome", "")),
                )
                if raw_key not in wanted:
                    continue
                try:
                    outcome_index = int(row["outcomeIndex"])
                except (KeyError, TypeError, ValueError):
                    continue
                found.setdefault((wallet, *raw_key), set()).add(outcome_index)
    return found


def payout_vectors(
    condition_db: Path,
    condition_ids: set[str],
) -> tuple[dict[str, list], str]:
    connection = sqlite3.connect(
        f"file:{condition_db.resolve()}?mode=ro",
        uri=True,
    )
    vectors = {}
    try:
        ordered = sorted(condition_ids)
        for start in range(0, len(ordered), 800):
            batch = ordered[start:start + 800]
            placeholders = ",".join("?" for _ in batch)
            for condition_id, vector_json in connection.execute(
                f"""
                SELECT condition_id, outcomes_by_index_json
                FROM condition_records
                WHERE condition_id IN ({placeholders})
                """,
                batch,
            ):
                vectors[condition_id] = json.loads(vector_json)
    finally:
        connection.close()
    digest = hashlib.sha256()
    for condition_id in sorted(vectors):
        digest.update(condition_id.encode("utf-8"))
        digest.update(b"\0")
        digest.update(json.dumps(vectors[condition_id], separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")
    return vectors, digest.hexdigest()


def run_audit(
    ledger_path: Path,
    tape_summary_path: Path,
    condition_db: Path,
    sample_size: int,
    seed: int,
) -> dict:
    ledger = load_json(ledger_path)
    trades = ledger.get("trades", [])
    if sample_size <= 0 or sample_size > len(trades):
        raise ValueError(
            f"sample size must be in [1, {len(trades)}], got {sample_size}"
        )
    sample = random.Random(seed).sample(trades, sample_size)
    tape_summary = load_json(tape_summary_path)
    raw_indices = raw_indices_for_sample(tape_summary, sample)
    conditions = {str(row["conditionId"]).lower() for row in sample}
    vectors, vectors_sha256 = payout_vectors(condition_db, conditions)

    checks = []
    for trade in sample:
        wallet = str(trade["leader_wallet"]).lower()
        condition_id = str(trade["conditionId"]).lower()
        key = (
            wallet,
            int(trade["trade_ts"]),
            condition_id,
            str(trade["outcome_side"]),
        )
        indices = sorted(raw_indices.get(key, set()))
        outcome_index = indices[0] if len(indices) == 1 else None
        vector = vectors.get(condition_id, [])
        try:
            indexed_outcome = float(vector[outcome_index])
        except (IndexError, TypeError, ValueError):
            indexed_outcome = None
        ledger_outcome = float(trade["outcome"])
        checks.append({
            "wallet": wallet,
            "trade_ts": int(trade["trade_ts"]),
            "condition": condition_id,
            "side": str(trade["outcome_side"]),
            "raw_outcome_indices": indices,
            "outcome_index": outcome_index,
            "indexed_outcome": indexed_outcome,
            "ledger_outcome": ledger_outcome,
            "match": indexed_outcome == ledger_outcome,
        })

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "definitions": {
            "sample": "uniform without replacement from the controlling ledger",
            "raw_join": "leader wallet x trade timestamp x condition x outcome label",
            "comparison": "raw outcomeIndex selects the condition-map payout-vector slot",
        },
        "sample_seed": seed,
        "sample_size": sample_size,
        "ledger_trade_count": len(trades),
        "raw_rows_found": sum(row["outcome_index"] is not None for row in checks),
        "condition_rows_found": len(vectors),
        "matches": sum(row["match"] for row in checks),
        "all_match": all(row["match"] for row in checks),
        "source_ledger": str(ledger_path),
        "source_ledger_sha256": sha256_file(ledger_path),
        "source_tape_summary": str(tape_summary_path),
        "source_tape_summary_sha256": sha256_file(tape_summary_path),
        "condition_db": str(condition_db),
        "sampled_condition_vectors_sha256": vectors_sha256,
        "checks": checks,
    }


def setup_logging(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(path, mode="w", encoding="utf-8"),
        ],
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    parser.add_argument("--tape-summary", type=Path, default=DEFAULT_TAPE_SUMMARY)
    parser.add_argument("--condition-db", type=Path, default=DEFAULT_CONDITION_DB)
    parser.add_argument("--sample-size", type=int, default=100)
    parser.add_argument("--seed", type=int, default=20260712)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--log", type=Path)
    args = parser.parse_args()
    log_path = args.log or args.out.with_suffix(".log")
    setup_logging(log_path)
    result = run_audit(
        args.ledger,
        args.tape_summary,
        args.condition_db,
        args.sample_size,
        args.seed,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.out.with_suffix(args.out.suffix + ".tmp")
    temporary.write_text(json.dumps(result, indent=2), encoding="utf-8")
    os.replace(temporary, args.out)
    logging.info(
        "Outcome-index audit matches=%d/%d raw_rows=%d condition_rows=%d ledger_sha256=%s",
        result["matches"],
        result["sample_size"],
        result["raw_rows_found"],
        result["condition_rows_found"],
        result["source_ledger_sha256"],
    )
    return 0 if result["all_match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())