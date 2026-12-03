"""Collect a trade-time OOS tape for the frozen copy-trading leader pool.

The original forward collector saved daily position snapshots. Those snapshots
cannot reproduce the historical simulator because they do not identify actual
trade timestamps or execution roles. This collector uses bounded Data API
queries instead:

* BUY trades for the requested OOS window, with ``takerOnly=true``;
* both reachable tails of each wallet's closed-position history, retained as
    post-hoc position records only. Their wallet-specific ``timestamp`` field is
    not used as outcome availability; downstream scoring requires the separate
    condition-resolution map.

The Data API silently caps a trade response at 1,000 rows. The shared client
recursively bisects saturated time windows and records any irreducibly
saturated one-second leaves. Output is one compressed JSON artifact per wallet,
so the job is resumable and failures do not invalidate completed wallets.

Example:
    python -u analysis/collectors/oos_trade_tape_v2.py \
      --start 2026-05-23 --end 2026-07-10 --resume
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ijson
from ijson.common import ObjectBuilder

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "analysis"))

from clients import json_gz  # noqa: E402
from clients.data_api import (  # noqa: E402
    closed_position_lifetime_complete,
    get_all_closed_positions_with_metadata,
    get_all_trades_in_window,
    set_request_delay,
)


LOCKED_POOL = ROOT / "analysis" / "data" / "oos_capture" / "locked_pool.json"
DEFAULT_ROOT = ROOT / "analysis" / "data" / "oos_trade_tape_v2"
DEFAULT_METRICS = ROOT / "analysis" / "metrics_v2"

logger = logging.getLogger("oos_trade_tape_v2")


def parse_day(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD") from error


def setup_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_path, mode="a", encoding="utf-8"),
        ],
        force=True,
    )


def load_wallets(path: Path) -> list[dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    wallets = payload.get("wallets", [])
    if not isinstance(wallets, list) or not wallets:
        raise RuntimeError(f"no wallets found in {path}")
    return wallets


def wallet_output_path(wallet_dir: Path, wallet: str) -> Path:
    return wallet_dir / f"{wallet[-8:]}_{wallet}.json"


def reusable_artifact(
    artifact: dict,
    start_ts: int,
    end_ts: int,
    score_since_ts: int,
    max_closed_positions: int,
    reuse_incomplete: bool = False,
) -> bool:
    window = artifact.get("window") or {}
    window_matches = bool(
        artifact.get("schema_version") == 2
        and window.get("start_ts") == start_ts
        and window.get("end_ts") == end_ts
        and window.get("score_since_ts") == score_since_ts
    )
    if not window_matches:
        return False
    if artifact.get("complete") is True:
        return True
    prior_limit = (artifact.get("selection_semantics") or {}).get(
        "max_closed_positions"
    )
    return bool(
        reuse_incomplete
        and isinstance(prior_limit, int)
        and prior_limit >= max_closed_positions
    )


def artifact_window_matches(
    artifact: dict,
    start_ts: int,
    end_ts: int,
    score_since_ts: int,
) -> bool:
    window = artifact.get("window") or {}
    return bool(
        artifact.get("schema_version") == 2
        and window.get("start_ts") == start_ts
        and window.get("end_ts") == end_ts
        and window.get("score_since_ts") == score_since_ts
    )


def reconcile_artifact_completeness(artifact: dict) -> bool:
    closed = artifact.get("closed_position_collection") or {}
    directions = closed.get("directions") or {}
    overlap = int(closed.get("direction_overlap_rows", 0) or 0)
    closed_complete = closed_position_lifetime_complete(directions, overlap)
    trade_complete = bool((artifact.get("trade_collection") or {}).get("complete"))
    artifact_complete = bool(trade_complete and closed_complete)
    changed = bool(
        closed.get("complete_lifetime_range") is not closed_complete
        or closed.get("missing_middle_history") is closed_complete
        or artifact.get("complete") is not artifact_complete
    )
    closed["complete_lifetime_range"] = closed_complete
    closed["missing_middle_history"] = not closed_complete
    artifact["closed_position_collection"] = closed
    artifact["complete"] = artifact_complete
    return changed


def select_wallets(
    wallets: list[dict],
    wallet_substring: str | None,
    wallet_offset: int,
    max_wallets: int | None,
) -> list[dict]:
    selected = wallets
    if wallet_substring:
        needle = wallet_substring.lower()
        selected = [
            entry
            for entry in selected
            if needle in entry["proxyWallet"].lower()
        ]
    selected = selected[wallet_offset:]
    return selected[:max_wallets] if max_wallets is not None else selected


def collect_wallet(
    wallet_entry: dict,
    start_ts: int,
    end_ts: int,
    score_since_ts: int,
    max_closed_positions: int,
    existing_artifact: dict | None = None,
) -> dict:
    wallet = wallet_entry["proxyWallet"].lower()
    started = time.monotonic()
    matching_existing = bool(
        existing_artifact
        and artifact_window_matches(
            existing_artifact,
            start_ts,
            end_ts,
            score_since_ts,
        )
    )
    reuse_trades = bool(
        matching_existing
        and (existing_artifact.get("trade_collection") or {}).get("complete")
    )
    reuse_closed = bool(
        matching_existing
        and (existing_artifact.get("closed_position_collection") or {}).get(
            "complete_lifetime_range"
        )
    )
    if reuse_trades:
        trades = existing_artifact.get("trades", [])
        trade_meta = existing_artifact["trade_collection"]
        logger.info("%s reusing %d complete trade rows", wallet[:14], len(trades))
    else:
        trades, trade_meta = get_all_trades_in_window(
            wallet,
            start=start_ts,
            end=end_ts,
            taker_only=True,
            side="BUY",
        )
    if reuse_closed:
        closed_positions = existing_artifact.get("closed_positions", [])
        closed_meta = existing_artifact["closed_position_collection"]
        logger.info(
            "%s reusing %d complete closed-position rows",
            wallet[:14],
            len(closed_positions),
        )
    else:
        closed_positions, closed_meta = get_all_closed_positions_with_metadata(
            wallet,
            max_positions=max_closed_positions,
        )
    complete = bool(
        trade_meta["complete"]
        and closed_meta["complete_lifetime_range"]
    )
    return {
        "schema_version": 2,
        "wallet": wallet,
        "username": wallet_entry.get("userName"),
        "window": {
            "start_ts": start_ts,
            "end_ts": end_ts,
            "score_since_ts": score_since_ts,
        },
        "selection_semantics": {
            "trades": "Data API BUY rows with takerOnly=true",
            "closed_positions": (
                "all reachable post-hoc position rows; timestamp is wallet-specific "
                "and is not a market-resolution clock"
            ),
            "score_clock": (
                "must be joined from a condition-level resolution map before analysis"
            ),
            "score_since_ts": (
                "target condition-resolution lookback boundary; not applied to wallet timestamps"
            ),
            "max_closed_positions": max_closed_positions,
        },
        "trades": trades,
        "closed_positions": closed_positions,
        "trade_collection": trade_meta,
        "closed_position_collection": closed_meta,
        "reused_components": {
            "trades": reuse_trades,
            "closed_positions": reuse_closed,
        },
        "complete": complete,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def save_summary(path: Path, summary: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def artifact_summary_row(wallet: str, artifact: dict, path: Path) -> dict:
    trade_meta = artifact.get("trade_collection") or {}
    closed_meta = artifact.get("closed_position_collection") or {}
    return artifact_summary_row_from_components(
        wallet,
        path,
        bool(artifact["complete"]),
        len(artifact.get("trades", [])),
        len(artifact.get("closed_positions", [])),
        trade_meta,
        closed_meta,
        float(artifact.get("elapsed_seconds", 0)),
    )


def artifact_summary_row_from_components(
    wallet: str,
    path: Path,
    complete: bool,
    n_trades: int,
    n_closed_positions: int,
    trade_meta: dict,
    closed_meta: dict,
    elapsed_seconds: float,
) -> dict:
    try:
        artifact_label = str(path.resolve().relative_to(ROOT.resolve()))
    except ValueError:
        artifact_label = str(path.resolve())
    return {
        "wallet": wallet,
        "artifact": artifact_label,
        "complete": complete,
        "n_trades": n_trades,
        "n_closed_positions": n_closed_positions,
        "trade_requests": trade_meta.get("requests_made", 0),
        "trade_timeout_splits": len(trade_meta.get("retryable_error_splits", [])),
        "trade_saturated_leaves": len(trade_meta.get("saturated_leaves", [])),
        "trade_failed_leaves": len(trade_meta.get("failed_leaves", [])),
        "closed_position_requests": closed_meta.get("requests_made", 0),
        "closed_position_overlap_rows": closed_meta.get(
            "direction_overlap_rows", 0
        ),
        "closed_position_hit_max": bool(closed_meta.get("hit_max_positions")),
        "elapsed_seconds": elapsed_seconds,
    }


def load_artifact_metadata_streaming(path: Path) -> dict:
    map_fields = {
        "window",
        "selection_semantics",
        "trade_collection",
        "closed_position_collection",
        "reused_components",
    }
    scalar_fields = {
        "schema_version",
        "wallet",
        "username",
        "complete",
        "elapsed_seconds",
        "collected_at",
    }
    builders: dict[str, ObjectBuilder] = {}
    result: dict = {}
    with gzip.open(path, "rb") as file:
        for prefix, event, value in ijson.parse(file, use_float=True):
            top = prefix.split(".", 1)[0]
            if top in map_fields:
                builder = builders.setdefault(top, ObjectBuilder())
                builder.event(event, value)
                if prefix == top and event in {"end_map", "end_array"}:
                    result[top] = builder.value
            elif prefix in scalar_fields and event in {
                "string",
                "number",
                "boolean",
                "null",
            }:
                result[prefix] = value
    return result


def stream_rewrite_closed_positions(
    path: Path,
    metadata: dict,
    closed_positions: list[dict],
    closed_meta: dict,
    max_closed_positions: int,
    elapsed_seconds: float,
) -> tuple[bool, int]:
    trade_meta = metadata.get("trade_collection") or {}
    complete = bool(
        trade_meta.get("complete")
        and closed_meta.get("complete_lifetime_range")
    )
    selection_semantics = dict(metadata.get("selection_semantics") or {})
    selection_semantics["max_closed_positions"] = max_closed_positions
    temporary = Path(str(path) + ".tmp")
    n_trades = 0
    with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=6) as output:
        output.write("{")
        header = {
            "schema_version": metadata.get("schema_version", 2),
            "wallet": metadata.get("wallet"),
            "username": metadata.get("username"),
            "window": metadata.get("window"),
            "selection_semantics": selection_semantics,
        }
        first = True
        for key, value in header.items():
            if not first:
                output.write(",")
            first = False
            output.write(json.dumps(key))
            output.write(":")
            output.write(json.dumps(value, separators=(",", ":"), ensure_ascii=False))
        output.write(',"trades":[')
        with gzip.open(path, "rb") as source:
            first_trade = True
            for trade in ijson.items(source, "trades.item", use_float=True):
                if not first_trade:
                    output.write(",")
                first_trade = False
                output.write(json.dumps(trade, separators=(",", ":"), ensure_ascii=False))
                n_trades += 1
        output.write('],"closed_positions":[')
        for index, position in enumerate(closed_positions):
            if index:
                output.write(",")
            output.write(json.dumps(position, separators=(",", ":"), ensure_ascii=False))
        tail = {
            "trade_collection": trade_meta,
            "closed_position_collection": closed_meta,
            "reused_components": {
                "trades": True,
                "closed_positions": False,
            },
            "complete": complete,
            "elapsed_seconds": round(elapsed_seconds, 3),
            "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        output.write("]")
        for key, value in tail.items():
            output.write(",")
            output.write(json.dumps(key))
            output.write(":")
            output.write(json.dumps(value, separators=(",", ":"), ensure_ascii=False))
        output.write("}")
    os.replace(temporary, path)
    return complete, n_trades


def replace_summary_row(summary: dict, row: dict) -> None:
    wallet = row["wallet"]
    summary["wallets"] = [
        existing
        for existing in summary.get("wallets", [])
        if existing.get("wallet") != wallet
    ]
    summary["wallets"].append(row)


def refresh_summary_counts(summary: dict) -> None:
    rows = summary.get("wallets", [])
    completed = [row for row in rows if row.get("artifact") and not row.get("error")]
    summary["n_completed"] = len(completed)
    summary["n_complete"] = sum(row.get("complete") is True for row in completed)
    summary["n_incomplete"] = sum(row.get("complete") is False for row in completed)
    summary["n_failed"] = sum(bool(row.get("error")) for row in rows)
    summary["total_trades"] = sum(int(row.get("n_trades", 0)) for row in completed)
    summary["total_closed_positions"] = sum(
        int(row.get("n_closed_positions", 0)) for row in completed
    )
    summary["n_pool_rows"] = len(rows)
    summary["n_pool_missing"] = max(
        0,
        int(summary.get("n_pool_wallets", len(rows))) - len(rows),
    )


def selection_has_problems(summary: dict, selected_wallets: set[str]) -> bool:
    by_wallet = {
        str(row.get("wallet", "")).lower(): row
        for row in summary.get("wallets", [])
    }
    for wallet in selected_wallets:
        row = by_wallet.get(wallet.lower())
        if row is None or row.get("error") or row.get("complete") is not True:
            return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=parse_day, default=parse_day("2026-05-23"))
    parser.add_argument("--end", type=parse_day, default=parse_day("2026-07-10"))
    parser.add_argument("--lookback-days", type=int, default=90)
    parser.add_argument("--locked-pool", type=Path, default=LOCKED_POOL)
    parser.add_argument("--out-root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--max-wallets", type=int)
    parser.add_argument("--wallet-offset", type=int, default=0)
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help=(
            "Wallet collection workers (1-4). API request starts remain "
            "limited by the shared process-wide rate limiter."
        ),
    )
    parser.add_argument(
        "--request-delay",
        type=float,
        default=0.2,
        help=(
            "Process-wide minimum seconds between Data API request starts "
            "(minimum 0.1; default 0.2)."
        ),
    )
    parser.add_argument("--max-closed-positions", type=int, default=100000)
    parser.add_argument(
        "--repair-closed-only",
        action="store_true",
        help="Stream-preserve a complete trade component while extending closed coverage",
    )
    parser.add_argument(
        "--reuse-incomplete",
        action="store_true",
        help="Skip matching incomplete artifacts already attempted at this limit",
    )
    parser.add_argument("--wallet", help="Collect only a wallet containing this substring")
    args = parser.parse_args()

    if args.end < args.start:
        parser.error("--end must not precede --start")
    if args.lookback_days < 1:
        parser.error("--lookback-days must be positive")
    if args.max_closed_positions < 1:
        parser.error("--max-closed-positions must be positive")
    if args.wallet_offset < 0:
        parser.error("--wallet-offset must be non-negative")
    if args.max_wallets is not None and args.max_wallets < 1:
        parser.error("--max-wallets must be positive")
    if args.workers < 1 or args.workers > 4:
        parser.error("--workers must be between 1 and 4")
    if args.request_delay < 0.1:
        parser.error("--request-delay must be at least 0.1 seconds")
    if args.repair_closed_only and not args.resume:
        parser.error("--repair-closed-only requires --resume")
    if args.repair_closed_only and args.workers != 1:
        parser.error("--repair-closed-only requires --workers 1")

    start_ts = int(args.start.timestamp())
    end_ts = int((args.end + timedelta(days=1)).timestamp()) - 1
    score_since_ts = start_ts - args.lookback_days * 86400
    label = f"{args.start:%Y-%m-%d}_to_{args.end:%Y-%m-%d}"
    run_dir = args.out_root / label
    wallet_dir = run_dir / "wallets"
    wallet_dir.mkdir(parents=True, exist_ok=True)
    log_path = DEFAULT_METRICS / f"oos_trade_tape_v2_{label}.log"
    summary_path = run_dir / "summary.json"
    setup_logging(log_path)

    pool_wallets = load_wallets(args.locked_pool)
    wallets = select_wallets(
        pool_wallets,
        args.wallet,
        args.wallet_offset,
        args.max_wallets,
    )
    if not wallets:
        raise RuntimeError("wallet selection is empty")

    existing_summary = (
        json.loads(summary_path.read_text(encoding="utf-8"))
        if args.resume and summary_path.exists()
        else None
    )
    if existing_summary and existing_summary.get("schema_version") == 2:
        summary = existing_summary
        summary["n_selected_wallets"] = len(wallets)
        summary["n_pool_wallets"] = len(pool_wallets)
        summary["wallet_offset"] = args.wallet_offset
        summary["n_skipped"] = 0
        summary["finished_at"] = None
        summary["resumed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    else:
        summary = {
            "schema_version": 2,
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "finished_at": None,
            "window": {
                "start": args.start.strftime("%Y-%m-%d"),
                "end": args.end.strftime("%Y-%m-%d"),
                "start_ts": start_ts,
                "end_ts": end_ts,
                "lookback_days": args.lookback_days,
                "score_since_ts": score_since_ts,
            },
            "locked_pool": str(args.locked_pool),
            "max_closed_positions": args.max_closed_positions,
            "closed_position_policy": (
                "collect both reachable lifetime tails; defer all date filtering "
                "to condition-resolution timestamps"
            ),
            "n_selected_wallets": len(wallets),
            "n_pool_wallets": len(pool_wallets),
            "wallet_offset": args.wallet_offset,
            "workers": args.workers,
            "n_completed": 0,
            "n_skipped": 0,
            "n_complete": 0,
            "n_incomplete": 0,
            "n_failed": 0,
            "total_trades": 0,
            "total_closed_positions": 0,
            "wallets": [],
        }
    summary["max_closed_positions"] = args.max_closed_positions
    summary["workers"] = args.workers
    summary["request_delay_seconds"] = args.request_delay
    refresh_summary_counts(summary)
    save_summary(summary_path, summary)

    logger.info("Starting OOS trade-tape collection for %d wallets", len(wallets))
    logger.info("Wallet workers: %d", args.workers)
    set_request_delay(args.request_delay)
    logger.info("Request-start delay: %.3fs", args.request_delay)
    logger.info("Window %s through %s; score lookback starts %s", args.start.date(), args.end.date(), datetime.fromtimestamp(score_since_ts, tz=timezone.utc).date())

    selected_wallets = {entry["proxyWallet"].lower() for entry in wallets}
    pending = []
    for index, entry in enumerate(wallets, 1):
        wallet = entry["proxyWallet"].lower()
        existing_artifact = None
        out_path = wallet_output_path(wallet_dir, wallet)
        final_existing_path = (
            out_path if out_path.exists() else Path(str(out_path) + ".gz")
        )
        if args.repair_closed_only:
            if not final_existing_path.exists():
                raise RuntimeError(
                    f"closed-only repair requires an existing artifact: {out_path}"
                )
            metadata = load_artifact_metadata_streaming(final_existing_path)
            if not artifact_window_matches(
                metadata,
                start_ts,
                end_ts,
                score_since_ts,
            ):
                raise RuntimeError(f"artifact window mismatch: {final_existing_path}")
            if not (metadata.get("trade_collection") or {}).get("complete"):
                raise RuntimeError(
                    f"closed-only repair requires complete trades: {final_existing_path}"
                )
            repair_started = time.monotonic()
            logger.info(
                "[%d/%d] %s extending closed coverage only",
                index,
                len(wallets),
                wallet[:14],
            )
            closed_positions, closed_meta = get_all_closed_positions_with_metadata(
                wallet,
                max_positions=args.max_closed_positions,
            )
            elapsed = time.monotonic() - repair_started
            complete, n_trades = stream_rewrite_closed_positions(
                final_existing_path,
                metadata,
                closed_positions,
                closed_meta,
                args.max_closed_positions,
                elapsed,
            )
            row = artifact_summary_row_from_components(
                wallet,
                final_existing_path,
                complete,
                n_trades,
                len(closed_positions),
                metadata["trade_collection"],
                closed_meta,
                elapsed,
            )
            replace_summary_row(summary, row)
            refresh_summary_counts(summary)
            save_summary(summary_path, summary)
            logger.info(
                "[%d/%d] %s closed=%d complete=%s elapsed=%.1fs",
                index,
                len(wallets),
                wallet[:14],
                len(closed_positions),
                complete,
                elapsed,
            )
            continue
        if args.resume and json_gz.exists(str(out_path)):
            try:
                existing_artifact = json_gz.load(str(out_path))
            except (OSError, ValueError, json.JSONDecodeError):
                existing_artifact = None
            if existing_artifact and reconcile_artifact_completeness(
                existing_artifact
            ):
                json_gz.dump(existing_artifact, str(out_path))
                logger.info(
                    "[%d/%d] %s upgraded saved completeness from coverage metadata",
                    index,
                    len(wallets),
                    wallet[:14],
                )
            if existing_artifact and reusable_artifact(
                existing_artifact,
                start_ts,
                end_ts,
                score_since_ts,
                args.max_closed_positions,
                reuse_incomplete=args.reuse_incomplete,
            ):
                existing_path = (
                    out_path
                    if out_path.exists()
                    else Path(str(out_path) + ".gz")
                )
                replace_summary_row(
                    summary,
                    artifact_summary_row(wallet, existing_artifact, existing_path),
                )
                refresh_summary_counts(summary)
                summary["n_skipped"] += 1
                logger.info("[%d/%d] %s skipped (complete matching artifact exists)", index, len(wallets), wallet[:14])
                continue
            logger.info("[%d/%d] %s recollecting incomplete or obsolete artifact", index, len(wallets), wallet[:14])

        summary["wallets"] = [row for row in summary["wallets"] if row.get("wallet") != wallet]
        pending.append((index, entry, existing_artifact, out_path))

    refresh_summary_counts(summary)
    save_summary(summary_path, summary)

    def collect_pending(task):
        index, entry, existing_artifact, out_path = task
        wallet = entry["proxyWallet"].lower()
        logger.info("[%d/%d] %s collecting", index, len(wallets), wallet[:14])
        try:
            artifact = collect_wallet(
                entry,
                start_ts,
                end_ts,
                score_since_ts,
                args.max_closed_positions,
                existing_artifact=existing_artifact,
            )
            final_path = json_gz.dump(artifact, str(out_path))
            row = artifact_summary_row(wallet, artifact, Path(final_path))
            logger.info(
                "[%d/%d] %s trades=%d closed=%d complete=%s requests=%d+%d elapsed=%.1fs",
                index,
                len(wallets),
                wallet[:14],
                row["n_trades"],
                row["n_closed_positions"],
                row["complete"],
                row["trade_requests"],
                row["closed_position_requests"],
                row["elapsed_seconds"],
            )
            return wallet, row, None
        except Exception as error:
            logger.exception("[%d/%d] %s failed", index, len(wallets), wallet[:14])
            return wallet, None, str(error)

    def record_result(result) -> None:
        wallet, row, error = result
        if row is not None:
            replace_summary_row(summary, row)
        else:
            replace_summary_row(summary, {"wallet": wallet, "error": error})
        refresh_summary_counts(summary)
        save_summary(summary_path, summary)

    if args.workers == 1:
        for task in pending:
            record_result(collect_pending(task))
    else:
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = [executor.submit(collect_pending, task) for task in pending]
            for future in as_completed(futures):
                record_result(future.result())

    completed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    summary["selection_finished_at"] = completed_at
    refresh_summary_counts(summary)
    summary["finished_at"] = (
        completed_at if summary["n_pool_missing"] == 0 else None
    )
    save_summary(summary_path, summary)
    logger.info(
        "Finished: completed=%d skipped=%d complete=%d incomplete=%d failed=%d trades=%d",
        summary["n_completed"],
        summary["n_skipped"],
        summary["n_complete"],
        summary["n_incomplete"],
        summary["n_failed"],
        summary["total_trades"],
    )
    logger.info("Summary: %s", summary_path)
    return 1 if selection_has_problems(summary, selected_wallets) else 0


if __name__ == "__main__":
    raise SystemExit(main())