"""Pre-specified entry-time order-book audit for the Days 1-60 follows (FRL revision kit).

Pre-specified on 2026-11-30, before any book was matched to a follow. It replaces
the retired October 2026 comparison (RESOLUTION_PLAN decision 8), whose join had
no maximum snapshot lag, preferred the capture clock, keyed books by the record's
``token_id`` label, omitted the wallet from the follow key, and parsed error
payloads (no order book returned) as empty books. Before 2026-06-16 the World Cup
collector also filed books under the wrong ``token_id`` label
(docs/handoff_clob_scramble_fix_2026-06-16.md); each book still carries its own
``asset_id`` and ``market``.

Question: near the follower's price observation, did the visible book offer the
price that the public-price stub assumes (m + c) or the leader's own fill?

Design:

* Events: the accepted direct-history follows in the frozen Days 1-60 ledger,
  keyed by (leader wallet, conditionId, outcome side, leader trade time). The
  token is the unique asset that the candidate evidence records for
  (conditionId, outcome side).
* Identity: a record is a snapshot of token X only if ``book.asset_id == X`` and
  ``book.market`` equals the follow's conditionId. Labels and file names are not
  used for identity. Records without ``book.asset_id`` are counted as "no book
  returned" and are never treated as empty books.
* Time: primary target T = t_p (the archived observation that the stub uses);
  secondary T = t + Delta (the requested entry). A snapshot is aligned when both
  its capture clock and its book clock lie within L of T (L = 60 s primary,
  300 s sensitivity). A capture-clock-only rule at 60 s is reported for
  comparison with the retired study. Among aligned snapshots the audit takes the
  one with the smallest larger-clock distance, then the earlier capture.
* Book: asks and bids with 0 < price <= 1 and size > 0. Outcomes: best ask at or
  below m + c; $100 fillable at or below m + c; best ask at or below the leader
  fill; the executable return 100 (y / VWAP_100 - 1), where VWAP_100 walks the
  asks up to 1.0 for a $100 order.

Scope: World Cup 2026 markets only (the corpus covers 2026-06-10 to 2026-07-22),
so the sample is small and descriptive. Visible depth is not a fill guarantee.
Outputs are for the response to referees; they are not in the manuscript.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import lzma
import os
import re
import statistics
import sys
import time
import zlib
from bisect import bisect_left
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("l2_entry_book_audit")

STAKE = 100.0
PRIMARY_LAG, SENSITIVITY_LAG = 60, 300
VARIANTS = (("both_clocks", PRIMARY_LAG), ("both_clocks", SENSITIVITY_LAG), ("capture_clock_only", PRIMARY_LAG))
TARGETS = {"observation_t_p": "observation_ts", "requested_entry_t_plus_delta": "entry_ts"}
ASSET_RE = re.compile(rb'"asset_id":\s*"(\d+)"')
TOKEN_RE = re.compile(rb'"token_id":\s*"(\d+)"')
SCRAMBLE_FIX = datetime(2026, 6, 16, tzinfo=timezone.utc)
# File-name labels are trusted only from this UTC date on; earlier days are scanned in full.
LABELS_TRUSTED_FROM = "2026-06-17"
# Published Days 1-60 values (leader_price_floor_primary_20261119.json, arms.prospective_days_1_60).
EXPECTED = {"n": 1470, "stub_mean_pct": 20.526161700680273, "floor_mean_pct": -0.5830144001374951}
TOLERANCE_PP = 1e-5
_WINDOWS: dict[str, list[int]] = {}
_MAX_LAG = SENSITIVITY_LAG


def parse_iso(value) -> int | None:
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        return None


def book_seconds(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number / 1000 if number > 1e11 else number


def levels(raw) -> list[tuple[float, float]]:
    out = []
    for level in raw or []:
        try:
            price, size = float(level["price"]), float(level["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 < price <= 1 and size > 0:
            out.append((price, size))
    return out


def book_state(book) -> dict | None:
    """Asks (ascending) and best bid; None for error payloads without an asset_id."""
    if not isinstance(book, dict) or book.get("asset_id") is None:
        return None
    asks = sorted(levels(book.get("asks")))
    bids = levels(book.get("bids"))
    return {"asks": asks, "best_ask": asks[0][0] if asks else None,
            "best_bid": max(p for p, _ in bids) if bids else None}


def depth_usd(asks: list[tuple[float, float]], limit: float) -> float:
    return sum(p * s for p, s in asks if p <= limit + 1e-12)


def vwap(asks: list[tuple[float, float]], usd: float = STAKE, cap: float = 1.0) -> float | None:
    """Average price paid for a `usd` buy that walks the asks up to `cap`; None if too thin."""
    remaining, shares = usd, 0.0
    for price, size in asks:
        if price > cap + 1e-12:
            break
        take = min(remaining, price * size)
        shares += take / price
        remaining -= take
        if remaining <= 1e-9:
            return usd / shares
    return None


def select_snapshot(snapshots: list[dict], target: int, rule: str, lag: int) -> dict | None:
    best, best_key = None, None
    for snap in snapshots:
        capture_gap = abs(snap["captured_ts"] - target)
        book_gap = abs(snap["book_ts"] - target) if snap["book_ts"] is not None else None
        if capture_gap > lag:
            continue
        if rule == "both_clocks":
            if book_gap is None or book_gap > lag:
                continue
            key = (max(capture_gap, book_gap), snap["captured_ts"])
        elif rule == "capture_clock_only":
            key = (capture_gap, snap["captured_ts"])
        else:
            raise ValueError(f"unknown alignment rule: {rule}")
        if best_key is None or key < best_key:
            best, best_key = snap, key
    return best


def follow_outcome(follow: dict, snap: dict) -> dict:
    stub, leader = follow["stub_fill"], follow["leader_price"]
    asks = snap["asks"]
    fill = vwap(asks)
    return {
        "best_ask": snap["best_ask"], "best_bid": snap["best_bid"],
        "ask_gap_vs_stub_cents": None if snap["best_ask"] is None else 100 * (snap["best_ask"] - stub),
        "ask_depth_usd_at_or_below_stub": depth_usd(asks, stub),
        "best_ask_at_or_below_stub": snap["best_ask"] is not None and snap["best_ask"] <= stub + 1e-12,
        "stub_fillable_100usd": fill is not None and fill <= stub + 1e-12,
        "best_ask_at_or_below_leader_fill": snap["best_ask"] is not None and snap["best_ask"] <= leader + 1e-12,
        "vwap_100usd": fill,
        "executable_return_pct": None if fill is None else 100 * (follow["payout"] / fill - 1),
        "clock_gaps_s": {"capture": snap["captured_ts"] - follow["target_ts"],
                         "book": None if snap["book_ts"] is None else snap["book_ts"] - follow["target_ts"]},
    }


def share(flags: list[bool]) -> dict:
    return {"n": len(flags), "count": sum(flags), "pct": 100 * sum(flags) / len(flags) if flags else None}


def mean_or_none(values):
    values = [v for v in values if v is not None]
    return statistics.fmean(values) if values else None


def summarize(rows: list[dict]) -> dict:
    """Aligned follows; return comparisons use only follows with a $100 fill at or below 1."""
    fillable = [r for r in rows if r["vwap_100usd"] is not None]
    gaps = sorted(r["ask_gap_vs_stub_cents"] for r in rows if r["ask_gap_vs_stub_cents"] is not None)
    return {
        "aligned_follows": len(rows),
        "leaders": len({r["leader_wallet"] for r in rows}),
        "conditions": len({r["conditionId"] for r in rows}),
        "with_any_ask": sum(r["best_ask"] is not None for r in rows),
        "best_ask_at_or_below_stub": share([r["best_ask_at_or_below_stub"] for r in rows]),
        "stub_fillable_100usd": share([r["stub_fillable_100usd"] for r in rows]),
        "best_ask_at_or_below_leader_fill": share([r["best_ask_at_or_below_leader_fill"] for r in rows]),
        "median_ask_gap_vs_stub_cents": statistics.median(gaps) if gaps else None,
        "fillable_100usd": len(fillable),
        "mean_return_pct_on_fillable": {
            "public_price_stub": mean_or_none(r["stub_return_pct"] for r in fillable),
            "leader_price_floor": mean_or_none(r["floor_return_pct"] for r in fillable),
            "visible_book_100usd": mean_or_none(r["executable_return_pct"] for r in fillable),
        },
    }


def load_follows(ledger: Path, evidence: Path, premium: float = 0.01) -> list[dict]:
    with gzip.open(evidence, "rt", encoding="utf-8") as handle:
        candidates = json.load(handle)["candidates"]
    tokens = defaultdict(set)
    for row in candidates:
        tokens[(row["conditionId"].lower(), row["outcome_side"])].add(str(row["asset"]))
    if any(len(assets) != 1 for assets in tokens.values()):
        raise ValueError("a (conditionId, outcome side) key maps to more than one asset")
    with gzip.open(ledger, "rt", encoding="utf-8") as handle:
        trades = json.load(handle)["trades"]
    follows = []
    for row in trades:
        if row["price_source"] != "oracle_history":
            continue
        key = (row["conditionId"].lower(), row["outcome_side"])
        if key not in tokens:
            raise ValueError(f"no token for accepted follow {key}")
        leader = float(row["leader_price"])
        follows.append({
            "leader_wallet": row["leader_wallet"], "conditionId": key[0], "outcome_side": key[1],
            "trade_ts": int(row["trade_ts"]), "entry_ts": int(row["entry_ts"]),
            "observation_ts": int(row["oracle_price_ts"]), "resolution_ts": int(row["resolution_ts"]),
            "token": next(iter(tokens[key])), "mid": float(row["follower_mid_price"]),
            "stub_fill": float(row["follower_fill_price"]), "leader_price": leader,
            "payout": float(row["outcome"]), "stub_return_pct": float(row["follower_return_pct"]),
            "floor_return_pct": 100 * (float(row["outcome"]) / max(float(row["follower_mid_price"]) + premium,
                                                                    leader) - 1),
        })
    keys = [(f["leader_wallet"], f["conditionId"], f["outcome_side"], f["trade_ts"]) for f in follows]
    if len(set(keys)) != len(keys):
        raise ValueError("accepted follows do not have unique full event keys")
    observed = {"n": len(follows),
                "stub_mean_pct": statistics.fmean(f["stub_return_pct"] for f in follows),
                "floor_mean_pct": statistics.fmean(f["floor_return_pct"] for f in follows)}
    if observed["n"] != EXPECTED["n"] or any(
            abs(observed[k] - EXPECTED[k]) > TOLERANCE_PP for k in ("stub_mean_pct", "floor_mean_pct")):
        raise ValueError(f"follows do not reproduce the published Days 1-60 results: {observed}")
    return follows


def token_prefix(path: Path) -> str:
    return path.name.rsplit(".json", 1)[0].split("__")[-1]


def day_of(path: Path, root: Path) -> str | None:
    parts = path.relative_to(root).parts
    if parts[0] in ("daily", "live") and len(parts) > 1:
        return parts[1][:10]
    return None


def corpus_files(root: Path, prefixes: set[str]) -> tuple[list[Path], Counter]:
    """Book files to scan: every file before LABELS_TRUSTED_FROM, then only target-labeled files."""
    files, counts = [], Counter()
    for source in ("_baseline/clob", "daily", "live"):
        for directory, _, names in os.walk(root / source):
            if source == "daily" and Path(directory).name != "clob":
                continue
            for name in names:
                if name.startswith("_") or not (name.endswith(".json.gz") or ".jsonl" in name):
                    continue
                path = Path(directory) / name
                day = day_of(path, root)
                if day is not None and day >= LABELS_TRUSTED_FROM and token_prefix(path) not in prefixes:
                    counts[f"{source}_skipped_by_trusted_label"] += 1
                    continue
                counts[f"{source}_scanned"] += 1
                files.append(path)
    return sorted(files), counts


def open_text(path: Path):
    if path.suffix == ".xz":
        return lzma.open(path, "rb")
    if path.suffix == ".gz":
        return gzip.open(path, "rb")
    return path.open("rb")


def near_target(token: str, captured: int) -> bool:
    times = _WINDOWS.get(token)
    if not times:
        return False
    index = bisect_left(times, captured - _MAX_LAG)
    return index < len(times) and times[index] <= captured + _MAX_LAG


def init_worker(windows: dict[str, list[int]], max_lag: int) -> None:
    global _WINDOWS, _MAX_LAG
    _WINDOWS, _MAX_LAG = windows, max_lag


def scan_file(path: str) -> tuple[list[tuple], Counter]:
    """Snapshots of target tokens whose capture clock lies within the widest lag of a target time."""
    found, counts = [], Counter()
    try:
        with open_text(Path(path)) as handle:
            for line in handle:
                counts["lines"] += 1
                hits = {i.decode() for i in ASSET_RE.findall(line)} & _WINDOWS.keys()
                labels = {i.decode() for i in TOKEN_RE.findall(line)} & _WINDOWS.keys()
                if not hits and not labels:
                    continue
                row = json.loads(line)
                captured = parse_iso(row.get("captured_at") or row.get("ts"))
                if captured is None:
                    counts["no_capture_clock"] += 1
                    continue
                book = row.get("book")
                state = book_state(book)
                if state is None:
                    if any(near_target(label, captured) for label in labels):
                        counts["no_book_returned_near_target"] += 1
                    continue
                asset = str(book["asset_id"])
                if not near_target(asset, captured):
                    continue
                counts["kept"] += 1
                found.append((asset, str(book.get("market", "")).lower(), captured,
                              book_seconds(book.get("timestamp")), state["asks"], state["best_ask"],
                              state["best_bid"]))
    except (OSError, EOFError, lzma.LZMAError, zlib.error, json.JSONDecodeError) as error:
        counts["unreadable_files"] += 1
        logger.warning("unreadable %s: %s", path, error)
    return found, counts


def run(ledger: Path, evidence: Path, corpus: Path, workers: int,
        dry_run: bool = False) -> tuple[dict, list[dict]]:
    started = time.monotonic()
    follows = load_follows(ledger, evidence)
    windows = defaultdict(list)
    for follow in follows:
        for field in TARGETS.values():
            windows[follow["token"]].append(follow[field])
    windows = {token: sorted(times) for token, times in windows.items()}
    files, file_counts = corpus_files(corpus, {token[:16] for token in windows})
    logger.info("Loaded %d follows (%d tokens); %d corpus files selected %s (%.0fs)",
                len(follows), len(windows), len(files), dict(file_counts), time.monotonic() - started)
    if dry_run:
        return {"dry_run": True, "follows": len(follows), "files": len(files),
                "file_selection": dict(file_counts)}, []
    listing = hashlib.sha256()
    for path in files:
        listing.update(f"{path.relative_to(corpus).as_posix()}\t{path.stat().st_size}\n".encode())
    snapshots, counts = defaultdict(list), Counter()
    with ProcessPoolExecutor(max_workers=workers, initializer=init_worker,
                             initargs=(windows, SENSITIVITY_LAG)) as pool:
        for done, (found, scan_counts) in enumerate(
                pool.map(scan_file, (str(p) for p in files), chunksize=64), 1):
            counts.update(scan_counts)
            for asset, market, captured, book_ts, asks, best_ask, best_bid in found:
                snapshots[asset].append({"market": market, "captured_ts": captured, "book_ts": book_ts,
                                         "asks": asks, "best_ask": best_ask, "best_bid": best_bid})
            if done % 20_000 == 0:
                logger.info("scanned %d/%d files (%.0fs); kept %d snapshots", done, len(files),
                            time.monotonic() - started, counts["kept"])
    funnel, variants, records = Counter(), {}, []
    for follow in follows:
        own = [s for s in snapshots.get(follow["token"], []) if s["market"] == follow["conditionId"]]
        funnel["follows"] += 1
        funnel["with_token_snapshots_within_300s"] += bool(own)
        funnel["market_mismatch_snapshots"] += len(snapshots.get(follow["token"], [])) - len(own)
        for target, field in TARGETS.items():
            for rule, lag in VARIANTS:
                snap = select_snapshot(own, follow[field], rule, lag)
                if snap is None:
                    continue
                outcome = follow_outcome({**follow, "target_ts": follow[field]}, snap)
                records.append({"target": target, "rule": rule, "lag_s": lag,
                                **{k: follow[k] for k in ("leader_wallet", "conditionId", "outcome_side",
                                                          "trade_ts", "mid", "stub_fill", "leader_price",
                                                          "payout", "stub_return_pct", "floor_return_pct")},
                                "before_scramble_fix": follow[field] < SCRAMBLE_FIX.timestamp(),
                                **outcome})
    for target in TARGETS:
        for rule, lag in VARIANTS:
            rows = [r for r in records if r["target"] == target and r["rule"] == rule and r["lag_s"] == lag]
            variants[f"{target}|{rule}|{lag}s"] = summarize(rows)
    logger.info("Scan finished in %.0fs: %s", time.monotonic() - started, dict(counts))
    for name, summary in variants.items():
        logger.info("%s: aligned=%d stub_top=%s leader_top=%s fillable=%d returns=%s", name,
                    summary["aligned_follows"], summary["best_ask_at_or_below_stub"]["pct"],
                    summary["best_ask_at_or_below_leader_fill"]["pct"], summary["fillable_100usd"],
                    summary["mean_return_pct_on_fillable"])
    result = {
        "schema_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "producer": {"path": "analysis/studies/d1_rebuild/l2_entry_book_audit.py",
                     "sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},
        "design": {"pre_specified": "2026-11-30 (module docstring)", "targets": TARGETS,
                   "variants": [{"rule": r, "lag_s": lag} for r, lag in VARIANTS],
                   "primary": "observation_t_p|both_clocks|60s", "stake_usd": STAKE},
        "inputs": {name: {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                   for name, path in (("days_1_60_ledger", ledger), ("candidate_evidence", evidence))},
        "corpus": {"root": str(corpus), "files": len(files), "listing_sha256": listing.hexdigest(),
                   "labels_trusted_from": LABELS_TRUSTED_FROM, "file_selection": dict(file_counts),
                   "scan_counts": dict(counts)},
        "funnel": dict(funnel),
        "variants": variants,
    }
    return result, records


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--corpus", type=Path, default=Path("/home/azureuser/polymarket/analysis/data/world_cup"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--dry-run", action="store_true", help="report the file selection and stop")
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(args.out.with_suffix(".log"), encoding="utf-8")])
    logging.Formatter.converter = time.gmtime
    result, records = run(args.ledger, args.evidence, args.corpus, args.workers, args.dry_run)
    if args.dry_run:
        logger.info("Dry run: %s", result)
        return 0
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    with gzip.open(args.out.with_name(args.out.stem + "_follows.json.gz"), "wt", encoding="utf-8") as handle:
        json.dump(records, handle)
    logger.info("Wrote %s", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
