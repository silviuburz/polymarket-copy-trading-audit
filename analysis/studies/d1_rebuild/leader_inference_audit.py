"""Leader-weighting and cluster-bootstrap inference for corrected ledgers."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import random
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from scipy.stats import t as student_t


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_HISTORICAL = (
    ROOT
    / "analysis"
    / "metrics_v2"
    / "historical_condition_map_sqlite"
    / "complete_wallets_ledger.json.gz"
)
DEFAULT_OOS = (
    ROOT
    / "analysis"
    / "metrics_v2"
    / "oos_condition_map_sqlite"
    / "complete_wallets_ledger.json.gz"
)
DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "leader_inference_audit.json"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_history(path: Path) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as file:
        payload = json.load(file)
    return [
        row
        for row in payload.get("trades", [])
        if row.get("price_source") == "oracle_history"
    ]


def leader_clusters(trades: list[dict]) -> dict[str, list[float]]:
    grouped: dict[str, list[float]] = defaultdict(list)
    for trade in trades:
        grouped[str(trade["leader_wallet"]).lower()].append(
            float(trade["follower_return_pct"])
        )
    return grouped


def equal_leader_summary(clusters: dict[str, list[float]]) -> dict:
    means = [statistics.fmean(values) for values in clusters.values()]
    if not means:
        return {"n_leaders": 0, "mean_pct": None, "ci95": [None, None]}
    mean = statistics.fmean(means)
    if len(means) < 2:
        return {
            "n_leaders": len(means),
            "mean_pct": round(mean, 6),
            "ci95": [None, None],
        }
    standard_error = statistics.stdev(means) / len(means) ** 0.5
    critical = float(student_t.ppf(0.975, df=len(means) - 1))
    return {
        "n_leaders": len(means),
        "mean_pct": round(mean, 6),
        "median_leader_mean_pct": round(statistics.median(means), 6),
        "se_pp": round(standard_error, 6),
        "ci95": [
            round(mean - critical * standard_error, 6),
            round(mean + critical * standard_error, 6),
        ],
    }


def cluster_bootstrap(
    clusters: dict[str, list[float]],
    n_bootstrap: int,
    seed: int,
) -> dict:
    rows = [(sum(values), len(values)) for values in clusters.values()]
    if not rows:
        return {"n_clusters": 0, "n_bootstrap": n_bootstrap, "ci95": [None, None]}
    rng = random.Random(seed)
    means = []
    for _ in range(n_bootstrap):
        sample = [rows[rng.randrange(len(rows))] for _ in rows]
        means.append(
            sum(total for total, _ in sample)
            / sum(count for _, count in sample)
        )
    means.sort()
    return {
        "n_clusters": len(rows),
        "n_bootstrap": n_bootstrap,
        "rng_seed": seed,
        "median_pct": round(statistics.median(means), 6),
        "ci95": [
            round(means[int(0.025 * (n_bootstrap - 1))], 6),
            round(means[int(0.975 * (n_bootstrap - 1))], 6),
        ],
    }


def audit_ledger(path: Path, n_bootstrap: int, seed: int) -> dict:
    trades = load_history(path)
    clusters = leader_clusters(trades)
    counts = sorted((len(values) for values in clusters.values()), reverse=True)
    return {
        "source": str(path),
        "source_sha256": sha256_file(path),
        "n_events": len(trades),
        "event_weighted_mean_pct": round(
            statistics.fmean(
                float(row["follower_return_pct"])
                for row in trades
            ),
            6,
        ),
        "equal_leader": equal_leader_summary(clusters),
        "event_weighted_leader_cluster_bootstrap": cluster_bootstrap(
            clusters,
            n_bootstrap,
            seed,
        ),
        "concentration": {
            "top_1_share": round(counts[0] / len(trades), 6),
            "top_2_share": round(sum(counts[:2]) / len(trades), 6),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--historical", type=Path, default=DEFAULT_HISTORICAL)
    parser.add_argument("--oos", type=Path, default=DEFAULT_OOS)
    parser.add_argument("--bootstrap", type=int, default=10_000)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "definitions": {
            "equal_leader": "unweighted mean of within-leader mean returns",
            "cluster_bootstrap": "resample leaders with replacement, retain every event in each sampled cluster, and recompute event-weighted mean",
        },
        "historical": audit_ledger(args.historical, args.bootstrap, seed=20260712),
        "oos": audit_ledger(args.oos, args.bootstrap, seed=20260713),
    }
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())