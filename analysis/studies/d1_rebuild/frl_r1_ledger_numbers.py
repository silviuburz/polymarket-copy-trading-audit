"""Ledger numbers for the FRL revision's minor comments m2 and m3 (pre-specification Section 8).

From the frozen Days 1-60 ledger (the 1,470 direct follows): the share of trades where the
archived price plus the premium lies below the leader's fill (the leader-price floor raises the
entry price), the share where the archived price alone lies below it, and the elapsed time from
the leader's purchase t to the price observation t_p, and from the target entry t + Delta to t_p.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

from analysis.studies.d1_rebuild.frl_r1_book_extract import EVIDENCE_SHA256, LEDGER_SHA256, PRESPEC_COMMIT, require_hash
from analysis.studies.d1_rebuild.l2_entry_book_audit import load_follows

PREMIUM = 0.01


def quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[int(q * (len(ordered) - 1))]


def ledger_numbers(follows: list[dict]) -> dict:
    n = len(follows)
    elapsed = [(f["observation_ts"] - f["trade_ts"]) / 60 for f in follows]
    lag = [(f["observation_ts"] - f["entry_ts"]) / 60 for f in follows]
    return {
        "n": n,
        "pct_mid_below_leader": 100 * sum(f["mid"] < f["leader_price"] for f in follows) / n,
        "pct_mid_plus_premium_below_leader": 100 * sum(f["mid"] + PREMIUM < f["leader_price"] - 1e-12
                                                      for f in follows) / n,
        "elapsed_leader_buy_to_t_p_minutes": {
            "median": statistics.median(elapsed), "p25": quantile(elapsed, 0.25), "p75": quantile(elapsed, 0.75),
            "p10": quantile(elapsed, 0.10), "p90": quantile(elapsed, 0.90), "max": max(elapsed)},
        "target_entry_to_t_p_minutes": {"median": statistics.median(lag), "p90": quantile(lag, 0.90)},
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    require_hash(args.ledger, LEDGER_SHA256)
    require_hash(args.evidence, EVIDENCE_SHA256)
    result = {"prespecification_commit": PRESPEC_COMMIT, "section": "8",
              "created_utc": datetime.now(timezone.utc).isoformat(),
              "inputs": {"ledger_sha256": LEDGER_SHA256, "evidence_sha256": EVIDENCE_SHA256},
              **ledger_numbers(load_follows(args.ledger, args.evidence))}
    args.out.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
