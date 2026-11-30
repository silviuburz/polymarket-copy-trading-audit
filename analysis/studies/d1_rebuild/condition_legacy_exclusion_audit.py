"""Classify legacy unusable condition rows without changing frozen eligibility."""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DB = ROOT / "analysis" / "data" / "condition_resolution_map_v2.sqlite"
DEFAULT_OUT = (
    ROOT / "analysis" / "metrics_v2" / "condition_legacy_exclusion_audit.json"
)


def classify_row(resolution_ts: int | None, outcomes_json: str) -> str:
    outcomes = json.loads(outcomes_json)
    if resolution_ts is None:
        return "missing common condition-resolution timestamp"
    if not outcomes:
        return "missing one-hot binary outcome vector"
    return "missing unambiguous outcome labels by index"


def run_audit(database: Path, output: Path) -> dict:
    connection = sqlite3.connect(f"file:{database.resolve()}?mode=ro", uri=True)
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        total, usable = connection.execute(
            "SELECT COUNT(*), SUM(usable) FROM condition_records"
        ).fetchone()
        named = Counter(dict(connection.execute(
            """
            SELECT exclusion_reason, COUNT(*)
            FROM condition_records
            WHERE usable=0 AND exclusion_reason IS NOT NULL
            GROUP BY exclusion_reason
            """
        ).fetchall()))
        legacy = Counter()
        rows = connection.execute(
            """
            SELECT resolution_ts, outcomes_by_index_json
            FROM condition_records
            WHERE usable=0 AND exclusion_reason IS NULL
            """
        )
        for resolution_ts, outcomes_json in rows:
            legacy[classify_row(resolution_ts, outcomes_json)] += 1
    finally:
        connection.close()

    combined = named + legacy
    unusable = total - int(usable or 0)
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "database": str(database),
        "integrity_check": integrity,
        "records": total,
        "usable_records": int(usable or 0),
        "unusable_records": unusable,
        "named_current_schema_exclusions": dict(sorted(named.items())),
        "legacy_null_reason_records": sum(legacy.values()),
        "legacy_field_classification": dict(sorted(legacy.items())),
        "combined_exclusion_accounting": dict(sorted(combined.items())),
        "accounting_complete": sum(combined.values()) == unusable,
        "eligibility_changed": False,
        "interpretation": (
            "Legacy compact-schema rows remain unusable; field classification "
            "explains their missing metadata without re-querying mutable sources."
        ),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    temporary.replace(output)
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    print(json.dumps(run_audit(args.database, args.out), indent=2))


if __name__ == "__main__":
    main()