"""WI-213: leaderboard accounting and transfer-prevalence audit.

This audit separates two questions:

1. Does Polymarket's public all-time leaderboard PnL include public REWARD or
   MAKER_REBATE transfers?
2. How common are maker-rebate and generic reward payouts among the leaders
   followed in the controlling prospective arm?

Wallet-level output is anonymized. Generic REWARD rows are never relabeled as
liquidity rewards because the public activity feed does not expose a subtype.
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import sqlite3
import statistics
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

from analysis.clients.data_api import (
    get_activity,
    get_all_closed_positions_with_metadata,
    get_all_positions,
    get_leaderboard,
)
from oos_condition_map_study import sha256_file


DEFAULT_OOS_LEDGER = (
    ROOT / "analysis" / "metrics_v2" / "oos_condition_map_sqlite"
    / "complete_wallets_ledger.json.gz"
)
DEFAULT_OOS_DB = ROOT / "analysis" / "data" / "oos_event_store_v1.sqlite"
DEFAULT_POOL = ROOT / "analysis" / "data" / "leaderboard" / "unique_wallets.json"
DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "wi213_leaderboard_transfer_audit.json"
MAX_ACCOUNTING_CLOSED_POSITIONS = 500
SNAPSHOT_STABILITY_USD = 0.02
ACCOUNTING_TOLERANCE_USD = 0.02
TRANSFER_EVIDENCE_MIN_USD = 1.0
ACTIVITY_LIMIT = 500

logger = logging.getLogger("wi213_leaderboard_transfer")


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


def load_oos_history(path: Path) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as file:
        payload = json.load(file)
    return [
        row for row in payload.get("trades", [])
        if row.get("price_source") == "oracle_history"
    ]


def find_diagnostic_maker(pool_path: Path) -> str | None:
    rows = json.loads(pool_path.read_text(encoding="utf-8"))
    matches = [
        str(row.get("proxyWallet", "")).lower()
        for row in rows
        if str(row.get("userName", "")).strip().lower()
        == "official-market-maker"
        and row.get("proxyWallet")
    ]
    if len(matches) > 1:
        raise ValueError("multiple self-labeled diagnostic maker wallets found")
    return matches[0] if matches else None


def select_accounting_wallets(
    event_db_path: Path,
    follow_counts: Counter[str],
    diagnostic_maker: str | None,
    max_closed_positions: int,
) -> list[dict]:
    connection = sqlite3.connect(event_db_path)
    try:
        placeholders = ",".join("?" for _ in follow_counts)
        rows = connection.execute(
            f"""
            SELECT wallet, n_closed_positions, complete
            FROM source_wallets
            WHERE wallet IN ({placeholders})
            """,
            tuple(follow_counts),
        ).fetchall()
    finally:
        connection.close()
    by_wallet = {
        str(wallet).lower(): {
            "n_closed_positions_at_oos_collection": int(n_closed),
            "oos_artifact_complete": bool(complete),
        }
        for wallet, n_closed, complete in rows
    }
    selected = [
        wallet for wallet, metadata in by_wallet.items()
        if metadata["oos_artifact_complete"]
        and metadata["n_closed_positions_at_oos_collection"] <= max_closed_positions
    ]
    selected.sort(key=lambda wallet: (-follow_counts[wallet], wallet))
    result = []
    for index, wallet in enumerate(selected, 1):
        result.append({
            "wallet": wallet,
            "alias": f"prospective-low-history-{index:02d}",
            "selection": "prospective followed leader with at most "
            f"{max_closed_positions} closed positions at OOS collection",
            "follow_count": int(follow_counts[wallet]),
            **by_wallet[wallet],
        })
    if diagnostic_maker and diagnostic_maker not in {row["wallet"] for row in result}:
        result.append({
            "wallet": diagnostic_maker,
            "alias": "self-labeled-maker-diagnostic",
            "selection": "public candidate-pool wallet whose username self-labels market making",
            "follow_count": int(follow_counts.get(diagnostic_maker, 0)),
            "n_closed_positions_at_oos_collection": None,
            "oos_artifact_complete": None,
        })
    return result


def _single_leaderboard_pnl(wallet: str) -> dict:
    rows = get_leaderboard(
        category="OVERALL",
        time_period="ALL",
        order_by="PNL",
        limit=1,
        user=wallet,
    )
    if len(rows) != 1:
        raise RuntimeError(
            f"expected one user-filtered leaderboard row, received {len(rows)}"
        )
    return rows[0]


def _sum_field(rows: list[dict], field: str) -> float:
    return sum(float(row.get(field) or 0) for row in rows)


def collect_activity(wallet: str, activity_type: str) -> dict:
    rows = get_activity(
        wallet,
        limit=ACTIVITY_LIMIT,
        activity_type=activity_type,
    )
    timestamps = [
        int(row.get("timestamp") or 0)
        for row in rows
        if row.get("timestamp") is not None
    ]
    return {
        "rows": rows,
        "n": len(rows),
        "sum_usdc": _sum_field(rows, "usdcSize"),
        "saturated": len(rows) == ACTIVITY_LIMIT,
        "newest_ts": max(timestamps) if timestamps else None,
        "oldest_ts": min(timestamps) if timestamps else None,
        "nonempty_condition_ids": sum(bool(row.get("conditionId")) for row in rows),
    }


def classify_accounting(
    leaderboard_before: float,
    leaderboard_after: float,
    closed_realized_pnl: float,
    open_cash_pnl: float,
    maker_rebate_usdc: float,
    generic_reward_usdc: float,
    closed_complete: bool,
    transfer_history_complete: bool,
    snapshot_stability_usd: float = SNAPSHOT_STABILITY_USD,
    accounting_tolerance_usd: float = ACCOUNTING_TOLERANCE_USD,
) -> dict:
    leaderboard_midpoint = (leaderboard_before + leaderboard_after) / 2
    snapshot_move = leaderboard_after - leaderboard_before
    position_pnl = closed_realized_pnl + open_cash_pnl
    public_transfers = maker_rebate_usdc + generic_reward_usdc
    position_error = leaderboard_midpoint - position_pnl
    position_plus_rebate_error = (
        leaderboard_midpoint - (position_pnl + maker_rebate_usdc)
    )
    position_plus_all_transfer_error = (
        leaderboard_midpoint - (position_pnl + public_transfers)
    )
    snapshot_stable = abs(snapshot_move) <= snapshot_stability_usd
    eligible = snapshot_stable and closed_complete
    position_identity_matches = (
        eligible and abs(position_error) <= accounting_tolerance_usd
    )
    usable = bool(
        position_identity_matches
        and transfer_history_complete
        and public_transfers >= TRANSFER_EVIDENCE_MIN_USD
    )
    transfer_exclusion_evidence = bool(
        usable
        and abs(position_plus_all_transfer_error)
        > abs(position_error) + accounting_tolerance_usd
    )
    adding_transfers_improves_fit = bool(
        public_transfers >= TRANSFER_EVIDENCE_MIN_USD
        and abs(position_plus_all_transfer_error) < abs(position_error)
    )
    return {
        "leaderboard_pnl_before": round(leaderboard_before, 6),
        "leaderboard_pnl_after": round(leaderboard_after, 6),
        "leaderboard_pnl_midpoint": round(leaderboard_midpoint, 6),
        "leaderboard_snapshot_move_usd": round(snapshot_move, 6),
        "snapshot_stable": snapshot_stable,
        "closed_position_history_complete": closed_complete,
        "transfer_history_complete_within_public_500_row_limit": transfer_history_complete,
        "eligible_stable_and_complete": eligible,
        "endpoint_snapshot_aligned": position_identity_matches,
        "usable_for_transfer_inclusion_test": usable,
        "closed_realized_pnl_usd": round(closed_realized_pnl, 6),
        "open_cash_pnl_usd": round(open_cash_pnl, 6),
        "position_account_pnl_usd": round(position_pnl, 6),
        "public_maker_rebate_usdc": round(maker_rebate_usdc, 6),
        "public_generic_reward_usdc": round(generic_reward_usdc, 6),
        "position_only_error_usd": round(position_error, 6),
        "position_plus_rebate_error_usd": round(position_plus_rebate_error, 6),
        "position_plus_all_transfers_error_usd": round(
            position_plus_all_transfer_error, 6
        ),
        "position_identity_matches": position_identity_matches,
        "adding_transfers_improves_fit": adding_transfers_improves_fit,
        "transfer_exclusion_evidence": transfer_exclusion_evidence,
    }


def audit_wallet(row: dict) -> dict:
    alias = row["alias"]
    wallet = row["wallet"]
    logger.info("Accounting %s", alias)
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    leaderboard_before = _single_leaderboard_pnl(wallet)
    closed_positions, closed_metadata = get_all_closed_positions_with_metadata(
        wallet,
        max_positions=100_000,
    )
    open_positions = get_all_positions(wallet)
    maker_rebates = collect_activity(wallet, "MAKER_REBATE")
    generic_rewards = collect_activity(wallet, "REWARD")
    leaderboard_after = _single_leaderboard_pnl(wallet)
    accounting = classify_accounting(
        float(leaderboard_before.get("pnl") or 0),
        float(leaderboard_after.get("pnl") or 0),
        _sum_field(closed_positions, "realizedPnl"),
        _sum_field(open_positions, "cashPnl"),
        float(maker_rebates["sum_usdc"]),
        float(generic_rewards["sum_usdc"]),
        bool(closed_metadata.get("complete_lifetime_range")),
        not maker_rebates["saturated"] and not generic_rewards["saturated"],
    )
    return {
        "alias": alias,
        "selection": row["selection"],
        "follow_count": row["follow_count"],
        "n_closed_positions_at_oos_collection": row[
            "n_closed_positions_at_oos_collection"
        ],
        "oos_artifact_complete": row["oos_artifact_complete"],
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "fresh_counts": {
            "closed_positions": len(closed_positions),
            "open_positions": len(open_positions),
            "maker_rebate_events": maker_rebates["n"],
            "generic_reward_events": generic_rewards["n"],
        },
        "closed_collection": {
            "requests_made": closed_metadata.get("requests_made"),
            "direction_overlap_rows": closed_metadata.get(
                "direction_overlap_rows"
            ),
            "complete_lifetime_range": closed_metadata.get(
                "complete_lifetime_range"
            ),
            "missing_middle_history": closed_metadata.get(
                "missing_middle_history"
            ),
        },
        "public_transfer_coverage": {
            "maker_rebate_saturated": maker_rebates["saturated"],
            "generic_reward_saturated": generic_rewards["saturated"],
            "maker_rebate_condition_ids_nonempty": maker_rebates[
                "nonempty_condition_ids"
            ],
            "generic_reward_condition_ids_nonempty": generic_rewards[
                "nonempty_condition_ids"
            ],
        },
        "accounting": accounting,
    }


def summarize_arm_activity(
    leaders: list[str],
    follow_counts: Counter[str],
    start_ts: int,
    end_ts: int,
) -> dict:
    output = {}
    for activity_type in ("MAKER_REBATE", "REWARD"):
        recipient_rows = []
        saturated = 0
        potentially_truncated = 0
        for index, wallet in enumerate(leaders, 1):
            logger.info("Arm activity %s %d/%d", activity_type, index, len(leaders))
            activity = collect_activity(wallet, activity_type)
            if activity["saturated"]:
                saturated += 1
            rows = [
                row for row in activity["rows"]
                if start_ts <= int(row.get("timestamp") or 0) <= end_ts
            ]
            if (
                activity["saturated"]
                and activity["oldest_ts"] is not None
                and activity["oldest_ts"] > start_ts
            ):
                potentially_truncated += 1
            if not rows:
                continue
            recipient_rows.append({
                "wallet": wallet,
                "n": len(rows),
                "sum_usdc": _sum_field(rows, "usdcSize"),
                "follows": follow_counts[wallet],
            })
        amounts = [row["sum_usdc"] for row in recipient_rows]
        output[activity_type] = {
            "public_activity_label": (
                "maker rebate" if activity_type == "MAKER_REBATE"
                else "generic reward; subtype unavailable"
            ),
            "leaders_with_events": len(recipient_rows),
            "share_of_leaders": round(
                len(recipient_rows) / len(leaders), 8
            ) if leaders else None,
            "follow_events_from_recipient_leaders": sum(
                row["follows"] for row in recipient_rows
            ),
            "share_of_follow_events_from_recipient_leaders": round(
                sum(row["follows"] for row in recipient_rows)
                / sum(follow_counts.values()),
                8,
            ) if follow_counts else None,
            "n_events": sum(row["n"] for row in recipient_rows),
            "total_usdc": round(sum(amounts), 6),
            "median_recipient_usdc": round(
                statistics.median(amounts), 6
            ) if amounts else None,
            "max_recipient_usdc": round(max(amounts), 6) if amounts else None,
            "wallets_saturated_at_500_rows": saturated,
            "wallets_with_potentially_truncated_arm_window": potentially_truncated,
        }
    return output


def aggregate_accounting(rows: list[dict]) -> dict:
    eligible = [
        row for row in rows
        if row["accounting"]["eligible_stable_and_complete"]
    ]
    aligned = [
        row for row in eligible
        if row["accounting"]["endpoint_snapshot_aligned"]
    ]
    usable = [
        row for row in aligned
        if row["accounting"]["usable_for_transfer_inclusion_test"]
    ]
    exclusion = [
        row for row in usable
        if row["accounting"]["transfer_exclusion_evidence"]
    ]
    transfer_bearing = [
        row for row in eligible
        if (
            float(row["accounting"]["public_maker_rebate_usdc"])
            + float(row["accounting"]["public_generic_reward_usdc"])
        ) >= TRANSFER_EVIDENCE_MIN_USD
    ]
    improved_by_transfers = [
        row for row in transfer_bearing
        if row["accounting"]["adding_transfers_improves_fit"]
    ]
    errors = [
        abs(float(row["accounting"]["position_only_error_usd"]))
        for row in aligned
    ]
    return {
        "n_attempted": len(rows),
        "n_eligible_stable_and_complete": len(eligible),
        "n_endpoint_snapshot_aligned": len(aligned),
        "n_usable_transfer_inclusion_tests": len(usable),
        "n_transfer_exclusion_evidence": len(exclusion),
        "n_inconclusive_endpoint_mismatches": len(eligible) - len(aligned),
        "n_transfer_bearing_rows": len(transfer_bearing),
        "n_rows_where_adding_transfers_improves_fit": len(improved_by_transfers),
        "max_abs_position_only_error_among_aligned_rows_usd": (
            round(max(errors), 6) if errors else None
        ),
        "interpretation": (
            "Every endpoint-aligned transfer-bearing row identifies transfer exclusion; asynchronous endpoint mismatches are inconclusive, and adding transfers improves no transfer-bearing row."
            if usable
            and len(exclusion) == len(usable)
            and not improved_by_transfers
            else "Accounting evidence does not support a uniform conclusion; inspect row-level gates."
        ),
    }


def run_audit(
    oos_ledger_path: Path,
    event_db_path: Path,
    pool_path: Path,
    out_path: Path,
    max_closed_positions: int = MAX_ACCOUNTING_CLOSED_POSITIONS,
) -> dict:
    history = load_oos_history(oos_ledger_path)
    follow_counts = Counter(
        str(row["leader_wallet"]).lower() for row in history
    )
    leaders = sorted(follow_counts)
    start_ts = min(int(row["trade_ts"]) for row in history)
    end_ts = max(int(row["trade_ts"]) for row in history)
    diagnostic_maker = find_diagnostic_maker(pool_path)
    selected = select_accounting_wallets(
        event_db_path,
        follow_counts,
        diagnostic_maker,
        max_closed_positions,
    )
    accounting_rows = [audit_wallet(row) for row in selected]
    arm_activity = summarize_arm_activity(
        leaders,
        follow_counts,
        start_ts,
        end_ts,
    )
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "design": {
            "leaderboard": "OVERALL / ALL / PNL, user-filtered immediately before and after position collection",
            "position_identity": "sum(closed realizedPnl) + sum(open cashPnl)",
            "snapshot_stability_usd": SNAPSHOT_STABILITY_USD,
            "accounting_tolerance_usd": ACCOUNTING_TOLERANCE_USD,
            "transfer_types": ["MAKER_REBATE", "REWARD"],
            "generic_reward_semantics": "public activity label only; subtype unavailable",
            "accounting_sample": "complete low-history prospective leaders plus one self-labeled maker diagnostic",
            "wallet_disclosure": "row aliases only; addresses are not emitted",
            "causal_scope": "accounting and prevalence, not a causal effect of transfers on copy returns",
        },
        "sources": {
            "oos_ledger": str(oos_ledger_path),
            "oos_ledger_sha256": sha256_file(oos_ledger_path),
            "event_store": str(event_db_path),
            "candidate_pool": str(pool_path),
            "candidate_pool_sha256": sha256_file(pool_path),
        },
        "prospective_arm": {
            "window": {
                "start_ts": start_ts,
                "end_ts": end_ts,
                "start_utc": datetime.fromtimestamp(
                    start_ts, tz=timezone.utc
                ).isoformat(),
                "end_utc": datetime.fromtimestamp(
                    end_ts, tz=timezone.utc
                ).isoformat(),
            },
            "n_followed_leaders": len(leaders),
            "n_follow_events": len(history),
            "activity_prevalence": arm_activity,
        },
        "accounting": {
            "selection": {
                "max_closed_positions_at_oos_collection": max_closed_positions,
                "n_selected_rows": len(selected),
            },
            "summary": aggregate_accounting(accounting_rows),
            "rows": accounting_rows,
        },
        "limitations": [
            "The accounting audit establishes current platform field semantics; it does not reconstruct May 2 ranks.",
            "The public activity endpoint returns at most 500 rows per type and generic REWARD rows lack subtype and market identifiers.",
            "Maker-rebate prevalence identifies mixed business models, not causation and not misconduct.",
            "The accounting sample is deliberately restricted to wallets whose fresh closed-position histories can be collected completely during a stable leaderboard snapshot.",
        ],
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_suffix(out_path.suffix + ".tmp")
    temporary.write_text(json.dumps(result, indent=2), encoding="utf-8")
    os.replace(temporary, out_path)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--oos-ledger", type=Path, default=DEFAULT_OOS_LEDGER)
    parser.add_argument("--event-db", type=Path, default=DEFAULT_OOS_DB)
    parser.add_argument("--pool", type=Path, default=DEFAULT_POOL)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--max-closed-positions",
        type=int,
        default=MAX_ACCOUNTING_CLOSED_POSITIONS,
    )
    args = parser.parse_args()
    setup_logging(args.out.with_suffix(".log"))
    result = run_audit(
        args.oos_ledger,
        args.event_db,
        args.pool,
        args.out,
        max_closed_positions=args.max_closed_positions,
    )
    print(json.dumps({
        "accounting": result["accounting"]["summary"],
        "activity_prevalence": result["prospective_arm"]["activity_prevalence"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
