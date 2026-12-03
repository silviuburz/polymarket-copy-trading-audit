"""Timing of the ranking inputs (FRL revision, pre-specification Section 5; amendments A6, A9).

``captures`` (Section 5.2): the daily ``/positions`` captures (``oos-capture-archive/<date>.tar.xz``,
from 2026-05-07) show what was visible on each day. For every position scored at each ranking
time T_d of Days 1-60 (settled in [T_d - 90 days, T_d), from the frozen v1 scoring rows), the check
looks for the latest capture taken before T_d that holds the same (wallet, condition, token), and
compares its ``avgPrice`` with the scored value (within 1e-6). Positions opened and closed between
two captures, or settled before the first capture, cannot appear. Results are given for all
wallets and for the wallets in each day's published top ten.

T_d is the first trade time of each UTC day, and the published top ten is recomputed from the
frozen scoring rows with the published rule (mean Brier over at least 10 rows settled in the 90
days before T_d), as in ``oos_sqlite_study.run_disk_simulator``. Outputs hold no addresses.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sqlite3
import sys
import tarfile
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger("frl_r1_ranking_timing")

PRESPEC_COMMIT = "18755d8"
DAY = 86400
LOOKBACK = 90 * DAY
FIRST_CAPTURE = date(2026, 5, 7)
TOLERANCE = 1e-6


def position_key(wallet: str, condition: str, asset: str) -> int:
    digest = hashlib.blake2b(f"{wallet.lower()}|{condition.lower()}|{asset}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def ranking_times(store: sqlite3.Connection) -> list[int]:
    return [row[0] for row in store.execute(
        """SELECT MIN(t.ts) FROM trade_events t JOIN source_wallets w USING(wallet_id) WHERE w.complete=1
           GROUP BY t.ts / 86400 ORDER BY 1""")]


def top_ten(rows: list[tuple[int, str, float]], times: list[int]) -> list[set[str]]:
    """Published rule: per T_d, wallets with at least 10 rows settled in [T_d - 90 d, T_d), lowest mean Brier."""
    by_wallet = defaultdict(list)
    for ts, wallet, brier in sorted(rows):
        by_wallet[wallet].append((ts, brier))
    series = {}
    for wallet, items in by_wallet.items():
        stamps, sums = [ts for ts, _ in items], [0.0]
        for _, brier in items:
            sums.append(sums[-1] + brier)
        series[wallet] = (stamps, sums)
    out = []
    for t in times:
        scored = []
        for wallet, (stamps, sums) in series.items():
            lo, hi = bisect_left(stamps, t - LOOKBACK), bisect_left(stamps, t)
            if hi - lo >= 10:
                scored.append(((sums[hi] - sums[lo]) / (hi - lo), wallet))
        out.append({wallet for _, wallet in sorted(scored)[:10]})
    return out


def latest_before(captures: list[tuple[int, float]], t: int) -> tuple[int, float] | None:
    best = None
    for captured_at, price in captures:
        if captured_at < t and (best is None or captured_at > best[0]):
            best = (captured_at, price)
    return best


BANDS = ((TOLERANCE, "equal_1e-6"), (1.0001e-4, "within_0.01_cent"), (0.0005, "within_0.05_cent"),
         (0.005, "within_0.5_cent"), (0.01, "within_1_cent"), (float("inf"), "larger"))


def band(difference: float) -> str:
    return next(label for limit, label in BANDS if difference <= limit)


def compare(scored: dict, captures: dict[int, list[tuple[int, float]]], times: list[int],
            selected: list[set[int]] | None = None) -> dict:
    """Counts of (position, T_d) pairs: scored, seen in an earlier capture, and equal there.

    ``scored`` holds numpy arrays sorted by settlement time: key, wallet, resolution_ts, price.
    Exploratory diagnostic (not pre-specified): the size of the difference, split by whether the
    latest earlier capture was taken after the position settled (its average price is then final).
    The capture endpoint reports ``avgPrice`` with four decimals, so differences up to 0.0001 are
    precision, not timing.
    """
    import numpy as np

    keys, wallets, stamps, prices = (scored[name] for name in ("key", "wallet", "resolution_ts", "price"))
    seen_mask = np.fromiter((int(k) in captures for k in keys), dtype=bool, count=len(keys))
    totals = {"pairs": 0, "seen_before": 0, "equal": 0}
    diagnostic = {"capture_after_settlement": Counter(), "capture_before_settlement": Counter()}
    per_day = []
    for i, t in enumerate(times):
        lo, hi = np.searchsorted(stamps, [t - LOOKBACK, t], side="left")
        members = np.arange(lo, hi)
        if selected is not None:
            members = members[np.isin(wallets[lo:hi], list(selected[i]))]
        day = {"pairs": int(len(members)), "seen_before": 0, "equal": 0}
        for j in members[seen_mask[members]]:
            found = latest_before(captures[int(keys[j])], t)
            if found is None:
                continue
            difference = abs(found[1] - float(prices[j]))
            day["seen_before"] += 1
            day["equal"] += difference <= TOLERANCE
            phase = "capture_after_settlement" if found[0] >= int(stamps[j]) else "capture_before_settlement"
            diagnostic[phase][band(difference)] += 1
        per_day.append({"t_d": t, **day})
        for k in totals:
            totals[k] += day[k]
    totals["share_seen_before"] = totals["seen_before"] / totals["pairs"] if totals["pairs"] else None
    totals["share_equal_among_seen"] = totals["equal"] / totals["seen_before"] if totals["seen_before"] else None
    return {"totals": totals, "exploratory_difference_bands": {k: dict(v) for k, v in diagnostic.items()},
            "per_day": per_day}


def run_captures(args) -> int:
    import numpy as np

    with sqlite3.connect(f"file:{args.store}?mode=ro", uri=True) as store:
        store.execute("ATTACH DATABASE ? AS econ", (args.economics.resolve().as_uri() + "?mode=ro",))
        times = ranking_times(store)
        logger.info("pre-specification %s, Section 5.2; ranking times %d (%s to %s)", PRESPEC_COMMIT, len(times),
                    datetime.fromtimestamp(times[0], timezone.utc).date(), datetime.fromtimestamp(times[-1], timezone.utc).date())
        wallet_index: dict[str, int] = {}
        brier_rows, columns = [], {"key": [], "wallet": [], "resolution_ts": [], "price": []}
        for wallet, resolution_ts, brier, condition, asset, average in store.execute(
                """SELECT w.wallet, r.resolution_ts, r.brier, e.condition_id, e.asset, e.average_price
                   FROM resolution_events r JOIN source_wallets w USING(wallet_id)
                   JOIN econ.score_economics e USING(resolution_id) WHERE w.complete=1"""):
            wallet = wallet.lower()
            unit = wallet_index.setdefault(wallet, len(wallet_index))
            brier_rows.append((resolution_ts, unit, brier))
            if times[0] - LOOKBACK <= resolution_ts < times[-1]:
                columns["key"].append(position_key(wallet, condition, asset))
                columns["wallet"].append(unit)
                columns["resolution_ts"].append(resolution_ts)
                columns["price"].append(average)
    order = np.argsort(np.array(columns["resolution_ts"], dtype=np.int64), kind="stable")
    scored = {"key": np.array(columns["key"], dtype=np.int64)[order],
              "wallet": np.array(columns["wallet"], dtype=np.int32)[order],
              "resolution_ts": np.array(columns["resolution_ts"], dtype=np.int64)[order],
              "price": np.array(columns["price"], dtype=np.float64)[order]}
    del columns
    logger.info("scoring rows %d; rows scored on at least one ranking day %d", len(brier_rows), len(order))
    selected = top_ten(brier_rows, times)
    del brier_rows
    wanted = set(scored["key"].tolist())
    last_day = datetime.fromtimestamp(times[-1], timezone.utc).date()
    captures: dict[int, list[tuple[int, float]]] = defaultdict(list)
    day, archives = FIRST_CAPTURE, []
    while day <= last_day:
        path = args.archive / f"{day.isoformat()}.tar.xz"
        if path.exists():
            archives.append(path)
        day += timedelta(days=1)
    started = time.time()
    for index, path in enumerate(archives, 1):
        matched = rows = 0
        with tarfile.open(path, "r:xz") as tar:
            for member in tar:
                if not member.name.startswith("positions/") or not member.isfile():
                    continue
                document = json.load(tar.extractfile(member))
                captured_at = int(datetime.fromisoformat(document["captured_at"].replace("Z", "+00:00")).timestamp())
                wallet = str(document["wallet"]).lower()
                for position in document.get("positions", []):
                    rows += 1
                    if position.get("avgPrice") is None or not position.get("conditionId"):
                        continue
                    key = position_key(wallet, str(position["conditionId"]), str(position["asset"]))
                    if key in wanted:
                        captures[key].append((captured_at, float(position["avgPrice"])))
                        matched += 1
        elapsed = time.time() - started
        logger.info("[%d/%d] %s rows %d matched %d; positions seen so far %d; %.1f min; ETA %.1f min", index,
                    len(archives), path.name, rows, matched, len(captures), elapsed / 60,
                    elapsed / index * (len(archives) - index) / 60)
    result = {"prespecification_commit": PRESPEC_COMMIT, "section": "5.2",
              "created_utc": datetime.now(timezone.utc).isoformat(), "archives": [p.name for p in archives],
              "ranking_times": len(times), "scored_positions": int(len(scored["key"])),
              "positions_in_any_capture": sum(key in captures for key in wanted),
              "tolerance": TOLERANCE,
              "all_wallets": compare(scored, captures, times),
              "published_top_ten": compare(scored, captures, times, selected),
              "top_ten_distinct_wallets": len(set().union(*selected))}
    for scope in ("all_wallets", "published_top_ten"):
        logger.info("%s: %s", scope, result[scope]["totals"])
    args.out.write_text(json.dumps(result, indent=1), encoding="utf-8")
    logger.info("wrote %s", args.out)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    captures = sub.add_parser("captures")
    captures.add_argument("--store", type=Path, required=True, help="frozen v1 event store")
    captures.add_argument("--economics", type=Path, required=True, help="economics companion (average prices)")
    captures.add_argument("--archive", type=Path, required=True, help="oos-capture-archive directory")
    captures.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(args.out.with_suffix(".log")), logging.StreamHandler(sys.stdout)])
    return run_captures(args)


if __name__ == "__main__":
    sys.exit(main())
