"""Calendar-based churn from immutable daily leaderboard archives without unpacking."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import statistics
import sys
import tarfile
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.methods_expansion_common import (
    atomic_json, read_json, setup_logging, sha256_file, utc_now,
)

logger = logging.getLogger("methods_churn")


def extract_daily(path: Path, manifest: dict) -> dict:
    expected = manifest["file_hashes"].get("leaderboard.jsonl")
    if expected is None:
        raise ValueError(f"leaderboard hash missing in {path.name}")
    raw = None
    with tarfile.open(path, "r|xz") as archive:
        for member in archive:
            if member.isfile() and member.name == "leaderboard.jsonl":
                raw = archive.extractfile(member).read()
                break
    if raw is None or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"leaderboard content hash mismatch: {path.name}")
    tabs = defaultdict(dict)
    conflicting_ranks = defaultdict(set)
    duplicates = 0
    for line in raw.splitlines():
        row = json.loads(line)
        category, horizon = row["_category"], row["_timePeriod"]
        wallet = row["proxyWallet"].lower()
        rank = int(row["rank"])
        key = f"{category}/{horizon}"
        if rank in tabs[key]:
            duplicates += 1
            if tabs[key][rank] != wallet:
                conflicting_ranks[key].add(rank)
        tabs[key][rank] = wallet
    result, unavailable = {}, {}
    for tab, ranks in sorted(tabs.items()):
        result[tab] = [ranks[index] for index in sorted(ranks)]
        issues = {}
        for top in (10, 50):
            prefix = [ranks[index] for index in range(1, top + 1) if index in ranks]
            reasons = []
            if len(prefix) != top:
                reasons.append("missing_rank_in_requested_prefix")
            if any(rank <= top for rank in conflicting_ranks[tab]):
                reasons.append("conflicting_wallets_at_same_rank")
            if len(set(prefix)) != len(prefix):
                reasons.append("duplicate_wallet_in_requested_prefix")
            if reasons:
                issues[str(top)] = reasons
                logger.warning("Leaderboard prefix unclassified date=%s tab=%s top=%d reasons=%s",
                               path.name, tab, top, reasons)
        if issues:
            unavailable[tab] = issues
    return {"tabs": result, "duplicate_rows": duplicates,
            "unavailable_prefixes": unavailable,
            "leaderboard_sha256": expected, "leaderboard_bytes": len(raw)}


def jaccard(left: set, right: set) -> float | None:
    union = left | right
    return len(left & right) / len(union) if union else None


def tab_statistics(snapshots: dict, tab: str) -> dict:
    days = sorted(snapshots)
    result = {}
    for top in (10, 50):
        samples = {
            day: set(snapshots[day]["tabs"][tab][:top])
            for day in days if tab in snapshots[day]["tabs"]
            and len(snapshots[day]["tabs"][tab]) >= top
            and str(top) not in snapshots[day].get("unavailable_prefixes", {}).get(tab, {})
        }
        lags = {}
        for lag in (1, 30, 60, 90):
            values, pairs = [], []
            eligible = max(0, (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days + 1 - lag)
            for day, members in samples.items():
                earlier = (date.fromisoformat(day) - timedelta(days=lag)).isoformat()
                if earlier < days[0]:
                    continue
                if earlier in samples:
                    value = jaccard(samples[earlier], members)
                    if value is not None:
                        values.append(value)
                        pairs.append({"from": earlier, "to": day, "jaccard": value})
            lags[str(lag)] = {
                "calendar_pairs_available": len(values),
                "calendar_pairs_unavailable": eligible - len(values),
                "calendar_pairs_total": eligible,
                "mean": statistics.fmean(values) if values else None,
                "median": statistics.median(values) if values else None,
                "pairs": pairs,
            }
        spells, current, previous_day = [], {}, None
        for day in days:
            members = samples.get(day)
            consecutive = previous_day is not None and (date.fromisoformat(day) - previous_day).days == 1
            if members is None or not consecutive:
                spells.extend(current.values())
                current = {}
            if members is not None:
                for wallet in set(current) - members:
                    spells.append(current.pop(wallet))
                for wallet in members:
                    current[wallet] = current.get(wallet, 0) + 1
            previous_day = date.fromisoformat(day)
        spells.extend(current.values())
        may = [day for day in samples if day.startswith("2026-05-")]
        origins = sorted(set(([may[0]] if may else []) + (["2026-05-23"] if "2026-05-23" in samples else [])))
        cohorts = []
        for origin in origins:
            for month in ("2026-07", "2026-09", "2026-11"):
                endpoints = [day for day in samples if day.startswith(month)]
                target = endpoints[-1] if endpoints else None
                cohorts.append({
                    "origin": origin, "target_month": month, "target_date": target,
                    "retained": len(samples[origin] & samples[target]) if target else None,
                    "cohort_n": len(samples[origin]),
                    "retained_fraction": len(samples[origin] & samples[target]) / len(samples[origin]) if target else None,
                })
        result[str(top)] = {
            "snapshot_count": len(samples), "lags": lags,
            "unclassified_snapshot_dates": [day for day in days if day not in samples],
            "observed_spell_count": len(spells),
            "median_consecutive_observed_days": statistics.median(spells) if spells else None,
            "spells_are_censored_at_capture_gaps": True, "cohort_retention": cohorts,
        }
    return result


def run(archive_root: Path, frozen: Path, workspace: Path, output: Path) -> dict:
    before = read_json(frozen)
    checkpoint = workspace / "leaderboard_daily_derived.json"
    snapshots = read_json(checkpoint)["snapshots"] if checkpoint.exists() else {}
    for index, record in enumerate(before["archives"], 1):
        path = archive_root / record["path"]
        day = path.name.removesuffix(".tar.xz")
        if day in snapshots:
            if snapshots[day]["archive_sha256"] != record["sha256"]:
                raise ValueError("archive checkpoint hash differs")
            continue
        manifest_path = archive_root / record["manifest"]["path"]
        if sha256_file(manifest_path) != record["manifest"]["sha256"]:
            raise ValueError("immutable archive manifest changed")
        daily = extract_daily(path, read_json(manifest_path))
        daily["archive_sha256"] = record["sha256"]
        snapshots[day] = daily
        atomic_json(checkpoint, {"snapshots": snapshots, "scope": "Derived wallet sets, kept on VM only."})
        logger.info("Streamed leaderboard=%d/%d date=%s tabs=%d",
                    index, len(before["archives"]), day, len(daily["tabs"]))
    tabs = sorted(set(tab for daily in snapshots.values() for tab in daily["tabs"]))
    days = sorted(snapshots)
    start, stop = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    expected = [(start + timedelta(days=n)).isoformat() for n in range((stop - start).days + 1)]
    result = {
        "schema_version": 1, "status": "complete", "generated_at": utc_now(),
        "producer_sha256": sha256_file(Path(__file__)),
        "frozen_input_manifest_sha256": sha256_file(frozen),
        "derived_daily_sets_sha256": sha256_file(checkpoint),
        "archive_count": len(snapshots), "first_date": days[0], "last_date": days[-1],
        "calendar_span_days": len(expected), "missing_calendar_dates": sorted(set(expected) - set(days)),
        "unclassified_prefixes": {
            day: row.get("unavailable_prefixes", {}) for day, row in snapshots.items()
            if row.get("unavailable_prefixes")
        },
        "tabs": {tab: tab_statistics(snapshots, tab) for tab in tabs},
        "scope": "Descriptive observed ranks; actual calendar lags. Gaps are not replaced with the next snapshot, and observed spells are censored.",
    }
    atomic_json(output, result)
    logger.info("Leaderboard churn complete archives=%d tabs=%d missing_days=%d",
                len(snapshots), len(tabs), len(result["missing_calendar_dates"]))
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, required=True)
    parser.add_argument("--frozen-inputs", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    setup_logging(args.workspace / "churn.log")
    run(args.archive_root, args.frozen_inputs, args.workspace, args.out)


if __name__ == "__main__":
    main()
