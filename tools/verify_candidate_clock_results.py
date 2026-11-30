"""Independently recalculate candidate-clock summaries from shipped evidence."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIRECTORY = Path("analysis/metrics_v2/candidate_clock_20261025")


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def decision(row: dict, clock: str, level: str = "shared") -> bool | None:
    if level in ("shared", "reference") and row["store_status"] != 3:
        return False
    end = row["reference_resolution_ts"] if clock == "common" else row["wallet_close_ts"]
    if end is None:
        return None
    if row["score_resolution_ts"] >= row["ranking_ts"]:
        return False
    if not row["ranking_ts"] <= row["trade_ts"] < row["entry_ts"] < end:
        return False
    observation = row["quote"]
    if observation["status"] == "unavailable":
        return None
    if observation["status"] == "no_observation":
        return False
    if not row["entry_ts"] <= observation["timestamp"] < end:
        return False
    if level == "timestamp":
        return True
    price = observation["price"]
    index = row["raw_index"]
    vector = row["reference_payouts"]
    local_valid = (
        row["side"] == "BUY" and type(index) is int and index >= 0
        and row["store_outcome"] in (0.0, 1.0)
        and vector is not None and sorted(vector) == [0.0, 1.0]
        and isinstance(price, (float, int)) and math.isfinite(price)
        and 0.0 <= price <= 0.99
    )
    if not local_valid:
        return False
    if level == "schema":
        return True
    if row["reference_join"] == "inconsistent":
        return False
    if row["reference_join"] != "verified":
        return None
    return end == row["reference_resolution_ts"] if level == "reference" else True


def acceptance_path(rows: list[dict], clock: str) -> list[str]:
    possible_free = defaultdict(lambda: True)
    possibly_used = defaultdict(lambda: False)
    result = []
    for row in rows:
        key = (row["leader_unit"], row["conditionId"], row["outcome_side"])
        if not possible_free[key]:
            result.append("suppressed")
            continue
        valid = decision(row, clock)
        if valid is False:
            result.append("rejected")
        elif valid is None:
            possibly_used[key] = True
            result.append("unknown_evidence")
        else:
            result.append("unknown_prior_cap" if possibly_used[key] else "accepted")
            possible_free[key] = False
    return result


def return_pct(row: dict) -> float:
    fill = row["quote"]["price"] + 0.01
    return round((row["store_outcome"] / fill - 1.0) * 100.0, 4)


def path_summary(rows: list[dict], statuses: list[str]) -> dict:
    kept = [row for row, status in zip(rows, statuses, strict=True) if status == "accepted"]
    direct = [row for row in kept if row["quote"]["source"] == "history"]
    return {
        "statuses": dict(Counter(statuses)), "accepted": len(kept), "direct_history": len(direct),
        "mean_pct": statistics.fmean([return_pct(row) for row in kept]) if kept else None,
        "direct_mean_pct": statistics.fmean([return_pct(row) for row in direct]) if direct else None,
        "accepted_sequences": [row["sequence"] for row in kept],
    }


def derive(evidence: dict) -> dict:
    rows = evidence["candidates"]
    supported = [row for row in rows if decision(row, "common") is not None
                 and decision(row, "wallet") is not None]
    full = {name: path_summary(rows, acceptance_path(rows, name)) for name in ("common", "wallet")}
    conditional = {name: path_summary(supported, acceptance_path(supported, name))
                   for name in ("common", "wallet")}
    common_ids = set(conditional["common"]["accepted_sequences"])
    wallet_ids = set(conditional["wallet"]["accepted_sequences"])
    conditional["overlap"] = {
        "both": len(common_ids & wallet_ids),
        "common_only": len(common_ids - wallet_ids), "wallet_only": len(wallet_ids - common_ids),
        "neither": len(supported) - len(common_ids | wallet_ids),
        "mean_difference_wallet_minus_common_pp": (
            conditional["wallet"]["mean_pct"] - conditional["common"]["mean_pct"]
            if common_ids and wallet_ids else None
        ),
    }
    conditional["composition"] = {}
    for group, indices in (
        ("both", common_ids & wallet_ids), ("common_only", common_ids - wallet_ids),
        ("wallet_only", wallet_ids - common_ids),
    ):
        selected = [row for row in supported if row["sequence"] in indices]
        conditional["composition"][group] = {
            "n": len(selected),
            "mean_pct": statistics.fmean([return_pct(row) for row in selected]) if selected else None,
            "sum_return_pct": sum(return_pct(row) for row in selected),
        }
    accepted = set(full["common"]["accepted_sequences"])
    observed = [row["event_key_sha256"] for row in rows if row["sequence"] in accepted]
    direct_clocks = Counter()
    for row in rows:
        if row["sequence"] not in accepted or row["quote"]["source"] != "history":
            continue
        label = (
            "unique" if row["wallet_close_ts"] is not None else
            "missing" if row["wallet_close_record_count"] == 0 else
            "multiple" if len(row["wallet_close_times"]) > 1 else "invalid"
        )
        direct_clocks[label] += 1
    full["common"]["known_accepts_match_frozen_in_order"] = observed == evidence["frozen_selection"]
    full["common"]["frozen_accepts_not_reproduced"] = sum(
        (Counter(evidence["frozen_selection"]) - Counter(observed)).values()
    )
    for value in full.values():
        value["full_path_fully_classified"] = not (
            value["statuses"].get("unknown_evidence", 0) or value["statuses"].get("unknown_prior_cap", 0)
        )
    baselines = {}
    for level in ("timestamp", "schema", "reference"):
        values = [decision(row, "wallet", level) for row in rows]
        baselines[level] = {
            "accept": sum(value is True for value in values),
            "reject": sum(value is False for value in values),
            "unclassified": sum(value is None for value in values),
            "accepted_clock_differs_from_common": sum(
                value is True and row["reference_resolution_ts"] is not None
                and row["wallet_close_ts"] != row["reference_resolution_ts"]
                for row, value in zip(rows, values, strict=True)
            ),
        }
    table = Counter()
    for row in rows:
        a, b = decision(row, "common"), decision(row, "wallet")
        table["unclassified" if a is None or b is None else
              ("accept" if a else "reject") + "_common__" + ("accept" if b else "reject") + "_wallet"] += 1
    return {
        "candidate_count": len(rows), "paired_known_candidate_count": len(supported),
        "raw_action_unique": sum(row["raw_action_unique"] for row in rows),
        "wallet_clock_unique": sum(row["wallet_close_ts"] is not None for row in rows),
        "wallet_clock_multiple": sum(len(row["wallet_close_times"]) > 1 for row in rows),
        "wallet_clock_no_matching_record": sum(row["wallet_close_record_count"] == 0 for row in rows),
        "wallet_clock_invalid": sum(row["invalid_wallet_clock_rows"] > 0 for row in rows),
        "reference_joins": dict(Counter(row["reference_join"] for row in rows)),
        "quote_coverage": dict(Counter(row["quote"]["status"] for row in rows)),
        "frozen_direct_clock_linkage": dict(direct_clocks),
        "record_decisions": dict(table),
        "baseline_checks_on_wallet_representation": baselines,
        "full_frame_paths": full, "supported_frame_paths": conditional,
    }


def verify(directory: Path) -> dict:
    root = directory.resolve().parents[2]
    report_path = directory / "candidate_clock_audit_20261025.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    evidence_path = root / report["evidence"]["path"]
    with gzip.open(evidence_path, "rt", encoding="utf-8") as handle:
        evidence = json.load(handle)
    expected = report["results"]
    actual = derive(evidence)
    checks = []

    def check(label, left, right):
        checks.append({"label": label, "passed": left == right})
        if left != right:
            checks[-1].update({"recomputed": left, "reported": right})

    check("evidence bytes", file_hash(evidence_path), report["evidence"]["sha256"])
    check("specification", evidence["specification_sha256"], report["specification_sha256"])
    rows = evidence["candidates"]
    check("frame sequence", [row["sequence"] for row in rows], list(range(1, len(rows) + 1)))
    check("event order", [(row["trade_ts"], row["store_event_id"]) for row in rows],
          sorted((row["trade_ts"], row["store_event_id"]) for row in rows))
    check("unique stored events", len({row["store_event_id"] for row in rows}), len(rows))
    for name, value in actual.items():
        check(name, value, expected[name])
    selected = json.loads((root / report["reference_sample"]["path"]).read_text(encoding="utf-8"))
    group_rank = {"changed_decision": 0, "ambiguous_reference": 1, "agreement": 2}
    condition_groups = {}
    first_rows = {}
    for row in rows:
        a, b = decision(row, "common"), decision(row, "wallet")
        group = "ambiguous_reference" if a is None or b is None else "changed_decision" if a != b else "agreement"
        condition = row["conditionId"]
        first_rows.setdefault(condition, row)
        previous = condition_groups.get(condition)
        if previous is None or group_rank[group] < group_rank[previous]:
            condition_groups[condition] = group
    references = []
    for group in group_rank:
        conditions = [condition for condition, assigned in condition_groups.items() if assigned == group]
        conditions.sort(key=lambda condition: hashlib.sha256(
            ("candidate-clock-20261025|" + condition).encode()).digest())
        for condition in conditions[:10]:
            row = first_rows[condition]
            references.append({
                "group": group, "conditionId": condition, "sequence": row["sequence"],
                "resolution_ts": row["reference_resolution_ts"],
                "reference_payouts": row["reference_payouts"],
            })
    check("prespecified independent-reference selection", references, selected["sample"])
    return {
        "schema_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "producer_sha256": file_hash(Path(__file__)),
        "source_report_sha256": file_hash(report_path),
        "evidence_sha256": file_hash(evidence_path),
        "scope": "Independent summary, cap-state and sample-selection calculation from candidate facts, not independent reconstruction of private raw records.",
        "checks": checks, "n_checks": len(checks),
        "n_failures": sum(not row["passed"] for row in checks),
    }


def compare_replay(reference_path: Path, replay_path: Path) -> list[dict]:
    reference = json.loads(reference_path.read_text(encoding="utf-8"))
    replay = json.loads(replay_path.read_text(encoding="utf-8"))
    payloads = []
    for path, report in ((reference_path, reference), (replay_path, replay)):
        root = path.resolve().parents[3]
        with gzip.open(root / report["evidence"]["path"], "rt", encoding="utf-8") as handle:
            payloads.append(json.load(handle))
    return [
        {"label": "raw replay matches reference summaries",
         "passed": reference["results"] == replay["results"]},
        {"label": "raw replay matches reference candidate facts",
         "passed": payloads[0] == payloads[1]},
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=ROOT / DEFAULT_DIRECTORY)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--compare-report", type=Path)
    args = parser.parse_args()
    result = verify(args.directory)
    if args.compare_report is not None:
        result["checks"].extend(compare_replay(
            args.compare_report, args.directory / "candidate_clock_audit_20261025.json",
        ))
        result["reference_report_sha256"] = file_hash(args.compare_report)
        result["n_checks"] = len(result["checks"])
        result["n_failures"] = sum(not row["passed"] for row in result["checks"])
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"candidate-clock independent checks={result['n_checks']} failures={result['n_failures']}")
    for check in result["checks"]:
        if not check["passed"]:
            print(json.dumps(check))
    return 1 if result["n_failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
