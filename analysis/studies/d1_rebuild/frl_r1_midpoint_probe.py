"""Exploratory (not pre-specified): what the archived price m measures at entry.

For trades with a visible book at t_p under rule R1 (statuses empty ask side, thin, or usable),
compare the archived price m with the rebuilt book at t_p: the midpoint of the best bid and best
ask when both exist, and, when the ask side is empty, the best bid and (best bid + 1) / 2. The
question is whether m behaves like a midpoint, and whether an empty ask side depresses it below
the prices that buyers paid. Results are reported as exploratory.
"""
from __future__ import annotations

import argparse
import gzip
import json
import statistics
import sys
from collections import Counter
from pathlib import Path

from analysis.studies.d1_rebuild.frl_r1_book_check import RULES, book_at, load_market_rows
from analysis.studies.d1_rebuild.frl_r1_book_extract import hours_for_follow
from analysis.studies.d1_rebuild.l2_entry_book_audit import load_follows


def classify(m: float, bids: dict, asks: dict, tolerance: float = 0.005) -> dict:
    best_bid = max(bids) if bids else None
    best_ask = min(asks) if asks else None
    out = {"best_bid": best_bid, "best_ask": best_ask}
    if best_bid is not None and best_ask is not None:
        out["case"] = "two_sided"
        out["m_matches_mid"] = abs(m - (best_bid + best_ask) / 2) <= tolerance
    elif best_bid is not None:
        out["case"] = "no_ask"
        out["m_matches_bid"] = abs(m - best_bid) <= tolerance
        out["m_matches_bid_to_one_mid"] = abs(m - (best_bid + 1) / 2) <= tolerance
    else:
        out["case"] = "no_bid"
    return out


def main(argv=None) -> int:
    import duckdb

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--extract-dir", type=Path, required=True)
    parser.add_argument("--book-records", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    follows = load_follows(args.ledger, args.evidence)
    book = json.load(gzip.open(args.book_records, "rt", encoding="utf-8"))
    key = lambda r: (r["leader_wallet"], r["conditionId"], r["outcome_side"], r["trade_ts"])
    status = {key(r): (r["results"]["R1@t_p"]["status"], r["group"]) for r in book["records"]}
    manifest = [json.loads(line) for line in (args.extract_dir / "manifest.jsonl").read_text().splitlines()]
    hours_ok = {r["hour"] for r in manifest if r["status"] == "ok"}
    apply_updates, max_age = RULES["R1"]
    con = duckdb.connect()
    rows = []
    for follow in follows:
        state, group = status[key(follow)]
        if state not in ("empty_ask_side", "thin", "usable"):
            continue
        files = [str(args.extract_dir / "rows" / f"{h}.parquet")
                 for h in hours_for_follow(follow["entry_ts"], follow["observation_ts"]) if h in hours_ok]
        token_rows = load_market_rows(con, files, follow["conditionId"]).get(follow["token"], [])
        rebuilt = book_at(token_rows, follow["observation_ts"] * 1000, apply_updates, max_age)
        rows.append({"group": group, "status": state, "m": follow["mid"], "leader_price": follow["leader_price"],
                     **classify(follow["mid"], rebuilt["bids"], rebuilt["asks"])})
    summary = {}
    for group in ("all", "G1", "G2"):
        chosen = [r for r in rows if group == "all" or r["group"] == group]
        cases = Counter(r["case"] for r in chosen)
        two = [r for r in chosen if r["case"] == "two_sided"]
        none = [r for r in chosen if r["case"] == "no_ask"]
        summary[group] = {
            "books": len(chosen), "cases": dict(cases),
            "two_sided_m_matches_mid": sum(r["m_matches_mid"] for r in two),
            "no_ask_m_matches_bid": sum(r["m_matches_bid"] for r in none),
            "no_ask_m_matches_bid_to_one_mid": sum(r["m_matches_bid_to_one_mid"] for r in none),
            "no_ask_median_m": statistics.median(r["m"] for r in none) if none else None,
            "no_ask_median_best_bid": statistics.median(r["best_bid"] for r in none) if none else None,
            "no_ask_median_leader_price": statistics.median(r["leader_price"] for r in none) if none else None,
        }
    args.out.write_text(json.dumps({"exploratory": True, "summary": summary}, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
