"""Run the frozen-pool OOS arm through the corrected condition-map simulator."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import ijson


ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from price_history_client import PriceHistoryClient  # noqa: E402
from simulator_v2 import (  # noqa: E402
    SimulatorV2,
    load_condition_resolution_map,
    make_real_price_oracle,
)
from wi204_matched_execution_audit import summarize_returns  # noqa: E402


DEFAULT_RUN_DIR = (
    ROOT
    / "analysis"
    / "data"
    / "oos_trade_tape_v2"
    / "2026-05-23_to_2026-07-10"
)
DEFAULT_MAP = ROOT / "analysis" / "data" / "condition_resolution_map_v2.json.gz"
DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "oos_condition_map_study"

logger = logging.getLogger("oos_condition_map_study")


def setup_logging(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(path, mode="a", encoding="utf-8"),
        ],
        force=True,
    )


def resolve_artifact_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def select_artifact_rows(
    summary: dict,
    include_incomplete: bool = False,
    max_wallets: int | None = None,
) -> tuple[list[dict], dict]:
    rows = summary.get("wallets") or []
    selected = [
        row
        for row in rows
        if row.get("artifact")
        and (row.get("complete") is True or include_incomplete)
    ]
    selected.sort(key=lambda row: str(row.get("wallet", "")))
    if max_wallets is not None:
        selected = selected[:max_wallets]
    diagnostics = {
        "summary_rows": len(rows),
        "pool_wallets": int(summary.get("n_pool_wallets", len(rows))),
        "missing_wallet_rows": max(
            0,
            int(summary.get("n_pool_wallets", len(rows))) - len(rows),
        ),
        "selected_artifacts": len(selected),
        "complete_artifacts": sum(row.get("complete") is True for row in rows),
        "incomplete_artifacts": sum(row.get("complete") is False for row in rows),
        "failed_wallets": sum(bool(row.get("error")) for row in rows),
        "include_incomplete": include_incomplete,
    }
    return selected, diagnostics


def condition_ids_from_artifacts(paths: list[Path]) -> set[str]:
    condition_ids: set[str] = set()
    for index, path in enumerate(paths, 1):
        for collection in ("trades", "closed_positions"):
            with gzip.open(path, "rb") as file:
                for value in ijson.items(file, f"{collection}.item.conditionId"):
                    if value:
                        condition_ids.add(str(value).lower())
        if index % 100 == 0:
            logger.info(
                "Inventoried %d/%d OOS artifacts; conditions=%d",
                index,
                len(paths),
                len(condition_ids),
            )
    return condition_ids


def require_complete_pool(
    diagnostics: dict,
    allow_incomplete_pool: bool,
    subset_requested: bool,
) -> None:
    coverage_problems = (
        diagnostics["missing_wallet_rows"]
        + diagnostics["incomplete_artifacts"]
        + diagnostics["failed_wallets"]
    )
    if coverage_problems and not (allow_incomplete_pool or subset_requested):
        raise RuntimeError(
            "OOS pool is incomplete: "
            f"missing={diagnostics['missing_wallet_rows']} "
            f"incomplete={diagnostics['incomplete_artifacts']} "
            f"failed={diagnostics['failed_wallets']}"
        )


def stream_oos_traders(paths: list[Path], start_ts: int, end_ts: int):
    for path in paths:
        with gzip.open(path, "rt", encoding="utf-8") as file:
            artifact = json.load(file)
        artifact["trades"] = [
            trade
            for trade in artifact.get("trades", [])
            if start_ts <= int(trade.get("timestamp", 0) or 0) <= end_ts
        ]
        yield artifact


def summarize_cells(trades: list[dict]) -> dict:
    def summarize(rows: list[dict]) -> dict:
        return summarize_returns(
            (trade, float(trade["follower_return_pct"]))
            for trade in rows
        )

    executable = [
        trade for trade in trades if trade.get("price_source") == "oracle_history"
    ]
    asymmetric = [
        trade
        for trade in executable
        if float(trade.get("follower_fill_price", 1.0)) <= 0.97
    ]
    sample_flow = [
        trade
        for trade in asymmetric
        if float(trade.get("cumvol_at_T_shares", 0.0)) >= 10000
    ]
    cells = {
        "raw": summarize(trades),
        "A_oracle_history": summarize(executable),
        "AB_asymmetric_fill_le_0_97": summarize(asymmetric),
        "ABC_sample_buy_flow_ge_10000": summarize(sample_flow),
    }
    for lower in (0.01, 0.02, 0.03, 0.05, 0.10):
        symmetric = [
            trade
            for trade in executable
            if lower
            <= float(trade.get("follower_mid_price", -1.0))
            <= 1.0 - lower
        ]
        cells[f"A_symmetric_mid_{lower:g}_{1.0 - lower:g}"] = summarize(symmetric)
    return cells


def make_oos_simulator() -> SimulatorV2:
    return SimulatorV2(
        k=10,
        lookback_days=90,
        min_resolved=10,
        warmup_days=0,
        delta_seconds=3600,
        bid_ask_premium=0.01,
        position_size=100.0,
        max_follow_per_market=1,
        follow_cap_scope="leader_market_side",
        resolution_mode="condition_map",
        leader_metric="brier",
    )


def atomic_json(path: Path, payload: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def atomic_gzip_json(path: Path, payload: dict) -> None:
    temporary = Path(str(path) + ".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=6) as file:
        json.dump(payload, file, separators=(",", ":"))
    os.replace(temporary, path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", type=Path, default=DEFAULT_RUN_DIR)
    parser.add_argument("--condition-resolution-map", type=Path, default=DEFAULT_MAP)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--include-incomplete", action="store_true")
    parser.add_argument(
        "--allow-incomplete-pool",
        action="store_true",
        help="Permit a coverage-limited sensitivity run",
    )
    parser.add_argument("--max-wallets", type=int)
    parser.add_argument("--no-prefetch", action="store_true")
    args = parser.parse_args()

    if args.max_wallets is not None and args.max_wallets < 1:
        parser.error("--max-wallets must be positive")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(args.out_dir / "run.log")

    summary_path = args.run_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    window = summary.get("window") or {}
    start_ts = int(window["start_ts"])
    end_ts = int(window["end_ts"])
    rows, input_diagnostics = select_artifact_rows(
        summary,
        include_incomplete=args.include_incomplete,
        max_wallets=args.max_wallets,
    )
    require_complete_pool(
        input_diagnostics,
        allow_incomplete_pool=args.allow_incomplete_pool,
        subset_requested=args.max_wallets is not None,
    )
    paths = [resolve_artifact_path(row["artifact"]) for row in rows]
    missing_paths = [str(path) for path in paths if not path.exists()]
    if missing_paths:
        raise RuntimeError(f"missing {len(missing_paths)} OOS artifacts")
    if not paths:
        raise RuntimeError("no eligible OOS artifacts")

    logger.info("Selected %d OOS artifacts", len(paths))
    condition_ids = condition_ids_from_artifacts(paths)
    logger.info("Loading %d requested condition records", len(condition_ids))
    condition_map = load_condition_resolution_map(
        str(args.condition_resolution_map),
        condition_ids,
    )
    found = condition_map.get("subset_found_conditions", 0)
    if found != len(condition_ids):
        raise RuntimeError(
            f"condition map covers {found}/{len(condition_ids)} OOS conditions; "
            "extend the map before analysis"
        )

    price_client = PriceHistoryClient()
    price_oracle = make_real_price_oracle(
        price_client,
        condition_resolution_map=condition_map,
        resolution_mode="condition_map",
    )
    simulator = make_oos_simulator()
    started = time.monotonic()
    result = simulator.run(
        stream_oos_traders(paths, start_ts, end_ts),
        price_oracle=price_oracle,
        prefetch_client=None if args.no_prefetch else price_client,
        condition_resolution_map=condition_map,
    )
    elapsed = time.monotonic() - started

    ledger_path = args.out_dir / "ledger.json.gz"
    summary_out = args.out_dir / "summary.json"
    atomic_gzip_json(ledger_path, result)
    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_run_summary": str(summary_path),
        "source_run_summary_sha256": sha256_file(summary_path),
        "condition_resolution_map": str(args.condition_resolution_map),
        "condition_resolution_map_sha256": sha256_file(
            args.condition_resolution_map
        ),
        "window": window,
        "input_diagnostics": {
            **input_diagnostics,
            "unique_condition_ids": len(condition_ids),
            "condition_records_found": found,
        },
        "params": result.get("params"),
        "elapsed_seconds": round(elapsed, 3),
        "cells": summarize_cells(result.get("trades", [])),
        "resolution_diagnostics": result.get("resolution_diagnostics"),
        "price_client_stats": price_client.stats(),
        "ledger": str(ledger_path),
        "ledger_sha256": sha256_file(ledger_path),
    }
    atomic_json(summary_out, output)
    logger.info("OOS study complete: %s", summary_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())