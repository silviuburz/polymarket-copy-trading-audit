"""Compare temporal, local-schema, and reference-linked checks on fixed cases."""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from analysis.studies.d1_rebuild.protocol_validation_audit import (
    FollowRecord, contract_failures, fixed_cases, timestamp_failures,
)


def schema_failures(row: FollowRecord) -> list[str]:
    import math

    failures = timestamp_failures(row)
    if row.side != "BUY":
        failures.append("not_a_buy")
    if sorted(row.payouts) != [0.0, 1.0]:
        failures.append("non_binary_payout")
    if not isinstance(row.outcome_index, int) or row.outcome_index < 0:
        failures.append("invalid_local_index")
    if row.reported_outcome not in (0.0, 1.0):
        failures.append("invalid_local_payoff")
    if not math.isfinite(row.price) or not 0 <= row.price <= 0.99:
        failures.append("invalid_local_price")
    if row.followed_before:
        failures.append("duplicate_follow")
    return failures


def evaluate() -> dict:
    groups = defaultdict(Counter)
    results = []
    for name, row, valid in fixed_cases():
        temporal = timestamp_failures(row)
        schema = schema_failures(row)
        contract = contract_failures(row)
        category = "valid" if valid else ("temporal_invalid" if temporal else "other_invalid")
        verdicts = {"timestamp_accept": not temporal, "schema_accept": not schema,
                    "contract_accept": not contract}
        groups[category]["n"] += 1
        for key, value in verdicts.items():
            groups[category][key] += value
        results.append({"case": name, "category": category, "expected_accept": valid, **verdicts})
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "producer_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "case_source_sha256": hashlib.sha256(
            Path(__file__).with_name("protocol_validation_audit.py").read_bytes()
        ).hexdigest(),
        "design": "Same disclosed 24-case conformance set; no new cases chosen to favor a baseline.",
        "schema_baseline": "Temporal order plus local side, payout, index, price, and follow-key checks; no external identity or settlement reference.",
        "groups": {key: dict(value) for key, value in groups.items()},
        "reference_failures_missed_by_schema": [
            row["case"] for row in results if not row["expected_accept"] and row["schema_accept"]
        ],
        "cases": results,
        "all_contract_verdicts_correct": all(
            row["contract_accept"] == row["expected_accept"] for row in results
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = evaluate()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["groups"], sort_keys=True))
    return 0 if result["all_contract_verdicts_correct"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
