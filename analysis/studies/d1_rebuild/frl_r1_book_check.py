"""Pre-specified order-book check for the FRL revision (pre-specification Sections 2.4-2.8).

Reads the PMXT v2 rows that ``frl_r1_book_extract.py`` kept for the 1,470 Days 1-60 trades,
rebuilds the book at each target time under rules R1-R4, prices a $100 buy against the asks,
and writes one record per trade with a result per (rule, target time). ``summarize`` computes
the Section 2.8 outputs with the Table 3 estimator (``return_summary``); it needs scipy, so it
runs in the main repository environment, not on the extraction VM. Subcommand:
``python -m analysis.studies.d1_rebuild.frl_r1_book_check summarize --records R --out S``, with
``--first F --consistency-out C`` for the amendment A7 check of a second extraction.

Pre-specification: docs/research/paper_copy_trading/FRL_R1_PRESPECIFICATION_2026-12-02.md
(frozen at commit 18755d8).

Implementation note (reported as a deviation): rows were extracted by market, so a token that
appears under another market cannot be seen. A trade is an "identity conflict" when its market
has rows for two other asset ids and none for its token; with fewer other ids it is "not captured".
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from analysis.studies.d1_rebuild.frl_r1_book_extract import (
    EVIDENCE_SHA256, LEDGER_SHA256, PRESPEC_COMMIT, hour_key, hours_for_follow, require_hash)
from analysis.studies.d1_rebuild.l2_entry_book_audit import load_follows

logger = logging.getLogger("frl_r1_book_check")

STAKE = 100.0
PREMIUM = 0.01
# rule: (apply later price_change level updates, maximum snapshot age in seconds)
RULES = {"R1": (True, 1800), "R2": (False, 60), "R3": (False, 300), "R4": (True, 300)}
# Amendment A7 (sensitivities, run on the 6-hour-lookback extraction).
EXTRA_RULES = {"R5": (True, 7200), "R6": (True, 21600)}
ALL_RULES = {**RULES, **EXTRA_RULES}
TARGETS = {"t_p": "observation_ts", "t_plus_delta": "entry_ts"}
DEGRADED = ((date(2026, 6, 11), date(2026, 6, 28)), (date(2026, 7, 8), date(2026, 7, 14)))
HOLD_BANDS = ((3600, "0-1h"), (6 * 3600, "1-6h"), (24 * 3600, "6-24h"), (float("inf"), "24h+"))
STATUS_ORDER = ("missing_hour", "not_captured", "identity_conflict", "stale", "empty_ask_side", "thin", "usable")


def parse_levels(text: str | None) -> dict[float, float]:
    """JSON [[price, size], ...] -> {price: size}; keeps 0 < price < 1 and size > 0."""
    levels = {}
    for price, size in json.loads(text or "[]"):
        p, s = round(float(price), 6), float(size)
        if 0 < p < 1 and s > 0:
            levels[p] = s
    return levels


def rebuild_book(snapshot: dict, updates: list[dict], apply_updates: bool,
                 ask_side: str = "SELL") -> tuple[dict, dict, int]:
    """Start from the snapshot; each update sets one level to its new size (0 removes it)."""
    bids, asks = parse_levels(snapshot["bids"]), parse_levels(snapshot["asks"])
    applied = 0
    if apply_updates:
        bid_side = "BUY" if ask_side == "SELL" else "SELL"
        for row in updates:
            book = asks if row["side"] == ask_side else bids if row["side"] == bid_side else None
            price = round(float(row["price"]), 6)
            if book is None or not 0 < price < 1:
                continue
            size = float(row["size"])
            if size > 0:
                book[price] = size
            else:
                book.pop(price, None)
            applied += 1
    return bids, asks, applied


def buy_100(asks: dict[float, float], stake: float = STAKE) -> dict:
    """Spend the stake on the asks from the lowest price; 'thin' if the asks hold less."""
    levels = sorted(asks.items())
    if not levels:
        return {"fill": "empty"}
    remaining, shares = stake, 0.0
    for price, size in levels:
        cost = price * size
        if cost >= remaining:
            shares += remaining / price
            remaining = 0.0
            break
        shares += size
        remaining -= cost
    result = {"best_ask": levels[0][0], "ask_notional": sum(p * s for p, s in levels)}
    if remaining > 1e-9:
        return {"fill": "thin", **result}
    return {"fill": "ok", "p_book": stake / shares, **result}


def notional_at_or_below(asks: dict[float, float], limit: float) -> float:
    return sum(p * s for p, s in asks.items() if p <= limit + 1e-12)


def book_at(token_rows: list[dict], tau_ms: int, apply_updates: bool, max_age_s: float,
            ask_side: str = "SELL") -> dict:
    """Latest snapshot at or before tau (same millisecond counts), then later updates up to tau.

    ``token_rows`` are one token's rows ordered by (receive time, file, file row number).
    """
    snap_index = None
    for index, row in enumerate(token_rows):
        if row["t_ms"] > tau_ms:
            break
        if row["event_type"] == "book":
            snap_index = index
    if snap_index is None:
        return {"status": "stale", "snapshot_age_s": None}
    snapshot = token_rows[snap_index]
    age = (tau_ms - snapshot["t_ms"]) / 1000
    if age > max_age_s:
        return {"status": "stale", "snapshot_age_s": age}
    updates = [row for row in token_rows[snap_index + 1:]
               if row["event_type"] == "price_change" and snapshot["t_ms"] < row["t_ms"] <= tau_ms]
    bids, asks, applied = rebuild_book(snapshot, updates, apply_updates, ask_side)
    return {"status": "book", "snapshot_age_s": age, "updates_applied": applied, "bids": bids, "asks": asks}


def returns(payout: float, price: float) -> float:
    return 100 * (payout / price - 1)


def holding_band(seconds: float) -> str:
    return next(label for limit, label in HOLD_BANDS if seconds < limit)


def period(ts: int) -> str:
    day = datetime.fromtimestamp(ts, timezone.utc).date()
    return "degraded" if any(lo <= day <= hi for lo, hi in DEGRADED) else "other"


def assess(follow: dict, rows_by_asset: dict[str, list[dict]], hours_ok: set[str],
           apply_updates: bool, max_age_s: float, tau_ts: int) -> dict:
    """Status and prices for one trade, rule, and target time (status order of Section 2.7)."""
    if hour_key(tau_ts) not in hours_ok:
        return {"status": "missing_hour"}
    token_rows = rows_by_asset.get(follow["token"], [])
    if not token_rows:
        others = set(rows_by_asset) - {follow["token"]}
        return {"status": "identity_conflict" if len(others) >= 2 else "not_captured"}
    book = book_at(token_rows, tau_ts * 1000, apply_updates, max_age_s)
    if book["status"] == "stale":
        return {"status": "stale", "snapshot_age_s": book["snapshot_age_s"]}
    fill = buy_100(book["asks"])
    stub = follow["mid"] + PREMIUM
    floor = max(stub, follow["leader_price"])
    result = {"snapshot_age_s": book["snapshot_age_s"], "updates_applied": book["updates_applied"]}
    if fill["fill"] == "empty":
        return {"status": "empty_ask_side", **result}
    result.update(best_ask=fill["best_ask"], ask_notional=fill["ask_notional"],
                  notional_le_stub=notional_at_or_below(book["asks"], stub),
                  notional_le_leader=notional_at_or_below(book["asks"], follow["leader_price"]))
    if fill["fill"] == "thin":
        return {"status": "thin", **result}
    return {"status": "usable", **result, "p_book": fill["p_book"],
            "book_return_pct": returns(follow["payout"], fill["p_book"]),
            "stub_return_pct": returns(follow["payout"], stub),
            "floor_return_pct": returns(follow["payout"], floor)}


def load_market_rows(con, files: list[str], market: str) -> dict[str, list[dict]]:
    query = f"""
        SELECT asset_id, event_type, epoch_ms(timestamp_received) AS t_ms, filename, file_row_number,
               bids, asks, price, size, side
        FROM read_parquet({files!r}, filename = true)
        WHERE market_id = ?
        ORDER BY t_ms, filename, file_row_number"""
    by_asset: dict[str, list[dict]] = defaultdict(list)
    columns = ("asset_id", "event_type", "t_ms", "filename", "file_row_number", "bids", "asks", "price", "size", "side")
    for values in con.execute(query, [market]).fetchall():
        row = dict(zip(columns, values))
        by_asset[str(row["asset_id"])].append(row)
    return by_asset


def run(args) -> int:
    import duckdb

    require_hash(args.ledger, LEDGER_SHA256)
    require_hash(args.evidence, EVIDENCE_SHA256)
    follows = load_follows(args.ledger, args.evidence)
    counts = Counter(f["leader_wallet"] for f in follows)
    top_two = {wallet for wallet, _ in counts.most_common(2)}
    manifest = [json.loads(line) for line in (args.extract_dir / "manifest.jsonl").read_text(encoding="utf-8").splitlines()]
    latest = {record["hour"]: record for record in manifest}
    hours_ok = {hour for hour, record in latest.items() if record["status"] == "ok"}
    logger.info("pre-specification %s; trades %d; manifest hours %d (ok %d); top-two follows %s",
                PRESPEC_COMMIT, len(follows), len(latest), len(hours_ok), sorted(counts[w] for w in top_two))
    con = duckdb.connect()
    rules = {name: ALL_RULES[name] for name in args.rules.split(",")}
    lookback_s = args.lookback_minutes * 60
    logger.info("rules %s; lookback %d min", sorted(rules), args.lookback_minutes)
    records, started = [], time.time()
    for index, follow in enumerate(follows, 1):
        hours = hours_for_follow(follow["entry_ts"], follow["observation_ts"], lookback_s)
        files = [str(args.extract_dir / "rows" / f"{h}.parquet") for h in hours if h in hours_ok]
        rows_by_asset = load_market_rows(con, files, follow["conditionId"]) if files else {}
        record = {
            "leader_wallet": follow["leader_wallet"], "conditionId": follow["conditionId"],
            "outcome_side": follow["outcome_side"], "trade_ts": follow["trade_ts"], "token": follow["token"],
            "group": "G1" if follow["leader_wallet"] in top_two else "G2",
            "period": period(follow["observation_ts"]),
            "holding_band": holding_band(follow["resolution_ts"] - follow["observation_ts"]),
            "mid": follow["mid"], "leader_price": follow["leader_price"], "payout": follow["payout"],
            "ledger_stub_return_pct": follow["stub_return_pct"], "ledger_floor_return_pct": follow["floor_return_pct"],
            "results": {},
        }
        for rule, (apply_updates, max_age_s) in rules.items():
            for target, field in TARGETS.items():
                record["results"][f"{rule}@{target}"] = assess(
                    follow, rows_by_asset, hours_ok, apply_updates, max_age_s, follow[field])
        records.append(record)
        if index % 100 == 0 or index == len(follows):
            primary = Counter(r["results"]["R1@t_p"]["status"] for r in records)
            logger.info("[%d/%d] %.1f min; R1@t_p status so far %s", index, len(follows),
                        (time.time() - started) / 60, dict(primary))
    output = {"prespecification_commit": PRESPEC_COMMIT, "created_utc": datetime.now(timezone.utc).isoformat(),
              "inputs": {"ledger_sha256": LEDGER_SHA256, "evidence_sha256": EVIDENCE_SHA256},
              "manifest_hours": len(latest), "manifest_hours_ok": len(hours_ok), "rules": rules,
              "lookback_minutes": args.lookback_minutes, "records": records}
    with gzip.open(args.out, "wt", encoding="utf-8") as handle:
        json.dump(output, handle, sort_keys=True)
    logger.info("wrote %s", args.out)
    return 0


def summarize(document: dict) -> dict:
    """Section 2.8 outputs from the per-trade records (needs scipy for return_summary)."""
    from analysis.studies.d1_rebuild.methods_expansion_simulator import return_summary

    records = document["records"]
    out = {}
    for variant in sorted(records[0]["results"]):
        status = {"all": Counter(), "G1": Counter(), "G2": Counter()}
        by_period, by_band = defaultdict(Counter), defaultdict(Counter)
        usable = []
        for record in records:
            result = record["results"][variant]
            for key in ("all", record["group"]):
                status[key][result["status"]] += 1
            by_period[record["period"]][result["status"]] += 1
            by_band[record["holding_band"]][result["status"]] += 1
            if result["status"] == "usable":
                usable.append((record, result))
        summary = {"status": {k: {s: v[s] for s in STATUS_ORDER} for k, v in status.items()},
                   "status_by_period": {k: {s: v[s] for s in STATUS_ORDER} for k, v in by_period.items()},
                   "status_by_holding_band": {k: {s: v[s] for s in STATUS_ORDER} for k, v in by_band.items()}}
        for group in ("all", "G1", "G2"):
            chosen = [(rec, res) for rec, res in usable if group == "all" or rec["group"] == group]
            if not chosen:
                summary[f"usable_{group}"] = {"n": 0}
                continue
            stub = [rec["mid"] + PREMIUM for rec, _ in chosen]
            rows = [{"unit": rec["leader_wallet"], "stub": res["stub_return_pct"], "floor": res["floor_return_pct"],
                     "book": res["book_return_pct"],
                     "book_minus_stub": res["book_return_pct"] - res["stub_return_pct"],
                     "book_minus_floor": res["book_return_pct"] - res["floor_return_pct"]} for rec, res in chosen]
            summary[f"usable_{group}"] = {
                "n": len(chosen),
                "share_p_book_le_stub": statistics.fmean(res["p_book"] <= s + 1e-12 for (_, res), s in zip(chosen, stub)),
                # Books whose asks at or below m + c alone fill the whole stake.
                "share_full_100_le_stub": statistics.fmean(res["notional_le_stub"] >= STAKE - 1e-9 for _, res in chosen),
                "share_best_ask_le_stub": statistics.fmean(res["best_ask"] <= s + 1e-12 for (_, res), s in zip(chosen, stub)),
                "share_p_book_le_leader": statistics.fmean(res["p_book"] <= rec["leader_price"] + 1e-12 for rec, res in chosen),
                "median_p_book_minus_stub_cents": statistics.median(100 * (res["p_book"] - s) for (_, res), s in zip(chosen, stub)),
                **{f"returns_{field}": return_summary(rows, field)
                   for field in ("stub", "floor", "book", "book_minus_stub", "book_minus_floor")},
            }
        out[variant] = summary
    return out


def consistency(first: list[dict], second: list[dict], variants: list[str]) -> dict:
    """Amendment A7 check: R1-R4 book outcomes on the wider extraction equal the first run's.

    Book outcomes (empty, thin, usable, with prices) must be identical; a coverage label may move
    from "not_captured" to "stale" only. Every move is counted.
    """
    key = lambda r: (r["leader_wallet"], r["conditionId"], r["outcome_side"], r["trade_ts"])
    later = {key(r): r for r in second}
    outcome = ("empty_ask_side", "thin", "usable")
    fields = ("status", "best_ask", "p_book", "ask_notional", "book_return_pct")
    out = {}
    for variant in variants:
        moves, mismatches = Counter(), 0
        for record in first:
            a = record["results"][variant]
            b = later[key(record)]["results"][variant]
            if a["status"] != b["status"]:
                moves[f"{a['status']}->{b['status']}"] += 1
            if (a["status"] in outcome or b["status"] in outcome) and any(a.get(f) != b.get(f) for f in fields):
                mismatches += 1
        allowed = set(moves) <= {"not_captured->stale"}
        out[variant] = {"label_moves": dict(moves), "book_outcome_mismatches": mismatches,
                        "passed": mismatches == 0 and allowed}
    return out


def world_cup_cross_check(records: list[dict], wc_rows: list[dict], variant: str = "R1@t_p") -> dict:
    """Section 2.10: best-ask agreement on trades that this check and the World Cup audit both observe.

    The World Cup rows are the audit's pre-specified primary variant (target t_p, both clocks,
    60 s). A trade counts when the World Cup audit aligned a snapshot and this check observed a
    book (empty, thin, or usable).
    """
    key = lambda r: (r["leader_wallet"], r["conditionId"], r["outcome_side"], r["trade_ts"])
    world_cup = {key(r): r for r in wc_rows if r["target"] == "observation_t_p" and r["rule"] == "both_clocks"
                 and r["lag_s"] == 60}
    counts = Counter()
    gaps = []
    for record in records:
        other = world_cup.get(key(record))
        if other is None:
            continue
        counts["world_cup_aligned"] += 1
        result = record["results"][variant]
        if result["status"] not in ("empty_ask_side", "thin", "usable"):
            counts[f"this_check_{result['status']}"] += 1
            continue
        counts["both_observed"] += 1
        ours, theirs = result.get("best_ask"), other["best_ask"]
        if ours is None and theirs is None:
            counts["both_no_ask"] += 1
        elif ours is None or theirs is None:
            counts["ask_in_one_only"] += 1
        else:
            counts["both_ask"] += 1
            counts["best_ask_equal"] += abs(ours - theirs) <= 1e-4
            gaps.append(100 * (ours - theirs))
    return {"counts": dict(counts), "median_best_ask_gap_cents": statistics.median(gaps) if gaps else None,
            "world_cup_primary_rows": len(world_cup)}


def run_summarize(argv: list[str]) -> int:
    """``summarize`` subcommand: Section 2.8 summary of a records file; with ``--first``, the A7 check."""
    parser = argparse.ArgumentParser(prog="frl_r1_book_check summarize")
    parser.add_argument("--records", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--first", type=Path, help="first-run records, for the amendment A7 consistency check")
    parser.add_argument("--consistency-out", type=Path)
    args = parser.parse_args(argv)
    if (args.first is None) != (args.consistency_out is None):
        parser.error("--first and --consistency-out go together")
    with gzip.open(args.records, "rt", encoding="utf-8") as handle:
        document = json.load(handle)
    args.out.write_text(json.dumps(summarize(document), indent=1), encoding="utf-8")
    if args.first is not None:
        with gzip.open(args.first, "rt", encoding="utf-8") as handle:
            first = json.load(handle)["records"]
        result = consistency(first, document["records"], sorted(first[0]["results"]))
        args.consistency_out.write_text(json.dumps(result, indent=1, sort_keys=True), encoding="utf-8")
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["summarize"]:
        return run_summarize(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--extract-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="per-trade records (.json.gz)")
    parser.add_argument("--rules", default=",".join(RULES), help="R1-R4 pre-specified; R5,R6 amendment A7")
    parser.add_argument("--lookback-minutes", type=int, default=30, help="must match the extraction's lookback")
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(args.out.with_suffix("").with_suffix(".log")),
                                  logging.StreamHandler(sys.stdout)])
    logging.Formatter.converter = time.gmtime
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
