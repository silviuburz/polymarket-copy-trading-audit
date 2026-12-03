"""Build the source manifest for corrected disk-backed historical studies."""
from __future__ import annotations

import argparse
import gzip
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import ijson


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TRADERS = ROOT / "analysis" / "data" / "traders"
DEFAULT_OUT = (
    ROOT / "analysis" / "data" / "historical_condition_map_run" / "summary.json"
)


def source_paths(directory: Path) -> list[Path]:
    paths = sorted(list(directory.glob("*.json")) + list(directory.glob("*.json.gz")))
    gzip_stems = {
        path.name[:-len(".json.gz")]
        for path in paths
        if path.name.endswith(".json.gz")
    }
    return [
        path
        for path in paths
        if not (
            path.name.endswith(".json")
            and path.name[:-len(".json")] in gzip_stems
        )
    ]


def artifact_label(path: Path) -> str:
    resolved = path.resolve()
    try:
        return str(resolved.relative_to(ROOT.resolve()))
    except ValueError:
        return str(resolved)


def top_level_scalars(path: Path) -> dict:
    opener = gzip.open if path.name.endswith(".gz") else open
    result = {}
    actual_counts = {"trades": 0, "closed_positions": 0}
    with opener(path, "rb") as file:
        for prefix, event, value in ijson.parse(file, use_float=True):
            if "." not in prefix and event in {
                "string",
                "number",
                "boolean",
                "null",
            }:
                result[prefix] = value
            elif event == "start_map" and prefix in {
                "trades.item",
                "closed_positions.item",
            }:
                actual_counts[prefix.split(".", 1)[0]] += 1
    result["_actual_trades_count"] = actual_counts["trades"]
    result["_actual_closed_positions_count"] = actual_counts[
        "closed_positions"
    ]
    return result


def build_manifest(traders_dir: Path, pool_label: str) -> dict:
    rows = []
    for path in source_paths(traders_dir):
        metadata = top_level_scalars(path)
        wallet = str(metadata.get("wallet", "")).lower()
        declared_trades_count = int(metadata.get("trades_count", 0) or 0)
        recovered = bool(metadata.get("_trades_recovered_at"))
        complete = bool(recovered or declared_trades_count < 4000)
        rows.append({
            "wallet": wallet,
            "artifact": artifact_label(path),
            "complete": complete,
            "n_trades": int(metadata["_actual_trades_count"]),
            "n_closed_positions": int(
                metadata["_actual_closed_positions_count"]
            ),
            "declared_trades_count": declared_trades_count,
            "trade_recovery": {
                "recovered_at": metadata.get("_trades_recovered_at"),
                "via": metadata.get("_trades_recovered_via"),
                "uncapped_original": declared_trades_count < 4000,
            },
        })
    rows.sort(key=lambda row: row["wallet"])
    start = datetime(2023, 1, 1, tzinfo=timezone.utc)
    end = datetime(2026, 5, 2, 23, 59, 59, tzinfo=timezone.utc)
    score_since = start.timestamp() - 90 * 86400
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "methodology": (
            f"Corrected historical {pool_label} candidate events from "
            "2023-01-01 through the May-2-2026 lock; score history begins "
            "90 days earlier."
        ),
        "pool": pool_label,
        "window": {
            "start": "2023-01-01",
            "end": "2026-05-02",
            "start_ts": int(start.timestamp()),
            "end_ts": int(end.timestamp()),
            "lookback_days": 90,
            "score_since_ts": int(score_since),
        },
        "n_pool_wallets": len(rows),
        "n_complete": sum(row["complete"] for row in rows),
        "n_incomplete": sum(not row["complete"] for row in rows),
        "total_trades_declared": sum(row["n_trades"] for row in rows),
        "total_closed_positions_declared": sum(
            row["n_closed_positions"] for row in rows
        ),
        "wallets": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--traders-dir", type=Path, default=DEFAULT_TRADERS)
    parser.add_argument("--pool-label", default="leaderboard")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    payload = build_manifest(args.traders_dir, args.pool_label)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.out.with_suffix(args.out.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(temporary, args.out)
    print(json.dumps({
        "out": str(args.out),
        "wallets": payload["n_pool_wallets"],
        "complete": payload["n_complete"],
        "incomplete": payload["n_incomplete"],
        "trades": payload["total_trades_declared"],
        "closed_positions": payload["total_closed_positions_declared"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())