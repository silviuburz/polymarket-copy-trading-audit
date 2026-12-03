"""Memory-bounded corrected OOS study backed by SQLite event streams."""
from __future__ import annotations

import argparse
import gzip
import itertools
import json
import logging
import math
import os
import re
import sqlite3
import statistics
import sys
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

import ijson
from scipy.stats import t as student_t


ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from oos_condition_map_study import (  # noqa: E402
    atomic_json,
    resolve_artifact_path,
    sha256_file,
)
from price_history_client import PriceHistoryClient  # noqa: E402
from simulator_v2 import (  # noqa: E402
    _condition_outcome,
    _condition_resolution_ts,
    make_execution_price_oracle,
)


DEFAULT_RUN_DIR = (
    ROOT
    / "analysis"
    / "data"
    / "oos_trade_tape_v2"
    / "2026-05-23_to_2026-07-10"
)
DEFAULT_CONDITION_DB = (
    ROOT / "analysis" / "data" / "condition_resolution_map_v2.sqlite"
)
DEFAULT_EVENT_DB = ROOT / "analysis" / "data" / "oos_event_store_v1.sqlite"
DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "oos_condition_map_sqlite"
CONDITION_ID_RE = re.compile(r"^0x[0-9a-f]{64}$")

logger = logging.getLogger("oos_sqlite_study")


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


def open_event_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA temp_store=FILE")
    connection.execute("PRAGMA cache_size=-65536")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS source_wallets (
            wallet_id INTEGER PRIMARY KEY,
            wallet TEXT NOT NULL UNIQUE,
            artifact TEXT NOT NULL,
            complete INTEGER NOT NULL,
            n_trades INTEGER NOT NULL,
            n_closed_positions INTEGER NOT NULL,
            positions_seen INTEGER NOT NULL,
            positions_usable INTEGER NOT NULL,
            positions_missing_condition INTEGER NOT NULL,
            positions_missing_clock INTEGER NOT NULL,
            positions_missing_outcome INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS trade_events (
            event_id INTEGER PRIMARY KEY,
            wallet_id INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            asset TEXT NOT NULL,
            condition_id TEXT NOT NULL,
            outcome_side TEXT NOT NULL,
            side TEXT NOT NULL DEFAULT 'BUY',
            leader_price REAL NOT NULL,
            leader_size REAL NOT NULL,
            resolution_status INTEGER NOT NULL,
            resolution_ts INTEGER,
            outcome REAL,
            clock_source TEXT
        );
        CREATE TABLE IF NOT EXISTS resolution_events (
            resolution_id INTEGER PRIMARY KEY,
            wallet_id INTEGER NOT NULL,
            resolution_ts INTEGER NOT NULL,
            brier REAL NOT NULL,
            won REAL NOT NULL,
            return_per_dollar REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS follow_trades (
            run_id TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            leader_wallet TEXT NOT NULL,
            condition_id TEXT NOT NULL,
            price_source TEXT NOT NULL,
            follower_mid_price REAL NOT NULL,
            follower_fill_price REAL NOT NULL,
            cumvol_shares REAL NOT NULL,
            follower_return_pct REAL NOT NULL,
            follower_pnl REAL NOT NULL,
            row_json TEXT NOT NULL,
            PRIMARY KEY(run_id, sequence)
        );
        """
    )
    trade_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(trade_events)")
    }
    if "side" not in trade_columns:
        connection.execute(
            "ALTER TABLE trade_events ADD COLUMN side TEXT NOT NULL DEFAULT 'BUY'"
        )
    return connection


def metadata_value(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute(
        "SELECT value FROM metadata WHERE key = ?",
        (key,),
    ).fetchone()
    return row[0] if row else None


def set_metadata(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        """
        INSERT INTO metadata(key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """,
        (key, value),
    )


def normalize_condition_id(value) -> str | None:
    normalized = str(value or "").lower()
    return normalized if CONDITION_ID_RE.fullmatch(normalized) else None


def iter_chunks(path: Path, prefix: str, chunk_size: int = 2000):
    chunk = []
    with gzip.open(path, "rb") as file:
        for row in ijson.items(file, f"{prefix}.item", use_float=True):
            chunk.append(row)
            if len(chunk) >= chunk_size:
                yield chunk
                chunk = []
    if chunk:
        yield chunk


def load_condition_records(
    connection: sqlite3.Connection,
    condition_ids: Iterable[str],
) -> dict[str, dict]:
    ordered = sorted(set(condition_ids))
    records: dict[str, dict] = {}
    for start in range(0, len(ordered), 800):
        batch = ordered[start:start + 800]
        placeholders = ",".join("?" for _ in batch)
        rows = connection.execute(
            f"""
            SELECT condition_id, usable, resolution_ts, clock_source,
                   outcomes_json, outcomes_by_index_json
            FROM condition_records
            WHERE condition_id IN ({placeholders})
            """,
            batch,
        )
        for row in rows:
            records[row[0]] = {
                "usable_for_simulation": bool(row[1]),
                "resolution_ts": row[2],
                "clock_source": row[3],
                "outcomes": json.loads(row[4]),
                "outcomes_by_index": json.loads(row[5]),
            }
    return records


def resolution_status(
    record: dict | None,
    outcome_side: str,
    outcome_index,
) -> tuple[int, int | None, float | None, str | None]:
    if record is None:
        return 0, None, None, None
    resolution_ts = _condition_resolution_ts(record)
    if resolution_ts is None:
        return 1, None, None, record.get("clock_source")
    outcome = _condition_outcome(record, outcome_side, outcome_index)
    if outcome is None:
        return 2, resolution_ts, None, record.get("clock_source")
    return 3, resolution_ts, outcome, record.get("clock_source")


def ingest_wallet(
    event_db: sqlite3.Connection,
    condition_db: sqlite3.Connection,
    wallet_row: dict,
    score_since_ts: int,
    start_ts: int,
    end_ts: int,
) -> None:
    wallet = str(wallet_row["wallet"]).lower()
    artifact_path = resolve_artifact_path(wallet_row["artifact"])
    event_db.execute("BEGIN")
    try:
        cursor = event_db.execute(
            """
            INSERT INTO source_wallets(
                wallet, artifact, complete, n_trades, n_closed_positions,
                positions_seen, positions_usable,
                positions_missing_condition, positions_missing_clock,
                positions_missing_outcome
            ) VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, 0)
            """,
            (
                wallet,
                str(artifact_path),
                int(wallet_row.get("complete") is True),
                int(wallet_row.get("n_trades", 0)),
                int(wallet_row.get("n_closed_positions", 0)),
            ),
        )
        wallet_id = int(cursor.lastrowid)

        for chunk in iter_chunks(artifact_path, "trades"):
            normalized_ids = {
                condition_id
                for condition_id in (
                    normalize_condition_id(row.get("conditionId"))
                    for row in chunk
                )
                if condition_id
            }
            records = load_condition_records(condition_db, normalized_ids)
            inserts = []
            for row in chunk:
                condition_id = normalize_condition_id(row.get("conditionId"))
                asset = str(row.get("asset") or "")
                if not condition_id or not asset:
                    continue
                try:
                    timestamp = int(row["timestamp"])
                    leader_price = float(row["price"])
                    leader_size = float(row.get("size", 0) or 0)
                except (KeyError, TypeError, ValueError):
                    continue
                if timestamp < start_ts or timestamp > end_ts:
                    continue
                outcome_side = str(row.get("outcome", ""))
                side = str(row.get("side", "")).upper()
                status, resolved_at, outcome, clock_source = resolution_status(
                    records.get(condition_id),
                    outcome_side,
                    row.get("outcomeIndex"),
                )
                inserts.append((
                    wallet_id,
                    timestamp,
                    asset,
                    condition_id,
                    outcome_side,
                    side,
                    leader_price,
                    leader_size,
                    status,
                    resolved_at,
                    outcome,
                    clock_source,
                ))
            event_db.executemany(
                """
                INSERT INTO trade_events(
                    wallet_id, ts, asset, condition_id, outcome_side, side,
                    leader_price, leader_size, resolution_status,
                    resolution_ts, outcome, clock_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                inserts,
            )

        counts = {
            "positions_seen": 0,
            "positions_usable": 0,
            "positions_missing_condition": 0,
            "positions_missing_clock": 0,
            "positions_missing_outcome": 0,
        }
        for chunk in iter_chunks(artifact_path, "closed_positions"):
            normalized_ids = {
                condition_id
                for condition_id in (
                    normalize_condition_id(row.get("conditionId"))
                    for row in chunk
                )
                if condition_id
            }
            records = load_condition_records(condition_db, normalized_ids)
            inserts = []
            for row in chunk:
                counts["positions_seen"] += 1
                condition_id = normalize_condition_id(row.get("conditionId"))
                record = records.get(condition_id) if condition_id else None
                status, resolved_at, outcome, _ = resolution_status(
                    record,
                    str(row.get("outcome", "")),
                    row.get("outcomeIndex"),
                )
                if status == 0:
                    counts["positions_missing_condition"] += 1
                    continue
                if status == 1:
                    counts["positions_missing_clock"] += 1
                    continue
                if status == 2:
                    counts["positions_missing_outcome"] += 1
                    continue
                counts["positions_usable"] += 1
                if resolved_at < score_since_ts or resolved_at >= end_ts:
                    continue
                try:
                    average_price = float(row["avgPrice"])
                    realized_pnl = float(row.get("realizedPnl", 0) or 0)
                    total_bought = float(row.get("totalBought", 0) or 0)
                except (KeyError, TypeError, ValueError):
                    continue
                won = 1.0 if realized_pnl > 0 else 0.0 if realized_pnl < 0 else outcome
                return_per_dollar = (
                    realized_pnl / total_bought if total_bought > 0 else 0.0
                )
                inserts.append((
                    wallet_id,
                    resolved_at,
                    (average_price - outcome) ** 2,
                    won,
                    return_per_dollar,
                ))
            event_db.executemany(
                """
                INSERT INTO resolution_events(
                    wallet_id, resolution_ts, brier, won, return_per_dollar
                ) VALUES (?, ?, ?, ?, ?)
                """,
                inserts,
            )
        event_db.execute(
            """
            UPDATE source_wallets SET
                positions_seen=?, positions_usable=?,
                positions_missing_condition=?, positions_missing_clock=?,
                positions_missing_outcome=?
            WHERE wallet_id=?
            """,
            (
                counts["positions_seen"],
                counts["positions_usable"],
                counts["positions_missing_condition"],
                counts["positions_missing_clock"],
                counts["positions_missing_outcome"],
                wallet_id,
            ),
        )
        event_db.commit()
    except Exception:
        event_db.rollback()
        raise


def build_event_store(
    run_dir: Path,
    condition_db_path: Path,
    event_db_path: Path,
) -> dict:
    summary_path = run_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    source_hash = sha256_file(summary_path)
    window = summary["window"]
    event_db = open_event_db(event_db_path)
    condition_db = sqlite3.connect(
        f"file:{condition_db_path.resolve()}?mode=ro",
        uri=True,
    )
    try:
        prior_hash = metadata_value(event_db, "source_summary_sha256")
        existing_wallets = event_db.execute(
            "SELECT COUNT(*) FROM source_wallets"
        ).fetchone()[0]
        if prior_hash and prior_hash != source_hash and existing_wallets:
            raise RuntimeError(
                "event-store source summary changed; use a new --event-db"
            )
        set_metadata(event_db, "source_summary_sha256", source_hash)
        set_metadata(event_db, "source_summary", str(summary_path.resolve()))
        set_metadata(event_db, "condition_db", str(condition_db_path.resolve()))
        set_metadata(event_db, "start_ts", str(window["start_ts"]))
        set_metadata(event_db, "end_ts", str(window["end_ts"]))
        set_metadata(event_db, "score_since_ts", str(window["score_since_ts"]))
        event_db.commit()

        existing = {
            row[0]
            for row in event_db.execute("SELECT wallet FROM source_wallets")
        }
        rows = sorted(
            [row for row in summary["wallets"] if row.get("artifact")],
            key=lambda row: row["wallet"],
        )
        for index, row in enumerate(rows, 1):
            wallet = str(row["wallet"]).lower()
            if wallet in existing:
                continue
            started = time.monotonic()
            ingest_wallet(
                event_db,
                condition_db,
                row,
                int(window["score_since_ts"]),
                int(window["start_ts"]),
                int(window["end_ts"]),
            )
            logger.info(
                "Ingested %d/%d %s trades=%d closed=%d complete=%s elapsed=%.1fs",
                index,
                len(rows),
                wallet[:14],
                row.get("n_trades", 0),
                row.get("n_closed_positions", 0),
                row.get("complete"),
                time.monotonic() - started,
            )
        logger.info("Building event-store indexes")
        event_db.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_trade_events_ts
                ON trade_events(ts, event_id);
            CREATE INDEX IF NOT EXISTS idx_resolution_events_ts
                ON resolution_events(resolution_ts, resolution_id);
            CREATE INDEX IF NOT EXISTS idx_follow_trades_run
                ON follow_trades(run_id, sequence);
            """
        )
        event_db.commit()
        return event_store_counts(event_db)
    finally:
        condition_db.close()
        event_db.close()


def event_store_counts(connection: sqlite3.Connection) -> dict:
    wallets, complete, trades, resolutions = connection.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM source_wallets),
            (SELECT COALESCE(SUM(complete), 0) FROM source_wallets),
            (SELECT COUNT(*) FROM trade_events),
            (SELECT COUNT(*) FROM resolution_events)
        """
    ).fetchone()
    return {
        "wallets": int(wallets),
        "complete_wallets": int(complete),
        "incomplete_wallets": int(wallets - complete),
        "trade_events": int(trades),
        "resolution_events_in_scoring_window": int(resolutions),
    }


def cluster_interval_sql(
    connection: sqlite3.Connection,
    run_id: str,
    where: str,
    group_column: str,
) -> dict:
    if group_column not in {"leader_wallet", "condition_id"}:
        raise ValueError(group_column)
    row = connection.execute(
        f"""
        SELECT COUNT(*), AVG(follower_return_pct)
        FROM follow_trades
        WHERE run_id=? AND ({where})
        """,
        (run_id,),
    ).fetchone()
    count = int(row[0])
    if not count:
        return {
            "n": 0,
            "n_clusters": 0,
            "mean_pct": None,
            "se_pp": None,
            "ci95": [None, None],
        }
    mean = float(row[1])
    totals = [
        float(group_row[0])
        for group_row in connection.execute(
            f"""
            SELECT SUM(follower_return_pct - ?)
            FROM follow_trades
            WHERE run_id=? AND ({where})
            GROUP BY {group_column}
            """,
            (mean, run_id),
        )
    ]
    clusters = len(totals)
    if clusters < 2:
        return {
            "n": count,
            "n_clusters": clusters,
            "mean_pct": round(mean, 6),
            "se_pp": None,
            "ci95": [None, None],
        }
    variance = (
        clusters
        / (clusters - 1)
        * sum(total * total for total in totals)
        / (count * count)
    )
    standard_error = math.sqrt(max(variance, 0.0))
    critical = float(student_t.ppf(0.975, df=clusters - 1))
    return {
        "n": count,
        "n_clusters": clusters,
        "mean_pct": round(mean, 6),
        "se_pp": round(standard_error, 6),
        "critical_value": round(critical, 6),
        "ci95": [
            round(mean - critical * standard_error, 6),
            round(mean + critical * standard_error, 6),
        ],
    }


def summarize_sql(
    connection: sqlite3.Connection,
    run_id: str,
    where: str,
) -> dict:
    count, mean = connection.execute(
        f"""
        SELECT COUNT(*), AVG(follower_return_pct)
        FROM follow_trades
        WHERE run_id=? AND ({where})
        """,
        (run_id,),
    ).fetchone()
    count = int(count)
    if not count:
        return {
            "n": 0,
            "mean_pct": None,
            "median_pct": None,
            "leader_clustered": cluster_interval_sql(
                connection, run_id, where, "leader_wallet"
            ),
            "market_clustered": cluster_interval_sql(
                connection, run_id, where, "condition_id"
            ),
        }
    offsets = sorted({(count - 1) // 2, count // 2})
    middle = [
        float(connection.execute(
            f"""
            SELECT follower_return_pct FROM follow_trades
            WHERE run_id=? AND ({where})
            ORDER BY follower_return_pct
            LIMIT 1 OFFSET ?
            """,
            (run_id, offset),
        ).fetchone()[0])
        for offset in offsets
    ]
    return {
        "n": count,
        "mean_pct": round(float(mean), 6),
        "median_pct": round(statistics.fmean(middle), 6),
        "leader_clustered": cluster_interval_sql(
            connection, run_id, where, "leader_wallet"
        ),
        "market_clustered": cluster_interval_sql(
            connection, run_id, where, "condition_id"
        ),
    }


def summarize_cells_sql(
    connection: sqlite3.Connection,
    run_id: str,
) -> dict:
    history = "price_source='oracle_history'"
    cells = {
        "raw": summarize_sql(connection, run_id, "1=1"),
        "A_oracle_history": summarize_sql(connection, run_id, history),
        "AB_asymmetric_fill_le_0_97": summarize_sql(
            connection,
            run_id,
            f"{history} AND follower_fill_price <= 0.97",
        ),
        "ABC_sample_buy_flow_ge_10000": summarize_sql(
            connection,
            run_id,
            f"{history} AND follower_fill_price <= 0.97 AND cumvol_shares >= 10000",
        ),
    }
    for lower in (0.01, 0.02, 0.03, 0.05, 0.10):
        cells[f"A_symmetric_mid_{lower:g}_{1.0 - lower:g}"] = summarize_sql(
            connection,
            run_id,
            f"{history} AND follower_mid_price >= {lower} "
            f"AND follower_mid_price <= {1.0 - lower}",
        )
    return cells


def stream_days(cursor):
    for _, group in itertools.groupby(cursor, key=lambda row: int(row[0]) // 86400):
        yield list(group)


def run_disk_simulator(
    event_db_path: Path,
    out_dir: Path,
    include_incomplete: bool = False,
    price_client: PriceHistoryClient | None = None,
    price_oracle: Callable | None = None,
    prefetch: bool = True,
    delta_seconds: int = 3600,
) -> dict:
    if delta_seconds < 0:
        raise ValueError("delta_seconds must be non-negative")
    connection = open_event_db(event_db_path)
    base_run_id = (
        "all_wallets_sensitivity" if include_incomplete else "complete_wallets"
    )
    run_id = (
        base_run_id
        if delta_seconds == 3600
        else f"{base_run_id}_d{delta_seconds}"
    )
    wallet_filter = "1=1" if include_incomplete else "w.complete=1"
    try:
        connection.execute("DELETE FROM follow_trades WHERE run_id=?", (run_id,))
        connection.commit()
        if price_client is None and price_oracle is None:
            price_client = PriceHistoryClient()
        if price_oracle is None:
            price_oracle = make_execution_price_oracle(price_client)

        score_since_ts = int(metadata_value(connection, "score_since_ts"))
        start_ts = int(metadata_value(connection, "start_ts"))
        end_ts = int(metadata_value(connection, "end_ts"))
        lookback_seconds = 90 * 86400
        resolution_rows = iter(connection.execute(
            f"""
            SELECT r.resolution_ts, w.wallet, r.brier, r.won,
                   r.return_per_dollar
            FROM resolution_events r
            JOIN source_wallets w USING(wallet_id)
            WHERE {wallet_filter}
            ORDER BY r.resolution_ts, r.resolution_id
            """
        ))
        next_resolution = next(resolution_rows, None)
        trailing: dict[str, deque] = defaultdict(deque)
        volume: dict[str, list[float]] = {}
        followed: set[tuple[str, str, str]] = set()
        sequence = 0
        diagnostics = {
            "resolution_mode": "condition_map_sqlite",
            "trade_events_processed": 0,
            "trade_events_not_buy": 0,
            "buy_events_not_selected": 0,
            "selected_buy_candidates": 0,
            "follow_events_missing_condition_record": 0,
            "follow_events_missing_resolution_clock": 0,
            "follow_events_missing_outcome": 0,
            "follow_events_entry_not_before_resolution": 0,
            "follow_events_price_missing": 0,
            "follow_events_price_timestamp_missing": 0,
            "follow_events_price_before_entry": 0,
            "follow_events_price_not_before_resolution": 0,
            "follow_events_price_value_invalid": 0,
            "follow_events_fill_out_of_bounds": 0,
            "follow_events_suppressed_by_prior_follow_cap": 0,
            "follow_events_suppressed_by_same_day_follow_cap": 0,
            "follow_events_accepted": 0,
        }

        def advance_resolutions(before_ts: int) -> None:
            nonlocal next_resolution
            while next_resolution and int(next_resolution[0]) < before_ts:
                resolved_at, wallet, brier, won, return_per_dollar = next_resolution
                trailing[wallet].append((
                    int(resolved_at),
                    float(brier),
                    float(won),
                    float(return_per_dollar),
                ))
                next_resolution = next(resolution_rows, None)

        trade_cursor = connection.execute(
            f"""
            SELECT t.ts, w.wallet, t.asset, t.condition_id,
                     t.outcome_side, t.side, t.leader_price, t.leader_size,
                   t.resolution_status, t.resolution_ts, t.outcome,
                   t.clock_source
            FROM trade_events t
            JOIN source_wallets w USING(wallet_id)
            WHERE {wallet_filter}
            ORDER BY t.ts, t.event_id
            """
        )
        for day_index, day_rows in enumerate(stream_days(trade_cursor), 1):
            first_timestamp = int(day_rows[0][0])
            advance_resolutions(first_timestamp)
            cutoff = first_timestamp - lookback_seconds
            scored = []
            for wallet, rows in trailing.items():
                while rows and rows[0][0] < cutoff:
                    rows.popleft()
                if len(rows) < 10:
                    continue
                count = len(rows)
                mean_brier = sum(row[1] for row in rows) / count
                win_rate = sum(row[2] for row in rows) / count
                mean_return = sum(row[3] for row in rows) / count
                scored.append((wallet, mean_brier, win_rate, mean_return))
            scored.sort(key=lambda row: (row[1], row[0]))
            top = scored[:10]
            leaders = {row[0] for row in top}
            leader_brier = {row[0]: row[1] for row in top}

            candidates = []
            for _, timestamp_group in itertools.groupby(
                day_rows,
                key=lambda row: int(row[0]),
            ):
                same_timestamp = list(timestamp_group)
                for row in same_timestamp:
                    condition_id = row[3]
                    current = volume.setdefault(condition_id, [0.0, 0.0])
                    current[0] += float(row[7])
                    current[1] += float(row[7]) * float(row[6])
                for row in same_timestamp:
                    (
                        timestamp,
                        wallet,
                        asset,
                        condition_id,
                        outcome_side,
                        side,
                        leader_price,
                        leader_size,
                        status,
                        resolution_ts,
                        outcome,
                        clock_source,
                    ) = row
                    diagnostics["trade_events_processed"] += 1
                    if side != "BUY":
                        diagnostics["trade_events_not_buy"] += 1
                        continue
                    if wallet not in leaders:
                        diagnostics["buy_events_not_selected"] += 1
                        continue
                    diagnostics["selected_buy_candidates"] += 1
                    key = (wallet, condition_id, outcome_side)
                    if key in followed:
                        diagnostics[
                            "follow_events_suppressed_by_prior_follow_cap"
                        ] += 1
                        continue
                    if status == 0:
                        diagnostics["follow_events_missing_condition_record"] += 1
                        continue
                    if status == 1:
                        diagnostics["follow_events_missing_resolution_clock"] += 1
                        continue
                    if status == 2:
                        diagnostics["follow_events_missing_outcome"] += 1
                        continue
                    entry_ts = int(timestamp) + delta_seconds
                    if entry_ts >= int(resolution_ts):
                        diagnostics["follow_events_entry_not_before_resolution"] += 1
                        continue
                    cumulative = volume[condition_id]
                    candidates.append({
                        "ts": int(timestamp),
                        "trade_ts": int(timestamp),
                        "entry_ts": entry_ts,
                        "wallet": wallet,
                        "asset": asset,
                        "conditionId": condition_id,
                        "outcome_side": outcome_side,
                        "leader_price": float(leader_price),
                        "leader_size": float(leader_size),
                        "resolution_ts": int(resolution_ts),
                        "outcome": float(outcome),
                        "clock_source": clock_source,
                        "cumvol_shares": cumulative[0],
                        "cumvol_usd": cumulative[1],
                        "leader_trailing_brier": leader_brier.get(wallet),
                    })

            if prefetch and price_client is not None:
                for start in range(0, len(candidates), 5000):
                    price_client.prefetch_for_events(
                        candidates[start:start + 5000],
                        delta_seconds=delta_seconds,
                    )

            inserts = []
            for event in candidates:
                key = (
                    event["wallet"],
                    event["conditionId"],
                    event["outcome_side"],
                )
                if key in followed:
                    diagnostics[
                        "follow_events_suppressed_by_same_day_follow_cap"
                    ] += 1
                    continue
                oracle_result = price_oracle(event, event["entry_ts"])
                if oracle_result is None or oracle_result.get("p") is None:
                    diagnostics["follow_events_price_missing"] += 1
                    continue
                try:
                    observed_at = int(oracle_result["t"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    diagnostics["follow_events_price_timestamp_missing"] += 1
                    continue
                if observed_at < event["entry_ts"]:
                    diagnostics["follow_events_price_before_entry"] += 1
                    continue
                if observed_at >= event["resolution_ts"]:
                    diagnostics["follow_events_price_not_before_resolution"] += 1
                    continue
                try:
                    mid_price = float(oracle_result["p"])
                except (TypeError, ValueError):
                    diagnostics["follow_events_price_value_invalid"] += 1
                    continue
                if not math.isfinite(mid_price) or not 0 <= mid_price <= 1:
                    diagnostics["follow_events_price_value_invalid"] += 1
                    continue
                fill_price = mid_price + 0.01
                if fill_price <= 0 or fill_price > 1:
                    diagnostics["follow_events_fill_out_of_bounds"] += 1
                    continue
                shares = 100.0 / fill_price
                pnl = shares * event["outcome"] - 100.0
                return_pct = 100.0 * pnl / 100.0
                row = {
                    "trade_ts": event["trade_ts"],
                    "entry_ts": event["entry_ts"],
                    "oracle_price_ts": observed_at,
                    "oracle_lag_seconds": observed_at - event["entry_ts"],
                    "leader_wallet": event["wallet"],
                    "conditionId": event["conditionId"],
                    "outcome_side": event["outcome_side"],
                    "leader_price": event["leader_price"],
                    "follower_mid_price": round(mid_price, 6),
                    "follower_fill_price": round(fill_price, 6),
                    "price_source": oracle_result.get("source", "oracle"),
                    "outcome": event["outcome"],
                    "resolution_ts": event["resolution_ts"],
                    "resolution_clock_source": event["clock_source"],
                    "follower_pnl": round(pnl, 4),
                    "follower_return_pct": round(return_pct, 4),
                    "trade_brier": round((fill_price - event["outcome"]) ** 2, 6),
                    "cumvol_at_T_shares": round(event["cumvol_shares"], 2),
                    "cumvol_at_T_usd_notional": round(event["cumvol_usd"], 2),
                    "leader_trailing_brier": (
                        round(event["leader_trailing_brier"], 6)
                        if event["leader_trailing_brier"] is not None
                        else None
                    ),
                    "random_pool_median_brier_at_T": None,
                    "leader_below_random_pool_median": None,
                    "leader_is_skilled": None,
                }
                sequence += 1
                diagnostics["follow_events_accepted"] += 1
                inserts.append((
                    run_id,
                    sequence,
                    event["wallet"],
                    event["conditionId"],
                    row["price_source"],
                    mid_price,
                    fill_price,
                    event["cumvol_shares"],
                    return_pct,
                    pnl,
                    json.dumps(row, separators=(",", ":")),
                ))
                followed.add(key)
            connection.executemany(
                """
                INSERT INTO follow_trades(
                    run_id, sequence, leader_wallet, condition_id,
                    price_source, follower_mid_price, follower_fill_price,
                    cumvol_shares, follower_return_pct, follower_pnl, row_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                inserts,
            )
            connection.commit()
            logger.info(
                "Day %d %s events=%d candidates=%d follows_total=%d leaders=%d",
                day_index,
                datetime.fromtimestamp(first_timestamp, tz=timezone.utc).date(),
                len(day_rows),
                len(candidates),
                sequence,
                len(leaders),
            )

        rejection_count = sum(
            value for key, value in diagnostics.items()
            if key.startswith("follow_events_") and key != "follow_events_accepted"
        )
        accounting = {
            "scope": "Loaded event-store rows from included wallets; one first-exit category per row.",
            "trade_rows_reconciled": diagnostics["trade_events_processed"] == (
                diagnostics["trade_events_not_buy"]
                + diagnostics["buy_events_not_selected"]
                + diagnostics["selected_buy_candidates"]
            ),
            "selected_candidates_reconciled": diagnostics["selected_buy_candidates"] == (
                rejection_count + diagnostics["follow_events_accepted"]
            ),
            "rejected_candidates": rejection_count,
            "accepted_events": sequence,
        }
        if not all(accounting[key] for key in (
            "trade_rows_reconciled", "selected_candidates_reconciled"
        )):
            raise RuntimeError(f"candidate accounting does not reconcile: {accounting}")
        logger.info("Candidate accounting %s", json.dumps(accounting, sort_keys=True))

        source_counts = connection.execute(
            f"""
            SELECT COUNT(*), COALESCE(SUM(n_trades), 0),
                   COALESCE(SUM(n_closed_positions), 0),
                   COALESCE(SUM(positions_seen), 0),
                   COALESCE(SUM(positions_usable), 0),
                   COALESCE(SUM(positions_missing_condition), 0),
                   COALESCE(SUM(positions_missing_clock), 0),
                   COALESCE(SUM(positions_missing_outcome), 0)
            FROM source_wallets w WHERE {wallet_filter}
            """
        ).fetchone()
        diagnostics.update({
            "wallets": int(source_counts[0]),
            "source_trade_rows": int(source_counts[1]),
            "source_closed_position_rows": int(source_counts[2]),
            "positions_seen": int(source_counts[3]),
            "positions_usable": int(source_counts[4]),
            "positions_missing_condition_record": int(source_counts[5]),
            "positions_missing_resolution_clock": int(source_counts[6]),
            "positions_missing_outcome": int(source_counts[7]),
        })
        cells = summarize_cells_sql(connection, run_id)
        out_dir.mkdir(parents=True, exist_ok=True)
        ledger_path = out_dir / f"{run_id}_ledger.json.gz"
        temporary = Path(str(ledger_path) + ".tmp")
        params = {
            "k": 10,
            "lookback_days": 90,
            "min_resolved": 10,
            "warmup_days": 0,
            "delta_seconds": delta_seconds,
            "bid_ask_premium": 0.01,
            "position_size": 100.0,
            "max_follow_per_market": 1,
            "follow_cap_scope": "leader_market_side",
            "resolution_mode": "condition_map",
            "leader_metric": "brier",
        }
        with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=6) as file:
            file.write(json.dumps({
                "run_id": run_id,
                "params": params,
                "resolution_diagnostics": diagnostics,
            }, separators=(",", ":"))[:-1])
            file.write(',"trades":[')
            first = True
            for (row_json,) in connection.execute(
                """
                SELECT row_json FROM follow_trades
                WHERE run_id=? ORDER BY sequence
                """,
                (run_id,),
            ):
                if not first:
                    file.write(",")
                first = False
                file.write(row_json)
            file.write("]}")
        os.replace(temporary, ledger_path)
        source_summary = Path(metadata_value(connection, "source_summary"))
        summary = {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "run_id": run_id,
            "include_incomplete_wallets": include_incomplete,
            "window": {
                "start_ts": start_ts,
                "end_ts": end_ts,
                "score_since_ts": score_since_ts,
            },
            "params": params,
            "event_store": str(event_db_path),
            "event_store_counts": event_store_counts(connection),
            "source_summary": str(source_summary),
            "source_summary_sha256": sha256_file(source_summary),
            "input_diagnostics": diagnostics,
            "candidate_accounting": accounting,
            "cells": cells,
            "price_client_stats": price_client.stats() if price_client else None,
            "ledger": str(ledger_path),
            "ledger_sha256": sha256_file(ledger_path),
        }
        atomic_json(out_dir / f"{run_id}_summary.json", summary)
        return summary
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", type=Path, default=DEFAULT_RUN_DIR)
    parser.add_argument("--condition-db", type=Path, default=DEFAULT_CONDITION_DB)
    parser.add_argument("--event-db", type=Path, default=DEFAULT_EVENT_DB)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--include-incomplete", action="store_true")
    parser.add_argument("--no-prefetch", action="store_true")
    parser.add_argument("--delta-seconds", type=int, default=3600)
    args = parser.parse_args()
    setup_logging(args.out_dir / "run.log")
    counts = build_event_store(args.run_dir, args.condition_db, args.event_db)
    logger.info("Event store ready: %s", counts)
    if args.build_only:
        return 0
    summary = run_disk_simulator(
        args.event_db,
        args.out_dir,
        include_incomplete=args.include_incomplete,
        prefetch=not args.no_prefetch,
        delta_seconds=args.delta_seconds,
    )
    logger.info("Study complete: %s", summary["cells"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())