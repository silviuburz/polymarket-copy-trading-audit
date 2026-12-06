"""Was the market open and the outcome public at entry? (FRL revision, Section 4)

Pre-specification (commit 18755d8), Section 4, with amendments A3 and A4:

* ``scan`` (VM): reads Polygon logs through a public RPC. For conditions whose oracle is the
  Polymarket UMA CTF adapter, the UMA request id is the condition's questionId. For Neg Risk
  conditions, the chain is followed on-chain: NegRiskAdapter.getOracle(marketId) gives the
  market's operator (two operators occur), operator.oracle() gives the operator's UMA adapter,
  adapter.optimisticOracle() gives the oracle, and the operator's QuestionReported events link
  each questionId to its request id. ProposePrice events of each UMA Optimistic Oracle are
  matched by requester and keccak-256 of the ancillary data. T_prop is the block time
  of the earliest proposal; the earliest proposal with an outcome (not "too early") is kept too.
* ``trades`` (VM): per trade, the Section 4.3 market-open status (an ask in the R1 book at t_p,
  or a fill in either token of the condition between t_p and t_r in the Data API v2 market feed
  of deviation D2) and the Section 4.2 public status (T_prop <= t_p).
* ``summarize`` (local): the Section 4.4 counts and comparisons.

Every step is logged with a UTC timestamp. The outputs hold no wallet addresses.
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
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("frl_r1_entry_timing")

RPC_URL = "https://polygon.gateway.tenderly.co"
UMA_ADAPTER = "0x65070be91477460d8a7aeeb94ef92fe056c2f2a7"
NEG_RISK_ADAPTER = "0xd91e80cf2e7be2e162c6513ced06f1dd0da35296"
PROPOSE_PRICE = "ProposePrice(address,address,bytes32,uint256,bytes,int256,uint256,address)"
QUESTION_REPORTED = "QuestionReported(bytes32,bytes32,bool)"
CHUNK_BLOCKS = 50_000
BLOCKS_PER_DAY = 57_000  # Polygon, May-August 2026 (block 87,600,000 on 05-29; 92,000,000 on 08-14)
MARGIN_DAYS = 30
TOO_EARLY = -(2 ** 255)
ONE = 10 ** 18
OPEN_LABELS = ("open", "no_visible_ask_and_no_later_fill", "cannot_verify")
PUBLIC_LABELS = ("proposal_before_entry", "no_proposal_before_entry", "cannot_verify")


def keccak_hex(data: bytes) -> str:
    from Crypto.Hash import keccak

    digest = keccak.new(digest_bits=256)
    digest.update(data)
    return "0x" + digest.hexdigest()


def topic(signature: str) -> str:
    return keccak_hex(signature.encode())


def pad_address(address: str) -> str:
    return "0x" + "0" * 24 + address.lower().removeprefix("0x")


def decode_propose_price(log: dict) -> dict:
    """Decode the non-indexed fields of a UMA OptimisticOracleV2 ProposePrice log."""
    data = bytes.fromhex(log["data"][2:])
    word = lambda i: data[32 * i: 32 * (i + 1)]
    offset = int.from_bytes(word(2), "big")
    length = int.from_bytes(data[offset: offset + 32], "big")
    ancillary = data[offset + 32: offset + 32 + length]
    return {
        "requester": "0x" + log["topics"][1][-40:],
        "request_id": keccak_hex(ancillary),
        "request_timestamp": int.from_bytes(word(1), "big"),
        "proposed_price": int.from_bytes(word(3), "big", signed=True),
        "expiration_timestamp": int.from_bytes(word(4), "big"),
        "block": int(log["blockNumber"], 16),
        "log_index": int(log["logIndex"], 16),
        "block_ts": int(log["blockTimestamp"], 16),
        "transaction_hash": log["transactionHash"],
    }


def price_code(price: int) -> str:
    """UMA CTF adapter price codes: 1e18 pays outcome index 0, 0 pays index 1, 0.5e18 splits."""
    return {ONE: "index0", 0: "index1", ONE // 2: "split", TOO_EARLY: "too_early"}.get(price, "other")


def payout_code(numerators: list[int]) -> str:
    if numerators[0] > 0 and numerators[1] > 0:
        return "split"
    return "index0" if numerators[0] > 0 else "index1"


def classify_open(book_status: str, fill_rows_after: int | None) -> str:
    """Section 4.3 with the A3 label: open, no visible ask and no later fill, or cannot verify."""
    if book_status in ("thin", "usable") or (fill_rows_after or 0) > 0:
        return "open"
    book_answered = book_status == "empty_ask_side"
    feed_answered = fill_rows_after is not None
    return "no_visible_ask_and_no_later_fill" if book_answered and feed_answered else "cannot_verify"


def classify_public(t_prop: int | None, t_p: int, linked: bool) -> str:
    if not linked:
        return "cannot_verify"
    if t_prop is None:
        return "no_proposal_before_entry"
    return "proposal_before_entry" if t_prop <= t_p else "no_proposal_before_entry"


class RPC:
    def __init__(self, url: str = RPC_URL, delay: float = 0.25, retries: int = 6):
        import requests

        self.session, self.url, self.delay, self.retries = requests.Session(), url, delay, retries
        self.calls = 0

    def post(self, method: str, params: list):
        for attempt in range(self.retries + 1):
            time.sleep(self.delay)
            self.calls += 1
            try:
                response = self.session.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                             "params": params}, timeout=90)
                if response.status_code == 429 or response.status_code >= 500:
                    raise RuntimeError(f"HTTP {response.status_code}")
                payload = response.json()
            except Exception as exc:
                if attempt == self.retries:
                    raise
                logger.warning("rpc %s retry %d: %s", method, attempt + 1, exc)
                time.sleep(min(2 ** attempt, 30))
                continue
            if "error" in payload:
                raise RuntimeError(f"rpc error: {payload['error']}")
            return payload["result"]
        raise RuntimeError("unreachable")

    def call(self, to: str, signature: str, argument: str = "") -> str:
        return self.post("eth_call", [{"to": to, "data": topic(signature)[:10] + argument}, "latest"])

    def logs(self, address: str, topics: list, low: int, high: int) -> list[dict]:
        out, start = [], low
        while start <= high:
            end = min(start + CHUNK_BLOCKS - 1, high)
            out += self._logs_split(address, topics, start, end)
            start = end + 1
        return out

    def _logs_split(self, address: str, topics: list, low: int, high: int) -> list[dict]:
        try:
            return self.post("eth_getLogs", [{"address": address, "topics": topics,
                                              "fromBlock": hex(low), "toBlock": hex(high)}])
        except RuntimeError as exc:
            if high - low < 100 or "rpc error" not in str(exc):
                raise
            middle = (low + high) // 2
            logger.warning("splitting log range %d-%d: %s", low, high, str(exc)[:120])
            return self._logs_split(address, topics, low, middle) + self._logs_split(address, topics, middle + 1, high)


def run_scan(args) -> int:
    census = json.loads(args.census.read_text(encoding="utf-8"))["conditions"]
    blocks = [c["block_number"] for c in census.values()]
    low, high = min(blocks) - MARGIN_DAYS * BLOCKS_PER_DAY, max(blocks)
    groups = Counter(c["oracle"] for c in census.values())
    logger.info("conditions %d; oracles %s; blocks %d-%d", len(census), dict(groups), low, high)
    rpc = RPC()
    neg_risk = {cid: c for cid, c in census.items() if c["oracle"] == NEG_RISK_ADAPTER}
    oracle_of = lambda adapter: "0x" + rpc.call(adapter, "optimisticOracle()")[-40:]
    market_operator, operators = {}, defaultdict(set)
    for c in neg_risk.values():
        market_id = c["question_id"][:-2] + "00"
        if market_id not in market_operator:
            market_operator[market_id] = "0x" + rpc.call(NEG_RISK_ADAPTER, "getOracle(bytes32)", market_id[2:])[-40:]
        operators[market_operator[market_id]].add(c["question_id"])
    links = {"uma_adapter": {"address": UMA_ADAPTER, "optimistic_oracle": oracle_of(UMA_ADAPTER)},
             "neg_risk_operators": {}}
    requesters = defaultdict(set)
    requesters[links["uma_adapter"]["optimistic_oracle"]].add(UMA_ADAPTER)
    reports, operator_adapter, reported_total = defaultdict(list), {}, 0
    for operator, question_set in sorted(operators.items()):
        adapter = "0x" + rpc.call(operator, "oracle()")[-40:]
        info = {"questions": len(question_set), "uma_adapter": adapter, "optimistic_oracle": oracle_of(adapter),
                "nr_adapter": "0x" + rpc.call(operator, "nrAdapter()")[-40:]}
        if info["nr_adapter"] != NEG_RISK_ADAPTER:
            raise ValueError(f"operator {operator} serves another Neg Risk adapter: {info['nr_adapter']}")
        links["neg_risk_operators"][operator] = info
        requesters[info["optimistic_oracle"]].add(adapter)
        operator_adapter[operator] = adapter
        reported = rpc.logs(operator, [topic(QUESTION_REPORTED)], low, high)
        reported_total += len(reported)
        for log in reported:
            if log["topics"][1] in question_set:
                data = bytes.fromhex(log["data"][2:])
                reports[log["topics"][1]].append({"request_id": "0x" + data[:32].hex(), "result": bool(data[63]),
                                                  "operator": operator, "block": int(log["blockNumber"], 16),
                                                  "block_ts": int(log["blockTimestamp"], 16)})
        logger.info("operator %s: %s; QuestionReported logs %d; questions linked so far %d", operator, info,
                    len(reported), len(reports))
    logger.info("contract links %s", links)
    targets = {}
    for cid, c in census.items():
        if c["oracle"] == UMA_ADAPTER:
            targets[(UMA_ADAPTER, c["question_id"])] = cid
        elif c["oracle"] == NEG_RISK_ADAPTER:
            for report in reports.get(c["question_id"], []):
                targets[(operator_adapter[report["operator"]], report["request_id"])] = cid
    proposals, seen = defaultdict(list), 0
    for oracle, oracle_requesters in sorted(requesters.items()):
        start = low
        while start <= high:
            end = min(start + 20 * CHUNK_BLOCKS - 1, high)
            for log in rpc.logs(oracle, [topic(PROPOSE_PRICE), [pad_address(r) for r in sorted(oracle_requesters)]],
                                start, end):
                seen += 1
                decoded = decode_propose_price(log)
                cid = targets.get((decoded["requester"], decoded["request_id"]))
                if cid is not None:
                    proposals[cid].append(decoded)
            logger.info("ProposePrice on %s blocks %d-%d scanned; logs so far %d; conditions matched %d; rpc calls %d",
                        oracle, start, end, seen, len(proposals), rpc.calls)
            start = end + 1
    out = {}
    for cid, c in sorted(census.items()):
        group = {UMA_ADAPTER: "uma", NEG_RISK_ADAPTER: "neg_risk"}.get(c["oracle"], "other")
        linked = group == "uma" or (group == "neg_risk" and bool(reports.get(c["question_id"])))
        found = sorted(proposals.get(cid, []), key=lambda p: (p["block"], p["log_index"]))
        valid = [p for p in found if p["proposed_price"] != TOO_EARLY]
        entry = {"group": group, "linked": linked, "n_proposals": len(found),
                 "n_too_early": len(found) - len(valid), "resolution_block": c["block_number"],
                 "payout": payout_code(c["payout_numerators"]),
                 "request_ids": sorted({p["request_id"] for p in found})}
        for label, chosen in (("earliest", found[:1]), ("earliest_with_outcome", valid[:1])):
            entry[label] = ({k: chosen[0][k] for k in ("block", "block_ts", "request_timestamp", "expiration_timestamp",
                                                       "transaction_hash")} | {"price": price_code(chosen[0]["proposed_price"])}
                            if chosen else None)
        if group == "neg_risk":
            entry["reports"] = reports.get(c["question_id"], [])
        out[cid] = entry
    status = Counter((e["group"], e["linked"], e["n_proposals"] > 0) for e in out.values())
    agree = Counter(e["earliest_with_outcome"]["price"] == e["payout"] for e in out.values() if e["earliest_with_outcome"])
    logger.info("conditions by (group, linked, proposal found): %s", {str(k): v for k, v in status.items()})
    logger.info("earliest outcome proposal equals the on-chain payout: %s", dict(agree))
    document = {"prespecification_commit": "18755d8", "created_utc": datetime.now(timezone.utc).isoformat(),
                "rpc": RPC_URL, "blocks": [low, high],
                "contracts": {"neg_risk_adapter": NEG_RISK_ADAPTER, **links},
                "event_topics": {"ProposePrice": topic(PROPOSE_PRICE), "QuestionReported": topic(QUESTION_REPORTED)},
                "proposal_logs_scanned": seen, "question_reported_logs": reported_total, "rpc_calls": rpc.calls,
                "conditions": out}
    args.out.write_text(json.dumps(document, indent=1, sort_keys=True), encoding="utf-8")
    logger.info("wrote %s", args.out)
    return 0


def run_trades(args) -> int:
    from analysis.studies.d1_rebuild.frl_r1_book_extract import EVIDENCE_SHA256, LEDGER_SHA256, require_hash
    from analysis.studies.d1_rebuild.l2_entry_book_audit import load_follows

    require_hash(args.ledger, LEDGER_SHA256)
    require_hash(args.evidence, EVIDENCE_SHA256)
    follows = load_follows(args.ledger, args.evidence)
    with gzip.open(args.book_records, "rt", encoding="utf-8") as handle:
        books = {(r["leader_wallet"], r["conditionId"], r["outcome_side"], r["trade_ts"]): r
                 for r in json.load(handle)["records"]}
    proposals = json.loads(args.proposals.read_text(encoding="utf-8"))["conditions"]
    feeds = {}
    records = []
    for follow in follows:
        key = (follow["leader_wallet"], follow["conditionId"], follow["outcome_side"], follow["trade_ts"])
        book = books[key]
        r1 = book["results"]["R1@t_p"]
        market = follow["conditionId"]
        if market not in feeds:
            path = args.market_feeds / f"{market}.json.gz"
            feed = None
            if path.exists():
                with gzip.open(path, "rt", encoding="utf-8") as handle:
                    document = json.load(handle)
                if document.get("all_legs_meta", {}).get("complete"):
                    feed = sorted(row["timestamp"] for row in document["all_legs"])
            feeds[market] = feed
        times = feeds[market]
        t_p, t_r = follow["observation_ts"], follow["resolution_ts"]
        after = None if times is None else [t for t in times if t_p < t < t_r]
        proposal = proposals.get(market)
        earliest = (proposal or {}).get("earliest")
        with_outcome = (proposal or {}).get("earliest_with_outcome")
        linked = bool(proposal and proposal["linked"] and proposal["n_proposals"] > 0)
        record = {
            "leader_wallet": key[0], "conditionId": key[1], "outcome_side": key[2], "trade_ts": key[3],
            "entry_ts": follow["entry_ts"], "observation_ts": t_p, "resolution_ts": t_r,
            "group": book["group"], "holding_band": book["holding_band"], "period": book["period"],
            "oracle_group": (proposal or {}).get("group", "missing"),
            "r1_status": r1["status"], "fill_rows_after_entry": None if after is None else len(after),
            "first_fill_after_entry_s": (after[0] - t_p) if after else None,
            "open_status": classify_open(r1["status"], None if after is None else len(after)),
            "t_prop_minus_t_p_s": (earliest["block_ts"] - t_p) if earliest else None,
            "t_prop_minus_trade_s": (earliest["block_ts"] - key[3]) if earliest else None,
            "t_prop_outcome_minus_t_p_s": (with_outcome["block_ts"] - t_p) if with_outcome else None,
            "t_r_minus_t_prop_s": (t_r - earliest["block_ts"]) if earliest else None,
            "public_status": classify_public(earliest["block_ts"] if earliest else None, t_p, linked),
            "public_status_outcome_proposal": classify_public(with_outcome["block_ts"] if with_outcome else None,
                                                              t_p, linked),
            "proposal_price": earliest["price"] if earliest else None,
            "first_outcome_proposal_equals_payout": (with_outcome["price"] == proposal["payout"]) if with_outcome else None,
            "payout_side_won": follow["payout"],
            "stub_return_pct": follow["stub_return_pct"], "floor_return_pct": follow["floor_return_pct"],
            "leader_return_pct": 100 * (follow["payout"] / follow["leader_price"] - 1),
            "book_return_pct": r1.get("book_return_pct"),
            "p_book_le_stub": (r1["p_book"] <= follow["mid"] + 0.01 + 1e-12) if r1["status"] == "usable" else None,
        }
        records.append(record)
    counts = Counter((r["open_status"], r["public_status"]) for r in records)
    logger.info("trades %d; (open, public) %s; market feeds missing %d", len(records),
                {f"{a}|{b}": n for (a, b), n in sorted(counts.items())}, sum(v is None for v in feeds.values()))
    output = {"prespecification_commit": "18755d8", "created_utc": datetime.now(timezone.utc).isoformat(),
              "inputs": {"ledger_sha256": LEDGER_SHA256, "evidence_sha256": EVIDENCE_SHA256},
              "records": records}
    with gzip.open(args.out, "wt", encoding="utf-8") as handle:
        json.dump(output, handle, sort_keys=True)
    logger.info("wrote %s", args.out)
    return 0


def summarize(document: dict) -> dict:
    """Section 4.4 outputs (needs scipy for return_summary)."""
    from analysis.studies.d1_rebuild.methods_expansion_simulator import return_summary

    records = document["records"]
    out = {"n": len(records)}
    for field, labels in (("open_status", OPEN_LABELS), ("public_status", PUBLIC_LABELS),
                          ("public_status_outcome_proposal", PUBLIC_LABELS)):
        table = {}
        for dimension in ("all", "group", "holding_band", "oracle_group"):
            cells = defaultdict(Counter)
            for r in records:
                cells["all" if dimension == "all" else r[dimension]][r[field]] += 1
            table[dimension] = {k: {label: v[label] for label in labels} for k, v in sorted(cells.items())}
        out[field] = table
    band_group = defaultdict(Counter)
    for r in records:
        band_group[f"{r['holding_band']}|{r['group']}"][f"{r['open_status']}|{r['public_status']}"] += 1
    out["open_and_public_by_band_and_group"] = {k: dict(v) for k, v in sorted(band_group.items())}
    proposed = [r for r in records if r["t_prop_minus_t_p_s"] is not None]
    hours = lambda values: ({"n": len(values), "median": statistics.median(values),
                             "p10": sorted(values)[int(0.1 * (len(values) - 1))],
                             "p90": sorted(values)[int(0.9 * (len(values) - 1))]} if values else {"n": 0})
    out["t_prop_minus_t_p_hours"] = {
        group: hours([r["t_prop_minus_t_p_s"] / 3600 for r in proposed if group == "all" or r["group"] == group])
        for group in ("all", "G1", "G2")}
    out["t_r_minus_t_prop_hours"] = {
        group: hours([r["t_r_minus_t_prop_s"] / 3600 for r in proposed if group == "all" or r["group"] == group])
        for group in ("all", "G1", "G2")}
    out["first_outcome_proposal_differs_from_payout_trades"] = sum(
        r["first_outcome_proposal_equals_payout"] is False for r in records)
    # Sensitivity: trades whose first outcome proposal was later replaced count as having no proposal.
    matched = [r for r in records if r["public_status"] == "proposal_before_entry"
               and r["first_outcome_proposal_equals_payout"] is not False]
    out["proposal_before_entry_first_matches_payout"] = {
        "n": len(matched), "by_group": dict(Counter(r["group"] for r in matched)),
        "by_holding_band": dict(Counter(r["holding_band"] for r in matched))}
    # Exploratory (not pre-specified): was the outcome already proposed when the leader bought?
    phase = lambda r: (None if r["t_prop_minus_trade_s"] is None else "before_leader_buy"
                       if r["t_prop_minus_trade_s"] <= 0 else "between_leader_buy_and_entry"
                       if r["t_prop_minus_t_p_s"] <= 0 else "after_entry")
    exploratory = {}
    for label in ("before_leader_buy", "between_leader_buy_and_entry", "after_entry"):
        chosen = [r for r in records if phase(r) == label]
        rows = [{"unit": r["leader_wallet"], **{k: r[f"{k}_return_pct"] for k in ("stub", "floor", "leader")}}
                for r in chosen]
        exploratory[label] = {"n": len(chosen), "by_group": dict(Counter(r["group"] for r in chosen)),
                              "by_holding_band": dict(Counter(r["holding_band"] for r in chosen)),
                              **({f"returns_{k}": return_summary(rows, k) for k in ("stub", "floor", "leader")}
                                 if rows else {})}
    out["exploratory_proposal_phase"] = exploratory
    subsets = {
        "a_open_and_no_proposal_before_entry": [r for r in records if r["open_status"] == "open"
                                                and r["public_status"] == "no_proposal_before_entry"],
        "b_proposal_before_entry": [r for r in records if r["public_status"] == "proposal_before_entry"],
    }
    for name, chosen in subsets.items():
        entry = {"n": len(chosen), "by_group": dict(Counter(r["group"] for r in chosen)),
                 "by_holding_band": dict(Counter(r["holding_band"] for r in chosen))}
        rows = [{"unit": r["leader_wallet"], **{k: r[f"{k}_return_pct"] for k in ("stub", "floor", "leader")}}
                for r in chosen]
        for group in ("all", "G1", "G2"):
            members = [row for row, r in zip(rows, chosen) if group == "all" or r["group"] == group]
            usable = [r for r in chosen if r["book_return_pct"] is not None and (group == "all" or r["group"] == group)]
            book_rows = [{"unit": r["leader_wallet"], "stub": r["stub_return_pct"], "floor": r["floor_return_pct"],
                          "book": r["book_return_pct"]} for r in usable]
            entry[group] = {
                "n": len(members),
                **({f"returns_{k}": return_summary(members, k) for k in ("stub", "floor", "leader")} if members else {}),
                "usable_books": {"n": len(usable),
                                 **({"share_p_book_le_stub": statistics.fmean(r["p_book_le_stub"] for r in usable),
                                     **{f"returns_{k}": return_summary(book_rows, k) for k in ("stub", "floor", "book")}}
                                    if usable else {})},
            }
        out[name] = entry
    return out


def reclassify_open(records: list[dict], book_records: list[dict], variant: str) -> dict:
    """Exploratory (not pre-specified): the Section 4.3 open check with the book of another rule.

    The fill evidence is unchanged; only the book status at t_p comes from ``variant`` (for
    example ``R6@t_p``, amendment A7). Counts only.
    """
    key = lambda r: (r["leader_wallet"], r["conditionId"], r["outcome_side"], r["trade_ts"])
    book = {key(r): r["results"][variant]["status"] for r in book_records}
    status, moves, by_group, unverified = Counter(), Counter(), defaultdict(Counter), Counter()
    open_no_proposal = 0
    for record in records:
        new = classify_open(book[key(record)], record["fill_rows_after_entry"])
        status[new] += 1
        by_group[record["group"]][new] += 1
        if new != record["open_status"]:
            moves[f"{record['open_status']}->{new}"] += 1
        if new == "cannot_verify":
            unverified[book[key(record)]] += 1
        open_no_proposal += new == "open" and record["public_status"] == "no_proposal_before_entry"
    return {"exploratory": True, "variant": variant, "n": len(records),
            "open_status": {label: status[label] for label in OPEN_LABELS},
            "open_status_by_group": {g: {label: c[label] for label in OPEN_LABELS} for g, c in sorted(by_group.items())},
            "moves_from_r1": dict(sorted(moves.items())), "cannot_verify_by_book_status": dict(sorted(unverified.items())),
            "open_and_no_proposal_before_entry": open_no_proposal}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    scan = sub.add_parser("scan")
    scan.add_argument("--census", type=Path, required=True)
    scan.add_argument("--out", type=Path, required=True)
    trades = sub.add_parser("trades")
    for name in ("--ledger", "--evidence", "--book-records", "--proposals", "--market-feeds", "--out"):
        trades.add_argument(name, type=Path, required=True)
    summary = sub.add_parser("summarize")
    summary.add_argument("--records", type=Path, required=True)
    summary.add_argument("--out", type=Path, required=True)
    again = sub.add_parser("reclassify-open", help="exploratory: open check with the book of another rule")
    again.add_argument("--records", type=Path, required=True)
    again.add_argument("--book-records", type=Path, required=True)
    again.add_argument("--variant", default="R6@t_p")
    again.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(args.out.with_suffix(".log")), logging.StreamHandler(sys.stdout)])
    if args.command == "scan":
        return run_scan(args)
    if args.command == "trades":
        return run_trades(args)
    if args.command == "reclassify-open":
        with gzip.open(args.records, "rt", encoding="utf-8") as handle:
            records = json.load(handle)["records"]
        with gzip.open(args.book_records, "rt", encoding="utf-8") as handle:
            book_records = json.load(handle)["records"]
        result = reclassify_open(records, book_records, args.variant)
        args.out.write_text(json.dumps(result, indent=1, sort_keys=True), encoding="utf-8")
        logger.info("open status with %s: %s; wrote %s", args.variant, result["open_status"], args.out)
        return 0
    with gzip.open(args.records, "rt", encoding="utf-8") as handle:
        result = summarize(json.load(handle))
    args.out.write_text(json.dumps(result, indent=1, sort_keys=True), encoding="utf-8")
    logger.info("wrote %s", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
