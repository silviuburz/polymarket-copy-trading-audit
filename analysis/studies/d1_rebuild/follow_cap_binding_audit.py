"""Replay frozen policy selections offline and measure follow-cap suppression."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.oos_sqlite_study import (
    run_disk_simulator,
    setup_logging,
)
from analysis.studies.d1_rebuild.oos_condition_map_study import sha256_file


DEFAULT_OUT = (
    ROOT / "analysis" / "metrics_v2" / "follow_cap_binding_audit_20260726.json"
)
ARMS = {
    "historical": {
        "database": ROOT / "analysis" / "data" / "historical_event_store_v2.sqlite",
        "source_summary": (
            ROOT / "analysis" / "data" / "historical_condition_map_run" / "summary.json"
        ),
        "ledger": (
            ROOT / "analysis" / "metrics_v2" / "historical_condition_map_sqlite"
            / "complete_wallets_ledger.json.gz"
        ),
    },
    "prospective": {
        "database": ROOT / "analysis" / "data" / "oos_event_store_60d_v1.sqlite",
        "source_summary": (
            ROOT / "analysis" / "data" / "oos_trade_tape_v2"
            / "2026-05-23_to_2026-07-21" / "summary.json"
        ),
        "ledger": (
            ROOT / "analysis" / "metrics_v2" / "oos_condition_map_sqlite_60d"
            / "complete_wallets_ledger.json.gz"
        ),
    },
}
logger = logging.getLogger("follow_cap_binding_audit")
DERIVED_TOLERANCE = 0.0001 + 1e-12


def event_key(row: dict) -> tuple[int, str, str, str]:
    return (
        int(row["trade_ts"]),
        str(row.get("leader_wallet", row.get("wallet"))).lower(),
        str(row["conditionId"]),
        str(row["outcome_side"]),
    )


def load_trades(path: Path) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)["trades"]


def canonical_trade_hash(trades: list[dict]) -> str:
    payload = json.dumps(trades, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def canonical_selection_hash(trades: list[dict]) -> str:
    payload = json.dumps(
        [event_key(trade) for trade in trades],
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def compare_ledgers(frozen: list[dict], reproduced: list[dict]) -> dict:
    frozen_keys = [event_key(trade) for trade in frozen]
    reproduced_keys = [event_key(trade) for trade in reproduced]
    mismatch_counts: dict[str, int] = {}
    max_numeric_difference: dict[str, float] = {}
    for left, right in zip(frozen, reproduced):
        for field in set(left) | set(right):
            if left.get(field) == right.get(field):
                continue
            mismatch_counts[field] = mismatch_counts.get(field, 0) + 1
            if isinstance(left.get(field), (int, float)) and isinstance(
                right.get(field), (int, float)
            ):
                difference = abs(float(left[field]) - float(right[field]))
                max_numeric_difference[field] = max(
                    difference,
                    max_numeric_difference.get(field, 0.0),
                )
    tolerated_fields = {"follower_pnl", "follower_return_pct"}
    rounding_only = set(mismatch_counts).issubset(tolerated_fields) and all(
        difference <= DERIVED_TOLERANCE
        for difference in max_numeric_difference.values()
    )
    keys_identical = frozen_keys == reproduced_keys
    return {
        "event_keys_identical_in_order": keys_identical,
        "frozen_selection_sha256": canonical_selection_hash(frozen),
        "reproduced_selection_sha256": canonical_selection_hash(reproduced),
        "mismatch_counts": dict(sorted(mismatch_counts.items())),
        "max_numeric_difference": dict(sorted(max_numeric_difference.items())),
        "derived_tolerance": DERIVED_TOLERANCE,
        "rounding_only": rounding_only,
        "equivalent": keys_identical and len(frozen) == len(reproduced) and rounding_only,
    }


def make_ledger_oracle(trades: list[dict]):
    by_event = {}
    for trade in trades:
        key = event_key(trade)
        if key in by_event:
            raise ValueError(f"frozen ledger event key is not unique: {key}")
        by_event[key] = {
            "p": float(trade["follower_mid_price"]),
            "t": int(trade["oracle_price_ts"]),
            "source": trade["price_source"],
        }

    def oracle(event: dict, entry_ts: int) -> dict | None:
        del entry_ts
        return by_event.get(event_key(event))

    return oracle


def set_contained_metadata(database: Path, source_summary: Path) -> None:
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "UPDATE metadata SET value=? WHERE key='source_summary'",
            (str(source_summary.resolve()),),
        )
        connection.execute(
            "UPDATE metadata SET value=? WHERE key='condition_db'",
            (str((ROOT / "analysis/data/condition_resolution_map_v2.sqlite").resolve()),),
        )
        connection.commit()
    finally:
        connection.close()


def replay_arm(name: str, config: dict, workspace: Path) -> dict:
    arm_workspace = workspace / name
    output = arm_workspace / "output"
    arm_workspace.mkdir(parents=True)
    database = arm_workspace / config["database"].name
    logger.info("Copying %s database to %s", name, database)
    shutil.copy2(config["database"], database)
    set_contained_metadata(database, config["source_summary"])

    frozen = load_trades(config["ledger"])
    frozen_hash = canonical_trade_hash(frozen)
    logger.info("Replaying %s arm with %d frozen oracle events", name, len(frozen))
    summary = run_disk_simulator(
        database,
        output,
        price_oracle=make_ledger_oracle(frozen),
        prefetch=False,
    )
    reproduced = load_trades(Path(summary["ledger"]))
    reproduced_hash = canonical_trade_hash(reproduced)
    comparison = compare_ledgers(frozen, reproduced)
    cap = {
        key: value
        for key, value in summary["input_diagnostics"].items()
        if "follow_cap" in key
    }
    database.unlink()
    return {
        "source_database": str(config["database"]),
        "source_database_sha256": sha256_file(config["database"]),
        "source_ledger": str(config["ledger"]),
        "source_ledger_sha256": sha256_file(config["ledger"]),
        "frozen_events": len(frozen),
        "reproduced_events": len(reproduced),
        "frozen_canonical_trade_sha256": frozen_hash,
        "reproduced_canonical_trade_sha256": reproduced_hash,
        "selected_ledger_identical": frozen_hash == reproduced_hash,
        "selected_ledger_comparison": comparison,
        "selected_ledger_equivalent": comparison["equivalent"],
        "follow_cap_diagnostics": cap,
        "cells": summary["cells"],
        "workspace": str(arm_workspace),
    }


def run_audit(output: Path, workspace: Path) -> dict:
    if workspace.exists():
        raise FileExistsError(workspace)
    workspace.mkdir(parents=True)
    result = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "method": (
            "Frozen ledgers supply only execution price, observation timestamp, and source; "
            "the copied SQLite stores independently replay ranking, eligibility, outcomes, "
            "volume, and follow-cap state without network access."
        ),
        "arms": {},
    }
    for name, config in ARMS.items():
        result["arms"][name] = replay_arm(name, config, workspace)
    result["all_selected_ledgers_equivalent"] = all(
        arm["selected_ledger_equivalent"] for arm in result["arms"].values()
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    temporary.replace(output)
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--workspace",
        type=Path,
        default=ROOT / "analysis" / "validation" / "follow_cap_binding_20260726",
    )
    parser.add_argument(
        "--log",
        type=Path,
        default=ROOT / "logs" / "follow_cap_binding_audit_20260726.log",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    setup_logging(args.log)
    result = run_audit(args.out, args.workspace)
    print(json.dumps({
        "all_selected_ledgers_equivalent": result["all_selected_ledgers_equivalent"],
        "cap": {
            name: arm["follow_cap_diagnostics"]
            for name, arm in result["arms"].items()
        },
    }, indent=2))
    return 0 if result["all_selected_ledgers_equivalent"] else 1


if __name__ == "__main__":
    raise SystemExit(main())