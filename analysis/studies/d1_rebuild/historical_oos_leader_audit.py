"""Compare corrected historical and OOS returns at the leader level."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from scipy.stats import spearmanr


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
DEFAULT_OUT = (
    ROOT
    / "analysis"
    / "metrics_v2"
    / "historical_oos_leader_audit.json"
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_trades(path: Path) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as file:
        payload = json.load(file)
    return [
        row
        for row in payload.get("trades", [])
        if row.get("price_source") == "oracle_history"
    ]


def summarize_by_leader(trades: list[dict]) -> dict[str, dict]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for trade in trades:
        grouped[str(trade["leader_wallet"]).lower()].append(trade)
    result = {}
    for wallet, rows in grouped.items():
        returns = [float(row["follower_return_pct"]) for row in rows]
        fills = [float(row["follower_fill_price"]) for row in rows]
        result[wallet] = {
            "wallet": wallet,
            "n": len(rows),
            "event_share": round(len(rows) / len(trades), 6),
            "mean_return_pct": round(statistics.fmean(returns), 6),
            "median_return_pct": round(statistics.median(returns), 6),
            "win_rate": round(
                statistics.fmean(float(row["outcome"]) for row in rows),
                6,
            ),
            "mean_fill": round(statistics.fmean(fills), 6),
            "first_entry_ts": min(int(row["entry_ts"]) for row in rows),
            "last_entry_ts": max(int(row["entry_ts"]) for row in rows),
        }
    return result


def rank_correlation(rows: list[dict], min_events: int) -> dict:
    eligible = [
        row
        for row in rows
        if row["historical"]["n"] >= min_events
        and row["oos"]["n"] >= min_events
    ]
    if len(eligible) < 3:
        return {"min_events_per_arm": min_events, "n": len(eligible), "rho": None}
    value = float(spearmanr(
        [row["historical"]["mean_return_pct"] for row in eligible],
        [row["oos"]["mean_return_pct"] for row in eligible],
    ).statistic)
    return {
        "min_events_per_arm": min_events,
        "n": len(eligible),
        "rho": round(value, 6),
    }


def run_audit(historical_path: Path, oos_path: Path) -> dict:
    historical_trades = load_trades(historical_path)
    oos_trades = load_trades(oos_path)
    historical = summarize_by_leader(historical_trades)
    oos = summarize_by_leader(oos_trades)
    common_wallets = sorted(historical.keys() & oos.keys())
    joined = [
        {
            "wallet": wallet,
            "historical": historical[wallet],
            "oos": oos[wallet],
            "return_change_oos_minus_historical_pp": round(
                oos[wallet]["mean_return_pct"]
                - historical[wallet]["mean_return_pct"],
                6,
            ),
        }
        for wallet in common_wallets
    ]
    top_oos = sorted(
        oos.values(),
        key=lambda row: (-row["n"], row["wallet"]),
    )
    top_oos_with_history = [
        {
            "oos_rank_by_follow_count": index,
            "wallet": row["wallet"],
            "oos": row,
            "historical": historical.get(row["wallet"]),
        }
        for index, row in enumerate(top_oos, 1)
    ]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "definitions": {
            "sample": "oracle_history follow rows in each controlling complete-wallet ledger",
            "leader_return": "unweighted mean follower return within leader and arm",
            "event_share": "leader follow count divided by all oracle_history follows in that arm",
            "rank_correlation": "Spearman across leaders observed in both arms",
        },
        "counts": {
            "historical_events": len(historical_trades),
            "oos_events": len(oos_trades),
            "historical_leaders": len(historical),
            "oos_leaders": len(oos),
            "common_leaders": len(common_wallets),
        },
        "rank_correlations": [
            rank_correlation(joined, minimum)
            for minimum in (1, 5, 10)
        ],
        "top_oos_leaders": top_oos_with_history,
        "common_leader_rows": joined,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--historical", type=Path, default=DEFAULT_HISTORICAL)
    parser.add_argument("--oos", type=Path, default=DEFAULT_OOS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    result = run_audit(args.historical, args.oos)
    result["sources"] = {
        "historical": str(args.historical),
        "historical_sha256": sha256_file(args.historical),
        "oos": str(args.oos),
        "oos_sha256": sha256_file(args.oos),
    }
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({
        "counts": result["counts"],
        "rank_correlations": result["rank_correlations"],
        "top_two_oos_leaders": result["top_oos_leaders"][:2],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())