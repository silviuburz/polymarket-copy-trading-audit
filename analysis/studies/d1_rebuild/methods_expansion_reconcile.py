"""Verify legacy common clocks and prepare a read-only strict-chain analysis overlay."""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.methods_expansion_build import CachedPolygon
from analysis.studies.d1_rebuild.methods_expansion_common import (
    atomic_json, read_json, readonly, setup_logging, sha256_file, utc_now,
)
from analysis.studies.d1_rebuild.methods_expansion_evidence import candidate_records
from analysis.collectors.condition_resolution_map import (
    build_condition_record, open_state_db, store_condition_records,
)

logger = logging.getLogger("methods_clock_reconciliation")
DAY = 86400


def prepare(root: Path, workspace: Path) -> dict:
    source = root / "analysis/data/condition_resolution_map_v2.sqlite"
    frozen_path = workspace / "STRICT_CLOCK_RECONCILIATION.json"
    if frozen_path.exists():
        existing = read_json(frozen_path)
        if (existing["source_condition_map_sha256"] != sha256_file(source)
                or existing["certificate_sha256"] != sha256_file(workspace / "LEGACY_CONDITION_CLOCK_CERTIFICATION.json")):
            raise ValueError("frozen clock reconciliation input changed")
        return existing
    with readonly(source) as db:
        legacy = {
            row[0]: {"timestamp": row[1], "payouts": json.loads(row[2]), "labels": json.loads(row[3])}
            for row in db.execute("""SELECT condition_id,resolution_ts,outcomes_by_index_json,outcomes_json
                FROM condition_records WHERE usable=1
                AND (clock_source IS NULL OR clock_source<>'polygon_condition_resolution')""")
        }
    certificate_path = workspace / "LEGACY_CONDITION_CLOCK_CERTIFICATION.json"
    if certificate_path.exists():
        certificate = read_json(certificate_path)
        if certificate["conditions"] != legacy:
            raise ValueError("legacy clock certificate and immutable source map differ")
    else:
        cache = workspace / "legacy_clock_certification"
        cache.mkdir(exist_ok=True)
        if not (cache / "HEAD.json").exists():
            shutil.copyfile(workspace / "condition_requests/polygon/HEAD.json", cache / "HEAD.json")
        records = CachedPolygon(cache).get_resolutions(sorted(legacy))
        certificate = {"conditions": legacy, "chain_records": records}
        atomic_json(certificate_path, certificate)
    overrides = {}
    for condition, old in legacy.items():
        chain = certificate["chain_records"].get(condition)
        vector = chain["outcomes_by_index"] if chain else None
        usable = chain is not None and vector in ([0.0, 1.0], [1.0, 0.0]) and vector == old["payouts"]
        overrides[condition] = {
            "usable": usable, "original_resolution_ts": old["timestamp"],
            "resolution_ts": chain["block_timestamp"] if chain else None,
            "clock_source": "polygon_condition_resolution" if chain else None,
            "payouts_identical": vector == old["payouts"] if chain else None,
            "chain": chain, "frozen_labels": old["labels"], "frozen_payouts": old["payouts"],
        }
    scores = {}
    for arm in ("historical", "prospective"):
        with readonly(workspace / f"derived/{arm}_economics.sqlite") as db:
            placeholders = ",".join("?" for _ in legacy)
            rows = db.execute(
                f"SELECT resolution_id,wallet_id,condition_id FROM score_economics WHERE condition_id IN ({placeholders})",
                list(legacy),
            ).fetchall() if legacy else []
        scores[arm] = [{"resolution_id": identity, "unit": unit, "condition_id": condition,
                        "original_ts": overrides[condition]["original_resolution_ts"],
                        "corrected_ts": overrides[condition]["resolution_ts"],
                        "usable": overrides[condition]["usable"]} for identity, unit, condition in rows]
    equality, target_counts = {}, {}
    for arm, score_arm in (("historical", "historical"), ("prospective60", "prospective")):
        path = workspace / "contexts" / arm / "simulation_context.sqlite"
        with readonly(path) as db:
            times = dict(db.execute("SELECT day,MIN(ts) FROM trades GROUP BY day"))
        changes = sum(
            (row["original_ts"] >= ranking - lookback * DAY and row["original_ts"] < ranking)
            != (row["corrected_ts"] >= ranking - lookback * DAY and row["corrected_ts"] < ranking)
            for row in scores[score_arm] if row["usable"]
            for ranking in times.values() for lookback in (30, 60, 90, 180)
        )
        equality[arm] = {"changed_score_window_memberships": changes,
                         "dropped_score_rows": sum(not row["usable"] for row in scores[score_arm])}
        report = read_json(workspace / "reports" / f"D1_{arm}.json")
        case = report["baseline"]
        target_counts[arm] = sum(
            row["conditionId"] in overrides for row in candidate_records(
                workspace / "evidence" / arm / case["evidence_file"]))
    result = {
        "schema_version": 1, "created_at": utc_now(), "producer_sha256": sha256_file(Path(__file__)),
        "source_condition_map_sha256": sha256_file(source),
        "certificate_sha256": sha256_file(certificate_path),
        "conditions": overrides, "score_rows": scores,
        "baseline_score_window_reconciliation": equality,
        "baseline_selected_candidates_with_legacy_condition": target_counts,
        "policy": "Use verified Polygon clocks with unchanged binary payout vectors. Exclude uncertified or changed/nonbinary legacy conditions. Preserve all frozen files and original event-store rows.",
    }
    atomic_json(workspace / "STRICT_CLOCK_RECONCILIATION.json", result)
    logger.info("Legacy reconciliation conditions=%d verified_usable=%d score_rows=%d",
                len(overrides), sum(row["usable"] for row in overrides.values()),
                sum(len(rows) for rows in scores.values()))
    return result


def apply_condition_map(workspace: Path) -> dict:
    overlay = read_json(workspace / "STRICT_CLOCK_RECONCILIATION.json")
    connection = open_state_db(workspace / "derived/condition_resolution_map_150d.sqlite")
    records = {}
    for condition, row in overlay["conditions"].items():
        labels = []
        for value in row["frozen_payouts"]:
            matching = [label for label, payout in row["frozen_labels"].items() if payout == value]
            if len(matching) != 1:
                raise ValueError("frozen outcome-index label order is ambiguous")
            labels.append(matching[0])
        record = build_condition_record(condition, {"conditionId": condition, "outcomes": json.dumps(labels)},
                                        row["chain"], None)
        if not row["usable"]:
            record["usable_for_simulation"] = False
            record["exclusion_reason"] = "legacy_condition_lacks_verified_unchanged_binary_payout"
        record["frozen_label_provenance"] = {
            "source_condition_map_sha256": overlay["source_condition_map_sha256"],
            "note": "Unchanged labels reconstructed from the immutable map, not a fresh Gamma response.",
        }
        records[condition] = record
    store_condition_records(connection, records)
    connection.commit()
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    result = {"conditions": len(records), "overlay_sha256": sha256_file(workspace / "STRICT_CLOCK_RECONCILIATION.json"),
              "condition_store_sha256": sha256_file(workspace / "derived/condition_resolution_map_150d.sqlite")}
    atomic_json(workspace / "LEGACY_CONDITION_MAP_REPAIR.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--apply-condition-map", action="store_true")
    args = parser.parse_args()
    setup_logging(args.workspace / "strict_clock_reconciliation.log")
    if args.apply_condition_map:
        apply_condition_map(args.workspace)
    else:
        prepare(args.root, args.workspace)


if __name__ == "__main__":
    main()
