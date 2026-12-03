"""Evaluate a fixed audit contract and trace a frozen raw-record panel offline."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import math
import random
import shutil
import sqlite3
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import ijson

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.follow_cap_binding_audit import (
    ARMS,
    compare_ledgers,
    load_trades,
    make_ledger_oracle,
)
from analysis.studies.d1_rebuild.leader_inference_audit import sha256_file
from analysis.studies.d1_rebuild.oos_sqlite_study import load_condition_records, run_disk_simulator
from analysis.studies.d1_rebuild.oos_condition_map_study import atomic_json
from analysis.studies.d1_rebuild.price_history_client import PriceHistoryClient
from analysis.studies.d1_rebuild.simulator_v2 import _condition_outcome
from analysis.studies.d1_rebuild.wi204_matched_execution_audit import cluster_mean_ci

logger = logging.getLogger("protocol_validation")
DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "protocol_validation_20261024.json"


@dataclass(frozen=True)
class FollowRecord:
    ranking_ts: int = 1000
    score_resolution_ts: int = 900
    action_ts: int = 1001
    target_ts: int = 4601
    observation_ts: int | None = 4601
    reported_resolution_ts: int = 10000
    common_resolution_ts: int = 10000
    side: str = "BUY"
    action_condition: str = "condition"
    settlement_condition: str = "condition"
    action_token: str = "token"
    quote_token: str = "token"
    outcome_label: str = "No"
    outcome_index: int = 0
    reported_outcome: float = 1.0
    payouts: tuple[float, float] = (1.0, 0.0)
    labels: tuple[str, str] = ("No", "Yes")
    price: float = 0.5
    followed_before: bool = False


def timestamp_failures(row: FollowRecord) -> list[str]:
    failures = []
    if row.score_resolution_ts >= row.ranking_ts:
        failures.append("score_not_before_ranking")
    if row.observation_ts is None or not (
        row.ranking_ts <= row.action_ts < row.target_ts
        <= row.observation_ts < row.reported_resolution_ts
    ):
        failures.append("event_time_order")
    return failures


def contract_failures(row: FollowRecord) -> list[str]:
    failures = timestamp_failures(row)
    if row.reported_resolution_ts != row.common_resolution_ts:
        failures.append("wrong_settlement_clock")
    if row.action_condition != row.settlement_condition:
        failures.append("wrong_settlement_condition")
    if row.action_token != row.quote_token:
        failures.append("wrong_quote_token")
    if row.side != "BUY":
        failures.append("not_a_buy")
    if sorted(row.payouts) != [0.0, 1.0]:
        failures.append("non_binary_payout")
    reference = _condition_outcome(
        {"outcomes": dict(zip(row.labels, row.payouts)),
         "outcomes_by_index": list(row.payouts)},
        row.outcome_label, row.outcome_index,
    )
    if reference is None or reference != row.reported_outcome:
        failures.append("outcome_join")
    if not math.isfinite(row.price) or not 0 <= row.price <= 0.99:
        failures.append("invalid_price_or_fill")
    if row.followed_before:
        failures.append("duplicate_follow")
    return failures


def fixed_cases() -> list[tuple[str, FollowRecord, bool]]:
    base = FollowRecord()
    return [
        ("valid_no_first", base, True),
        ("valid_yes_first", replace(base, labels=("Yes", "No"), outcome_label="Yes"), True),
        ("valid_losing_side", replace(base, outcome_label="Yes", outcome_index=1,
                                     reported_outcome=0.0), True),
        ("valid_target_equality", replace(base, action_ts=1000, target_ts=4600), True),
        ("valid_last_pre_settlement_second", replace(base, observation_ts=9999), True),
        ("valid_one_dollar_fill", replace(base, price=0.99), True),
        ("future_score", replace(base, score_resolution_ts=1001), False),
        ("score_cutoff_equality", replace(base, score_resolution_ts=1000), False),
        ("action_before_ranking", replace(base, action_ts=999), False),
        ("missing_observation_time", replace(base, observation_ts=None), False),
        ("observation_before_target", replace(base, observation_ts=4600), False),
        ("observation_at_settlement", replace(base, observation_ts=10000), False),
        ("wallet_clock_after_common_resolution", replace(base, common_resolution_ts=4000), False),
        ("wrong_condition", replace(base, settlement_condition="other"), False),
        ("wrong_token_same_time", replace(base, quote_token="other-token"), False),
        ("sell_with_valid_timestamps", replace(base, side="SELL"), False),
        ("index_label_conflict", replace(base, outcome_label="Yes"), False),
        ("wrong_reported_payoff", replace(base, reported_outcome=0.0), False),
        ("negative_outcome_index", replace(base, outcome_index=-1), False),
        ("fractional_payout", replace(base, payouts=(0.5, 0.5)), False),
        ("nonfinite_price", replace(base, price=float("inf")), False),
        ("over_one_dollar_fill", replace(base, price=1.0), False),
        ("negative_price", replace(base, price=-0.001), False),
        ("repeated_follow_key", replace(base, followed_before=True), False),
    ]


def benchmark() -> dict:
    results = []
    for name, record, expected in fixed_cases():
        timestamp_reasons = timestamp_failures(record)
        full_reasons = contract_failures(record)
        row = asdict(record)
        if not math.isfinite(row["price"]):
            row["price"] = str(row["price"])
        results.append({
            "case": name, "record": row, "expected_accept": expected,
            "timestamp_only_accept": not timestamp_reasons,
            "contract_accept": not full_reasons,
            "contract_reasons": full_reasons,
        })
    return {
        "design": "24 disclosed deterministic cases; a conformance test, not a held-out error-rate estimate.",
        "timestamp_baseline": "Strict score cutoff and the four reported timestamps only.",
        "reference": "Hand-specified valid/invalid cases, separate from policy returns.",
        "cases": results,
        "n_cases": len(results),
        "valid_controls": sum(row["expected_accept"] for row in results),
        "invalid_cases": sum(not row["expected_accept"] for row in results),
        "timestamp_only_invalid_accepted": sum(
            row["timestamp_only_accept"] and not row["expected_accept"] for row in results
        ),
        "contract_correct": sum(
            row["contract_accept"] == row["expected_accept"] for row in results
        ),
    }


def raw_reference_panel(root: Path, cache_root: Path, sample_size: int, seed: int) -> dict:
    ledger_path = root / "analysis/metrics_v2/oos_condition_map_sqlite_60d/complete_wallets_ledger.json.gz"
    summary_path = root / "analysis/data/oos_trade_tape_v2/2026-05-23_to_2026-07-21/summary.json"
    condition_path = root / "analysis/data/condition_resolution_map_v2.sqlite"
    rows = [row for row in load_trades(ledger_path) if row["price_source"] == "oracle_history"]
    if not 0 < sample_size <= len(rows):
        raise ValueError("sample size must be positive and no larger than the direct-history ledger")
    sample = random.Random(seed).sample(rows, sample_size)
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    paths = {row["wallet"].lower(): Path(row["artifact"]) for row in summary["wallets"]}
    targets = defaultdict(list)
    for number, row in enumerate(sample, 1):
        targets[row["leader_wallet"].lower()].append((number, row))
    with sqlite3.connect(condition_path.as_uri() + "?mode=ro", uri=True) as connection:
        conditions = load_condition_records(connection, [row["conditionId"].lower() for row in sample])
    client = PriceHistoryClient(
        cache_dir=str(cache_root / "analysis/data/price_history"),
        trades_cache_dir=str(cache_root / "analysis/data/market_trades"),
    )
    client.offline = True
    checks = []
    for wallet, selected in sorted(targets.items()):
        path = paths[wallet]
        if not path.is_absolute():
            path = root / path
        wanted = {(int(row["trade_ts"]), row["conditionId"].lower(), row["outcome_side"])
                  for _, row in selected}
        trades = defaultdict(list)
        closes = defaultdict(set)
        with gzip.open(path, "rb") as handle:
            for trade in ijson.items(handle, "trades.item", use_float=True):
                key = (int(trade["timestamp"]), str(trade["conditionId"]).lower(),
                       str(trade.get("outcome", "")))
                if key in wanted:
                    trades[key].append(trade)
        condition_sides = {(row["conditionId"].lower(), row["outcome_side"]) for _, row in selected}
        with gzip.open(path, "rb") as handle:
            for position in ijson.items(handle, "closed_positions.item", use_float=True):
                key = (str(position["conditionId"]).lower(), str(position.get("outcome", "")))
                if key in condition_sides and position.get("timestamp") is not None:
                    closes[key].add(int(position["timestamp"]))
        for number, row in selected:
            key = (int(row["trade_ts"]), row["conditionId"].lower(), row["outcome_side"])
            matched = trades[key]
            identities = {(trade.get("asset"), trade.get("side"), trade.get("outcomeIndex"))
                          for trade in matched}
            if len(identities) != 1:
                raise ValueError(f"panel event {number}: missing or ambiguous raw trade identity")
            asset, side, index = identities.pop()
            record = conditions[key[1]]
            payout = record["outcomes_by_index"][int(index)]
            quote = client.get_price_at(asset, int(row["entry_ts"]), condition_id=key[1])
            if quote is None:
                raise ValueError(f"panel event {number}: missing archived exact-token observation")
            close_times = closes[(key[1], key[2])]
            wallet_clock = next(iter(close_times)) if len(close_times) == 1 else None
            observed = int(row["oracle_price_ts"])
            checks.append({
                "panel_event": number,
                "raw_buy": side == "BUY",
                "indexed_payoff_matches": float(payout) == float(row["outcome"]),
                "common_clock_matches": record["resolution_ts"] == row["resolution_ts"],
                "exact_token_quote_matches": (
                    quote["source"] == "history" and int(quote["t"]) == observed
                    and abs(float(quote["p"]) - float(row["follower_mid_price"])) <= 0.0000005
                ),
                "common_clock_admissible": int(row["entry_ts"]) <= observed < int(record["resolution_ts"]),
                "wallet_clock_unique": wallet_clock is not None,
                "wallet_clock_admissible": (
                    int(row["entry_ts"]) <= observed < wallet_clock
                    if wallet_clock is not None else None
                ),
                "evidence": {
                    "raw_side": side,
                    "raw_outcome_index": int(index),
                    "reference_payouts": record["outcomes_by_index"],
                    "ledger_outcome": float(row["outcome"]),
                    "common_resolution_ts": int(record["resolution_ts"]),
                    "ledger_resolution_ts": int(row["resolution_ts"]),
                    "wallet_close_ts": wallet_clock,
                    "target_ts": int(row["entry_ts"]),
                    "cached_observation_ts": int(quote["t"]),
                    "ledger_observation_ts": observed,
                    "cached_price": float(quote["p"]),
                    "ledger_price": float(row["follower_mid_price"]),
                    "cached_source": quote["source"],
                    "raw_asset_sha256": hashlib.sha256(str(asset).encode()).hexdigest(),
                },
            })
        logger.info("Panel wallet processed; events=%d/%d", len(checks), sample_size)
    fields = ("raw_buy", "indexed_payoff_matches", "common_clock_matches",
              "exact_token_quote_matches", "common_clock_admissible")
    return {
        "sample_size": sample_size, "seed": seed,
        "frame": "Uniform sample without replacement from 1,470 frozen direct-history prospective follows.",
        "scope": (
            "Raw API records, frozen condition map, and exact-token cached histories. "
            "Not independent on-chain trade-side validation or historical feed-availability validation. "
            "The wallet-clock substitution changes only the final timestamp test on this fixed selected panel."
        ),
        "source_ledger_sha256": sha256_file(ledger_path),
        "source_tape_summary_sha256": sha256_file(summary_path),
        "source_condition_db_sha256": sha256_file(condition_path),
        "matches": {field: sum(row[field] for row in checks) for field in fields},
        "wallet_clock_unique": sum(row["wallet_clock_unique"] for row in checks),
        "wallet_clock_rejects": sum(row["wallet_clock_admissible"] is False for row in checks),
        "all_reference_checks_match": all(row[field] for row in checks for field in fields),
        "checks": sorted(checks, key=lambda row: row["panel_event"]),
        "price_client_stats": client.stats(),
    }


def dependence_checks(root: Path) -> dict:
    output = {}
    for name, directory in (
        ("historical", "historical_condition_map_sqlite"),
        ("prospective", "oos_condition_map_sqlite_60d"),
    ):
        path = root / "analysis/metrics_v2" / directory / "complete_wallets_ledger.json.gz"
        rows = [row for row in load_trades(path) if row["price_source"] == "oracle_history"]
        values = [float(row["follower_return_pct"]) for row in rows]
        output[name] = {
            "source_ledger_sha256": sha256_file(path),
            "scope": "Separate one-way condition and ISO-entry-week checks; neither resolves shared ownership or event-family dependence.",
            "condition": cluster_mean_ci(values, [row["conditionId"] for row in rows]),
            "entry_week": cluster_mean_ci(values, [
                datetime.fromtimestamp(int(row["entry_ts"]), timezone.utc).strftime("%G-W%V")
                for row in rows
            ]),
        }
    return output


def candidate_replay(root: Path, workspace: Path) -> dict:
    if workspace.exists():
        raise FileExistsError(workspace)
    workspace.mkdir(parents=True)
    results = {}
    for name, config in ARMS.items():
        database = root / config["database"].relative_to(ROOT)
        ledger = root / config["ledger"].relative_to(ROOT)
        working_db = workspace / database.name
        logger.info("Copying %s store; frozen source remains read-only", name)
        shutil.copy2(database, working_db)
        with sqlite3.connect(working_db) as connection:
            source_summary = root / config["source_summary"].relative_to(ROOT)
            connection.execute(
                "UPDATE metadata SET value=? WHERE key='source_summary'",
                (str(source_summary),),
            )
        frozen = load_trades(ledger)
        summary = run_disk_simulator(
            working_db, workspace / name,
            price_oracle=make_ledger_oracle(frozen), prefetch=False,
        )
        comparison = compare_ledgers(frozen, load_trades(Path(summary["ledger"])))
        if not comparison["equivalent"]:
            raise ValueError(f"{name} candidate replay changed the frozen ledger: {comparison}")
        results[name] = {
            "source_ledger_sha256": sha256_file(ledger),
            "scope": (
                "Selection replay using frozen accepted-event prices only. "
                "price_missing counts candidates absent from that ledger, not missing historical endpoint data."
            ),
            "ledger_comparison": comparison,
            "candidate_accounting": summary["candidate_accounting"],
            "diagnostics": summary["input_diagnostics"],
            "price_client_stats": summary["price_client_stats"],
        }
        logger.info("%s replay complete: %s", name, summary["candidate_accounting"])
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path)
    parser.add_argument("--cache-root", type=Path)
    parser.add_argument("--sample-size", type=int, default=100)
    parser.add_argument("--seed", type=int, default=20261024)
    parser.add_argument("--replay-workspace", type=Path)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(args.out.with_suffix(".log"), encoding="utf-8")],
    )
    result = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_sha256": sha256_file(Path(__file__)),
        "benchmark": benchmark(),
        "passed": False,
    }
    atomic_json(args.out, result)
    if args.data_root is not None:
        result["reference_panel"] = raw_reference_panel(
            args.data_root.resolve(),
            (args.cache_root or args.data_root).resolve(),
            args.sample_size, args.seed,
        )
        result["dependence"] = dependence_checks(args.data_root.resolve())
        atomic_json(args.out, result)
        if args.replay_workspace is not None:
            result["candidate_replay"] = candidate_replay(
                args.data_root.resolve(), args.replay_workspace,
            )
    elif args.replay_workspace is not None:
        parser.error("--replay-workspace requires --data-root")
    result["passed"] = (
        result["benchmark"]["contract_correct"] == result["benchmark"]["n_cases"]
        and ("reference_panel" not in result or result["reference_panel"]["all_reference_checks_match"])
    )
    temporary = args.out.with_suffix(".tmp")
    temporary.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(args.out)
    logger.info("Validation complete passed=%s report=%s", result["passed"], args.out)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
