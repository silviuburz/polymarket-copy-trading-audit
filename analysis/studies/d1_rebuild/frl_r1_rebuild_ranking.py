"""Ranking scores rebuilt from trade records (FRL revision, pre-specification Section 5.1; A6, A9).

For each wallet, every position's average price is rebuilt from its BUY trades in the Data API v2
re-pull (``frl_r1_v2_repull.py``; trade timestamps come from the chain): the volume-weighted
price of the buys before the condition settled. Settlement time and payout come from the frozen
condition map, through the published rule (``oos_sqlite_study.resolution_status``); positions
that settled in the scoring window (2026-02-22 to 2026-07-21) become scoring rows with Brier score
(average price - payout)^2. The ranking engine then applies the same 90-day lookback by
settlement time, the minimum of 10 resolved positions, and the daily top ten, so a score at T_d
uses only positions settled before T_d, whose buys all came before T_d.

The follow candidates stay the published v1 trades, so only the rankings change. Mode ``taker``
uses taker-only BUY rows (primary, as in v1); mode ``all_legs`` uses all BUY fill legs (A9
sensitivity). As A6 states, a trade-based average ignores sells, merges, splits, and buys before
the re-pull window (2025-11-24); the comparison is of rankings, not of raw scores. Scored positions
first entered before the window are counted from the v2 positions' ``first_entry_at``.
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from analysis.studies.d1_rebuild.frl_r1_v1_v2_compare import (
    PRESPEC_COMMIT, SCORE_START, V1_END, map_overlay, rerun, v2_positions, v2_trades,
)
from analysis.studies.d1_rebuild.frl_r1_v2_repull import START as PULL_START

logger = logging.getLogger("frl_r1_rebuild_ranking")

MODES = {"taker": ("taker_positions", "trades_taker"), "all_legs": ("all_legs", "trades_all")}


def position_vwaps(trades, settlement: dict) -> tuple[dict, Counter]:
    """Volume-weighted BUY price per (condition, token) from trades before the condition settled.

    ``settlement`` maps a condition id to its settlement time; trades at or after it are counted
    and left out.
    """
    sums, counts = {}, Counter()
    for row in trades:
        if str(row["side"]).upper() != "BUY" or float(row["size"]) <= 0:
            continue
        condition = str(row["conditionId"]).lower()
        settled_at = settlement.get(condition)
        if settled_at is not None and int(row["timestamp"]) >= settled_at:
            counts["buys_at_or_after_settlement"] += 1
            continue
        key = condition, str(row["asset"])
        shares, cost, label, index = sums.get(key, (0.0, 0.0, row.get("outcome", ""), row.get("outcomeIndex")))
        sums[key] = (shares + float(row["size"]), cost + float(row["price"]) * float(row["size"]), label, index)
        counts["buys_used"] += 1
    return {key: {"shares": s, "vwap": c / s, "outcome": label, "outcomeIndex": index}
            for key, (s, c, label, index) in sums.items() if s > 0}, counts


def run_store(args) -> int:
    from analysis.studies.d1_rebuild.methods_expansion_build import economics_db
    from analysis.studies.d1_rebuild.oos_sqlite_study import (
        load_condition_records, open_event_db, resolution_status, set_metadata,
    )
    from analysis.studies.d1_rebuild.simulator_v2 import _condition_resolution_ts

    mode_dir, trades_dir = MODES[args.mode]
    work = args.out.parent
    work.mkdir(parents=True, exist_ok=True)
    store = open_event_db(args.out)
    store.execute("ATTACH DATABASE ? AS v1", (args.v1_store.resolve().as_uri() + "?mode=ro",))
    if not store.execute("SELECT COUNT(*) FROM source_wallets").fetchone()[0]:
        store.execute("INSERT INTO source_wallets SELECT * FROM v1.source_wallets")
        store.execute("INSERT INTO trade_events SELECT * FROM v1.trade_events")
        for key, value in store.execute("SELECT key, value FROM v1.metadata").fetchall():
            set_metadata(store, key, value)
        set_metadata(store, "frl_r1_rebuild", f"Section 5.1 scoring rows from v2 trades, mode {args.mode}")
        store.commit()
    wallets = store.execute("SELECT wallet_id, lower(wallet), complete FROM source_wallets ORDER BY wallet").fetchall()
    store.execute("DETACH DATABASE v1")
    done = {path.stem for path in (args.repull / mode_dir / "wallets").glob("*.json")}
    economics = economics_db(work / "rebuild_economics.sqlite")
    conditions = sqlite3.connect(f"file:{args.condition_db}?mode=ro", uri=True)
    totals, sources = Counter(), Counter()
    started = time.time()
    for index, (unit, wallet, complete) in enumerate(wallets, 1):
        if store.execute("SELECT 1 FROM resolution_events WHERE wallet_id=? LIMIT 1", (unit,)).fetchone():
            continue
        if wallet not in done:
            sources["no_v2_record"] += 1
            continue
        sources["v2_repull"] += 1
        # Two passes over the file keep memory bounded for wallets with millions of fill legs.
        trades = lambda: v2_trades(args.repull, wallet, mode_dir, trades_dir)
        records = load_condition_records(conditions, {str(r["conditionId"]).lower() for r in trades()})
        settlement = {c: _condition_resolution_ts(r) for c, r in records.items()}
        vwaps, counts = position_vwaps(trades(), {c: t for c, t in settlement.items() if t is not None})
        totals.update(counts)
        first_entry = {(str(p["conditionId"]).lower(), str(p["asset"])): p.get("first_entry_at")
                       for p in v2_positions(args.repull, wallet)}
        inserts = []
        for (condition, asset), position in sorted(vwaps.items()):
            status, resolved_at, payout, _ = resolution_status(records.get(condition), str(position["outcome"]),
                                                               position["outcomeIndex"])
            if status != 3 or not SCORE_START <= resolved_at < V1_END:
                totals[f"positions_status_{status}_or_outside_window"] += 1
                continue
            totals["scoring_rows"] += 1
            entered = first_entry.get((condition, asset))
            if entered is not None and entered < PULL_START:
                totals["scoring_rows_first_entered_before_pull_window"] += 1
            if entered is None:
                totals["scoring_rows_without_v2_position"] += 1
            inserts.append((condition, asset, resolved_at, (position["vwap"] - payout) ** 2, payout, position))
        for condition, asset, resolved_at, brier, payout, position in inserts:
            cursor = store.execute("INSERT INTO resolution_events(wallet_id, resolution_ts, brier, won, return_per_dollar) "
                                   "VALUES (?, ?, ?, ?, 0.0)", (unit, resolved_at, brier, payout))
            economics.execute("INSERT INTO score_economics VALUES (?,?,?,?,?,?,?,?,?)",
                              (cursor.lastrowid, unit, condition, asset, position["vwap"], None, position["shares"],
                               position["vwap"] * position["shares"], f"frl_r1_rebuild_{args.mode}"))
        store.commit()
        economics.commit()
        if index % 50 == 0 or index == len(wallets):
            elapsed = time.time() - started
            logger.info("[%d/%d] rebuilt; scoring rows %d; %.1f min; ETA %.1f min", index, len(wallets),
                        totals["scoring_rows"], elapsed / 60, elapsed / index * (len(wallets) - index) / 60)
    store.executescript("CREATE INDEX IF NOT EXISTS idx_resolution_events_ts ON resolution_events(resolution_ts, resolution_id);")
    store.commit()
    store.close()
    economics.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    economics.close()
    conditions.close()
    overlay = map_overlay(args.workspace, args.v1_store, args.out, work / "rebuild_economics.sqlite",
                          work / "STRICT_CLOCK_RECONCILIATION_rebuild.json")
    summary = {"prespecification_commit": PRESPEC_COMMIT, "section": "5.1", "mode": args.mode,
               "created_utc": datetime.now(timezone.utc).isoformat(), "wallet_sources": dict(sources),
               "counts": dict(totals), "pull_window_start": PULL_START, "overlay": overlay}
    (work / "rebuild_store_build.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    logger.info("rebuild store %s", summary)
    return 0


def run_rerun(args) -> int:
    work = args.out.parent
    output = rerun(args.root, args.workspace, args.v1_store, args.v1_selection, args.store,
                   work / "rebuild_economics.sqlite", work / "STRICT_CLOCK_RECONCILIATION_rebuild.json",
                   work / "rerun", "5.1")
    output["build"] = json.loads((work / "rebuild_store_build.json").read_text(encoding="utf-8"))
    args.out.write_text(json.dumps(output, indent=1), encoding="utf-8")
    logger.info("rerun %s", {k: output[k] for k in ("daily_top_ten_jaccard", "accepted_follows", "stub", "floor")})
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    store = sub.add_parser("store")
    store.add_argument("--mode", choices=sorted(MODES), required=True)
    store.add_argument("--repull", type=Path, required=True)
    store.add_argument("--condition-db", type=Path, required=True)
    again = sub.add_parser("rerun")
    again.add_argument("--root", type=Path, required=True)
    again.add_argument("--store", type=Path, required=True)
    again.add_argument("--v1-selection", type=Path, required=True)
    for command in (store, again):
        command.add_argument("--v1-store", type=Path, required=True)
        command.add_argument("--workspace", type=Path, required=True)
        command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[logging.FileHandler(args.out.with_suffix(".log")), logging.StreamHandler(sys.stdout)])
    return {"store": run_store, "rerun": run_rerun}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
