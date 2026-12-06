"""WI-211: audit whether closed-position timestamps mark outcome availability.

The simulator currently treats ``closed_positions.timestamp`` as a market
resolution timestamp. The official Data API schema does not define that field.
This audit uses three internal checks:

* the same market-side should have the same timestamp across wallets if the
  field records market resolution;
* the timestamp should be near the record's common ``endDate``;
* a timestamp equal or close to the wallet's last fill is more consistent with
  position close/activity time than with market resolution time.

The audit is diagnostic. ``endDate`` is a scheduled market date, not guaranteed
ground-truth resolution time, so no single comparison is treated as decisive.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import math
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


ROOT = Path(__file__).resolve().parents[3]
POOLS = {
    "leaderboard": ROOT / "analysis" / "data" / "traders",
    "random": ROOT / "analysis" / "data" / "traders_random",
}
DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "wi211_closed_position_timestamp_audit.json"
DEFAULT_LOG = ROOT / "analysis" / "metrics_v2" / "wi211_closed_position_timestamp_audit.log"

logger = logging.getLogger("wi211")


def setup_logging(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)s | %(message)s",
        "%Y-%m-%dT%H:%M:%S",
    )
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    file_handler = logging.FileHandler(path, mode="w", encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(stream)
    logger.addHandler(file_handler)


def parse_timestamp(value) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        timestamp = int(value)
        return timestamp if timestamp > 0 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        timestamp = int(float(text))
        if timestamp > 0:
            return timestamp
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def trader_paths(directory: Path, max_wallets: int | None = None) -> list[Path]:
    paths = sorted(list(directory.glob("*.json")) + list(directory.glob("*.json.gz")))
    gzip_stems = {
        path.name[:-len(".json.gz")]
        for path in paths
        if path.name.endswith(".json.gz")
    }
    paths = [
        path
        for path in paths
        if not (
            path.name.endswith(".json")
            and path.name[:-len(".json")] in gzip_stems
        )
    ]
    return paths[:max_wallets] if max_wallets is not None else paths


def load_trader(path: Path) -> dict:
    if path.name.endswith(".json.gz"):
        with gzip.open(path, "rt", encoding="utf-8") as file:
            return json.load(file)
    with path.open("r", encoding="utf-8") as file:
        return json.load(file)


def quantiles(values: list[float]) -> dict:
    finite = sorted(value for value in values if math.isfinite(value))
    if not finite:
        return {"n": 0}

    def percentile(probability: float) -> float:
        index = probability * (len(finite) - 1)
        lower = int(math.floor(index))
        upper = int(math.ceil(index))
        if lower == upper:
            return finite[lower]
        weight = index - lower
        return finite[lower] * (1 - weight) + finite[upper] * weight

    return {
        "n": len(finite),
        "min": round(finite[0], 6),
        "p05": round(percentile(0.05), 6),
        "p25": round(percentile(0.25), 6),
        "median": round(statistics.median(finite), 6),
        "p75": round(percentile(0.75), 6),
        "p95": round(percentile(0.95), 6),
        "max": round(finite[-1], 6),
    }


def summarize_traders(traders: Iterable[dict]) -> dict:
    counts = defaultdict(int)
    market_side_timestamps: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)
    timestamp_minus_end_days: list[float] = []
    timestamp_minus_last_fill_hours: list[float] = []
    before_end_examples: list[dict] = []

    for trader in traders:
        counts["wallets"] += 1
        wallet = str(trader.get("wallet", ""))
        last_fill: dict[tuple[str, str], int] = {}
        for trade in trader.get("trades") or []:
            condition_id = trade.get("conditionId")
            outcome = trade.get("outcome")
            timestamp = parse_timestamp(trade.get("timestamp"))
            if not condition_id or outcome is None or timestamp is None:
                continue
            key = (str(condition_id), str(outcome))
            last_fill[key] = max(last_fill.get(key, 0), timestamp)

        for position in trader.get("closed_positions") or []:
            counts["closed_positions"] += 1
            condition_id = position.get("conditionId")
            outcome = position.get("outcome")
            timestamp = parse_timestamp(position.get("timestamp"))
            if not condition_id or outcome is None or timestamp is None:
                counts["closed_positions_without_usable_key_timestamp"] += 1
                continue
            counts["closed_positions_with_timestamp"] += 1
            key = (str(condition_id), str(outcome))
            market_side_timestamps[key].append((wallet, timestamp))

            end_timestamp = parse_timestamp(position.get("endDate"))
            if end_timestamp is not None:
                counts["closed_positions_with_end_date"] += 1
                difference_days = (timestamp - end_timestamp) / 86400
                timestamp_minus_end_days.append(difference_days)
                if difference_days < -1:
                    counts["timestamp_more_than_one_day_before_end"] += 1
                    if len(before_end_examples) < 20:
                        before_end_examples.append({
                            "wallet": wallet,
                            "conditionId": str(condition_id),
                            "outcome": str(outcome),
                            "timestamp": timestamp,
                            "endDate": position.get("endDate"),
                            "difference_days": round(difference_days, 3),
                        })
                if abs(difference_days) <= 1:
                    counts["timestamp_within_one_day_of_end"] += 1

            latest = last_fill.get(key)
            if latest is not None:
                counts["closed_positions_with_matching_fill"] += 1
                difference_hours = (timestamp - latest) / 3600
                timestamp_minus_last_fill_hours.append(difference_hours)
                if abs(difference_hours) <= 1:
                    counts["timestamp_within_one_hour_of_last_fill"] += 1
                if timestamp == latest:
                    counts["timestamp_equals_last_fill"] += 1

    shared_ranges_hours: list[float] = []
    shared_groups = []
    for (condition_id, outcome), observations in market_side_timestamps.items():
        wallets = {wallet for wallet, _ in observations}
        timestamps = {timestamp for _, timestamp in observations}
        if len(wallets) < 2:
            continue
        counts["shared_market_side_groups"] += 1
        if len(timestamps) == 1:
            counts["shared_groups_identical_timestamp"] += 1
        else:
            counts["shared_groups_different_timestamps"] += 1
        range_hours = (max(timestamps) - min(timestamps)) / 3600
        shared_ranges_hours.append(range_hours)
        shared_groups.append({
            "conditionId": condition_id,
            "outcome": outcome,
            "n_wallets": len(wallets),
            "n_unique_timestamps": len(timestamps),
            "range_hours": round(range_hours, 3),
        })

    shared_groups.sort(key=lambda row: (row["range_hours"], row["n_wallets"]), reverse=True)
    shared_total = counts["shared_market_side_groups"]
    end_total = counts["closed_positions_with_end_date"]
    fill_total = counts["closed_positions_with_matching_fill"]
    return {
        "counts": dict(counts),
        "rates": {
            "shared_groups_with_identical_timestamp": round(
                counts["shared_groups_identical_timestamp"] / shared_total,
                6,
            ) if shared_total else None,
            "timestamp_within_one_day_of_end": round(
                counts["timestamp_within_one_day_of_end"] / end_total,
                6,
            ) if end_total else None,
            "timestamp_more_than_one_day_before_end": round(
                counts["timestamp_more_than_one_day_before_end"] / end_total,
                6,
            ) if end_total else None,
            "timestamp_equals_last_fill": round(
                counts["timestamp_equals_last_fill"] / fill_total,
                6,
            ) if fill_total else None,
            "timestamp_within_one_hour_of_last_fill": round(
                counts["timestamp_within_one_hour_of_last_fill"] / fill_total,
                6,
            ) if fill_total else None,
        },
        "distributions": {
            "shared_market_side_timestamp_range_hours": quantiles(shared_ranges_hours),
            "timestamp_minus_end_date_days": quantiles(timestamp_minus_end_days),
            "timestamp_minus_last_fill_hours": quantiles(timestamp_minus_last_fill_hours),
        },
        "largest_shared_timestamp_ranges": shared_groups[:20],
        "timestamp_before_end_examples": before_end_examples,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pool", choices=sorted(POOLS), default="leaderboard")
    parser.add_argument("--max-wallets", type=int, default=50)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    args = parser.parse_args()

    setup_logging(args.log)
    paths = trader_paths(POOLS[args.pool], args.max_wallets)
    logger.info("Auditing %d %s wallets", len(paths), args.pool)

    def traders():
        for index, path in enumerate(paths, 1):
            try:
                yield load_trader(path)
            except (OSError, ValueError, json.JSONDecodeError) as error:
                logger.warning("Could not load %s: %s", path.name, error)
            if index % 25 == 0:
                logger.info("Loaded %d/%d wallets", index, len(paths))

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pool": args.pool,
        "max_wallets": args.max_wallets,
        "source_directory": str(POOLS[args.pool]),
        "interpretation_guardrail": (
            "The Data API does not define closed_positions.timestamp. endDate "
            "is scheduled metadata, not guaranteed actual resolution time."
        ),
        **summarize_traders(traders()),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    logger.info("Shared groups with identical timestamps: %s", result["rates"]["shared_groups_with_identical_timestamp"])
    logger.info("Timestamp >1 day before endDate: %s", result["rates"]["timestamp_more_than_one_day_before_end"])
    logger.info("Timestamp within 1 hour of last fill: %s", result["rates"]["timestamp_within_one_hour_of_last_fill"])
    logger.info("Wrote %s", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())