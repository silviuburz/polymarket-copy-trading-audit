"""Check one frozen prospective follow per leader against public chain receipts."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import ijson
import requests

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.follow_cap_binding_audit import event_key, load_trades
from analysis.studies.d1_rebuild.leader_inference_audit import sha256_file
from analysis.clients.polygon_resolution import (
    CONDITION_RESOLUTION_TOPIC, CTF_ADDRESS, decode_condition_resolution_log,
)

logger = logging.getLogger("chain_reference")
SIGNATURE = "OrderFilled(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"
V2_SIGNATURE = "OrderFilled(bytes32,address,address,uint8,uint256,uint256,uint256,uint256,bytes32,bytes32)"
EXCHANGES = {
    "0x4bfb41d5b3570defd03c39a9a4d8de6bd8b8982e",
    "0xc5d563a36ae78145c45a50134d48a1215220f80a",
    "0xe111180000d2663c0091e4f400237545b87b996b",
    "0xe2222d279d744050d28e00520010520000310f59",
}
RPC_URLS = ("https://polygon.gateway.tenderly.co", "https://polygon-bor-rpc.publicnode.com")


def rpc(cache: Path, method: str, params: list) -> dict | str:
    identity = hashlib.sha256(json.dumps([method, params], sort_keys=True).encode()).hexdigest()
    path = cache / f"{identity}.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))["result"]
    errors = []
    for url in RPC_URLS:
        try:
            response = requests.post(
                url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                timeout=(15, 40),
            )
            response.raise_for_status()
            result = response.json()
            if result.get("error") or result.get("result") is None:
                raise ValueError(f"RPC {method}: {result.get('error', 'null result')}")
        except (requests.RequestException, ValueError) as error:
            errors.append(f"{url}: {error}")
            logger.warning("RPC endpoint failed for %s: %s", method, error)
            continue
        path.write_text(json.dumps({
            "url": url, "method": method, "params": params, "result": result["result"],
            "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }, indent=2) + "\n", encoding="utf-8")
        return result["result"]
    raise RuntimeError("No public receipt source: " + "; ".join(errors))


def decode_wallet_leg(
    log: dict, wallet: str, asset: str, topic: str, v2_topic: str | None = None,
) -> list[dict]:
    topics = log.get("topics", [])
    if len(topics) != 4 or str(log.get("address", "")).lower() not in EXCHANGES:
        return []
    data = bytes.fromhex(log["data"].removeprefix("0x"))
    if v2_topic is not None and topics[0].lower() == v2_topic.lower():
        if len(data) != 224:
            raise ValueError("V2 OrderFilled data must contain seven ABI words")
        words = [int.from_bytes(data[i:i + 32], "big") for i in range(0, len(data), 32)]
        side, token, maker_amount, taker_amount, *_ = words
        if side not in (0, 1):
            raise ValueError("V2 order side is not BUY or SELL")
        if ("0x" + topics[2][-40:]).lower() != wallet.lower() or token != int(asset):
            return []
        if maker_amount <= 0 or taker_amount <= 0:
            raise ValueError("V2 fill amounts must be positive")
        return [{
            "role": "order_owner",
            "side": "BUY" if side == 0 else "SELL",
            "price": maker_amount / taker_amount if side == 0 else taker_amount / maker_amount,
        }]
    if topics[0].lower() != topic.lower():
        return []
    if len(data) != 160:
        raise ValueError("OrderFilled data must contain five ABI words")
    words = [int.from_bytes(data[i:i + 32], "big") for i in range(0, len(data), 32)]
    maker_asset, taker_asset, maker_amount, taker_amount, _fee = words
    matches = []
    for role, address, offered, received, paid, obtained in (
        ("maker", "0x" + topics[2][-40:], maker_asset, taker_asset, maker_amount, taker_amount),
        ("taker", "0x" + topics[3][-40:], taker_asset, maker_asset, taker_amount, maker_amount),
    ):
        if address.lower() != wallet.lower():
            continue
        if offered == 0 and received == int(asset) and obtained > 0:
            matches.append({"role": role, "side": "BUY", "price": paid / obtained})
        elif received == 0 and offered == int(asset) and paid > 0:
            matches.append({"role": role, "side": "SELL", "price": obtained / paid})
    return matches


def first_block_at_or_after(timestamp: int, lower: int, upper: int, block_time) -> int:
    if block_time(lower) > timestamp or block_time(upper) < timestamp:
        raise ValueError("timestamp is outside the supplied chain block range")
    while lower < upper:
        midpoint = (lower + upper) // 2
        if block_time(midpoint) < timestamp:
            lower = midpoint + 1
        else:
            upper = midpoint
    return lower


def settlement_reference(cache: Path, row: dict, trade_block: int,
                         latest: int, reference_payouts: list[float]) -> dict:
    def block_time(number):
        return int(rpc(cache, "eth_getBlockByNumber", [hex(number), False])["timestamp"], 16)

    candidate = first_block_at_or_after(int(row["resolution_ts"]), trade_block, latest, block_time)
    logs = rpc(cache, "eth_getLogs", [{
        "address": CTF_ADDRESS,
        "fromBlock": hex(max(0, candidate-64)),
        "toBlock": hex(candidate+64),
        "topics": [CONDITION_RESOLUTION_TOPIC, row["conditionId"]],
    }])
    events = [decode_condition_resolution_log(log) for log in logs]
    events = [event for event in events if not event["removed"]]
    if len(events) != 1:
        raise ValueError("settlement reference requires exactly one canonical condition-resolution log")
    event = events[0]
    timestamp = block_time(event["block_number"])
    return {
        "clock_matches": timestamp == int(row["resolution_ts"]),
        "payouts_match": event["outcomes_by_index"] == reference_payouts,
        "chain_resolution_ts": timestamp,
        "reported_resolution_ts": int(row["resolution_ts"]),
        "payouts": event["outcomes_by_index"],
        "reference_payouts": reference_payouts,
        "event_sha256": hashlib.sha256(json.dumps(event,sort_keys=True).encode()).hexdigest(),
    }


def read_contract(cache: Path, address: str, signature: str,
                  words: list[int], block: str) -> int:
    if any(not isinstance(word,int) or not 0 <= word < 2**256 for word in words):
        raise ValueError("contract arguments must be uint256 or bytes32 words")
    selector=rpc(cache,"web3_sha3",["0x"+signature.encode().hex()])[:10]
    result=rpc(cache,"eth_call",[{
        "to":address,"data":selector+"".join(f"{word:064x}" for word in words),
    },block])
    if not isinstance(result,str) or not result.startswith("0x") or len(result)!=66:
        raise ValueError("expected one ABI word from token derivation")
    return int(result,16)


def token_reference(cache: Path, exchange: str, condition: str, index: int,
                    asset: str, block: str) -> dict:
    collateral=read_contract(cache,exchange,"getCtfCollateral()",[],block)
    if not 0 < collateral < 2**160:
        raise ValueError("exchange returned an invalid CTF collateral address")
    collection=read_contract(
        cache,CTF_ADDRESS,"getCollectionId(bytes32,bytes32,uint256)",
        [0,int(condition,16),1<<index],block,
    )
    position=read_contract(
        cache,CTF_ADDRESS,"getPositionId(address,bytes32)",
        [collateral,collection],block,
    )
    return {
        "outcome_index":index,"token_matches":position==int(asset),
        "derived_token_sha256":hashlib.sha256(str(position).encode()).hexdigest(),
        "raw_token_sha256":hashlib.sha256(asset.encode()).hexdigest(),
        "parameter_block":block,
    }


def wallet_for_reference(receipt: dict,digest: str,topic: str,v2_topic: str) -> str:
    matches=set()
    for log in receipt["logs"]:
        topics=log.get("topics",[])
        if log.get("address","").lower() not in EXCHANGES or len(topics)<4 or topics[0] not in (topic,v2_topic):
            continue
        for value in topics[2:4]:
            wallet=("0x"+value[-40:]).lower()
            if hashlib.sha256(wallet.encode()).hexdigest()==digest:
                matches.add(wallet)
    if len(matches)!=1:
        raise ValueError("public reference does not identify a unique receipt wallet")
    return matches.pop()


def verify_reference(reference: dict,cache: Path,latest: int,
                     topic: str,v2_topic: str,number: int) -> dict:
    index=reference["outcome_index"]
    if type(index) is not int or index not in (0,1) or sorted(reference["reference_payouts"])!=[0,1]:
        raise ValueError("chain reference requires a binary index and one-hot payout")
    receipt=rpc(cache,"eth_getTransactionReceipt",[reference["transaction_hash"]])
    if not isinstance(receipt,dict):
        raise ValueError("reference transaction receipt is unavailable")
    wallet=wallet_for_reference(receipt,reference["wallet_sha256"],topic,v2_topic)
    block=rpc(cache,"eth_getBlockByNumber",[receipt["blockNumber"],False])
    legs=[
        dict(leg,exchange=log["address"]) for log in receipt["logs"]
        for leg in decode_wallet_leg(log,wallet,reference["asset"],topic,v2_topic)
    ]
    side=reference["side"]
    token_checks=[
        token_reference(cache,exchange,reference["conditionId"],index,
                        reference["asset"],receipt["blockNumber"])
        for exchange in sorted({leg["exchange"] for leg in legs if leg["side"]==side})
    ]
    settlement=settlement_reference(
        cache,reference,int(receipt["blockNumber"],16),latest,reference["reference_payouts"],
    )
    return {
        "panel_event":number,"reference":reference,
        "receipt_sha256":hashlib.sha256(json.dumps(receipt,sort_keys=True,separators=(",",":")).encode()).hexdigest(),
        "receipt_success":int(receipt["status"],16)==1,
        "block_time_matches":int(block["timestamp"],16)==reference["trade_ts"],
        "wallet_token_side_matches":any(leg["side"]==side for leg in legs),
        "matching_wallet_legs":len(legs),
        "matching_roles":sorted({leg["role"] for leg in legs if leg["side"]==side}),
        "raw_side":side,"block_ts":int(block["timestamp"],16),"raw_ts":reference["trade_ts"],
        "settlement":settlement,
        "token_derivation_matches":bool(token_checks) and all(check["token_matches"] for check in token_checks),
        "token_derivation":token_checks,
    }


def reference_digest(checks: list[dict]) -> str:
    return hashlib.sha256(json.dumps([row["reference"] for row in checks],
                                    sort_keys=True,separators=(",",":")).encode()).hexdigest()


def result_fields(checks: list[dict]) -> dict:
    if not checks:
        raise ValueError("chain reference requires a nonempty event set")
    fields=("receipt_success","block_time_matches","wallet_token_side_matches","token_derivation_matches")
    owners={row["reference"]["wallet_sha256"] for row in checks}
    return {
        "n_events":len(checks),"n_source_wallets":len(owners),
        "reference_spec_sha256":reference_digest(checks),
        "matches":{field:sum(row[field] for row in checks) for field in fields},
        "settlement_matches":{field:sum(row["settlement"][field] for row in checks)
                              for field in ("clock_matches","payouts_match")},
        "checks":checks,
        "all_match":len(owners)==len(checks) and all(row[field] for row in checks for field in fields) and all(
            row["settlement"][field] for row in checks for field in ("clock_matches","payouts_match")
        ),
    }


def run_public(report_path: Path,cache: Path) -> dict:
    source=json.loads(report_path.read_text(encoding="utf-8"))
    cache.mkdir(parents=True,exist_ok=True)
    latest=source["reference_head_block"]
    topic=rpc(cache,"web3_sha3",["0x"+SIGNATURE.encode().hex()])
    v2_topic=rpc(cache,"web3_sha3",["0x"+V2_SIGNATURE.encode().hex()])
    checks=[]
    for number,row in enumerate(source["checks"],1):
        checks.append(verify_reference(row["reference"],cache,latest,topic,v2_topic,number))
        logger.info("Public chain reference event=%d/%d",number,len(source["checks"]))
    return {
        "schema_version":1,"generated_at":datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "producer_sha256":sha256_file(Path(__file__)),
        "scope":"Recheck from public transaction and minimized source specifications; no author wallet histories or SQLite stores.",
        "reference_head_block":latest,**result_fields(checks),
    }


def run(root: Path, cache: Path) -> dict:
    ledger_path = root / "analysis/metrics_v2/oos_condition_map_sqlite_60d/complete_wallets_ledger.json.gz"
    tape_path = root / "analysis/data/oos_trade_tape_v2/2026-05-23_to_2026-07-21/summary.json"
    rows = [row for row in load_trades(ledger_path) if row["price_source"] == "oracle_history"]
    groups = defaultdict(list)
    for row in rows:
        groups[row["leader_wallet"]].append(row)
    selected = [
        min(group, key=lambda row: hashlib.sha256(
            json.dumps(event_key(row)).encode() + b"chain-reference-20261024"
        ).digest())
        for _, group in sorted(groups.items())
    ]
    tape = json.loads(tape_path.read_text(encoding="utf-8"))
    event_store = root / "analysis/data/oos_event_store_60d_v1.sqlite"
    with sqlite3.connect(event_store.as_uri() + "?mode=ro", uri=True) as connection:
        side_counts = dict(connection.execute("SELECT side, COUNT(*) FROM trade_events GROUP BY side"))
    paths = {row["wallet"].lower(): Path(row["artifact"]) for row in tape["wallets"]}
    cache.mkdir(parents=True, exist_ok=True)
    topic = rpc(cache, "web3_sha3", ["0x" + SIGNATURE.encode().hex()])
    v2_topic = rpc(cache, "web3_sha3", ["0x" + V2_SIGNATURE.encode().hex()])
    latest = int(rpc(cache, "eth_blockNumber", []), 16)
    condition_store = root / "analysis/data/condition_resolution_map_v2.sqlite"
    checks = []
    for number, row in enumerate(selected, 1):
        path = paths[row["leader_wallet"].lower()]
        if not path.is_absolute():
            path = root / path
        raw = []
        with gzip.open(path, "rb") as handle:
            for trade in ijson.items(handle, "trades.item", use_float=True):
                if (int(trade["timestamp"]), str(trade["conditionId"]).lower(),
                    str(trade["outcome"])) == (
                    int(row["trade_ts"]), row["conditionId"].lower(), row["outcome_side"],
                ):
                    raw.append(trade)
        identities = {(trade["transactionHash"], trade["asset"], trade["side"]) for trade in raw}
        if len(identities) != 1:
            raise ValueError(f"reference event {number} has ambiguous raw receipt identity")
        transaction, asset, side = identities.pop()
        indices={int(trade["outcomeIndex"]) for trade in raw}
        if len(indices)!=1:
            raise ValueError("chain reference event has ambiguous outcome index")
        index=indices.pop()
        if index not in (0,1):
            raise ValueError("chain reference requires binary outcome indices")
        with sqlite3.connect(condition_store.as_uri() + "?mode=ro",uri=True) as connection:
            vector_json = connection.execute(
                "SELECT outcomes_by_index_json FROM condition_records WHERE condition_id=?",
                (row["conditionId"].lower(),),
            ).fetchone()[0]
        reference={
            "transaction_hash":transaction,"wallet_sha256":hashlib.sha256(row["leader_wallet"].lower().encode()).hexdigest(),
            "conditionId":row["conditionId"].lower(),"asset":asset,"side":side,"outcome_index":index,
            "trade_ts":int(row["trade_ts"]),"resolution_ts":int(row["resolution_ts"]),
            "reference_payouts":json.loads(vector_json),
        }
        checks.append(verify_reference(reference,cache,latest,topic,v2_topic,number))
        logger.info("Chain reference event=%d/%d matched=%s", number, len(selected),
                    checks[-1]["wallet_token_side_matches"])
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "design": "One deterministic hashed-event selection per observed prospective leader; post-window diagnostic, not a random venue sample.",
        "scope": "Legacy USDC-token wallet legs or V2 explicit order-owner side/token fields; not universal maker/taker attribution, feed receipt time, executable quotes, or latent identity.",
        "source_ledger_sha256": sha256_file(ledger_path),
        "source_tape_sha256": sha256_file(tape_path),
        "source_event_store_sha256": sha256_file(event_store),
        "source_condition_store_sha256": sha256_file(condition_store),
        "source_trade_side_counts": side_counts,
        "producer_sha256": sha256_file(Path(__file__)),
        "event_signature": SIGNATURE,
        "event_topic": topic,
        "v2_event_signature": V2_SIGNATURE,
        "v2_event_topic": v2_topic,
        "reference_head_block":latest,
        "decoder_sources": [
            "https://github.com/Polymarket/ctf-exchange/blob/main/src/exchange/interfaces/ITrading.sol",
            "https://github.com/Polymarket/ctf-exchange-v2/blob/main/src/exchange/interfaces/ITrading.sol",
            "https://github.com/Polymarket/ctf-exchange-v2/blob/main/src/exchange/libraries/Structs.sol",
            "https://github.com/Polymarket/ctf-exchange-v2#deployed-contracts",
            "https://github.com/Polymarket/ctf-exchange-v2/blob/main/src/exchange/mixins/Assets.sol",
        ],
        **result_fields(checks),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--data-root",type=Path)
    mode.add_argument("--reference-report",type=Path)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(args.out.with_suffix(".log"), encoding="utf-8")],
    )
    args.out.write_text(json.dumps({
        "schema_version":1,"run_status":"in_progress","all_match":False,
        "producer_sha256":sha256_file(Path(__file__)),
    },indent=2)+"\n",encoding="utf-8")
    result = (
        run(args.data_root.resolve(),args.cache) if args.data_root is not None
        else run_public(args.reference_report,args.cache)
    )
    result["run_status"] = "completed"
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    logger.info("Chain reference finished all_match=%s", result["all_match"])
    return 0 if result["all_match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
