"""Re-pull the Days 1-60 wallet histories through Data API v2 (FRL revision, Sections 5 and 6).

Section 6.1 of the pre-specification (commit 18755d8): for the 1,054 wallets, pull the BUY
trade records and the positions that the Days 1-60 pipeline uses. The v1 records were BUY rows
with ``takerOnly=true`` (the ``selection_semantics`` of every v1 wallet artifact), so the
primary pull uses the same filter. Amendment A9 (2026-12-02, before any re-pull data existed):

* the trade window starts on 2025-11-24, 90 days before the first lookback (2026-02-22), so
  that the Section 5.1 rebuild sees the earlier buys of positions that settled in a lookback.
  The Section 6.2 comparison uses only the v1 dates;
* a second pull keeps all BUY fill legs (``taker_only=false``) for a Section 5.1 sensitivity.
  Position average prices include maker buys, which taker rows leave out.

Modes:

* ``taker_positions``: taker BUY trades (streamed to ``trades_taker/``) and every position
  state (``positions/``);
* ``all_legs``: all BUY fill legs (streamed to ``trades_all/``).

Trades are written page by page, so memory stays small for the largest wallets. A wallet is
complete when its header file exists; a stopped run skips complete wallets. Outputs hold real
addresses and stay on the VM. Log lines name wallets only by their index in the sorted list.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import shutil
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from analysis.clients.data_api_v2 import APIContractError, DataAPIv2, normalize_trade, trade_identity
from analysis.studies.d1_rebuild.frl_r1_book_extract import PRESPEC_COMMIT

logger = logging.getLogger("frl_r1_v2_repull")

START = 1763942400  # 2025-11-24T00:00:00Z (Amendment A9)
LOOKBACK_START = 1771718400  # 2026-02-22T00:00:00Z
END = 1784678399  # 2026-07-21T23:59:59Z
MIN_FREE_GB = 8
MODES = {
    "taker_positions": {"taker_only": True, "trades_dir": "trades_taker", "positions": True},
    "all_legs": {"taker_only": False, "trades_dir": "trades_all", "positions": False},
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_wallets(store: Path) -> list[str]:
    with sqlite3.connect(f"file:{store}?mode=ro", uri=True) as connection:
        return [str(row[0]).lower() for row in connection.execute("SELECT wallet FROM source_wallets ORDER BY wallet")]


def stream_trades(api: DataAPIv2, wallet: str, start: int, end: int, taker_only: bool, path: Path) -> dict:
    """Write the wallet's BUY trades as gzip JSON lines; check every row against the filters."""
    filters = {"start": start, "end": end, "limit": 500, "taker_only": str(taker_only).lower(),
               "user": wallet, "side": "BUY"}
    seen: set[bytes] = set()
    pages = rows = duplicates = 0
    lowest = highest = None
    temporary = path.with_name(path.name + ".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8") as handle:
        for batch, _ in api.pages("trades", filters):
            pages += 1
            for raw in batch:
                row = normalize_trade(raw)
                if row["proxyWallet"] != wallet:
                    raise APIContractError("trade page broadened beyond the requested wallet")
                if row["side"] != "BUY" or not start <= row["timestamp"] <= end:
                    raise APIContractError("trade page violated its fixed time/side filters")
                key = hashlib.blake2b(json.dumps(trade_identity(row)).encode(), digest_size=16).digest()
                if key in seen:
                    duplicates += 1
                    continue
                seen.add(key)
                rows += 1
                lowest = row["timestamp"] if lowest is None else min(lowest, row["timestamp"])
                highest = row["timestamp"] if highest is None else max(highest, row["timestamp"])
                handle.write(json.dumps(row, separators=(",", ":")) + "\n")
    temporary.replace(path)
    return {"complete": True, "pages": pages, "rows": rows, "duplicate_rows": duplicates,
            "first_timestamp": lowest, "last_timestamp": highest, "filters": filters}


def collect(wallet: str, index: int, out: Path, mode: str) -> dict:
    spec = MODES[mode]
    header_path = out / mode / "wallets" / f"{wallet}.json"
    if header_path.exists():
        header = json.loads(header_path.read_text())
        return {**header["counts"], "index": index, "reused": True}
    if shutil.disk_usage(out).free < MIN_FREE_GB * 1024 ** 3:
        raise OSError(f"disk guard: less than {MIN_FREE_GB} GiB free")
    api = DataAPIv2()
    started = time.monotonic()
    trades_path = out / mode / spec["trades_dir"] / f"{wallet}.jsonl.gz"
    header = {"schema_version": 1, "wallet": wallet, "mode": mode, "window": [START, END],
              "prespecification_commit": PRESPEC_COMMIT, "captured_at": utc_now()}
    header["trade_collection"] = stream_trades(api, wallet, START, END, spec["taker_only"], trades_path)
    header["trades_sha256"] = sha256_file(trades_path)
    counts = {"trades": header["trade_collection"]["rows"]}
    if spec["positions"]:
        positions, meta = api.positions(wallet)
        positions_path = out / mode / "positions" / f"{wallet}.json.gz"
        temporary = positions_path.with_name(positions_path.name + ".tmp")
        with gzip.open(temporary, "wt", encoding="utf-8") as handle:
            json.dump({"wallet": wallet, "positions": positions}, handle, separators=(",", ":"))
        temporary.replace(positions_path)
        header["position_collection"] = meta
        header["positions_sha256"] = sha256_file(positions_path)
        counts["positions"] = len(positions)
    header["requests"] = api.calls
    header["elapsed_seconds"] = round(time.monotonic() - started, 3)
    header["counts"] = {**counts, "requests": api.calls, "seconds": header["elapsed_seconds"]}
    temporary = header_path.with_name(header_path.name + ".tmp")
    temporary.write_text(json.dumps(header, indent=1, sort_keys=True))
    temporary.replace(header_path)
    return {**header["counts"], "index": index, "reused": False}


def run(args) -> int:
    wallets = load_wallets(args.wallet_store)
    if args.limit:
        wallets = wallets[: args.limit]
    spec = MODES[args.mode]
    for sub in ("wallets", spec["trades_dir"], *(("positions",) if spec["positions"] else ())):
        (args.out / args.mode / sub).mkdir(parents=True, exist_ok=True)
    logger.info("pre-specification %s, amendment A9; mode %s; window %s to %s; wallets %d; workers %d",
                PRESPEC_COMMIT, args.mode, datetime.fromtimestamp(START, timezone.utc).date(),
                datetime.fromtimestamp(END, timezone.utc).date(), len(wallets), args.workers)
    started = time.monotonic()
    done, failures, totals = 0, [], {"trades": 0, "positions": 0, "requests": 0}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(collect, wallet, index, args.out, args.mode): (index, wallet)
                   for index, wallet in enumerate(wallets)}
        for future in as_completed(futures):
            index, wallet = futures[future]
            done += 1
            try:
                result = future.result()
            except Exception as exc:  # recorded; the next run retries the wallet
                failures.append({"index": index, "wallet": wallet, "error_type": type(exc).__name__,
                                 "error": str(exc)[:300]})
                logger.error("[%d/%d] wallet #%d failed: %s: %s", done, len(wallets), index,
                             type(exc).__name__, str(exc)[:160].replace(wallet, "<wallet>"))
                continue
            for key in totals:
                totals[key] += result.get(key, 0)
            elapsed = time.monotonic() - started
            logger.info("[%d/%d] wallet #%d trades=%d positions=%s requests=%d %.1fs reused=%s; "
                        "elapsed %.1f min; ETA %.1f min", done, len(wallets), index, result["trades"],
                        result.get("positions", "-"), result["requests"], result["seconds"],
                        result["reused"], elapsed / 60, elapsed / done * (len(wallets) - done) / 60)
    summary = {"mode": args.mode, "window": [START, END], "prespecification_commit": PRESPEC_COMMIT,
               "wallet_store_sha256": sha256_file(args.wallet_store), "requested_wallets": len(wallets),
               "completed_wallets": len(wallets) - len(failures), "failures": failures, "totals": totals,
               "elapsed_seconds": round(time.monotonic() - started, 1), "finished_at": utc_now()}
    (args.out / args.mode / "COLLECTION.json").write_text(json.dumps(summary, indent=1))
    logger.info("DONE mode=%s completed=%d failed=%d totals=%s", args.mode, summary["completed_wallets"],
                len(failures), totals)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--wallet-store", type=Path, required=True,
                        help="v1 event store; its source_wallets table lists the 1,054 wallets")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--mode", choices=sorted(MODES), required=True)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(args.out / f"repull_{args.mode}.log"),
                                  logging.StreamHandler(sys.stdout)])
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
