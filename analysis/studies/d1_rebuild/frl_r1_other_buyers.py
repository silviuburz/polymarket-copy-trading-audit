"""Other buyers' trades after the target delay (pre-specification Section 3; deviation D2).

Reads the Data API v2 market feeds saved by ``frl_r1_market_trades.py``. For each of the 1,470
Days 1-60 trades, buyer legs are feed rows with side BUY for the trade's token, excluding the
leader's own wallet: all fill legs (``all_legs``, primary) and taker legs (``taker_only``,
sensitivity; amendment A1 shows them side by side). Windows: W1 = [t+Delta, t+Delta + 5 min],
W2 = [t+Delta, t+Delta + 15 min], W3 = [t_p, t_p + 5 min]. Per trade and window: the number of
legs, shares, the volume-weighted price, the lowest price, and the return at the volume-weighted
price. The script also records the fill evidence of Section 4.3: fills in either token of the
condition after t_p and before t_r.

The leader's address comes from a private alias map on the VM; no address is written out.

With ``--receipts``, the script runs the Section 3.2 check instead: 20 buyer legs, drawn with the
seed from the legs that Section 3 uses (trades without a usable R1 book; windows W1-W3; all
legs), are compared with their Polygon transaction receipts: the transaction succeeded, the
block time equals the feed time, and the buyer received the trade's token from the Conditional
Tokens contract (TransferSingle or TransferBatch) in at least the feed's size. Transaction
hashes are written only as salted SHA-256 digests.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import random
import sys
import time
from collections import Counter
from pathlib import Path

from analysis.studies.d1_rebuild.frl_r1_book_check import PREMIUM, holding_band, period, returns
from analysis.studies.d1_rebuild.frl_r1_book_extract import EVIDENCE_SHA256, LEDGER_SHA256, PRESPEC_COMMIT, require_hash
from analysis.studies.d1_rebuild.l2_entry_book_audit import load_follows

logger = logging.getLogger("frl_r1_other_buyers")

WINDOWS = {"W1": ("entry_ts", 0, 300), "W2": ("entry_ts", 0, 900), "W3": ("observation_ts", 0, 300)}
MODES = ("all_legs", "taker_only")
SEED = 20261202
RECEIPT_SAMPLE = 20
CTF = "0x4d97dcd97ec945f40cf65f87097ace5ea0476045"
TRANSFER_SINGLE = "TransferSingle(address,address,address,uint256,uint256)"
TRANSFER_BATCH = "TransferBatch(address,address,address,uint256[],uint256[])"


def buyer_legs(rows: list[dict], token: str, exclude_wallet: str, start: int, end: int) -> list[dict]:
    return [r for r in rows if r["asset"] == token and r["side"] == "BUY" and r["proxyWallet"] != exclude_wallet
            and start <= r["timestamp"] <= end and r["size"] > 0 and 0 < r["price"] < 1]


def leg_summary(legs: list[dict], stub: float, payout: float) -> dict:
    if not legs:
        return {"legs": 0}
    shares = sum(r["size"] for r in legs)
    vwap = sum(r["price"] * r["size"] for r in legs) / shares
    low = min(r["price"] for r in legs)
    return {"legs": len(legs), "shares": shares, "vwap": vwap, "min_price": low,
            "vwap_le_stub": vwap <= stub + 1e-12, "min_le_stub": low <= stub + 1e-12,
            "vwap_return_pct": returns(payout, vwap)}


def token_transfers(receipt: dict, topic) -> list[tuple[str, str, int, int]]:
    """(from, to, token id, amount) of every Conditional Tokens transfer in a receipt."""
    single, batch = topic(TRANSFER_SINGLE), topic(TRANSFER_BATCH)
    word = lambda data, at: int.from_bytes(data[at: at + 32], "big")
    out = []
    for log in receipt["logs"]:
        if log["address"].lower() != CTF or not log["topics"] or log["topics"][0] not in (single, batch):
            continue
        sender, receiver = "0x" + log["topics"][2][-40:], "0x" + log["topics"][3][-40:]
        data = bytes.fromhex(log["data"][2:])
        if log["topics"][0] == single:
            out.append((sender, receiver, word(data, 0), word(data, 32)))
            continue
        ids_at, values_at = word(data, 0), word(data, 32)
        ids = [word(data, ids_at + 32 * (i + 1)) for i in range(word(data, ids_at))]
        values = [word(data, values_at + 32 * (i + 1)) for i in range(word(data, values_at))]
        out += [(sender, receiver, token, value) for token, value in zip(ids, values, strict=True)]
    return out


def check_receipt(leg: dict, receipt: dict, block_ts: int, topic) -> dict:
    received = sum(value for _, to, token, value in token_transfers(receipt, topic)
                   if token == int(leg["asset"]) and to == leg["proxyWallet"]) / 1e6
    return {"status_ok": int(receipt["status"], 16) == 1, "block_time_equals_feed": block_ts == leg["timestamp"],
            "buyer_received_token": received > 0, "received_at_least_feed_size": received >= leg["size"] - 1e-6,
            "received_equals_feed_size": abs(received - leg["size"]) <= 1e-6}


def run_receipts(args) -> int:
    from analysis.studies.d1_rebuild.frl_r1_entry_timing import RPC, topic

    require_hash(args.ledger, LEDGER_SHA256)
    require_hash(args.evidence, EVIDENCE_SHA256)
    follows = load_follows(args.ledger, args.evidence)
    aliases = json.loads(args.alias_map.read_text(encoding="utf-8"))
    with gzip.open(args.book_records, "rt", encoding="utf-8") as handle:
        usable = {(r["leader_wallet"], r["conditionId"], r["outcome_side"], r["trade_ts"])
                  for r in json.load(handle)["records"] if r["results"]["R1@t_p"]["status"] == "usable"}
    pool = {}
    for follow in follows:
        if (follow["leader_wallet"], follow["conditionId"], follow["outcome_side"], follow["trade_ts"]) in usable:
            continue
        with gzip.open(args.feeds / f"{follow['conditionId']}.json.gz", "rt", encoding="utf-8") as handle:
            rows = json.load(handle)["all_legs"]
        for field, lo, hi in WINDOWS.values():
            for leg in buyer_legs(rows, follow["token"], aliases[follow["leader_wallet"]],
                                  follow[field] + lo, follow[field] + hi):
                key = (leg["transactionHash"], leg["asset"], leg["proxyWallet"], leg["timestamp"], leg["price"], leg["size"])
                pool[key] = leg
    keys = sorted(pool)
    sample = [pool[key] for key in random.Random(SEED).sample(keys, min(RECEIPT_SAMPLE, len(keys)))]
    logger.info("pre-specification %s, Section 3.2; buyer legs in the pool %d; sample %d", PRESPEC_COMMIT,
                len(keys), len(sample))
    rpc, salt, checks = RPC(), hashlib.sha256(str(SEED).encode()).hexdigest(), []
    for index, leg in enumerate(sample, 1):
        receipt = rpc.post("eth_getTransactionReceipt", [leg["transactionHash"]])
        stamps = {int(log["blockTimestamp"], 16) for log in receipt["logs"] if log.get("blockTimestamp")}
        block_ts = stamps.pop() if len(stamps) == 1 else int(
            rpc.post("eth_getBlockByNumber", [receipt["blockNumber"], False])["timestamp"], 16)
        result = check_receipt(leg, receipt, block_ts, topic)
        checks.append({"tx_sha256": hashlib.sha256((salt + leg["transactionHash"]).encode()).hexdigest(),
                       "block": int(receipt["blockNumber"], 16), "feed_price": leg["price"], "feed_size": leg["size"],
                       **result})
        logger.info("[%d/%d] %s", index, len(sample), result)
    summary = {name: sum(check[name] for check in checks) for name in
               ("status_ok", "block_time_equals_feed", "buyer_received_token", "received_at_least_feed_size",
                "received_equals_feed_size")}
    output = {"prespecification_commit": PRESPEC_COMMIT, "section": "3.2", "deviation": "D2 (Data API v2 market feed)",
              "seed": SEED, "pool_size": len(keys), "rpc": rpc.url, "salt": "sha256(str(seed))",
              "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "summary": summary, "checks": checks}
    args.out.write_text(json.dumps(output, indent=1), encoding="utf-8")
    logger.info("summary %s; wrote %s", summary, args.out)
    return 0


def summarize(document: dict, book_document: dict, variant: str = "R1@t_p") -> dict:
    """Section 3.4 outputs for trades without a usable book (and all trades, for context)."""
    from analysis.studies.d1_rebuild.methods_expansion_simulator import return_summary

    key = lambda r: (r["leader_wallet"], r["conditionId"], r["outcome_side"], r["trade_ts"])
    status = {key(r): r["results"][variant]["status"] for r in book_document["records"]}
    out = {}
    for population in ("no_usable_book", "all"):
        chosen = [r for r in document["records"] if population == "all" or status[key(r)] != "usable"]
        for group in ("all", "G1", "G2"):
            rows = [r for r in chosen if group == "all" or r["group"] == group]
            cell = {"trades": len(rows)}
            for window in WINDOWS:
                for mode in MODES:
                    hits = [r for r in rows if r["windows"][f"{window}:{mode}"]["legs"] > 0]
                    s = [r["windows"][f"{window}:{mode}"] for r in hits]
                    cell[f"{window}:{mode}"] = {
                        "with_buyer_legs": len(hits),
                        "share_with_buyer_legs": len(hits) / len(rows) if rows else None,
                        "share_vwap_le_stub": (sum(x["vwap_le_stub"] for x in s) / len(s)) if s else None,
                        "share_min_le_stub": (sum(x["min_le_stub"] for x in s) / len(s)) if s else None,
                        "vwap_returns": return_summary(
                            [{"unit": r["leader_wallet"], "v": x["vwap_return_pct"]} for r, x in zip(hits, s)], "v"),
                        "stub_returns_same_trades": return_summary(
                            [{"unit": r["leader_wallet"], "v": r["stub_return_pct"]} for r in hits], "v"),
                        "floor_returns_same_trades": return_summary(
                            [{"unit": r["leader_wallet"], "v": r["floor_return_pct"]} for r in hits], "v"),
                    }
            cell["with_fills_after_entry_before_settlement"] = sum(r["fills_after_entry_before_settlement"] > 0 for r in rows)
            out[f"{population}:{group}"] = cell
    return out


def run(args) -> int:
    require_hash(args.ledger, LEDGER_SHA256)
    require_hash(args.evidence, EVIDENCE_SHA256)
    follows = load_follows(args.ledger, args.evidence)
    aliases = json.loads(args.alias_map.read_text(encoding="utf-8"))
    counts = Counter(f["leader_wallet"] for f in follows)
    top_two = {wallet for wallet, _ in counts.most_common(2)}
    feeds: dict[str, dict] = {}
    records = []
    for follow in follows:
        market = follow["conditionId"]
        if market not in feeds:
            with gzip.open(args.feeds / f"{market}.json.gz", "rt", encoding="utf-8") as handle:
                feeds[market] = json.load(handle)
        feed = feeds[market]
        leader = aliases[follow["leader_wallet"]]
        stub = follow["mid"] + PREMIUM
        record = {
            "leader_wallet": follow["leader_wallet"], "conditionId": market, "outcome_side": follow["outcome_side"],
            "trade_ts": follow["trade_ts"], "token": follow["token"],
            "group": "G1" if follow["leader_wallet"] in top_two else "G2",
            "period": period(follow["observation_ts"]),
            "holding_band": holding_band(follow["resolution_ts"] - follow["observation_ts"]),
            "mid": follow["mid"], "leader_price": follow["leader_price"], "payout": follow["payout"],
            "stub_return_pct": returns(follow["payout"], stub),
            "floor_return_pct": returns(follow["payout"], max(stub, follow["leader_price"])),
            "windows": {},
        }
        for window, (field, lo, hi) in WINDOWS.items():
            start = follow[field] + lo
            for mode in MODES:
                legs = buyer_legs(feed[mode], follow["token"], leader, start, follow[field] + hi)
                record["windows"][f"{window}:{mode}"] = leg_summary(legs, stub, follow["payout"])
        after = [r for r in feed["all_legs"] if follow["observation_ts"] < r["timestamp"] < follow["resolution_ts"]]
        record["fills_after_entry_before_settlement"] = len(after)
        record["first_fill_after_entry_s"] = (min(r["timestamp"] for r in after) - follow["observation_ts"]) if after else None
        records.append(record)
    output = {"prespecification_commit": PRESPEC_COMMIT, "deviation": "D2 (Data API v2 market feed)",
              "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "inputs": {"ledger_sha256": LEDGER_SHA256, "evidence_sha256": EVIDENCE_SHA256}, "records": records}
    with gzip.open(args.out, "wt", encoding="utf-8") as handle:
        json.dump(output, handle, sort_keys=True)
    primary = Counter(r["windows"]["W1:all_legs"]["legs"] > 0 for r in records)
    logger.info("trades %d; with buyer legs in W1 (all legs) %d; wrote %s", len(records), primary[True], args.out)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--feeds", type=Path, required=True, help="market_trades/markets directory")
    parser.add_argument("--alias-map", type=Path, required=True, help="private alias -> address map (VM only)")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--receipts", action="store_true", help="run the Section 3.2 receipt check")
    parser.add_argument("--book-records", type=Path, help="R1 book-check records (needed with --receipts)")
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(args.out.with_suffix("").with_suffix(".log")),
                                  logging.StreamHandler(sys.stdout)])
    logging.Formatter.converter = time.gmtime
    return run_receipts(args) if args.receipts else run(args)


if __name__ == "__main__":
    sys.exit(main())
