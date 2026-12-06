"""Rebuild-accuracy check on hours outside the window (pre-specification Section 2.9).

Draws six hours with the seed: three from 2026-05-16T00 to 2026-05-22T23 and three from
2026-07-22T00 to 2026-08-08T23, without degraded days (Dubach 2026, Table 11) or hours that
are missing from the checksum list. For each hour H it downloads H and the hour before it,
and for up to 200 assets (drawn with the seed) it rebuilds the book 1 ms before the asset's
last snapshot S2 in H from the latest earlier snapshot S1 with 60 s <= S2 - S1 <= 30 min plus
the level updates between them (rule R1 of ``frl_r1_book_check``). The rebuilt book is
compared with S2: equal best ask (to 0.0001), $100 average ask price within 0.5 cent, and the
same thin/usable outcome. The reversed side mapping (BUY -> asks) is also scored, which checks
the mapping that Section 2.5 assumes. Downloaded hours are deleted after use.

Pre-specification: docs/research/paper_copy_trading/FRL_R1_PRESPECIFICATION_2026-12-02.md.
"""
from __future__ import annotations

import argparse
import json
import logging
import random
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from analysis.studies.d1_rebuild.frl_r1_book_check import book_at, buy_100, parse_levels
from analysis.studies.d1_rebuild.frl_r1_book_extract import (
    PRESPEC_COMMIT, SEED, SUMS_SHA256, URL, download, file_name, load_sums, require_hash)

logger = logging.getLogger("frl_r1_book_validation")

RANGES = (("2026-05-16T00", "2026-05-22T23"), ("2026-07-22T00", "2026-08-08T23"))
DEGRADED_DAYS = {date(2026, 5, 21), date(2026, 5, 22), date(2026, 7, 28)}  # Dubach (2026), Table 11
PER_RANGE, PER_HOUR = 3, 200
MIN_GAP_MS, MAX_GAP_MS = 60_000, 1_800_000
GAP_BANDS = ((300_000, "<=5 min"), (900_000, "5-15 min"), (1_800_000, "15-30 min"),
             (3_600_000, "30-60 min"), (7_200_000, "60-120 min"), (21_600_000, "120-360 min"))


def hours_between(first: str, last: str) -> list[str]:
    start = datetime.strptime(first, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    end = datetime.strptime(last, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    out = []
    while start <= end:
        out.append(start.strftime("%Y-%m-%dT%H"))
        start += timedelta(hours=1)
    return out


def previous_hour(hour: str) -> str:
    return (datetime.strptime(hour, "%Y-%m-%dT%H") - timedelta(hours=1)).strftime("%Y-%m-%dT%H")


def draw_hours(sums: dict[str, str], seed: int = SEED) -> list[str]:
    rng = random.Random(seed)
    chosen = []
    for first, last in RANGES:
        candidates = [h for h in hours_between(first, last)
                      if datetime.strptime(h, "%Y-%m-%dT%H").date() not in DEGRADED_DAYS
                      and file_name(h) in sums and file_name(previous_hour(h)) in sums]
        chosen += sorted(rng.sample(candidates, PER_RANGE))
    return chosen


def gap_band(gap_ms: int) -> str:
    return next(label for limit, label in GAP_BANDS if gap_ms <= limit)


def compare(rebuilt_asks: dict, snapshot_asks: dict) -> dict:
    a, b = buy_100(rebuilt_asks), buy_100(snapshot_asks)
    best_equal = (a["fill"] == b["fill"] == "empty") or (
        a["fill"] != "empty" and b["fill"] != "empty" and abs(a["best_ask"] - b["best_ask"]) <= 1e-4)
    vwap = None
    if a["fill"] == b["fill"] == "ok":
        vwap = abs(a["p_book"] - b["p_book"]) <= 0.005
    return {"best_ask_equal": best_equal, "vwap_within_half_cent": vwap, "fill_outcome_equal": a["fill"] == b["fill"]}


def print_within(prints: list[int], t_ms: int, window_ms: int = 1000) -> bool:
    """Exploratory Section 2.9 check: a trade print of the asset in [t - window, t]."""
    return any(t_ms - window_ms <= p <= t_ms for p in prints)


def validate_hour(con, hour: str, files: list[str], seed: int = SEED,
                  min_gap_ms: int = MIN_GAP_MS, max_gap_ms: int = MAX_GAP_MS) -> list[dict]:
    """``files`` are the earlier hours followed by the drawn hour (the last element)."""
    books = con.execute(f"""
        SELECT asset_id, epoch_ms(timestamp_received) AS t_ms, filename, file_row_number, bids, asks
        FROM read_parquet({files!r}, filename = true, file_row_number = true)
        WHERE event_type = 'book' ORDER BY asset_id, t_ms, filename, file_row_number""").fetchall()
    by_asset: dict[str, list[tuple]] = defaultdict(list)
    for row in books:
        by_asset[str(row[0])].append(row)
    current = files[-1]
    pairs = {}
    for asset, rows in by_asset.items():
        in_hour = [r for r in rows if r[2] == current]
        if not in_hour:
            continue
        s2 = in_hour[-1]
        earlier = [r for r in rows if min_gap_ms <= s2[1] - r[1] <= max_gap_ms]
        if earlier:
            pairs[asset] = (earlier[-1], s2)
    sampled = sorted(random.Random(f"{seed}:{hour}").sample(sorted(pairs), min(PER_HOUR, len(pairs))))
    logger.info("%s: assets with a snapshot pair %d; sampled %d", hour, len(pairs), len(sampled))
    if not sampled:
        return []
    updates = con.execute(f"""
        SELECT asset_id, epoch_ms(timestamp_received) AS t_ms, filename, file_row_number, price, size, side
        FROM read_parquet({files!r}, filename = true, file_row_number = true)
        WHERE event_type = 'price_change' AND asset_id IN ({", ".join(repr(a) for a in sampled)})
        ORDER BY asset_id, t_ms, filename, file_row_number""").fetchall()
    updates_by_asset: dict[str, list[dict]] = defaultdict(list)
    for asset, t_ms, _, _, price, size, side in updates:
        updates_by_asset[str(asset)].append({"event_type": "price_change", "t_ms": t_ms, "price": price,
                                             "size": size, "side": side})
    prints_by_asset: dict[str, list[int]] = defaultdict(list)
    for asset, t_ms in con.execute(f"""
            SELECT asset_id, epoch_ms(timestamp_received) FROM read_parquet({files!r})
            WHERE event_type = 'last_trade_price' AND asset_id IN ({", ".join(repr(a) for a in sampled)})""").fetchall():
        prints_by_asset[str(asset)].append(t_ms)
    results = []
    for asset in sampled:
        s1, s2 = pairs[asset]
        rows = [{"event_type": "book", "t_ms": s1[1], "bids": s1[4], "asks": s1[5]}]
        rows += [u for u in updates_by_asset[asset] if s1[1] < u["t_ms"] < s2[1]]
        tau = s2[1] - 1
        record = {"hour": hour, "asset_id": asset, "gap_ms": s2[1] - s1[1], "gap_band": gap_band(s2[1] - s1[1]),
                  "updates": len(rows) - 1,
                  "trade_print_within_1s_before_s2": print_within(prints_by_asset[asset], s2[1])}
        snapshot_asks = parse_levels(s2[5])
        for mapping, ask_side in (("stated_sell_is_ask", "SELL"), ("reversed_buy_is_ask", "BUY")):
            rebuilt = book_at(rows, tau, apply_updates=True, max_age_s=max_gap_ms / 1000, ask_side=ask_side)
            record[mapping] = compare(rebuilt["asks"], snapshot_asks)
        record["snapshot_only"] = compare(parse_levels(s1[5]), snapshot_asks)
        results.append(record)
    return results


def rates(records: list[dict], key: str) -> dict:
    def share(field):
        values = [r[key][field] for r in records if r[key][field] is not None]
        return {"n": len(values), "share": (sum(values) / len(values)) if values else None}
    return {field: share(field) for field in ("best_ask_equal", "vwap_within_half_cent", "fill_outcome_equal")}


def run(args) -> int:
    import duckdb
    import requests

    require_hash(args.sums, SUMS_SHA256)
    sums = load_sums(args.sums)
    hours = draw_hours(sums)
    min_gap_ms, max_gap_ms = args.min_gap_minutes * 60_000, args.max_gap_minutes * 60_000
    logger.info("pre-specification %s; drawn hours %s; gaps %d-%d min; previous hours %d",
                PRESPEC_COMMIT, hours, args.min_gap_minutes, args.max_gap_minutes, args.previous_hours)
    scratch = args.out_dir / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    session = requests.Session()
    records = []
    for hour in hours:
        earlier = [hour]
        for _ in range(args.previous_hours):
            earlier.insert(0, previous_hour(earlier[0]))
        files = []
        for h in earlier:
            if file_name(h) not in sums:
                logger.warning("%s is not in the checksum list; skipped", h)
                continue
            path = scratch / file_name(h)
            status, digest, size = download(session, URL.format(name=file_name(h)), path)
            if status != 200 or digest != sums[file_name(h)]:
                raise RuntimeError(f"download or checksum failed for {h}: HTTP {status}")
            logger.info("downloaded %s (%d bytes; sha256 ok)", h, size)
            files.append(str(path))
            time.sleep(1.0)
        records += validate_hour(con, hour, files, min_gap_ms=min_gap_ms, max_gap_ms=max_gap_ms)
        for path in files:
            Path(path).unlink(missing_ok=True)
    summary = {"prespecification_commit": PRESPEC_COMMIT, "hours": hours, "assets": len(records),
               "gap_minutes": [args.min_gap_minutes, args.max_gap_minutes], "previous_hours": args.previous_hours}
    for key in ("stated_sell_is_ask", "reversed_buy_is_ask", "snapshot_only"):
        summary[key] = {"all": rates(records, key),
                        **{band: rates([r for r in records if r["gap_band"] == band], key)
                           for _, band in GAP_BANDS if any(r["gap_band"] == band for r in records)}}
    # Exploratory (pre-specification Section 2.9, labelled as such): drop comparison snapshots that
    # follow a trade print of the asset by at most 1 s.
    quiet = [r for r in records if not r["trade_print_within_1s_before_s2"]]
    summary["exploratory_without_trade_print_within_1s"] = {
        "assets": len(quiet), **{key: {"all": rates(quiet, key),
                                       **{band: rates([r for r in quiet if r["gap_band"] == band], key)
                                          for _, band in GAP_BANDS if any(r["gap_band"] == band for r in quiet)}}
                                 for key in ("stated_sell_is_ask", "snapshot_only")}}
    (args.out_dir / "rebuild_validation.json").write_text(
        json.dumps({"summary": summary, "records": records}, indent=1, default=str), encoding="utf-8")
    logger.info("summary %s", json.dumps(summary, default=str))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sums", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--min-gap-minutes", type=int, default=MIN_GAP_MS // 60_000,
                        help="1 is pre-specified (60 s); 30 is amendment A8")
    parser.add_argument("--max-gap-minutes", type=int, default=MAX_GAP_MS // 60_000,
                        help="30 is pre-specified; 360 is amendment A8")
    parser.add_argument("--previous-hours", type=int, default=1, help="1 is pre-specified; 6 is amendment A8")
    args = parser.parse_args(argv)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(args.out_dir / "rebuild_validation.log"),
                                  logging.StreamHandler(sys.stdout)])
    logging.Formatter.converter = time.gmtime
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
