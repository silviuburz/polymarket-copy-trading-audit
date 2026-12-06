"""Data API v1 and v2 on the same dates (FRL revision, pre-specification Section 6; A9).

Section 6.2 compares the frozen v1 records with the v2 re-pull of ``frl_r1_v2_repull.py``:

* ``keys``: trade keys (transaction hash, token, side, size, price, time) on the v1 dates
  (2026-05-23 to 2026-07-21): in both, v1 only, v2 only. Scoring fields per (wallet, condition,
  token) (``avgPrice``, size, realized PnL, outcome): in both, one only, and values that differ by
  more than 1e-6, for all positions and for positions on conditions that settled in the scoring
  window (2026-02-22 to 2026-07-21; frozen condition map).
* ``store``: writes the v2 records in the v1 artifact layout and ingests them with the published
  code (``oos_sqlite_study.ingest_wallet``), so v1 and v2 pass through the same filters. Every v2
  position state is kept as a scoring candidate; settlement comes from the condition map, as in
  the Days 61-150 pipeline. The economics companion is built by the same row matching as
  ``methods_expansion_build.build_economics``, and the three strict-clock score-row corrections
  are mapped to the v2 rows of the same (wallet, condition, token).
* ``rerun``: the published Brier case (Selection(), Execution()) on the v2 store with the
  methods-expansion engine; daily top-ten Jaccard against the v1 run; accepted follows in both, v1
  only, v2 only; stub and floor means.
* ``bands`` (exploratory, not pre-specified): sizes of the price and bought-share differences on
  the scored positions in both sources, with a check of v2's four-decimal rounding.

Outputs hold counts only; addresses stay on the VM.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import math
import sqlite3
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("frl_r1_v1_v2_compare")

PRESPEC_COMMIT = "18755d8"
V1_START, V1_END = 1779494400, 1784678399  # 2026-05-23 to 2026-07-21
SCORE_START = 1771718400  # 2026-02-22
TOLERANCE = 1e-6
FIELDS = ("avgPrice", "totalBought", "realizedPnl", "outcome")


def short_hash(*parts) -> int:
    digest = hashlib.blake2b("|".join(str(p) for p in parts).encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def trade_key(row: dict) -> int:
    return short_hash(str(row["transactionHash"]).lower(), str(row["asset"]), str(row["side"]).upper(),
                      f"{float(row['size']):.6f}", f"{float(row['price']):.6f}", int(row["timestamp"]))


def compare_trades(v1_rows, v2_rows) -> Counter:
    """Key counts on the v1 dates; a near match shares transaction, token, and time but not size or price."""
    def keyed(rows):
        strict = {}
        for row in rows:
            if V1_START <= int(row["timestamp"]) <= V1_END and str(row["side"]).upper() == "BUY":
                strict[trade_key(row)] = short_hash(str(row["transactionHash"]).lower(), str(row["asset"]),
                                                    int(row["timestamp"]))
        return strict
    s1, s2 = keyed(v1_rows), keyed(v2_rows)
    loose1, loose2 = set(s1.values()), set(s2.values())
    only1, only2 = s1.keys() - s2.keys(), s2.keys() - s1.keys()
    return Counter(v1=len(s1), v2=len(s2), both=len(s1.keys() & s2.keys()), v1_only=len(only1), v2_only=len(only2),
                   v1_only_near_match_in_v2=sum(s1[k] in loose2 for k in only1),
                   v2_only_near_match_in_v1=sum(s2[k] in loose1 for k in only2))


def position_fields(row: dict) -> dict:
    return {"avgPrice": float(row["avgPrice"]), "totalBought": float(row.get("totalBought", 0) or 0),
            "realizedPnl": float(row.get("realizedPnl", 0) or 0), "outcome": str(row.get("outcome", ""))}


def keyed_positions(rows, scored_conditions: set[str] | None = None) -> dict:
    out = {}
    for row in rows:
        condition = str(row.get("conditionId", "")).lower()
        if row.get("avgPrice") is None or (scored_conditions is not None and condition not in scored_conditions):
            continue
        out[(condition, str(row["asset"]))] = position_fields(row)
    return out


def compare_positions(v1_rows, v2_rows, scored_conditions: set[str] | None = None) -> Counter:
    p1, p2 = keyed_positions(v1_rows, scored_conditions), keyed_positions(v2_rows, scored_conditions)
    out = Counter(v1=len(p1), v2=len(p2), both=len(p1.keys() & p2.keys()), v1_only=len(p1.keys() - p2.keys()),
                  v2_only=len(p2.keys() - p1.keys()))
    for key in p1.keys() & p2.keys():
        a, b = p1[key], p2[key]
        for field in FIELDS:
            differs = a[field] != b[field] if field == "outcome" else abs(a[field] - b[field]) > TOLERANCE
            out[f"differs_{field}"] += differs
        out["all_fields_equal"] += all(
            (a[f] == b[f]) if f == "outcome" else abs(a[f] - b[f]) <= TOLERANCE for f in FIELDS)
        out["brier_inputs_equal"] += abs(a["avgPrice"] - b["avgPrice"]) <= TOLERANCE and a["outcome"] == b["outcome"]
    return out


SHARE_BANDS = ((TOLERANCE, "equal_1e-6"), (0.001, "within_0.1_pct"), (0.01, "within_1_pct"), (0.1, "within_10_pct"),
               (float("inf"), "larger"))


def difference_bands(v1_rows, v2_rows, scored_conditions: set[str] | None = None) -> Counter:
    """Exploratory (not pre-specified): size of the v1-v2 differences on positions in both sources.

    Price bands are those of the capture check; v2 reports ``avgPrice`` with four decimals, so the
    rounded and truncated v1 values are also compared. Bought shares use relative bands.
    """
    from analysis.studies.d1_rebuild.frl_r1_ranking_timing import band

    p1, p2 = keyed_positions(v1_rows, scored_conditions), keyed_positions(v2_rows, scored_conditions)
    out = Counter()
    for key in p1.keys() & p2.keys():
        a, b = p1[key]["avgPrice"], p2[key]["avgPrice"]
        out["both"] += 1
        out[f"avgPrice_{band(abs(a - b))}"] += 1
        out["avgPrice_v2_equals_v1_rounded_4dp"] += abs(b - round(a, 4)) <= 1e-9
        out["avgPrice_v2_equals_v1_truncated_4dp"] += abs(b - math.floor(a * 1e4 + 1e-9) / 1e4) <= 1e-9
        shares_a, shares_b = p1[key]["totalBought"], p2[key]["totalBought"]
        relative = abs(shares_a - shares_b) / max(abs(shares_a), abs(shares_b), 1e-12)
        out[f"totalBought_{next(label for limit, label in SHARE_BANDS if relative <= limit)}"] += 1
    return out


def v1_artifacts(store: Path) -> dict[str, Path]:
    with sqlite3.connect(f"file:{store}?mode=ro", uri=True) as connection:
        rows = connection.execute("SELECT wallet, artifact FROM source_wallets").fetchall()
    return {wallet.lower(): Path(artifact) for wallet, artifact in rows}


def stream(path: Path, prefix: str):
    import ijson

    with gzip.open(path, "rb") as handle:
        yield from ijson.items(handle, f"{prefix}.item", use_float=True)


def v2_trades(repull: Path, wallet: str, mode: str = "taker_positions", directory: str = "trades_taker"):
    path = repull / mode / directory / f"{wallet}.jsonl.gz"
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            yield json.loads(line)


def v2_positions(repull: Path, wallet: str) -> list[dict]:
    with gzip.open(repull / "taker_positions" / "positions" / f"{wallet}.json.gz", "rt", encoding="utf-8") as handle:
        return json.load(handle)["positions"]


def complete_v2_wallets(repull: Path) -> set[str]:
    return {path.stem for path in (repull / "taker_positions" / "wallets").glob("*.json")}


def scored_condition_set(condition_db: Path, condition_ids: set[str]) -> set[str]:
    from analysis.studies.d1_rebuild.oos_sqlite_study import load_condition_records
    from analysis.studies.d1_rebuild.simulator_v2 import _condition_resolution_ts

    with sqlite3.connect(f"file:{condition_db}?mode=ro", uri=True) as connection:
        records = load_condition_records(connection, condition_ids)
    out = set()
    for condition, record in records.items():
        ts = _condition_resolution_ts(record)
        if ts is not None and SCORE_START <= ts <= V1_END:
            out.add(condition)
    return out


def run_keys(args) -> int:
    artifacts = v1_artifacts(args.v1_store)
    done = complete_v2_wallets(args.repull)
    wallets = sorted(set(artifacts) & done)
    logger.info("pre-specification %s, Section 6.2; v1 wallets %d; v2 complete %d; compared %d", PRESPEC_COMMIT,
                len(artifacts), len(done), len(wallets))
    trades, positions, scored = Counter(), Counter(), Counter()
    per_wallet = []
    started = time.time()
    for index, wallet in enumerate(wallets, 1):
        t = compare_trades(stream(artifacts[wallet], "trades"), v2_trades(args.repull, wallet))
        v1_pos = list(stream(artifacts[wallet], "closed_positions"))
        v2_pos = v2_positions(args.repull, wallet)
        conditions = {str(r.get("conditionId", "")).lower() for r in v1_pos + v2_pos if r.get("conditionId")}
        scored_set = scored_condition_set(args.condition_db, conditions)
        p = compare_positions(v1_pos, v2_pos)
        s = compare_positions(v1_pos, v2_pos, scored_set)
        for row in v2_pos:
            if str(row.get("conditionId", "")).lower() in scored_set:
                s[f"v2_status_{row.get('status')}"] += 1
        trades.update(t)
        positions.update(p)
        scored.update(s)
        per_wallet.append({"index": index, "trades": dict(t), "scored_positions": dict(s)})
        if index % 25 == 0 or index == len(wallets):
            elapsed = time.time() - started
            logger.info("[%d/%d] trades %s; scored positions both %d v1-only %d v2-only %d; %.1f min; ETA %.1f min",
                        index, len(wallets), {k: trades[k] for k in ("both", "v1_only", "v2_only")}, scored["both"],
                        scored["v1_only"], scored["v2_only"], elapsed / 60, elapsed / index * (len(wallets) - index) / 60)
    output = {"prespecification_commit": PRESPEC_COMMIT, "section": "6.2",
              "created_utc": datetime.now(timezone.utc).isoformat(),
              "v1_wallets": len(artifacts), "v2_complete_wallets": len(done), "compared_wallets": len(wallets),
              "v1_wallets_without_v2": len(set(artifacts) - done),
              "trade_keys_on_v1_dates": dict(trades), "positions_all": dict(positions),
              "positions_on_conditions_settled_in_scoring_window": dict(scored), "per_wallet": per_wallet}
    args.out.write_text(json.dumps(output, indent=1), encoding="utf-8")
    logger.info("trades %s", dict(trades))
    logger.info("scored positions %s", dict(scored))
    logger.info("wrote %s", args.out)
    return 0


def only_position_profile(rows: list[dict], payout_of) -> Counter:
    """Exploratory: on-chain payout, v2 status, average price, and Brier term of a set of positions."""
    out = Counter()
    for row in rows:
        payout = payout_of(row)
        price = float(row["avgPrice"])
        out["n"] += 1
        out["won" if payout == 1 else "lost" if payout == 0 else "payout_unknown_or_split"] += 1
        out[f"status_{row.get('status') or 'none'}"] += 1
        out["sum_avgPrice"] += price
        if payout in (0, 1):
            out["sum_brier"] += (price - payout) ** 2
    return out


def run_bands(args) -> int:
    """Exploratory (not pre-specified): ``difference_bands`` and one-source position profiles.

    Totals are split by the v1 ``complete`` flag; the published policy uses complete wallets only.
    """
    from analysis.studies.d1_rebuild.oos_sqlite_study import load_condition_records
    from analysis.studies.d1_rebuild.simulator_v2 import _condition_outcome

    artifacts = v1_artifacts(args.v1_store)
    with sqlite3.connect(f"file:{args.v1_store}?mode=ro", uri=True) as v1:
        complete = {wallet.lower(): bool(flag) for wallet, flag in v1.execute("SELECT wallet, complete FROM source_wallets")}
    wallets = sorted(set(artifacts) & complete_v2_wallets(args.repull))
    condition_db = sqlite3.connect(f"file:{args.condition_db}?mode=ro", uri=True)
    groups = {name: {"wallets": 0, "bands": Counter(), "v1_only": Counter(), "v2_only": Counter(), "both_v2_rows": Counter()}
              for name in ("complete", "incomplete")}
    started = time.time()
    for index, wallet in enumerate(wallets, 1):
        group = groups["complete" if complete.get(wallet) else "incomplete"]
        group["wallets"] += 1
        v1_pos = list(stream(artifacts[wallet], "closed_positions"))
        v2_pos = v2_positions(args.repull, wallet)
        conditions = {str(r.get("conditionId", "")).lower() for r in v1_pos + v2_pos if r.get("conditionId")}
        scored = scored_condition_set(args.condition_db, conditions)
        group["bands"].update(difference_bands(v1_pos, v2_pos, scored))
        keyed = lambda rows: {(str(r.get("conditionId", "")).lower(), str(r["asset"])): r for r in rows
                              if r.get("avgPrice") is not None and str(r.get("conditionId", "")).lower() in scored}
        k1, k2 = keyed(v1_pos), keyed(v2_pos)
        refs = load_condition_records(condition_db, {condition for condition, _ in k1.keys() | k2.keys()})
        payout_of = lambda r: (_condition_outcome(refs[str(r["conditionId"]).lower()], str(r.get("outcome", "")),
                                                  r.get("outcomeIndex"))
                               if str(r["conditionId"]).lower() in refs else None)
        group["v1_only"].update(only_position_profile([k1[k] for k in k1.keys() - k2.keys()], payout_of))
        group["v2_only"].update(only_position_profile([k2[k] for k in k2.keys() - k1.keys()], payout_of))
        group["both_v2_rows"].update(only_position_profile([k2[k] for k in k1.keys() & k2.keys()], payout_of))
        if index % 100 == 0 or index == len(wallets):
            elapsed = time.time() - started
            logger.info("[%d/%d] bands; %.1f min; ETA %.1f min", index, len(wallets), elapsed / 60,
                        elapsed / index * (len(wallets) - index) / 60)
    condition_db.close()
    output = {"exploratory": True, "prespecification_commit": PRESPEC_COMMIT, "section": "6.2",
              "created_utc": datetime.now(timezone.utc).isoformat(), "compared_wallets": len(wallets),
              "groups": {name: {"wallets": g["wallets"],
                                **{part: dict(sorted(g[part].items())) for part in ("bands", "v1_only", "v2_only",
                                                                                    "both_v2_rows")}}
                         for name, g in groups.items()}}
    args.out.write_text(json.dumps(output, indent=1), encoding="utf-8")
    logger.info("wrote %s", args.out)
    return 0


def v1_layout_trade(row: dict) -> dict:
    return {"conditionId": row["conditionId"], "asset": row["asset"], "timestamp": row["timestamp"],
            "price": row["price"], "size": row["size"], "outcome": row.get("outcome", ""),
            "outcomeIndex": row.get("outcomeIndex"), "side": row["side"], "transactionHash": row["transactionHash"]}


def v1_layout_position(row: dict) -> dict:
    # realizedPnl takes v2 totalPnl, as in the Days 61-150 pipeline; it affects win rate and ROI, not Brier.
    return {"conditionId": row["conditionId"], "asset": row["asset"], "avgPrice": row["avgPrice"],
            "totalBought": row["totalBought"], "realizedPnl": row["totalPnl"], "outcome": row.get("outcome", ""),
            "outcomeIndex": row.get("outcomeIndex"), "status": row.get("status")}


def run_store(args) -> int:
    from analysis.studies.d1_rebuild.methods_expansion_build import economics_db, match_key
    from analysis.studies.d1_rebuild.oos_sqlite_study import (
        ingest_wallet, load_condition_records, open_event_db, set_metadata,
    )
    from analysis.studies.d1_rebuild.simulator_v2 import _condition_outcome, _condition_resolution_ts

    artifacts = v1_artifacts(args.v1_store)
    done = complete_v2_wallets(args.repull)
    with sqlite3.connect(f"file:{args.v1_store}?mode=ro", uri=True) as v1:
        complete = dict(v1.execute("SELECT lower(wallet), complete FROM source_wallets"))
    out_dir = args.out.parent
    layout = out_dir / "v2_in_v1_layout"
    layout.mkdir(parents=True, exist_ok=True)
    event_db = open_event_db(args.out)
    for key, value in (("start_ts", V1_START), ("end_ts", V1_END), ("score_since_ts", SCORE_START),
                       ("source", "Data API v2 re-pull (frl_r1_v2_repull.py, taker_positions)"),
                       ("prespecification_commit", PRESPEC_COMMIT)):
        set_metadata(event_db, key, str(value))
    event_db.commit()
    existing = {row[0] for row in event_db.execute("SELECT wallet FROM source_wallets")}
    condition_db = sqlite3.connect(f"file:{args.condition_db}?mode=ro", uri=True)
    economics = economics_db(out_dir / "v2_economics.sqlite")
    started = time.time()
    wallets = sorted(artifacts)
    for index, wallet in enumerate(wallets, 1):
        if wallet in existing:
            continue
        path = layout / f"{wallet}.json.gz"
        trades = [v1_layout_trade(r) for r in v2_trades(args.repull, wallet)] if wallet in done else []
        positions = [v1_layout_position(r) for r in v2_positions(args.repull, wallet)] if wallet in done else []
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            json.dump({"trades": trades, "closed_positions": positions}, handle, separators=(",", ":"))
        row = {"wallet": wallet, "artifact": str(path), "complete": bool(complete.get(wallet)) and wallet in done,
               "n_trades": len(trades), "n_closed_positions": len(positions)}
        ingest_wallet(event_db, condition_db, row, SCORE_START, V1_START, V1_END)
        unit = event_db.execute("SELECT wallet_id FROM source_wallets WHERE wallet=?", (wallet,)).fetchone()[0]
        expected = defaultdict(list)
        for identity, ts, brier, won, roi in event_db.execute(
                "SELECT resolution_id,resolution_ts,brier,won,return_per_dollar FROM resolution_events WHERE wallet_id=? "
                "ORDER BY resolution_id", (unit,)):
            expected[match_key(ts, brier, won, roi)].append(identity)
        refs = load_condition_records(condition_db, {str(p["conditionId"]).lower() for p in positions})
        inserts = []
        for position in positions:
            condition = str(position["conditionId"]).lower()
            ref = refs.get(condition)
            resolved_at = _condition_resolution_ts(ref) if ref else None
            if resolved_at is None:
                continue
            payout = _condition_outcome(ref, str(position.get("outcome", "")), position.get("outcomeIndex"))
            if payout is None:
                continue
            average, pnl, shares = float(position["avgPrice"]), float(position["realizedPnl"]), float(position["totalBought"])
            won = 1.0 if pnl > 0 else 0.0 if pnl < 0 else payout
            key = match_key(resolved_at, (average - payout) ** 2, won, pnl / shares if shares > 0 else 0.0)
            if expected.get(key):
                inserts.append((expected[key].pop(0), unit, condition, str(position["asset"]), average, pnl, shares,
                                average * shares if average > 0 and shares > 0 else None, "v2_repull_frl_r1"))
        if sum(map(len, expected.values())):
            raise ValueError(f"economics join leaves {sum(map(len, expected.values()))} v2 scoring rows unmatched")
        economics.executemany("INSERT INTO score_economics VALUES (?,?,?,?,?,?,?,?,?)", inserts)
        economics.commit()
        path.unlink()
        if index % 50 == 0 or index == len(wallets):
            elapsed = time.time() - started
            logger.info("[%d/%d] ingested; %.1f min; ETA %.1f min", index, len(wallets), elapsed / 60,
                        elapsed / index * (len(wallets) - index) / 60)
    event_db.executescript("""
        CREATE INDEX IF NOT EXISTS idx_trade_events_ts ON trade_events(ts, event_id);
        CREATE INDEX IF NOT EXISTS idx_resolution_events_ts ON resolution_events(resolution_ts, resolution_id);""")
    event_db.commit()
    counts = dict(zip(("wallets", "complete", "trade_events", "resolution_events"), event_db.execute(
        "SELECT (SELECT COUNT(*) FROM source_wallets),(SELECT SUM(complete) FROM source_wallets),"
        "(SELECT COUNT(*) FROM trade_events),(SELECT COUNT(*) FROM resolution_events)").fetchone()))
    event_db.close()
    economics.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    economics.close()
    condition_db.close()
    overlay = map_overlay(args.workspace, args.v1_store, args.out, out_dir / "v2_economics.sqlite",
                          out_dir / "STRICT_CLOCK_RECONCILIATION_v2.json")
    (out_dir / "v2_store_build.json").write_text(json.dumps({"counts": counts, "overlay": overlay}, indent=1),
                                                 encoding="utf-8")
    logger.info("v2 store %s; overlay %s", counts, overlay)
    return 0


def map_overlay(workspace: Path, v1_store_path: Path, store_path: Path, economics_path: Path, out_path: Path) -> dict:
    """Copy the strict-clock overlay; map its prospective score rows to the new rows of the same position."""
    overlay = json.loads((workspace / "STRICT_CLOCK_RECONCILIATION.json").read_text(encoding="utf-8"))
    v1_econ = sqlite3.connect(f"file:{workspace / 'derived/prospective_economics.sqlite'}?mode=ro", uri=True)
    new_econ = sqlite3.connect(f"file:{economics_path}?mode=ro", uri=True)
    v1_store = sqlite3.connect(f"file:{v1_store_path}?mode=ro", uri=True)
    store = sqlite3.connect(f"file:{store_path}?mode=ro", uri=True)
    mapped, unmatched = [], 0
    v1_rows = overlay["score_rows"]["prospective"]
    for row in v1_rows:
        found = v1_econ.execute("SELECT wallet_id, condition_id, asset FROM score_economics WHERE resolution_id=?",
                                (row["resolution_id"],)).fetchone()
        if found is None:
            unmatched += 1
            continue
        wallet = v1_store.execute("SELECT lower(wallet) FROM source_wallets WHERE wallet_id=?", (found[0],)).fetchone()[0]
        unit = store.execute("SELECT wallet_id FROM source_wallets WHERE wallet=?", (wallet,)).fetchone()
        candidates = [] if unit is None else [r[0] for r in new_econ.execute(
            "SELECT resolution_id FROM score_economics WHERE wallet_id=? AND condition_id=? AND asset=?",
            (unit[0], found[1], found[2]))]
        candidates = [rid for rid in candidates if store.execute(
            "SELECT resolution_ts FROM resolution_events WHERE resolution_id=?", (rid,)).fetchone()[0] == row["original_ts"]]
        if not candidates:
            unmatched += 1
        for rid in candidates:
            mapped.append({**row, "resolution_id": rid, "unit": unit[0]})
    overlay["score_rows"] = {"historical": [], "prospective": mapped}
    overlay["frl_r1_note"] = "prospective score rows mapped from v1 to new resolution ids by (wallet, condition, token)"
    out_path.write_text(json.dumps(overlay, indent=1), encoding="utf-8")
    return {"v1_rows": len(v1_rows), "mapped": len(mapped), "unmatched": unmatched, "path": out_path.name}


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a | b else 1.0


def rerun(root: Path, workspace: Path, v1_store: Path, v1_selection_path: Path, store: Path, economics: Path,
          overlay: Path, work_dir: Path, section: str) -> dict:
    """Published Brier case on a new source store; top-ten Jaccard and accepted follows against v1."""
    from analysis.clients.price_history_v2 import ExpansionPriceClient
    from analysis.studies.d1_rebuild.follow_cap_binding_audit import event_key, load_trades
    from analysis.studies.d1_rebuild.leader_price_floor_audit import apply_floor
    from analysis.studies.d1_rebuild.methods_expansion_evidence import candidate_records
    from analysis.studies.d1_rebuild.methods_expansion_runner import CLOB_MINIMUM_INTERVAL, frozen_quotes, run_case
    from analysis.studies.d1_rebuild.methods_expansion_simulator import Context, Execution, Selection, return_summary

    context = Context(store, economics, work_dir / "context", "prospective60", clock_overlay=overlay,
                      entity_exclusions=workspace / "ENTITY_EXCLUSIONS.json")
    frozen, _ = frozen_quotes(root, "prospective60")
    expansion_root = work_dir / "expansion_quote_root"
    link = expansion_root / "analysis" / "data" / "price_history"
    if not link.exists():
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(workspace / "new_quote_cache" / "prospective60" / "price_history", target_is_directory=True)
    client = ExpansionPriceClient(work_dir / "quote_cache", [
        root / "artifacts/rsos-investigations-20261025/supplemental_cache",
        root / "artifacts/cleanroom-validation-methods-v2-definitive", root, expansion_root,
    ], live=True)
    client.rate_limit_seconds = CLOB_MINIMUM_INTERVAL
    evidence_dir = work_dir / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    try:
        result = run_case(context, Selection(), Execution(), client, evidence_dir, frozen)
        _, new_selection = context.select(Selection())
    finally:
        client.close()
        context.db.close()
    accepted = [row for row in candidate_records(evidence_dir / result["evidence_file"])
                if row["first_exit"] == "accepted" and row["source"] == "history"]
    wallets = context.wallets
    new_keys = {(row["action_ts"], wallets[row["unit"]].lower(), row["conditionId"], row["label"]) for row in accepted}
    v1_rows = [row for row in load_trades(root / "analysis/metrics_v2/oos_condition_map_sqlite_60d/complete_wallets_ledger.json.gz")
               if row["price_source"] == "oracle_history"]
    v1_keys = {event_key(row) for row in v1_rows}
    with gzip.open(v1_selection_path, "rt", encoding="utf-8") as handle:
        v1_selection = json.load(handle)
    with sqlite3.connect(f"file:{v1_store}?mode=ro", uri=True) as v1:
        v1_wallets = {unit: wallet.lower() for unit, wallet in v1.execute("SELECT wallet_id, wallet FROM source_wallets")}
    by_day = lambda selection, names: {day: {names[s["unit"]].lower() for s in selection["slots"] if s["day"] == day}
                                       for day in selection["days"]}
    top1, top2 = by_day(v1_selection, v1_wallets), by_day(new_selection, wallets)
    days = sorted(set(top1) & set(top2))
    scores = [jaccard(top1[d], top2[d]) for d in days]
    priced, _ = apply_floor(accepted, "leader_fill_floor", 0.01)
    floor = return_summary(priced)
    return {
        "prespecification_commit": PRESPEC_COMMIT, "section": section, "created_utc": datetime.now(timezone.utc).isoformat(),
        "case_id": result["case_id"], "first_exit": result["first_exit"],
        "daily_top_ten_jaccard": {"days": len(days), "mean": statistics.fmean(scores), "minimum": min(scores),
                                  "days_identical": sum(s == 1.0 for s in scores)},
        "distinct_selected_wallets": {"v1": len(set().union(*top1.values())), "new": len(set().union(*top2.values()))},
        "accepted_follows": {"v1": len(v1_keys), "new": len(new_keys), "both": len(v1_keys & new_keys),
                             "v1_only": len(v1_keys - new_keys), "new_only": len(new_keys - v1_keys)},
        "stub": {k: result["full_support"][k] for k in ("n", "leaders", "mean_pct", "ci95", "effective_hhi")},
        "stub_equal_leader_pct": result["full_support"]["equal_leader"]["mean_pct"],
        "floor": {k: v for k, v in floor.items() if k in ("n", "leaders", "mean_pct", "ci95")},
        "floor_equal_leader_pct": floor["equal_leader"]["mean_pct"],
    }


def run_rerun(args) -> int:
    out_dir = args.out.parent
    output = rerun(args.root, args.workspace, args.v1_store, args.v1_selection, args.v2_store,
                   out_dir / "v2_economics.sqlite", out_dir / "STRICT_CLOCK_RECONCILIATION_v2.json",
                   out_dir / "rerun_v2", "6.2")
    args.out.write_text(json.dumps(output, indent=1), encoding="utf-8")
    logger.info("rerun %s", {k: output[k] for k in ("daily_top_ten_jaccard", "accepted_follows", "stub", "floor")})
    return 0


def leader_overlap(published: list[str], accepted: list[str]) -> dict:
    """Exploratory: how much of a rerun's accepted follows comes from the two published top leaders."""
    counts, new = Counter(published), Counter(accepted)
    top_two = {wallet for wallet, _ in counts.most_common(2)}
    return {"accepted": len(accepted), "top_two_published_trades": sum(counts[w] for w in top_two),
            "top_two_accepted": sum(new[w] for w in top_two), "top_two_selected": sum(1 for w in top_two if new[w]),
            "leaders": len(new), "leaders_also_published": sum(1 for w in new if w in counts)}


def run_leaders(args) -> int:
    """Exploratory (not pre-specified): ``leader_overlap`` for finished reruns; counts only."""
    from analysis.studies.d1_rebuild.follow_cap_binding_audit import load_trades
    from analysis.studies.d1_rebuild.methods_expansion_evidence import candidate_records

    ledger = args.root / "analysis/metrics_v2/oos_condition_map_sqlite_60d/complete_wallets_ledger.json.gz"
    published = [str(r["leader_wallet"]).lower() for r in load_trades(ledger) if r["price_source"] == "oracle_history"]
    runs = {}
    for name, run_dir, store in args.run:
        with sqlite3.connect(f"file:{store}?mode=ro", uri=True) as connection:
            wallets = {unit: wallet.lower() for unit, wallet in connection.execute("SELECT wallet_id, wallet FROM source_wallets")}
        accepted = [wallets[row["unit"]] for path in sorted(Path(run_dir, "evidence").glob("*.json.gz"))
                    for row in candidate_records(path) if row["first_exit"] == "accepted" and row["source"] == "history"]
        runs[name] = leader_overlap(published, accepted)
    output = {"exploratory": True, "prespecification_commit": PRESPEC_COMMIT,
              "created_utc": datetime.now(timezone.utc).isoformat(),
              "published": {"trades": len(published), "leaders": len(set(published))}, "runs": runs}
    args.out.write_text(json.dumps(output, indent=1), encoding="utf-8")
    logger.info("leaders %s; wrote %s", runs, args.out)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("keys", "store", "rerun", "bands"):
        command = sub.add_parser(name)
        command.add_argument("--v1-store", type=Path, required=True)
        command.add_argument("--out", type=Path, required=True)
        if name in ("keys", "store", "bands"):
            command.add_argument("--repull", type=Path, required=True)
            command.add_argument("--condition-db", type=Path, required=True)
        if name in ("store", "rerun"):
            command.add_argument("--workspace", type=Path, required=True)
        if name == "rerun":
            command.add_argument("--root", type=Path, required=True)
            command.add_argument("--v2-store", type=Path, required=True)
            command.add_argument("--v1-selection", type=Path, required=True,
                                 help="selection_<id>.json.gz of the v1 baseline (prospective60 context)")
    leaders = sub.add_parser("leaders", help="exploratory: accepted follows of the two published top leaders")
    leaders.add_argument("--root", type=Path, required=True)
    leaders.add_argument("--run", nargs=3, action="append", required=True, metavar=("NAME", "RUN_DIR", "STORE"))
    leaders.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[logging.FileHandler(args.out.with_suffix(".log")), logging.StreamHandler(sys.stdout)])
    return {"keys": run_keys, "store": run_store, "rerun": run_rerun, "bands": run_bands,
            "leaders": run_leaders}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
