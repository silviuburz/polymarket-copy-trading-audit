"""Corroborate the frozen candidate-clock condition sample on the public chain."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild import chain_reference_audit as chain
from analysis.studies.d1_rebuild.leader_inference_audit import sha256_file

logger = logging.getLogger("candidate_clock_chain")


def rpc_reader(cache: Path, offline: bool, records: dict | None = None):
    cache.mkdir(parents=True, exist_ok=True)

    def read(method, params):
        identity = hashlib.sha256(json.dumps([method, params], sort_keys=True).encode()).hexdigest()
        path = cache / f"{identity}.json"
        if offline and not path.is_file():
            raise FileNotFoundError(f"offline public-chain cache lacks {identity}")
        cached = path.is_file()
        result = chain.rpc(cache, method, params)
        if records is not None and identity not in records:
            records[identity] = {
                "request_sha256": identity, "method": method,
                "cache_file": path.name, "sha256": sha256_file(path),
                "bytes": path.stat().st_size,
                "source_mode": "archived" if cached else "public_request",
            }
        return result

    return read


def check_reference(reference: dict, read, head: int) -> dict:
    timestamp = reference["resolution_ts"]
    payouts = reference["reference_payouts"]
    if timestamp is None or payouts is None:
        return {**reference, "status": "unclassified_missing_reference"}
    if type(timestamp) is not int or timestamp <= 0 or sorted(payouts) != [0.0, 1.0]:
        raise ValueError("sample has an invalid common reference")

    def block_time(number):
        return int(read("eth_getBlockByNumber", [hex(number), False])["timestamp"], 16)

    try:
        candidate = chain.first_block_at_or_after(timestamp, 0, head, block_time)
        logs = read("eth_getLogs", [{
            "address": chain.CTF_ADDRESS,
            "fromBlock": hex(max(0, candidate - 64)),
            "toBlock": hex(candidate + 64),
            "topics": [chain.CONDITION_RESOLUTION_TOPIC, reference["conditionId"]],
        }])
        events = [chain.decode_condition_resolution_log(log) for log in logs]
        events = [event for event in events if not event["removed"]]
        if len(events) != 1:
            logger.warning("Condition reference not unique: sequence=%s logs=%d",
                           reference["sequence"], len(events))
            return {**reference, "status": "unclassified_resolution_log",
                    "canonical_logs": len(events)}
        event = events[0]
        actual_time = block_time(event["block_number"])
    except (FileNotFoundError, RuntimeError) as error:
        logger.warning("Public reference unavailable for sequence=%s: %s", reference["sequence"], error)
        return {**reference, "status": "unclassified_rpc", "error": str(error)}
    matches = actual_time == timestamp and event["outcomes_by_index"] == payouts
    return {
        **reference, "status": "confirmed" if matches else "disagrees",
        "chain_resolution_ts": actual_time, "chain_payouts": event["outcomes_by_index"],
        "clock_matches": actual_time == timestamp,
        "payouts_match": event["outcomes_by_index"] == payouts,
        "event_sha256": hashlib.sha256(json.dumps(
            event, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
    }


def run(sample_path: Path, cache: Path, offline: bool, head: int | None) -> dict:
    sample = json.loads(sample_path.read_text(encoding="utf-8"))
    rows = sample["sample"]
    if not rows or len(rows) > 30 or len({row["conditionId"] for row in rows}) != len(rows):
        raise ValueError("reference sample is empty, too large, or repeats conditions")
    if any(value > 10 for value in Counter(row["group"] for row in rows).values()):
        raise ValueError("sample exceeds the per-group limit")
    rpc_inputs = {}
    read = rpc_reader(cache, offline, rpc_inputs)
    if head is None:
        head = int(read("eth_blockNumber", []), 16)
    checks = []
    for index, reference in enumerate(rows, 1):
        checks.append(check_reference(reference, read, head))
        logger.info("Condition reference=%d/%d group=%s status=%s",
                    index, len(rows), reference["group"], checks[-1]["status"])
    grouped = {}
    for name in ("changed_decision", "ambiguous_reference", "agreement"):
        selected = [row for row in checks if row["group"] == name]
        grouped[name] = dict(Counter(row["status"] for row in selected))
    for record in rpc_inputs.values():
        if sha256_file(cache / record["cache_file"]) != record["sha256"]:
            raise ValueError("public-chain response changed during the reference audit")
    return {
        "schema_version": 1, "run_status": "complete",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scope": "Frozen condition sample, public settlement block-time and payout checks only; not first API availability or executable quotes.",
        "producer_sha256": sha256_file(Path(__file__)),
        "decoder_sha256": sha256_file(Path(chain.__file__)),
        "source_sample": sample_path.resolve().relative_to(ROOT).as_posix(),
        "source_sample_sha256": sha256_file(sample_path),
        "specification_sha256": sample["specification_sha256"],
        "reference_head_block": head, "sample_size": len(rows),
        "offline": offline, "rpc_endpoints": list(chain.RPC_URLS),
        "rpc_inputs": list(rpc_inputs.values()),
        "statuses": dict(Counter(row["status"] for row in checks)), "groups": grouped,
        "all_confirmed": all(row["status"] == "confirmed" for row in checks),
        "checks": checks,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--head-block", type=int)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(),
                  logging.FileHandler(args.out.with_suffix(".log"), encoding="utf-8")],
    )
    args.out.write_text(json.dumps({"run_status": "in_progress", "all_confirmed": False}) + "\n",
                        encoding="utf-8")
    result = run(args.sample, args.cache, args.offline, args.head_block)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    logger.info("Candidate independent references: %s", result["statuses"])
    return 1 if result["statuses"].get("disagrees", 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
