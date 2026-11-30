"""Concentration and temporal robustness audit for a corrected OOS ledger."""
from __future__ import annotations

import argparse
import gzip
import json
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.oos_condition_map_study import sha256_file
from analysis.studies.d1_rebuild.wi204_matched_execution_audit import (
    summarize_returns,
)


DEFAULT_LEDGER = (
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
    / "oos_condition_map_sqlite"
    / "concentration_temporal_audit.json"
)


def load_ledger(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as file:
        return json.load(file)


def summarize(trades: list[dict]) -> dict:
    return summarize_returns(
        (trade, float(trade["follower_return_pct"]))
        for trade in trades
    )


def gini_counts(counts: list[int]) -> float | None:
    if not counts or not sum(counts):
        return None
    ordered = sorted(counts)
    total = sum(ordered)
    count = len(ordered)
    weighted = sum((index + 1) * value for index, value in enumerate(ordered))
    return (2 * weighted) / (count * total) - (count + 1) / count


def run_audit(ledger_path: Path) -> dict:
    payload = load_ledger(ledger_path)
    trades = payload.get("trades", [])
    history = [
        trade
        for trade in trades
        if trade.get("price_source") == "oracle_history"
    ]
    by_leader: dict[str, list[dict]] = defaultdict(list)
    for trade in history:
        by_leader[str(trade["leader_wallet"])].append(trade)
    ordered_leaders = sorted(
        by_leader,
        key=lambda wallet: (-len(by_leader[wallet]), wallet),
    )
    counts = [len(by_leader[wallet]) for wallet in ordered_leaders]

    leader_rows = []
    leave_one_out = []
    for wallet in ordered_leaders:
        rows = by_leader[wallet]
        leader_rows.append({
            "wallet": wallet,
            "share": round(len(rows) / len(history), 8) if history else None,
            "cell": summarize(rows),
            "wins": sum(float(row["outcome"]) == 1.0 for row in rows),
            "mean_leader_price": round(
                statistics.fmean(float(row["leader_price"]) for row in rows),
                6,
            ),
            "mean_follower_mid": round(
                statistics.fmean(float(row["follower_mid_price"]) for row in rows),
                6,
            ),
        })
        retained = [
            trade for trade in history if trade["leader_wallet"] != wallet
        ]
        leave_one_out.append({
            "omitted_wallet": wallet,
            "cell": summarize(retained),
        })

    drop_dominant = []
    for count in range(0, min(5, len(ordered_leaders)) + 1):
        omitted = set(ordered_leaders[:count])
        retained = [
            trade for trade in history if trade["leader_wallet"] not in omitted
        ]
        drop_dominant.append({
            "drop_top_n": count,
            "omitted_wallets": ordered_leaders[:count],
            "cell": summarize(retained),
        })

    timestamps = sorted(int(trade["trade_ts"]) for trade in history)
    midpoint = timestamps[len(timestamps) // 2] if timestamps else None
    temporal = {}
    if midpoint is not None:
        temporal["first_half"] = summarize([
            trade for trade in history if int(trade["trade_ts"]) < midpoint
        ])
        temporal["second_half"] = summarize([
            trade for trade in history if int(trade["trade_ts"]) >= midpoint
        ])
        temporal["split_ts"] = midpoint
        temporal["split_utc"] = datetime.fromtimestamp(
            midpoint,
            tz=timezone.utc,
        ).isoformat()

    weekly: dict[str, list[dict]] = defaultdict(list)
    for trade in history:
        date = datetime.fromtimestamp(
            int(trade["trade_ts"]),
            tz=timezone.utc,
        )
        iso = date.isocalendar()
        weekly[f"{iso.year}-W{iso.week:02d}"].append(trade)
    weekly_rows = [
        {"week": week, "cell": summarize(rows)}
        for week, rows in sorted(weekly.items())
    ]

    time_bins = []
    for label, lower, upper in (
        ("le_1h", 0, 3600),
        ("1h_to_6h", 3601, 21600),
        ("6h_to_1d", 21601, 86400),
        ("1d_to_7d", 86401, 604800),
        ("gt_7d", 604801, 10**15),
    ):
        rows = [
            trade
            for trade in history
            if lower
            <= int(trade["resolution_ts"]) - int(trade["entry_ts"])
            <= upper
        ]
        time_bins.append({"bin": label, "cell": summarize(rows)})

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_ledger": str(ledger_path),
        "source_sha256": sha256_file(ledger_path),
        "cell_definition": "price_source == oracle_history",
        "overall": summarize(history),
        "concentration": {
            "n_leaders": len(ordered_leaders),
            "gini_follow_counts": (
                round(gini_counts(counts), 8) if counts else None
            ),
            "top_1_share": round(counts[0] / len(history), 8) if counts else None,
            "top_2_share": (
                round(sum(counts[:2]) / len(history), 8)
                if counts else None
            ),
        },
        "leaders": leader_rows,
        "leave_one_leader_out": leave_one_out,
        "drop_dominant_leaders": drop_dominant,
        "temporal_halves": temporal,
        "weekly": weekly_rows,
        "time_to_resolution": time_bins,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    result = run_audit(args.ledger)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({
        "overall": result["overall"],
        "concentration": result["concentration"],
        "drop_top_two": result["drop_dominant_leaders"][2],
        "temporal_halves": result["temporal_halves"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())