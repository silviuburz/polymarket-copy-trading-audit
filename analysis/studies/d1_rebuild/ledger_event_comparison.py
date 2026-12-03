"""Compare two corrected follow ledgers at the exact selected-event level."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_ledger(path: Path) -> dict:
    if path.name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as file:
            return json.load(file)
    return json.loads(path.read_text(encoding="utf-8"))


def event_key(row: dict) -> tuple[int, str, str, str]:
    return (
        int(row["trade_ts"]),
        str(row["leader_wallet"]).lower(),
        str(row["conditionId"]).lower(),
        str(row["outcome_side"]),
    )


def index_rows(rows: list[dict]) -> tuple[dict[tuple, list[str]], int]:
    indexed: dict[tuple, list[str]] = {}
    for row in rows:
        canonical = json.dumps(row, sort_keys=True, separators=(",", ":"))
        indexed.setdefault(event_key(row), []).append(canonical)
    for values in indexed.values():
        values.sort()
    duplicate_rows = sum(len(values) - 1 for values in indexed.values())
    return indexed, duplicate_rows


def key_payload(key: tuple) -> dict:
    return {
        "trade_ts": key[0],
        "leader_wallet": key[1],
        "conditionId": key[2],
        "outcome_side": key[3],
    }


def run_comparison(primary_path: Path, sensitivity_path: Path) -> dict:
    primary = load_ledger(primary_path)
    sensitivity = load_ledger(sensitivity_path)
    primary_rows = primary.get("trades", [])
    sensitivity_rows = sensitivity.get("trades", [])
    primary_index, primary_duplicates = index_rows(primary_rows)
    sensitivity_index, sensitivity_duplicates = index_rows(sensitivity_rows)
    primary_keys = set(primary_index)
    sensitivity_keys = set(sensitivity_index)
    shared = primary_keys & sensitivity_keys
    only_primary = sorted(primary_keys - sensitivity_keys)
    only_sensitivity = sorted(sensitivity_keys - primary_keys)
    changed = sorted(
        key for key in shared
        if primary_index[key] != sensitivity_index[key]
    )
    changed_field_counts = Counter()
    changed_field_samples = []
    for key in changed:
        fields = []
        if len(primary_index[key]) == len(sensitivity_index[key]) == 1:
            primary_row = json.loads(primary_index[key][0])
            sensitivity_row = json.loads(sensitivity_index[key][0])
            fields = sorted(
                field
                for field in primary_row.keys() | sensitivity_row.keys()
                if primary_row.get(field) != sensitivity_row.get(field)
            )
            changed_field_counts.update(fields)
        else:
            fields = ["row_multiplicity_or_pairing"]
            changed_field_counts.update(fields)
        if len(changed_field_samples) < 20:
            changed_field_samples.append({
                **key_payload(key),
                "changed_fields": fields,
            })
    exact_match = not only_primary and not only_sensitivity and not changed
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event_key": [
            "trade_ts",
            "leader_wallet",
            "conditionId",
            "outcome_side",
        ],
        "primary": {
            "path": str(primary_path),
            "sha256": sha256_file(primary_path),
            "run_id": primary.get("run_id"),
            "rows": len(primary_rows),
            "unique_events": len(primary_index),
            "duplicate_rows": primary_duplicates,
        },
        "sensitivity": {
            "path": str(sensitivity_path),
            "sha256": sha256_file(sensitivity_path),
            "run_id": sensitivity.get("run_id"),
            "rows": len(sensitivity_rows),
            "unique_events": len(sensitivity_index),
            "duplicate_rows": sensitivity_duplicates,
        },
        "params_equal": primary.get("params") == sensitivity.get("params"),
        "shared_events": len(shared),
        "only_primary": len(only_primary),
        "only_sensitivity": len(only_sensitivity),
        "common_events_with_changed_rows": len(changed),
        "changed_field_counts": dict(sorted(changed_field_counts.items())),
        "exact_match": exact_match,
        "difference_samples": {
            "only_primary": [key_payload(key) for key in only_primary[:20]],
            "only_sensitivity": [
                key_payload(key) for key in only_sensitivity[:20]
            ],
            "changed_common": changed_field_samples,
        },
    }


def setup_logging(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(path, mode="w", encoding="utf-8"),
        ],
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--primary", type=Path, required=True)
    parser.add_argument("--sensitivity", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--log", type=Path)
    args = parser.parse_args()
    setup_logging(args.log or args.out.with_suffix(".log"))
    result = run_comparison(args.primary, args.sensitivity)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.out.with_suffix(args.out.suffix + ".tmp")
    temporary.write_text(json.dumps(result, indent=2), encoding="utf-8")
    os.replace(temporary, args.out)
    logging.info(
        "Ledger comparison exact_match=%s shared=%d only_primary=%d only_sensitivity=%d changed=%d",
        result["exact_match"],
        result["shared_events"],
        result["only_primary"],
        result["only_sensitivity"],
        result["common_events_with_changed_rows"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())