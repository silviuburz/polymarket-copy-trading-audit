"""Account explicitly for locked addresses that the API identifies as protocol contracts."""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.methods_expansion_common import (
    atomic_json, read_json, readonly, setup_logging, sha256_file, utc_now,
)

logger = logging.getLogger("methods_corpus")


def ready_capture(workspace: Path):
    capture = read_json(workspace / "COLLECTION_extension_final.json")
    if capture["status"] == "complete" and capture["completed_wallets"] == 1054:
        return capture
    exclusions = read_json(workspace / "ENTITY_EXCLUSIONS.json")
    if exclusions["capture_manifest_sha256"] != sha256_file(workspace / "COLLECTION_extension_final.json"):
        raise ValueError("entity exclusions refer to a different capture manifest")
    expected = set(exclusions["excluded_wallets"])
    failed = {row["wallet"] for row in capture["failures"]}
    captured = {row["wallet"] for row in capture["records"]}
    if (failed != expected or captured & expected or len(captured) != capture["completed_wallets"]
            or len(captured) != len(capture["records"])
            or len(captured) + len(expected) != capture["requested_wallets"] or capture["requested_wallets"] != 1054):
        raise ValueError("capture contains an unaccounted failed or duplicated address")
    return capture


def prepare(root: Path, workspace: Path):
    path = workspace / "ENTITY_EXCLUSIONS.json"
    if path.exists():
        ready_capture(workspace)
        return read_json(path)
    capture_path = workspace / "COLLECTION_extension_final.json"
    capture = read_json(capture_path)
    evidence_path = workspace / "CAPTURE_REMAINING_ERROR_DETAILS.json"
    evidence = {row["wallet"]: row for row in read_json(evidence_path)}
    excluded = {}
    with readonly(root / "analysis/data/oos_event_store_60d_v1.sqlite") as db:
        for failure in capture["failures"]:
            wallet = failure["wallet"]
            row = evidence[wallet]
            body = row["response"]
            if (row["http"] != 400 or body.get("code") != "invalid_request"
                    or body.get("parameter") != "user" or body.get("retryable") is not False
                    or body.get("error") != f"user is a protocol contract address: {wallet}"):
                raise ValueError("a failed address is not a verified protocol-entity exclusion")
            unit, complete = db.execute(
                "SELECT wallet_id,complete FROM source_wallets WHERE wallet=?", (wallet,),
            ).fetchone()
            excluded[wallet] = {
                "wallet_id": unit, "original_complete_flag": complete,
                "reason": "API identifies address as a protocol contract, not a user account.",
                "api_error": body, "raw_capture": None,
            }
    if not excluded:
        raise ValueError("no protocol-entity exclusions to freeze")
    result = {
        "schema_version": 1, "created_at": utc_now(), "producer_sha256": sha256_file(Path(__file__)),
        "capture_manifest_sha256": sha256_file(capture_path),
        "native_error_evidence_sha256": sha256_file(evidence_path),
        "requested_addresses": capture["requested_wallets"],
        "completed_user_captures": capture["completed_wallets"],
        "excluded_protocol_entities": len(excluded), "excluded_wallets": excluded,
        "policy": "Exclude verified non-user protocol entities from new analysis selection, for all arms. Do not invent empty captures, change the locked pool, promote incomplete wallets, or overwrite any original score row.",
    }
    atomic_json(path, result)
    ready_capture(workspace)
    atomic_json(workspace / "SOURCE_READINESS.json", {
        "status": "ready_with_explicit_protocol_entity_exclusions",
        "accounted_locked_addresses": capture["completed_wallets"] + len(excluded),
        "completed_user_captures": capture["completed_wallets"], "protocol_entity_exclusions": len(excluded),
        "capture_manifest_sha256": result["capture_manifest_sha256"],
        "entity_exclusions_sha256": sha256_file(path),
    })
    logger.info("Accounted locked addresses=%d user captures=%d protocol exclusions=%d",
                capture["requested_wallets"], capture["completed_wallets"], len(excluded))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    args = parser.parse_args()
    setup_logging(args.workspace / "entity_exclusions.log")
    prepare(args.root, args.workspace)


if __name__ == "__main__":
    main()
