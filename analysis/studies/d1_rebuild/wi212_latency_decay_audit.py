"""WI-212: matched-event latency decay on corrected follow ledgers.

The controlling one-hour historical and prospective ledgers define the events.
For each event, this audit recovers the exact outcome token from the corrected
SQLite event store and reprices the same event at prespecified delays. It does
not reselect leaders or substitute settlement outcomes for missing prices.
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

HERE = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

from leader_inference_audit import (
    cluster_bootstrap,
    equal_leader_summary,
    sha256_file,
)
from oos_sqlite_study import open_event_db
from price_history_client import PriceHistoryClient
from simulator_v2 import make_execution_price_oracle
from wi204_matched_execution_audit import cluster_mean_ci


DEFAULT_HISTORICAL_LEDGER = (
    ROOT / "analysis" / "metrics_v2" / "historical_condition_map_sqlite"
    / "complete_wallets_ledger.json.gz"
)
DEFAULT_HISTORICAL_DB = ROOT / "analysis" / "data" / "historical_event_store_v2.sqlite"
DEFAULT_OOS_LEDGER = (
    ROOT / "analysis" / "metrics_v2" / "oos_condition_map_sqlite"
    / "complete_wallets_ledger.json.gz"
)
DEFAULT_OOS_DB = ROOT / "analysis" / "data" / "oos_event_store_v1.sqlite"
DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "wi212_latency_decay_audit.json"
DEFAULT_DELAYS = (60, 300, 900, 1800, 3600, 21600, 86400)
HEADLINE_DELAY = 3600
PREMIUM = 0.01
PRICE_SOURCE = "oracle_history"
BOOTSTRAP_SEED = 20260717

logger = logging.getLogger("wi212_latency_decay")
EventKey = tuple[int, str, str, str]


def setup_logging(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(path, mode="w", encoding="utf-8"),
        ],
        force=True,
    )


def event_key(row: dict) -> EventKey:
    return (
        int(row["trade_ts"]),
        str(row["leader_wallet"]).lower(),
        str(row["conditionId"]).lower(),
        str(row["outcome_side"]).strip().lower(),
    )


def load_controlling_events(path: Path) -> dict[EventKey, dict]:
    with gzip.open(path, "rt", encoding="utf-8") as file:
        payload = json.load(file)
    rows = [
        row for row in payload.get("trades", [])
        if row.get("price_source") == PRICE_SOURCE
    ]
    indexed: dict[EventKey, dict] = {}
    for row in rows:
        key = event_key(row)
        if key in indexed:
            raise ValueError(f"duplicate controlling event key: {key}")
        indexed[key] = row
    return indexed


def recover_event_inputs(
    event_db_path: Path,
    controlling: dict[EventKey, dict],
) -> tuple[dict[EventKey, dict], dict]:
    wanted = set(controlling)
    recovered: dict[EventKey, dict] = {}
    duplicate_equivalent = 0
    connection = open_event_db(event_db_path)
    try:
        connection.execute(
            """
            CREATE TEMP TABLE wanted_events (
                ts INTEGER NOT NULL,
                wallet TEXT NOT NULL,
                condition_id TEXT NOT NULL,
                outcome_side TEXT NOT NULL,
                PRIMARY KEY(ts, wallet, condition_id, outcome_side)
            ) WITHOUT ROWID
            """
        )
        connection.executemany(
            """
            INSERT INTO wanted_events(ts, wallet, condition_id, outcome_side)
            VALUES (?, ?, ?, ?)
            """,
            sorted(wanted),
        )
        event_store_trade_rows = int(
            connection.execute("SELECT COUNT(*) FROM trade_events").fetchone()[0]
        )
        cursor = connection.execute(
            """
            SELECT t.ts, w.wallet, t.asset, t.condition_id, t.outcome_side,
                   t.resolution_ts, t.outcome
            FROM trade_events t
            JOIN source_wallets w USING(wallet_id)
            WHERE EXISTS (
                SELECT 1
                FROM wanted_events q
                WHERE q.ts = t.ts
                  AND q.wallet = w.wallet
                  AND q.condition_id = t.condition_id
                  AND q.outcome_side = lower(trim(t.outcome_side))
            )
            ORDER BY t.event_id
            """
        )
        for timestamp, wallet, asset, condition_id, outcome_side, resolution_ts, outcome in cursor:
            key = (
                int(timestamp),
                str(wallet).lower(),
                str(condition_id).lower(),
                str(outcome_side).strip().lower(),
            )
            if key not in wanted:
                continue
            candidate = {
                "ts": int(timestamp),
                "trade_ts": int(timestamp),
                "wallet": str(wallet).lower(),
                "asset": str(asset),
                "conditionId": str(condition_id).lower(),
                "outcome_side": str(outcome_side),
                "resolution_ts": int(resolution_ts),
                "outcome": float(outcome),
            }
            if key in recovered:
                if candidate != recovered[key]:
                    raise ValueError(f"conflicting event-store rows for {key}")
                duplicate_equivalent += 1
            else:
                recovered[key] = candidate
    finally:
        connection.close()

    missing = wanted - set(recovered)
    if missing:
        raise ValueError(
            f"event store did not resolve {len(missing)} controlling events; "
            f"sample={sorted(missing)[:3]}"
        )

    field_mismatches = Counter()
    for key, event in recovered.items():
        original = controlling[key]
        if int(original["resolution_ts"]) != event["resolution_ts"]:
            field_mismatches["resolution_ts"] += 1
        if abs(float(original["outcome"]) - event["outcome"]) > 1e-12:
            field_mismatches["outcome"] += 1
    if field_mismatches:
        raise ValueError(f"event-store/ledger field mismatch: {dict(field_mismatches)}")

    return recovered, {
        "event_store_trade_rows": event_store_trade_rows,
        "matching_rows_returned": len(recovered) + duplicate_equivalent,
        "events_requested": len(controlling),
        "events_recovered": len(recovered),
        "equivalent_duplicate_rows": duplicate_equivalent,
        "missing_events": 0,
        "field_mismatches": {},
    }


def _return_pct(outcome: float, fill_price: float) -> float:
    return 100.0 * (outcome - fill_price) / fill_price


def reprice_delay(
    events: dict[EventKey, dict],
    delay_seconds: int,
    price_oracle: Callable[[dict, int], dict | None],
) -> tuple[dict[EventKey, dict], dict]:
    accepted: dict[EventKey, dict] = {}
    excluded = Counter()
    source_counts = Counter()
    for key, event in events.items():
        entry_ts = event["trade_ts"] + delay_seconds
        if entry_ts >= event["resolution_ts"]:
            excluded["entry_not_before_resolution"] += 1
            continue
        result = price_oracle(event, entry_ts)
        if result is None or result.get("p") is None:
            excluded["price_missing"] += 1
            continue
        source = str(result.get("source", "oracle"))
        source_counts[source] += 1
        if source != PRICE_SOURCE:
            excluded["not_direct_history"] += 1
            continue
        try:
            observed_at = int(result["t"])
            mid_price = float(result["p"])
        except (KeyError, TypeError, ValueError):
            excluded["invalid_price_record"] += 1
            continue
        if observed_at < entry_ts:
            excluded["observation_before_entry"] += 1
            continue
        if observed_at >= event["resolution_ts"]:
            excluded["observation_not_before_resolution"] += 1
            continue
        fill_price = mid_price + PREMIUM
        if fill_price <= 0 or fill_price > 1:
            excluded["infeasible_fill"] += 1
            continue
        accepted[key] = {
            "delay_seconds": delay_seconds,
            "entry_ts": entry_ts,
            "oracle_price_ts": observed_at,
            "oracle_lag_seconds": observed_at - entry_ts,
            "mid_price": mid_price,
            "fill_price": fill_price,
            "return_pct": _return_pct(event["outcome"], fill_price),
        }
    return accepted, {
        "requested": len(events),
        "accepted": len(accepted),
        "coverage_share": round(len(accepted) / len(events), 8) if events else None,
        "excluded": dict(sorted(excluded.items())),
        "source_counts": dict(sorted(source_counts.items())),
    }


def inference_summary(
    rows: Iterable[tuple[EventKey, dict]],
    events: dict[EventKey, dict],
    n_bootstrap: int,
    seed: int,
) -> dict:
    pairs = list(rows)
    values = [float(row["return_pct"]) for _, row in pairs]
    observation_lags = [
        int(row["oracle_lag_seconds"])
        for _, row in pairs
        if row.get("oracle_lag_seconds") is not None
    ]
    leaders = [events[key]["wallet"] for key, _ in pairs]
    clusters: dict[str, list[float]] = defaultdict(list)
    for value, leader in zip(values, leaders):
        clusters[leader].append(value)
    counts = sorted((len(rows) for rows in clusters.values()), reverse=True)
    if not values:
        return {
            "n": 0,
            "event_weighted_mean_pct": None,
            "leader_clustered": cluster_mean_ci([], []),
            "equal_leader": equal_leader_summary({}),
            "leader_bootstrap": cluster_bootstrap({}, n_bootstrap, seed),
            "concentration": {"top_1_share": None, "top_2_share": None},
            "observation_lag_seconds": {
                "median": None,
                "p90": None,
            },
        }
    ordered_lags = sorted(observation_lags)
    return {
        "n": len(values),
        "event_weighted_mean_pct": round(statistics.fmean(values), 6),
        "median_pct": round(statistics.median(values), 6),
        "leader_clustered": cluster_mean_ci(values, leaders),
        "equal_leader": equal_leader_summary(clusters),
        "leader_bootstrap": cluster_bootstrap(clusters, n_bootstrap, seed),
        "concentration": {
            "top_1_share": round(counts[0] / len(values), 6),
            "top_2_share": round(sum(counts[:2]) / len(values), 6),
        },
        "observation_lag_seconds": {
            "median": round(statistics.median(ordered_lags), 6),
            "p90": ordered_lags[int(0.9 * (len(ordered_lags) - 1))],
        },
    }


def paired_difference_summary(
    common_keys: set[EventKey],
    priced: dict[int, dict[EventKey, dict]],
    delay_seconds: int,
    events: dict[EventKey, dict],
    n_bootstrap: int,
    seed: int,
) -> dict:
    values = [
        priced[delay_seconds][key]["return_pct"]
        - priced[HEADLINE_DELAY][key]["return_pct"]
        for key in sorted(common_keys)
    ]
    leaders = [events[key]["wallet"] for key in sorted(common_keys)]
    clusters: dict[str, list[float]] = defaultdict(list)
    for value, leader in zip(values, leaders):
        clusters[leader].append(value)
    return {
        "comparison": f"delay_{delay_seconds}_minus_{HEADLINE_DELAY}",
        "n": len(values),
        "mean_difference_pp": round(statistics.fmean(values), 6) if values else None,
        "leader_clustered": cluster_mean_ci(values, leaders),
        "equal_leader": equal_leader_summary(clusters),
        "leader_bootstrap": cluster_bootstrap(clusters, n_bootstrap, seed),
    }


def headline_reproduction(
    controlling: dict[EventKey, dict],
    repriced: dict[EventKey, dict],
    tolerance: float = 1e-9,
) -> dict:
    missing = set(controlling) - set(repriced)
    mismatches = Counter()
    samples = []
    for key in sorted(set(controlling) & set(repriced)):
        original = controlling[key]
        current = repriced[key]
        comparisons = {
            "entry_ts": (
                int(original["entry_ts"]),
                int(current["entry_ts"]),
                None,
            ),
            "oracle_price_ts": (
                int(original["oracle_price_ts"]),
                int(current["oracle_price_ts"]),
                None,
            ),
            "mid_price": (
                float(original["follower_mid_price"]),
                float(current["mid_price"]),
                6,
            ),
            "fill_price": (
                float(original["follower_fill_price"]),
                float(current["fill_price"]),
                6,
            ),
            "return_pct": (
                float(original["follower_return_pct"]),
                float(current["return_pct"]),
                4,
            ),
        }
        changed = []
        for field, (old, new, decimal_places) in comparisons.items():
            if decimal_places is None:
                equal = old == new
            else:
                serialization_tolerance = 0.5 * 10 ** (-decimal_places)
                equal = abs(old - new) <= serialization_tolerance + tolerance
            if not equal:
                mismatches[field] += 1
                changed.append(field)
        if changed and len(samples) < 10:
            samples.append({"event_key": list(key), "fields": changed})
    exact = not missing and not mismatches
    return {
        "exact_within_tolerance": exact,
        "tolerance": tolerance,
        "controlling_events": len(controlling),
        "repriced_events": len(repriced),
        "missing_events": len(missing),
        "mismatch_counts": dict(sorted(mismatches.items())),
        "samples": samples,
    }


def audit_arm(
    name: str,
    ledger_path: Path,
    event_db_path: Path,
    delays: tuple[int, ...],
    price_oracle: Callable[[dict, int], dict | None],
    price_client: PriceHistoryClient | None,
    prefetch: bool,
    n_bootstrap: int,
) -> tuple[dict, list[dict]]:
    controlling = load_controlling_events(ledger_path)
    events, event_store_audit = recover_event_inputs(event_db_path, controlling)
    priced: dict[int, dict[EventKey, dict]] = {}
    coverage: dict[int, dict] = {}
    for delay in delays:
        logger.info("%s delay=%ds events=%d", name, delay, len(events))
        if prefetch and price_client is not None:
            price_client.prefetch_for_events(events.values(), delta_seconds=delay)
        priced[delay], coverage[delay] = reprice_delay(events, delay, price_oracle)

    if HEADLINE_DELAY not in priced:
        raise ValueError(f"delays must include the headline delay {HEADLINE_DELAY}")
    reproduction = headline_reproduction(controlling, priced[HEADLINE_DELAY])
    if not reproduction["exact_within_tolerance"]:
        raise RuntimeError(f"{name} one-hour reproduction failed: {reproduction}")

    common_keys = set(events)
    for delay in delays:
        common_keys &= set(priced[delay])

    delay_rows = []
    ledger_rows = []
    for delay_index, delay in enumerate(delays):
        policy_rows = priced[delay].items()
        common_rows = ((key, priced[delay][key]) for key in sorted(common_keys))
        delay_rows.append({
            "delay_seconds": delay,
            "coverage": coverage[delay],
            "available_event_summary": inference_summary(
                policy_rows,
                events,
                n_bootstrap,
                BOOTSTRAP_SEED + delay_index,
            ),
            "common_support_summary": inference_summary(
                common_rows,
                events,
                n_bootstrap,
                BOOTSTRAP_SEED + 100 + delay_index,
            ),
            "paired_vs_one_hour": paired_difference_summary(
                common_keys,
                priced,
                delay,
                events,
                n_bootstrap,
                BOOTSTRAP_SEED + 200 + delay_index,
            ),
        })
        for key in sorted(priced[delay]):
            row = priced[delay][key]
            ledger_rows.append({
                "arm": name,
                "trade_ts": key[0],
                "leader_wallet": key[1],
                "conditionId": key[2],
                "outcome_side": events[key]["outcome_side"],
                "delay_seconds": delay,
                "on_all_delay_common_support": key in common_keys,
                "entry_ts": row["entry_ts"],
                "oracle_price_ts": row["oracle_price_ts"],
                "oracle_lag_seconds": row["oracle_lag_seconds"],
                "follower_mid_price": round(row["mid_price"], 6),
                "follower_fill_price": round(row["fill_price"], 6),
                "outcome": events[key]["outcome"],
                "resolution_ts": events[key]["resolution_ts"],
                "follower_return_pct": round(row["return_pct"], 6),
            })

    return {
        "source_ledger": str(ledger_path),
        "source_ledger_sha256": sha256_file(ledger_path),
        "event_store": str(event_db_path),
        "event_store_size_bytes": event_db_path.stat().st_size,
        "event_store_audit": event_store_audit,
        "headline_reproduction": reproduction,
        "common_support": {
            "n": len(common_keys),
            "share_of_controlling_events": round(
                len(common_keys) / len(controlling), 8
            ) if controlling else None,
        },
        "delays": delay_rows,
    }, ledger_rows


def run_audit(
    historical_ledger: Path,
    historical_db: Path,
    oos_ledger: Path,
    oos_db: Path,
    delays: tuple[int, ...],
    out_path: Path,
    price_client: PriceHistoryClient | None = None,
    price_oracle: Callable[[dict, int], dict | None] | None = None,
    prefetch: bool = True,
    n_bootstrap: int = 10_000,
) -> dict:
    if not delays or any(delay < 0 for delay in delays):
        raise ValueError("delays must be non-empty and non-negative")
    delays = tuple(sorted(set(delays)))
    if HEADLINE_DELAY not in delays:
        raise ValueError(f"delays must include {HEADLINE_DELAY}")
    if price_client is None and price_oracle is None:
        price_client = PriceHistoryClient()
    if price_oracle is None:
        price_oracle = make_execution_price_oracle(price_client)

    historical, historical_rows = audit_arm(
        "historical",
        historical_ledger,
        historical_db,
        delays,
        price_oracle,
        price_client,
        prefetch,
        n_bootstrap,
    )
    oos, oos_rows = audit_arm(
        "prospective",
        oos_ledger,
        oos_db,
        delays,
        price_oracle,
        price_client,
        prefetch,
        n_bootstrap,
    )

    ledger_path = out_path.with_name(f"{out_path.stem}_ledger.json.gz")
    temporary_ledger = Path(str(ledger_path) + ".tmp")
    with gzip.open(temporary_ledger, "wt", encoding="utf-8") as file:
        json.dump({
            "schema_version": 1,
            "delays_seconds": list(delays),
            "rows": historical_rows + oos_rows,
        }, file, separators=(",", ":"))
    os.replace(temporary_ledger, ledger_path)

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "design": {
            "event_set": "controlling one-hour direct-history follows",
            "delays_seconds": list(delays),
            "headline_delay_seconds": HEADLINE_DELAY,
            "premium": PREMIUM,
            "price_source": PRICE_SOURCE,
            "common_support": "events with a valid direct-history price before resolution at every tested delay",
            "selection": "fixed; leaders and events are not reselected by delay",
            "inference": "event-weighted, equal-leader, finite-G leader-clustered, and leader bootstrap",
        },
        "historical": historical,
        "prospective": oos,
        "event_ledger": str(ledger_path),
        "event_ledger_sha256": sha256_file(ledger_path),
        "price_client_stats": price_client.stats() if price_client else None,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_suffix(out_path.suffix + ".tmp")
    temporary.write_text(json.dumps(result, indent=2), encoding="utf-8")
    os.replace(temporary, out_path)
    return result


def parse_delays(value: str) -> tuple[int, ...]:
    return tuple(int(item.strip()) for item in value.split(",") if item.strip())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--historical-ledger", type=Path, default=DEFAULT_HISTORICAL_LEDGER)
    parser.add_argument("--historical-db", type=Path, default=DEFAULT_HISTORICAL_DB)
    parser.add_argument("--oos-ledger", type=Path, default=DEFAULT_OOS_LEDGER)
    parser.add_argument("--oos-db", type=Path, default=DEFAULT_OOS_DB)
    parser.add_argument(
        "--delays",
        default=",".join(str(delay) for delay in DEFAULT_DELAYS),
    )
    parser.add_argument("--bootstrap", type=int, default=10_000)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--no-prefetch", action="store_true")
    args = parser.parse_args()
    setup_logging(args.out.with_suffix(".log"))
    result = run_audit(
        args.historical_ledger,
        args.historical_db,
        args.oos_ledger,
        args.oos_db,
        parse_delays(args.delays),
        args.out,
        prefetch=not args.no_prefetch,
        n_bootstrap=args.bootstrap,
    )
    logger.info(
        "WI-212 complete historical_common=%d prospective_common=%d",
        result["historical"]["common_support"]["n"],
        result["prospective"]["common_support"]["n"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
