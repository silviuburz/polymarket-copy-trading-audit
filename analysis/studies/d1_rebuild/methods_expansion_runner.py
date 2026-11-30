"""Run the fixed D1-D4 grids with per-case source-hashed checkpoints."""
from __future__ import annotations

import argparse
import itertools
import json
import logging
import statistics
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.clients.price_history_v2 import ExpansionPriceClient
from analysis.studies.d1_rebuild.follow_cap_binding_audit import event_key, load_trades
from analysis.studies.d1_rebuild.methods_expansion_common import (
    atomic_json, canonical_hash, read_json, setup_logging, sha256_file, utc_now, write_gzip,
)
from analysis.studies.d1_rebuild.methods_expansion_simulator import (
    DAY, Context, Execution, Selection, price_gate, return_summary, selection_funnel,
    simulate, summary_cells,
)
from analysis.studies.d1_rebuild.methods_expansion_evidence import candidate_records

logger = logging.getLogger("methods_runner")
RUNNER_SHA256 = sha256_file(Path(__file__))
CLOB_MINIMUM_INTERVAL = .05
START, END60, END120, END150 = 1779494400, 1784678399, 1789862399, 1792454399
FILENAMES = {
    "D1": "d1_extended_oos_120d_150d_summary.json",
    "D2": "d2_leader_identification_funnel.json",
    "D3": "d3_bounded_horizon_first_m_trades.json",
    "D4": "d4_execution_stage_grid.json",
}


def epoch(day: str, end=False) -> int:
    value = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())
    return value + DAY - 1 if end else value


def evidence(result: dict, directory: Path) -> Iterator[dict]:
    return candidate_records(directory / result["evidence_file"])


def frozen_quotes(root: Path, arm: str) -> tuple[dict, list[dict]]:
    folder = "historical_condition_map_sqlite" if arm == "historical" else "oos_condition_map_sqlite_60d"
    rows = load_trades(root / "analysis/metrics_v2" / folder / "complete_wallets_ledger.json.gz")
    quotes = {
        event_key(row): {"t": int(row["oracle_price_ts"]), "p": float(row["follower_mid_price"]),
                         "source": "history" if row["price_source"] == "oracle_history" else "trades"}
        for row in rows
    }
    return quotes, rows


def run_case(context, selection, execution, client, directory, quotes, start=None, end=None, carry=None):
    prefetch_key = (selection, execution.delay, start, end, carry, context.arm)
    if not hasattr(client, "prefetched_cases"):
        client.prefetched_cases = set()
    if prefetch_key not in client.prefetched_cases:
        identity, _ = context.select(selection)
        client.prefetch_candidates(context.candidates(
            identity, carry if carry is not None else context.start if start is None else start,
            context.end if end is None else end,
        ), execution.delay)
        client.prefetched_cases.add(prefetch_key)
    return simulate(
        context, selection, execution,
        lambda asset, target, **kwargs: client.get_price_at(
            asset, target, allow_secondary=execution.secondary_history, **kwargs),
        context.start if start is None else start, context.end if end is None else end,
        evidence_dir=directory, carry_from=carry, frozen_quotes=quotes,
        quote_producer_sha256=client.producer_sha256,
        quote_dependency_sha256=client.dependency_fingerprint,
    )


def view_result(context, original, directory, start, end, label):
    records = [row for row in evidence(original, directory) if start <= row["action_ts"] <= end]
    accepted = [row for row in records if row["first_exit"] == "accepted"]
    _, selection = context.select(Selection(**original["selection"]))
    exits = {}
    for row in records:
        exits[row["first_exit"]] = exits.get(row["first_exit"], 0) + 1
    return {
        "label": label, "start": start, "end": end,
        "calendar_days": (end - start + 1) // DAY,
        "cap_mode": "carried_from_arm_start", "parent_case_id": original["case_id"],
        "candidate_count": len(records), "first_exit": exits, **summary_cells(accepted),
        "selection_funnel": selection_funnel(selection, records, accepted, start, end),
        "parent_evidence_sha256": original["evidence_sha256"],
        "policy_coverage_complete": not any(exits.get(value, 0) for value in (
            "quote_request_unavailable", "unknown_prior_follow_cap", "unknown_prior_horizon_state")),
    }


def baseline_parity(context, result, directory, frozen_rows) -> dict:
    rows = [row for row in evidence(result, directory) if row["first_exit"] == "accepted"
            and row["action_ts"] <= END60]
    if context.arm == "historical":
        rows = [row for row in evidence(result, directory) if row["first_exit"] == "accepted"]
    keys = [(row["action_ts"], context.wallets[row["unit"]].lower(), row["conditionId"], row["label"])
            for row in rows]
    expected = [event_key(row) for row in frozen_rows]
    old_by_key = {event_key(row): row for row in frozen_rows}
    pairs = [(row, old_by_key[key]) for key, row in zip(keys, rows, strict=True) if key in old_by_key]
    max_difference = max((abs(a["return_pct"] - b["follower_return_pct"]) for a, b in pairs), default=0.0)
    result = {
        "source_keys_identical_in_order": keys == expected,
        "raw_follows": len(rows),
        "direct_history_follows": sum(row["source"] == "history" for row in rows),
        "maximum_recorded_serialization_return_difference_pp": max_difference,
        "returns_equal_at_reported_two_decimals": all(
            format(a["return_pct"], ".2f") == format(float(b["follower_return_pct"]), ".2f")
            for a, b in pairs
        ),
        "added_follow_keys": len(set(keys) - set(expected)),
        "removed_follow_keys": len(set(expected) - set(keys)),
        "difference_scope": "Returns compared on shared source event keys, never by shifted row positions.",
    }
    result["passed"] = keys == expected and max_difference <= .000100000001
    if not result["passed"] and context.arm != "historical":
        raise ValueError(f"baseline selection/return parity gate failed: {result}")
    if not result["passed"]:
        if (context.entity_digest is None or result["removed_follow_keys"]
                or max_difference > .000100000001):
            raise ValueError(f"historical change is not the declared additive entity-cleaning reconciliation: {result}")
        logger.warning("Historical reference differs after verified entity exclusions: %s", result)
        result["reconciliation_status"] = "changed_after_verified_protocol_entity_exclusion"
    return result


def d1(context, client, directory, quotes, frozen_rows, spec):
    baseline = run_case(context, Selection(), Execution(), client, directory, quotes)
    parity = baseline_parity(context, baseline, directory, frozen_rows)
    windows = []
    cumulative = []
    if context.arm == "historical":
        for first, last in spec["periods"]["historical_blocks"]:
            windows.append(view_result(context, baseline, directory, epoch(first), epoch(last, True),
                                       f"{first}..{last}"))
    else:
        for days in range(30, 151, 30):
            end = START + days * DAY - 1
            if end <= context.end:
                result = view_result(context, baseline, directory, START, end, f"cumulative_{days}d")
                cumulative.append(result)
                if days in (60, 120, 150):
                    windows.append(result)
        for block in range(5):
            first, last = START + block * 30 * DAY, START + (block + 1) * 30 * DAY - 1
            if last <= context.end:
                windows.append(view_result(context, baseline, directory, first, last, f"prospective_block_{block+1}"))
        if context.end > END60:
            for days, last in ((120, END120), (150, END150)):
                for mode in ("carried", "reset"):
                    if last > context.end:
                        continue
                    result = run_case(context, Selection(), Execution(), client, directory, quotes,
                                      END60 + 1, last, START if mode == "carried" else None)
                    windows.append({"label": f"days61_to_{days}_{mode}_cap", **result})
    return {"arm": context.arm, "baseline": baseline, "baseline_parity": parity,
            "windows": windows, "cumulative_checkpoints": cumulative}


def d2_configs():
    configs = set()
    for metric in ("win_rate", "total_pnl", "stake_roi", "equal_pos_roi", "brier"):
        counts = (5, 10, 25, 50) if metric == "brier" else (1, 5, 10, 25, 50)
        for minimum in counts:
            configs.add(Selection(metric=metric, minimum=minimum))
    for metric, minimum, lookback, top, recent in itertools.product(
        ("brier", "stake_roi"), (10, 25), (30, 60, 90, 180), (5, 10, 25), (False, True),
    ):
        configs.add(Selection(metric, lookback, minimum, top, recent))
    return sorted(configs, key=lambda row: (row.metric, row.lookback, row.minimum, row.top_k, row.recent))


def d2(context, client, directory, quotes):
    return {"arm": context.arm, "rows": [
        run_case(context, selection, Execution(), client, directory, quotes)
        for selection in d2_configs()
    ]}


def marginal_buckets(rows):
    result = {}
    for axis, field in (("lifetime", "lifetime_follow_index"), ("spell", "spell_follow_index")):
        values = []
        for lower, upper in ((1, 1), (2, 3), (4, 5), (6, 10), (11, 25), (26, None)):
            selected = [row for row in rows if row["source"] == "history" and row[field] >= lower
                        and (upper is None or row[field] <= upper)]
            values.append({
                "first_index": lower, "last_index": upper, "full_support": return_summary(selected),
                "interior": return_summary([row for row in selected if .01 <= row["mid"] <= .99]),
                "win_rate": statistics.fmean(row["payout"] for row in selected) if selected else None,
                "mean_fill": statistics.fmean(row["fill"] for row in selected) if selected else None,
            })
        result[axis] = values
    return result


def d3(context, client, directory, quotes):
    rows, marginal = [], []
    for metric, minimum, lookback in itertools.product(("brier", "stake_roi"), (10, 25), (30, 90)):
        selection = Selection(metric, lookback, minimum)
        uncapped = run_case(context, selection, Execution(), client, directory, quotes)
        accepted = [row for row in evidence(uncapped, directory) if row["first_exit"] == "accepted"]
        marginal.append({"selection": asdict(selection), "parent_case_id": uncapped["case_id"],
                         "parent_evidence_sha256": uncapped["evidence_sha256"],
                         "buckets": marginal_buckets(accepted)})
        for scope, first_m in itertools.product(("spell", "lifetime"), (1, 3, 5, 10, 25, None)):
            rows.append(run_case(context, selection, Execution(cap_scope=scope, first_m=first_m),
                                 client, directory, quotes))
        for days in (3, 7, 14, 30):
            rows.append(run_case(context, selection, Execution(horizon_days=days),
                                 client, directory, quotes))
    return {"arm": context.arm, "rows": rows, "marginal_follow_order": marginal}


def matched_gate_summary(accepted, gate):
    result = {}
    for label, desired in (("gate_pass", True), ("gate_reject", False)):
        rows = [row for row in accepted if row["source"] == "history"
                and price_gate(gate, row["mid"], row["leader_price"]) == desired]
        leader = [row for row in rows if row["leader_return_pct"] is not None]
        result[label] = {
            "follower_full": return_summary(rows),
            "follower_interior": return_summary([row for row in rows if .01 <= row["mid"] <= .99]),
            "leader_full": return_summary(leader, "leader_return_pct"),
            "leader_interior": return_summary([row for row in leader if .01 <= row["mid"] <= .99], "leader_return_pct"),
            "unavailable_leader_return": len(rows) - len(leader),
        }
    return result


def early_exit(context, baseline, directory, client):
    identity = canonical_hash({"parent_case_id": baseline["case_id"],
                               "producer_sha256": sha256_file(Path(__file__))})[:24]
    path = directory / f"historical_sell_mirroring_{identity}.json.gz"
    summary_path = directory / f"historical_sell_mirroring_{identity}.summary.json"
    if summary_path.exists():
        saved = read_json(summary_path)
        if saved["evidence_sha256"] != sha256_file(path):
            raise ValueError("historical exit checkpoint evidence changed")
        return saved
    context.db.execute("CREATE INDEX IF NOT EXISTS trades_sell_token ON trades(unit,asset,side,ts,event_id)")
    context.db.commit()
    accepted = [row for row in evidence(baseline, directory) if row["first_exit"] == "accepted"]
    records, exact, bound = [], [], []
    with_sell = eligible = unavailable = censored = 0
    exit_sources, exit_lags = Counter(), []
    for index, row in enumerate(accepted, 1):
        record = dict(row)
        sell = context.db.execute(
            """SELECT ts,leader_price,asset FROM trades
               WHERE unit=? AND condition_id=? AND asset=? AND side='SELL' AND ts>?
               ORDER BY ts,event_id LIMIT 1""",
            (row["unit"], row["conditionId"], row["asset"], row["observation_ts"]),
        ).fetchone()
        if sell is None:
            if row["resolution_ts"] > context.end:
                record["sell_status"] = "sell_tape_ends_before_settlement"
                censored += 1
            else:
                record["sell_status"] = "no_subsequent_sell"
                exact.append({**row, "return_pct": row["return_pct"]})
                bound.append({**row, "return_pct": row["return_pct"]})
        else:
            with_sell += 1
            target = sell[0] + 3600
            record.update({"leader_sell_ts": sell[0], "leader_sell_price": sell[1]})
            if target >= row["resolution_ts"]:
                record["sell_status"] = "sell_delay_not_before_settlement"
                exact.append({**row, "return_pct": row["return_pct"]})
                bound.append({**row, "return_pct": row["return_pct"]})
            elif sell[2] != row["asset"]:
                record["sell_status"] = "different_token_unclassified"
                unavailable += 1
            else:
                eligible += 1
                generous = 100 * (max(0, sell[1] - .01) / row["fill"] - 1)
                bound.append({**row, "return_pct": generous})
                record["leader_print_sensitivity_return_pct"] = generous
                try:
                    observation = client.get_price_at(row["asset"], target, condition_id=row["conditionId"])
                except (requests.RequestException, RuntimeError, ValueError, OSError) as error:
                    logger.error("Historical exit quote unavailable event=%d: %s", row["event_id"], error)
                    observation = None
                    record["exit_quote_error"] = f"{type(error).__name__}: {error}"
                if (observation is None or not target <= observation["t"] < row["resolution_ts"]
                        or not 0 <= observation["p"] <= 1):
                    unavailable += 1
                    record["sell_status"] = "no_verified_pre_settlement_exit_quote"
                else:
                    value = 100 * (max(0, observation["p"] - .01) / row["fill"] - 1)
                    exact.append({**row, "return_pct": value})
                    record.update({"sell_status": "mirrored_quote", "exit_quote": observation,
                                   "mirrored_return_pct": value})
                    exit_sources[observation["source"]] += 1
                    exit_lags.append(observation["t"] - target)
        records.append(record)
        if index % 250 == 0:
            logger.info("Historical sell-exit checks=%d/%d", index, len(accepted))
    write_gzip(path, {"records": records, "parent_case_id": baseline["case_id"]})
    result = {
        "follow_count": len(accepted), "with_subsequent_leader_sell": with_sell,
        "pct_with_leader_sell": 100 * with_sell / len(accepted) if accepted else None,
        "sell_delay_before_settlement": eligible, "unclassified_exit_quotes": unavailable,
        "sell_tape_censored_before_settlement": censored,
        "exit_quote_sources": dict(exit_sources),
        "median_exit_quote_lag_seconds": statistics.median(exit_lags) if exit_lags else None,
        "hold_to_settlement": summary_cells(accepted),
        "mirror_first_sell": summary_cells(exact),
        "leader_print_minus_cent_sensitivity": summary_cells(bound),
        "scope": "Public quote/recorded print sensitivities; missing required exits and source-tape censoring are not imputed as holds. Entry-direct-history cells have separately reported exit sources. Not executable profit or a guaranteed realizable bound.",
        "evidence_file": path.name, "evidence_sha256": sha256_file(path),
    }
    atomic_json(summary_path, result)
    return result


def d4(context, client, directory, quotes):
    selection = Selection()
    delays = [run_case(context, selection, Execution(delay=delay), client, directory, quotes)
              for delay in (60, 300, 900, 1800, 3600, 21600, 86400)]
    baseline = next(row for row in delays if row["execution"]["delay"] == 3600)
    accepted = [row for row in evidence(baseline, directory) if row["first_exit"] == "accepted"]
    gates = []
    for gate in ("G0_ungated", "G1_fill_le_leader", "G2_mid_le_leader",
                 "G3_drift_le_2c", "G4_drift_le_5c", "G5_flat_band"):
        gates.append({
            "gate": gate, "policy": run_case(context, selection, Execution(gate=gate), client, directory, quotes),
            "matched_ungated_event_partition": matched_gate_summary(accepted, gate),
        })
    return {"arm": context.arm, "delays": delays, "price_gates": gates,
            "conservative_secondary_history_sensitivity": run_case(
                context, selection, Execution(secondary_history=True), client, directory, quotes),
            "historical_sell_mirroring": early_exit(context, baseline, directory, client) if context.arm == "historical" else {
                "status": "not_identified_from_BUY_only_tape",
            }}


def combine(workspace: Path, output: Path, spec: dict):
    for deliverable, filename in FILENAMES.items():
        arms = {}
        for path in sorted((workspace / "reports").glob(f"{deliverable}_*.json")):
            content = read_json(path)
            arms[content["arm"]] = content
        expected = {"historical", "prospective60", "prospective120", "prospective150"}
        atomic_json(output / filename, {
            "schema_version": 1, "status": "complete" if set(arms) == expected else "in_progress",
            "generated_at": utc_now(), "deliverable": deliverable,
            "specification_sha256": sha256_file(workspace / "METHODS_EXPANSION_SPEC_20261112.json"),
            "specification_canonical_sha256": canonical_hash(spec),
            "producer_sha256": RUNNER_SHA256,
            "arms": arms, "missing_arms": sorted(expected - set(arms)),
            "scope": spec["status"],
            "source_quality": {
                name: read_json(workspace / path) if (workspace / path).exists()
                else {"status": "not_available_yet"}
                for name, path in (
                    ("economics", "BUILD_ECONOMICS.json"),
                    ("condition_mapping", "BUILD_CONDITIONS.json"),
                    ("extended_store", "BUILD_APPEND.json"),
                    ("migration_audit", "MIGRATION_DATA_QUALITY.json"),
                )
            } if deliverable == "D1" else None,
        })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--arm", choices=("historical", "prospective60", "prospective150"), required=True)
    parser.add_argument("--deliverables", default="D1,D2,D3,D4")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    setup_logging(args.workspace / f"diagnostics_{args.arm}.log")
    spec = read_json(args.workspace / "METHODS_EXPANSION_SPEC_20261112.json")
    if args.arm == "historical":
        source = args.root / "analysis/data/historical_event_store_v2.sqlite"
        economics = args.workspace / "derived/historical_economics.sqlite"
    elif args.arm == "prospective60":
        source = args.root / "analysis/data/oos_event_store_60d_v1.sqlite"
        economics = args.workspace / "derived/prospective_economics.sqlite"
    else:
        source = args.workspace / "derived/oos_event_store_150d_v1.sqlite"
        economics = args.workspace / "derived/prospective_150d_economics.sqlite"
    context = Context(source, economics, args.workspace / f"contexts/{args.arm}", args.arm,
                      clock_overlay=args.workspace / "STRICT_CLOCK_RECONCILIATION.json",
                      entity_exclusions=args.workspace / "ENTITY_EXCLUSIONS.json")
    frozen, frozen_rows = frozen_quotes(args.root, args.arm)
    client = ExpansionPriceClient(args.workspace / "new_quote_cache" / args.arm, [
        args.root / "artifacts/rsos-investigations-20261025/supplemental_cache",
        args.root / "artifacts/cleanroom-validation-methods-v2-definitive",
        args.root,
    ], live=not args.offline)
    client.rate_limit_seconds = CLOB_MINIMUM_INTERVAL
    logger.info("CLOB history request interval=%.2fs; v2 request gate remains unchanged", CLOB_MINIMUM_INTERVAL)
    reports = args.workspace / "reports"
    reports.mkdir(exist_ok=True)
    evidence_directory = args.workspace / f"evidence/{args.arm}"
    evidence_directory.mkdir(parents=True, exist_ok=True)
    try:
        for deliverable in args.deliverables.split(","):
            function = {"D1": d1, "D2": d2, "D3": d3, "D4": d4}[deliverable]
            if deliverable == "D1":
                result = function(context, client, evidence_directory, frozen, frozen_rows, spec)
            else:
                result = function(context, client, evidence_directory, frozen)
            result["runner_sha256"] = RUNNER_SHA256
            result["clob_minimum_request_interval_seconds"] = CLOB_MINIMUM_INTERVAL
            atomic_json(reports / f"{deliverable}_{args.arm}.json", result)
            if args.arm == "prospective150":
                # The cumulative 120-day arm uses the same fixed input store but no future score outcome.
                prior_end, prior_arm = context.end, context.arm
                context.end, context.arm = END120, "prospective120"
                if deliverable == "D1":
                    restricted = d1(context, client, evidence_directory, frozen, frozen_rows, spec)
                else:
                    restricted = function(context, client, evidence_directory, frozen)
                context.end, context.arm = prior_end, prior_arm
                restricted["runner_sha256"] = RUNNER_SHA256
                restricted["clob_minimum_request_interval_seconds"] = CLOB_MINIMUM_INTERVAL
                atomic_json(reports / f"{deliverable}_prospective120.json", restricted)
            combine(args.workspace, args.output, spec)
            logger.info("Completed deliverable=%s arm=%s", deliverable, args.arm)
    finally:
        client.close()
        context.db.close()
    atomic_json(args.workspace / f"QUOTE_INPUTS_{args.arm}.json", {
        "used_cache_files": list(client.used_files.values()),
        "lookup_database_sha256": sha256_file(client.query_path),
        "lookup_database_file": str(client.query_path.relative_to(args.workspace)),
        "quote_adapter_sha256": client.producer_sha256,
        "dependency_sha256": client.dependencies,
        "dependency_fingerprint": client.dependency_fingerprint,
    })


if __name__ == "__main__":
    main()
