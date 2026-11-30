"""WI-210: distinguish predictive persistence from persistent trading style.

Raw position-level Brier rewards wallets that repeatedly buy near-certain
contracts. This audit uses a common calendar split and reports three metrics:

* raw avgPrice Brier;
* midrange-only Brier for avgPrice in [0.15, 0.85];
* Brier residualized by pool x calendar-month x five-cent price bin.

The residual removes the average difficulty/payoff of the price-time stratum,
so persistence is less able to arise solely from stable boundary exposure.
"""

from __future__ import annotations

import argparse
import gzip
import ijson
import json
import logging
import math
import os
import random
import sqlite3
import statistics
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from scipy.stats import spearmanr


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "analysis"))

from studies.d1_rebuild.simulator_v2 import (  # noqa: E402
    _condition_outcome,
    _condition_records,
    _condition_resolution_ts,
    load_condition_resolution_map,
)


POOLS = {
    "leaderboard": ROOT / "analysis" / "data" / "traders",
    "random": ROOT / "analysis" / "data" / "traders_random",
}
DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "wi210_persistence_style_audit.json"
DEFAULT_MAP = ROOT / "analysis" / "data" / "condition_resolution_map_v2.json.gz"
DEFAULT_DB = ROOT / "analysis" / "data" / "condition_resolution_map_v2.sqlite"
DEFAULT_LOG = ROOT / "analysis" / "metrics_v2" / "wi210_persistence_style_audit.log"
logger = logging.getLogger("wi210")


def source_paths(directory: Path) -> list[Path]:
    paths = sorted(list(directory.glob("*.json")) + list(directory.glob("*.json.gz")))
    gzip_stems = {
        path.name[:-len(".json.gz")]
        for path in paths
        if path.name.endswith(".json.gz")
    }
    return [
        path
        for path in paths
        if not (
            path.name.endswith(".json")
            and path.name[:-len(".json")] in gzip_stems
        )
    ]


def stream_condition_positions(directory: Path):
    for path in source_paths(directory):
        opener = gzip.open if path.name.endswith(".gz") else open
        with opener(path, "rb") as file:
            wallet = next(ijson.items(file, "wallet"), "")
        positions = []
        with opener(path, "rb") as file:
            for row in ijson.items(
                file,
                "closed_positions.item",
                use_float=True,
            ):
                if row.get("conditionId") is None or row.get("avgPrice") is None:
                    continue
                positions.append({
                    "conditionId": row["conditionId"],
                    "outcome": row.get("outcome", ""),
                    "outcomeIndex": row.get("outcomeIndex"),
                    "avgPrice": row["avgPrice"],
                })
        yield str(wallet).lower(), positions


def price_time_key(timestamp: int, price: float) -> tuple[str, int]:
    month = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m")
    price_bin = min(19, max(0, int(price / 0.05)))
    return month, price_bin


def new_half() -> dict:
    return {
        "raw_sum": 0.0,
        "raw_n": 0,
        "mid_sum": 0.0,
        "mid_n": 0,
        "bins": defaultdict(lambda: [0.0, 0]),
    }


def mapped_position_values(
    position: dict,
    condition_records: dict[str, dict],
) -> tuple[int, float, float] | None:
    try:
        price = float(position["avgPrice"])
        condition_id = str(position["conditionId"]).lower()
    except (KeyError, TypeError, ValueError):
        return None
    record = condition_records.get(condition_id)
    resolution_ts = _condition_resolution_ts(record)
    outcome = _condition_outcome(
        record,
        str(position.get("outcome", "")),
        position.get("outcomeIndex"),
    )
    if resolution_ts is None or outcome is None:
        return None
    return resolution_ts, price, outcome


def load_sqlite_condition_records(
    connection: sqlite3.Connection,
    condition_ids: set[str],
) -> dict[str, dict]:
    records = {}
    ordered = sorted(condition_ids)
    for start in range(0, len(ordered), 800):
        batch = ordered[start:start + 800]
        placeholders = ",".join("?" for _ in batch)
        for row in connection.execute(
            f"""
            SELECT condition_id, usable, resolution_ts,
                   outcomes_json, outcomes_by_index_json
            FROM condition_records
            WHERE condition_id IN ({placeholders})
            """,
            batch,
        ):
            records[row[0]] = {
                "usable_for_simulation": bool(row[1]),
                "resolution_ts": row[2],
                "outcomes": json.loads(row[3]),
                "outcomes_by_index": json.loads(row[4]),
            }
    return records


def collect_pool(
    pool_dir: Path,
    split_ts: int,
    condition_records: dict[str, dict] | sqlite3.Connection,
) -> tuple[dict, dict, dict]:
    global_bins: dict[tuple[str, int], list[float | int]] = defaultdict(lambda: [0.0, 0])
    wallets = {}
    counts = {
        "wallets_seen": 0,
        "positions_seen": 0,
        "resolved_positions": 0,
        "positions_missing_mapped_clock_or_outcome": 0,
    }
    for wallet_index, (wallet, positions) in enumerate(
        stream_condition_positions(pool_dir),
        1,
    ):
        counts["wallets_seen"] += 1
        halves = [new_half(), new_half()]
        wallet_records = condition_records
        if isinstance(condition_records, sqlite3.Connection):
            wallet_records = load_sqlite_condition_records(
                condition_records,
                {
                    str(position.get("conditionId", "")).lower()
                    for position in positions
                    if position.get("conditionId")
                },
            )
        for position in positions:
            counts["positions_seen"] += 1
            mapped = mapped_position_values(position, wallet_records)
            if mapped is None:
                counts["positions_missing_mapped_clock_or_outcome"] += 1
                continue
            timestamp, price, outcome = mapped
            brier = (price - outcome) ** 2
            half = halves[0 if timestamp < split_ts else 1]
            half["raw_sum"] += brier
            half["raw_n"] += 1
            if 0.15 <= price <= 0.85:
                half["mid_sum"] += brier
                half["mid_n"] += 1
            key = price_time_key(timestamp, price)
            half["bins"][key][0] += brier
            half["bins"][key][1] += 1
            global_bins[key][0] += brier
            global_bins[key][1] += 1
            counts["resolved_positions"] += 1
        wallets[wallet] = halves
        if wallet_index % 100 == 0:
            logger.info(
                "%s wallets=%d positions=%d resolved=%d missing=%d",
                pool_dir.name,
                wallet_index,
                counts["positions_seen"],
                counts["resolved_positions"],
                counts["positions_missing_mapped_clock_or_outcome"],
            )
    return wallets, global_bins, counts


def metric_pairs(
    wallets: dict,
    global_bins: dict,
    metric: str,
    min_positions: int,
) -> list[tuple[float, float]]:
    pairs = []
    for halves in wallets.values():
        values = []
        valid = True
        for half in halves:
            if metric == "raw":
                if half["raw_n"] < min_positions:
                    valid = False
                    break
                values.append(half["raw_sum"] / half["raw_n"])
            elif metric == "midrange":
                if half["mid_n"] < min_positions:
                    valid = False
                    break
                values.append(half["mid_sum"] / half["mid_n"])
            elif metric == "price_time_residual":
                count = 0
                residual_sum = 0.0
                for key, (wallet_sum, wallet_n) in half["bins"].items():
                    global_sum, global_n = global_bins[key]
                    if not global_n:
                        continue
                    residual_sum += wallet_sum - wallet_n * (global_sum / global_n)
                    count += wallet_n
                if count < min_positions:
                    valid = False
                    break
                values.append(residual_sum / count)
            else:
                raise ValueError(metric)
        if valid:
            pairs.append((values[0], values[1]))
    return pairs


def bootstrap_spearman(
    pairs: list[tuple[float, float]],
    n_bootstrap: int,
    seed: int,
) -> dict:
    if len(pairs) < 5:
        return {"n": len(pairs), "rho": None, "bootstrap_ci95": [None, None]}
    x = [pair[0] for pair in pairs]
    y = [pair[1] for pair in pairs]
    rho = float(spearmanr(x, y).statistic)
    rng = random.Random(seed)
    boot = []
    for _ in range(n_bootstrap):
        sample = [pairs[rng.randrange(len(pairs))] for _ in pairs]
        value = float(spearmanr(
            [pair[0] for pair in sample],
            [pair[1] for pair in sample],
        ).statistic)
        if math.isfinite(value):
            boot.append(value)
    boot.sort()
    return {
        "n": len(pairs),
        "rho": round(rho, 6),
        "bootstrap_n": len(boot),
        "bootstrap_ci95": [
            round(boot[int(0.025 * (len(boot) - 1))], 6),
            round(boot[int(0.975 * (len(boot) - 1))], 6),
        ] if boot else [None, None],
    }


def top_decile_test(pairs: list[tuple[float, float]]) -> dict:
    if len(pairs) < 20:
        return {"n": len(pairs), "n_top_decile": 0}
    ordered = sorted(pairs, key=lambda pair: pair[0])
    n_top = max(1, math.ceil(0.10 * len(ordered)))
    top = ordered[:n_top]
    rest = ordered[n_top:]
    return {
        "n": len(pairs),
        "n_top_decile": n_top,
        "top_decile_second_half_mean": round(statistics.fmean(pair[1] for pair in top), 6),
        "remaining_second_half_mean": round(statistics.fmean(pair[1] for pair in rest), 6),
        "difference_top_minus_remaining": round(
            statistics.fmean(pair[1] for pair in top)
            - statistics.fmean(pair[1] for pair in rest),
            6,
        ),
    }


def run_pool(
    pool: str,
    split_ts: int,
    min_positions: int,
    n_bootstrap: int,
    condition_records: dict[str, dict] | sqlite3.Connection,
) -> dict:
    started = time.monotonic()
    wallets, global_bins, counts = collect_pool(
        POOLS[pool],
        split_ts,
        condition_records,
    )
    metrics = {}
    for index, metric in enumerate(("raw", "midrange", "price_time_residual")):
        pairs = metric_pairs(wallets, global_bins, metric, min_positions)
        metrics[metric] = {
            "split_half_spearman": bootstrap_spearman(
                pairs,
                n_bootstrap=n_bootstrap,
                seed=20260710 + index,
            ),
            "top_decile_test": top_decile_test(pairs),
        }
    return {
        "pool": pool,
        **counts,
        "n_price_time_strata": len(global_bins),
        "metrics": metrics,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def save_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(temporary, path)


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
    parser.add_argument("--split-date", default="2025-07-01")
    parser.add_argument("--min-positions", type=int, default=20)
    parser.add_argument("--bootstrap", type=int, default=5_000)
    parser.add_argument("--pools", default="leaderboard,random")
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument(
        "--condition-resolution-db",
        type=Path,
    )
    source_group.add_argument(
        "--condition-resolution-map",
        type=Path,
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    args = parser.parse_args()
    setup_logging(args.log)
    split = datetime.strptime(args.split_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    pools = [value.strip() for value in args.pools.split(",") if value.strip()]
    for pool in pools:
        if pool not in POOLS:
            parser.error(f"unknown pool {pool!r}")
    condition_db = None
    if args.condition_resolution_map is not None:
        condition_map = load_condition_resolution_map(
            str(args.condition_resolution_map)
        )
        condition_records = _condition_records(condition_map)
        condition_source = str(args.condition_resolution_map)
        condition_record_count = len(condition_records)
    else:
        condition_path = args.condition_resolution_db or DEFAULT_DB
        condition_db = sqlite3.connect(
            f"file:{condition_path.resolve()}?mode=ro",
            uri=True,
        )
        condition_records = condition_db
        condition_source = str(condition_path)
        condition_record_count = int(condition_db.execute(
            "SELECT COUNT(*) FROM condition_records"
        ).fetchone()[0])
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "split_date": args.split_date,
        "split_ts": int(split.timestamp()),
        "min_positions_per_half": args.min_positions,
        "n_bootstrap": args.bootstrap,
        "condition_resolution_source": condition_source,
        "condition_records": condition_record_count,
        "metric_definitions": {
            "clock": "condition-level resolution timestamp; wallet timestamp ignored",
            "outcome": "condition-side terminal outcome from the common map",
            "raw": "mean (avgPrice-outcome)^2",
            "midrange": "raw Brier restricted to avgPrice in [0.15,0.85]",
            "price_time_residual": "position Brier minus pool mean in calendar-month x 0.05 avgPrice bin",
        },
        "pools": [],
    }
    try:
        for pool in pools:
            logger.info("Starting corrected persistence audit for %s", pool)
            pool_result = run_pool(
                pool,
                int(split.timestamp()),
                args.min_positions,
                args.bootstrap,
                condition_records,
            )
            result["pools"].append(pool_result)
            save_json(args.out, result)
            logger.info(
                "Completed %s wallets=%d resolved=%d elapsed=%.1fs",
                pool,
                pool_result["wallets_seen"],
                pool_result["resolved_positions"],
                pool_result["elapsed_seconds"],
            )
    finally:
        if condition_db is not None:
            condition_db.close()
    summary = [
        {
            "pool": pool["pool"],
            "metrics": {
                name: values["split_half_spearman"]
                for name, values in pool["metrics"].items()
            },
        }
        for pool in result["pools"]
    ]
    logger.info("WI-210 summary: %s", json.dumps(summary, separators=(",", ":")))
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())