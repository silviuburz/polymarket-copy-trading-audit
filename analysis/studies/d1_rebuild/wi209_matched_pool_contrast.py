"""WI-209: matched leaderboard-versus-random-pool return contrast.

The manuscript interprets the raw A-cell mean difference as a leaderboard
selection advantage. This audit recomputes unclamped one-cent returns and asks
whether the gap survives:

1. exact common support on (conditionId, outcome_side); and
2. standardization over calendar-month x five-cent mid-price strata.

The corrected simulator permits one follow per (leader, market, side), so
exact common support aggregates all follow events within each market-side cell
before comparing pools.
"""

from __future__ import annotations

import argparse
import bisect
import gzip
import hashlib
import json
import math
import random
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from scipy.stats import t as student_t


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_LEADER = ROOT / "analysis" / "metrics_v2" / "sweep_fullcorpus_headline" / "sweep_cell_d3600_p0.01_k10_mbrier.json"
DEFAULT_RANDOM = ROOT / "analysis" / "metrics_v2" / "sweep_fullcorpus_random" / "sweep_cell_d3600_p0.01_k10_mbrier.json"
DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "wi209_matched_pool_contrast.json"
PREMIUM = 0.01


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_ledger(path: Path) -> dict:
    if path.name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as file:
            return json.load(file)
    return json.loads(path.read_text(encoding="utf-8"))


def modeled_return(trade: dict) -> float | None:
    mid = float(trade["follower_mid_price"])
    fill = mid + PREMIUM
    if mid <= 0 or fill <= 0 or fill > 1:
        return None
    return 100.0 * (float(trade["outcome"]) - fill) / fill


def prepare(ledger: dict) -> list[dict]:
    rows = []
    for trade in ledger.get("trades", []):
        if trade.get("price_source") != "oracle_history":
            continue
        if trade.get("follower_mid_price") is None or trade.get("outcome") is None:
            continue
        value = modeled_return(trade)
        if value is None:
            continue
        row = dict(trade)
        row["modeled_return_pct"] = value
        rows.append(row)
    return rows


def mean_ci(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "mean": None, "ci95": [None, None]}
    mean = statistics.fmean(values)
    if len(values) == 1:
        return {"n": 1, "mean": round(mean, 6), "ci95": [None, None]}
    sd = statistics.stdev(values)
    se = sd / math.sqrt(len(values))
    critical = float(student_t.ppf(0.975, df=len(values) - 1))
    return {
        "n": len(values),
        "mean": round(mean, 6),
        "sd": round(sd, 6),
        "se": round(se, 6),
        "ci95": [round(mean - critical * se, 6), round(mean + critical * se, 6)],
    }


def cluster_bootstrap_difference(
    leader_rows: list[dict],
    random_rows: list[dict],
    n_bootstrap: int,
    seed: int,
) -> dict:
    def aggregate(rows: list[dict]) -> list[tuple[float, int]]:
        by_wallet: dict[str, list[float]] = defaultdict(list)
        for row in rows:
            by_wallet[row["leader_wallet"]].append(row["modeled_return_pct"])
        return [(sum(values), len(values)) for values in by_wallet.values()]

    leader_clusters = aggregate(leader_rows)
    random_clusters = aggregate(random_rows)
    rng = random.Random(seed)
    differences = []
    for _ in range(n_bootstrap):
        leader_sample = [leader_clusters[rng.randrange(len(leader_clusters))] for _ in leader_clusters]
        random_sample = [random_clusters[rng.randrange(len(random_clusters))] for _ in random_clusters]
        leader_mean = sum(total for total, _ in leader_sample) / sum(count for _, count in leader_sample)
        random_mean = sum(total for total, _ in random_sample) / sum(count for _, count in random_sample)
        differences.append(leader_mean - random_mean)
    differences.sort()
    return {
        "n_bootstrap": n_bootstrap,
        "seed": seed,
        "n_leader_clusters": len(leader_clusters),
        "n_random_clusters": len(random_clusters),
        "median_difference_pp": round(statistics.median(differences), 6),
        "percentile_ci95_pp": [
            round(differences[int(0.025 * (n_bootstrap - 1))], 6),
            round(differences[int(0.975 * (n_bootstrap - 1))], 6),
        ],
    }


def exact_market_side_match(leader_rows: list[dict], random_rows: list[dict]) -> dict:
    def grouped(rows: list[dict]) -> dict[tuple, list[dict]]:
        result: dict[tuple, list[dict]] = defaultdict(list)
        for row in rows:
            key = (row.get("conditionId"), row.get("outcome_side"))
            result[key].append(row)
        return result

    leaders = grouped(leader_rows)
    randoms = grouped(random_rows)
    keys = sorted(leaders.keys() & randoms.keys())
    leader_cell_means = {
        key: statistics.fmean(row["modeled_return_pct"] for row in leaders[key])
        for key in keys
    }
    random_cell_means = {
        key: statistics.fmean(row["modeled_return_pct"] for row in randoms[key])
        for key in keys
    }
    differences = [
        leader_cell_means[key] - random_cell_means[key]
        for key in keys
    ]
    price_differences = [
        statistics.fmean(float(row["follower_mid_price"]) for row in leaders[key])
        - statistics.fmean(float(row["follower_mid_price"]) for row in randoms[key])
        for key in keys
    ]
    time_differences_hours = [
        (
            statistics.fmean(int(row["entry_ts"]) for row in leaders[key])
            - statistics.fmean(int(row["entry_ts"]) for row in randoms[key])
        ) / 3600.0
        for key in keys
    ]
    leader_common_rows = [row for key in keys for row in leaders[key]]
    random_common_rows = [row for key in keys for row in randoms[key]]
    return {
        "n_pairs": len(keys),
        "aggregation": "equal-weighted pool mean within each common market-side cell",
        "leader_observations_on_common_support": len(leader_common_rows),
        "random_observations_on_common_support": len(random_common_rows),
        "leader_common_support_share": round(len(leader_common_rows) / len(leader_rows), 6) if leader_rows else None,
        "random_common_support_share": round(len(random_common_rows) / len(random_rows), 6) if random_rows else None,
        "duplicate_rows_beyond_first": {
            "leader": sum(max(0, len(rows) - 1) for rows in leaders.values()),
            "random": sum(max(0, len(rows) - 1) for rows in randoms.values()),
        },
        "leader_observation_weighted_returns": mean_ci([
            row["modeled_return_pct"] for row in leader_common_rows
        ]),
        "random_observation_weighted_returns": mean_ci([
            row["modeled_return_pct"] for row in random_common_rows
        ]),
        "leader_equal_market_side_returns": mean_ci(list(leader_cell_means.values())),
        "random_equal_market_side_returns": mean_ci(list(random_cell_means.values())),
        "paired_difference_leader_minus_random_pp": mean_ci(differences),
        "mid_price_difference_leader_minus_random": mean_ci(price_differences),
        "absolute_entry_time_gap_hours": mean_ci([abs(value) for value in time_differences_hours]),
    }


def stratum(row: dict) -> tuple[str, int]:
    timestamp = int(row["entry_ts"])
    month = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m")
    mid = float(row["follower_mid_price"])
    price_bin = min(19, max(0, int(mid / 0.05)))
    return month, price_bin


def standardized_contrast(leader_rows: list[dict], random_rows: list[dict]) -> dict:
    leader_by: dict[tuple, list[float]] = defaultdict(list)
    random_by: dict[tuple, list[float]] = defaultdict(list)
    for row in leader_rows:
        leader_by[stratum(row)].append(row["modeled_return_pct"])
    for row in random_rows:
        random_by[stratum(row)].append(row["modeled_return_pct"])
    common = leader_by.keys() & random_by.keys()
    leader_common_n = sum(len(leader_by[key]) for key in common)
    random_common_n = sum(len(random_by[key]) for key in common)
    if not leader_common_n:
        return {"n_common_strata": 0}

    weighted_leader = 0.0
    weighted_random = 0.0
    rows = []
    for key in sorted(common):
        weight = len(leader_by[key]) / leader_common_n
        leader_mean = statistics.fmean(leader_by[key])
        random_mean = statistics.fmean(random_by[key])
        weighted_leader += weight * leader_mean
        weighted_random += weight * random_mean
        rows.append({
            "month": key[0],
            "mid_price_bin": [round(key[1] * 0.05, 2), round((key[1] + 1) * 0.05, 2)],
            "leader_n": len(leader_by[key]),
            "random_n": len(random_by[key]),
            "leader_weight": round(weight, 8),
            "leader_mean_pct": round(leader_mean, 6),
            "random_mean_pct": round(random_mean, 6),
        })
    return {
        "n_common_strata": len(common),
        "leader_n_on_common_support": leader_common_n,
        "random_n_on_common_support": random_common_n,
        "leader_common_support_share": round(leader_common_n / len(leader_rows), 6),
        "random_common_support_share": round(random_common_n / len(random_rows), 6),
        "leader_standardized_mean_pct": round(weighted_leader, 6),
        "random_standardized_to_leader_mean_pct": round(weighted_random, 6),
        "standardized_difference_leader_minus_random_pp": round(weighted_leader - weighted_random, 6),
        "strata": rows,
    }


def run_audit(leader_ledger: dict, random_ledger: dict, n_bootstrap: int) -> dict:
    leaders = prepare(leader_ledger)
    randoms = prepare(random_ledger)
    raw_leader_mean = statistics.fmean(row["modeled_return_pct"] for row in leaders)
    raw_random_mean = statistics.fmean(row["modeled_return_pct"] for row in randoms)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "definitions": {
            "sample": "oracle_history events with mid + 0.01 <= 1; no fill clamp",
            "exact_match": "pool mean within each common (conditionId, outcome_side), retaining all per-leader follows",
            "standardization": "calendar month x 0.05 mid-price bin; random means weighted to leader stratum shares",
        },
        "raw_unclamped": {
            "leader": mean_ci([row["modeled_return_pct"] for row in leaders]),
            "random": mean_ci([row["modeled_return_pct"] for row in randoms]),
            "difference_leader_minus_random_pp": round(raw_leader_mean - raw_random_mean, 6),
            "independent_wallet_cluster_bootstrap": cluster_bootstrap_difference(
                leaders, randoms, n_bootstrap=n_bootstrap, seed=20260710
            ),
        },
        "exact_market_side": exact_market_side_match(leaders, randoms),
        "month_price_standardized": standardized_contrast(leaders, randoms),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--leader", type=Path, default=DEFAULT_LEADER)
    parser.add_argument("--random", type=Path, default=DEFAULT_RANDOM)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--bootstrap", type=int, default=10_000)
    args = parser.parse_args()
    result = run_audit(
        load_ledger(args.leader),
        load_ledger(args.random),
        args.bootstrap,
    )
    result["source_ledgers"] = {
        "leader": str(args.leader),
        "leader_sha256": sha256_file(args.leader),
        "random": str(args.random),
        "random_sha256": sha256_file(args.random),
    }
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({
        "raw_difference_pp": result["raw_unclamped"]["difference_leader_minus_random_pp"],
        "raw_cluster_bootstrap_ci95": result["raw_unclamped"]["independent_wallet_cluster_bootstrap"]["percentile_ci95_pp"],
        "exact_pairs": result["exact_market_side"]["n_pairs"],
        "exact_paired_difference": result["exact_market_side"]["paired_difference_leader_minus_random_pp"],
        "standardized_difference_pp": result["month_price_standardized"].get("standardized_difference_leader_minus_random_pp"),
        "leader_common_support_share": result["month_price_standardized"].get("leader_common_support_share"),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())