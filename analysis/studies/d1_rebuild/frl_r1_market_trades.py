"""Fetch the Data API v2 trade feed of every target market (FRL revision, Sections 3 and 4.3).

Deviation D2 (2026-12-02, before any result): the Goldsky order-book subgraph that Section 3.2
names is paused and deprecated after Polymarket's V2 exchange migration ("the data is stale and
incorrect"). The replacement is Polymarket's public Data API v2 trade feed per market. It was
checked first: with the leaders' real addresses, the feed holds the leader's own buy, at the
same price, for 12 of 12 seeded trades.

For each of the markets of the 1,470 Days 1-60 trades, the script saves the market's full trade
feed twice: all fill legs (``taker_only=false``; the primary buyer legs of Section 3.3) and
taker legs only (``taker_only=true``; the Section 3.3 sensitivity). The feeds also give the
market-open evidence of Section 4.3 (fills after entry). The market feed ignores server time
bounds, so each feed is paged in full. Markets already saved are skipped, so a stopped run can
continue. Every step is logged with a UTC timestamp.
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from analysis.clients.data_api_v2 import DataAPIv2
from analysis.studies.d1_rebuild.frl_r1_book_extract import EVIDENCE_SHA256, LEDGER_SHA256, PRESPEC_COMMIT, require_hash
from analysis.studies.d1_rebuild.l2_entry_book_audit import load_follows

logger = logging.getLogger("frl_r1_market_trades")


def run(args) -> int:
    require_hash(args.ledger, LEDGER_SHA256)
    require_hash(args.evidence, EVIDENCE_SHA256)
    follows = load_follows(args.ledger, args.evidence)
    markets = sorted({f["conditionId"] for f in follows})
    out = args.out / "markets"
    out.mkdir(parents=True, exist_ok=True)
    todo = [m for m in markets if not (out / f"{m}.json.gz").exists()]
    logger.info("pre-specification %s (deviation D2: Data API v2 market feed); markets %d; to do %d",
                PRESPEC_COMMIT, len(markets), len(todo))
    api = DataAPIv2()
    started = time.time()
    for index, market in enumerate(todo, 1):
        record = {"conditionId": market, "fetched_utc": datetime.now(timezone.utc).isoformat()}
        try:
            for label, taker_only in (("all_legs", False), ("taker_only", True)):
                rows, meta = api.trades(user=None, condition=market, start=0, end=2_000_000_000,
                                        side=None, taker_only=taker_only)
                record[label] = rows
                record[f"{label}_meta"] = meta
            tmp = out / f"{market}.json.gz.tmp"
            with gzip.open(tmp, "wt", encoding="utf-8") as handle:
                json.dump(record, handle, sort_keys=True)
            tmp.replace(out / f"{market}.json.gz")
            status = f"ok all_legs={len(record['all_legs'])} taker_only={len(record['taker_only'])}"
        except Exception as exc:
            status = f"error {exc!r}"
            logger.exception("market %s failed", market)
        elapsed = time.time() - started
        logger.info("[%d/%d] %s %s; elapsed %.1f min; ETA %.1f min", index, len(todo), market[:12], status,
                    elapsed / 60, elapsed / index * (len(todo) - index) / 60)
    logger.info("DONE; api calls %d", api.calls)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(args.out / "market_trades.log"), logging.StreamHandler(sys.stdout)])
    logging.Formatter.converter = time.gmtime
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
