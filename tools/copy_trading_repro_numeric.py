"""Numerical adapters; every estimator below is existing public companion code."""
from __future__ import annotations

from array import array
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
import hashlib
import itertools
import json
import logging
import math
from pathlib import Path
import shutil
import sqlite3
import statistics
import time

import numpy as np

from reproduce_copy_trading import (
    InputContractError, canonical, invalid, json_lines, metric_ref, read_json,
    sha256, source_pair, write_json,
)

LOG = logging.getLogger("copy_trading_reproduction")
NOW = datetime.now(timezone.utc).isoformat(timespec="seconds")
FOLDERS = {
    "historical": "historical_condition_map_sqlite",
    "prospective": "oos_condition_map_sqlite_60d",
    "random_complete": "random_condition_map_sqlite",
    "random_all": "random_condition_map_sqlite",
}


def finite(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        invalid(f"{name} must be a finite JSON number")
    return value


def save_proof(path, report):
    write_json(path, report)
    if report["n_failures"]:
        invalid(f"independent numerical check failed: {path.name}")


def protocol(bundle, metrics, out):
    from analysis.studies.d1_rebuild.methods_expansion_simulator import Execution, Selection
    document = read_json(bundle.role("study_protocol"))
    capture = read_json(bundle.role("capture_metadata"))
    entities_path = bundle.role("entity_exclusions")
    entities = read_json(entities_path)
    selection, execution = Selection(), Execution()
    expected = {
        "k": selection.top_k, "lookback_days": selection.lookback,
        "min_resolved": selection.minimum, "leader_metric": selection.metric,
        "delta_seconds": execution.delay,
        "bid_ask_premium": bundle.contract["parameters"]["premium"],
        "position_size": bundle.contract["parameters"]["stake"],
        "max_follow_per_market": 1, "follow_cap_scope": "leader_market_side",
        "resolution_mode": "condition_map", "warmup_days": 0,
    }
    if document.get("schema_version") != 1 or document.get("policy_parameters") != expected:
        invalid("declared study policy differs from the executed baseline contract")
    cohorts = {}
    for arm in ("historical", "prospective"):
        facts = read_json(bundle.role("follows_" + arm))
        wallets = [row["wallet"] for row in facts["wallets"]]
        if (not wallets or any(not isinstance(value, str) or not value for value in wallets)
                or len(set(wallets)) != len(wallets)):
            invalid("declared cohort has missing or duplicate wallet identifiers")
        cohorts[arm] = set(wallets)
        if arm == "prospective":
            window = {
                name: datetime.fromtimestamp(facts["window"][field], timezone.utc).date().isoformat()
                for name, field in (("start", "start_ts"), ("end", "end_ts"))
            }
    if cohorts["historical"] != cohorts["prospective"]:
        invalid("original study arms do not share the declared locked cohort")
    if document["locked_universe"]["n_wallets"] != len(cohorts["prospective"]):
        invalid("protocol cohort count differs from the supplied wallet identities")
    if document["prospective_window"] != window:
        invalid("declared prospective dates differ from supplied follow facts")
    locks = document["development_history"]
    dates = [
        datetime.fromisoformat(locks[name]["committed_at"])
        for name in ("pool_and_initial_specification", "final_pre_window_design_record")
    ]
    if (any(value.tzinfo is None for value in dates) or dates[0] > dates[1]
            or dates[1].astimezone(timezone.utc).date().isoformat() >= window["start"]):
        invalid("declared protocol lock dates are not ordered before the study window")
    excluded = entities["excluded_wallets"]
    if not isinstance(excluded, dict) or not set(excluded).issubset(cohorts["historical"]):
        invalid("entity exclusions are outside the declared locked cohort")
    for wallet, row in excluded.items():
        error = row["api_error"]
        if (error.get("code") != "invalid_request" or error.get("parameter") != "user"
                or "protocol contract address" not in str(error.get("error", ""))
                or wallet.lower() not in str(error["error"]).lower()):
            invalid("entity exclusion lacks its captured native API classification")
    for arm in ("historical", "prospective60", "prospective150"):
        index = read_json(bundle.role("expansion_" + arm))
        if index["normalization"]["entity_exclusions_sha256"] != sha256(entities_path):
            invalid("expansion normalization uses a different entity-exclusion declaration")
        if set(excluded) & {wallet for _, wallet in index["wallets"]}:
            invalid("a declared excluded entity remains in the expansion wallet map")
    observed = datetime.fromisoformat(capture["extension_first_observed_at"])
    if observed.tzinfo is None:
        invalid("capture timestamp must include its recorded UTC offset")
    output = {
        "schema_version": 1,
        "development_history": locks, "policy_parameters": expected,
        "prospective_window": window,
        "locked_universe": {"n_wallets": len(cohorts["historical"])},
        "declaration_source_sha256": sha256(bundle.role("study_protocol")),
        "scope": "Declared protocol history is an input, not a recreated historical attestation. Policy, dates and cohort identities are checked against the supplied study facts.",
    }
    write_json(metrics / "policy_freeze_20260522.json", output)
    write_json(metrics / "study_input_metadata.json", {
        "schema_version": 1,
        "extension_capture": {"first_observed_at": capture["extension_first_observed_at"]},
        "cohort": {"excluded_protocol_entities": len(excluded)},
        "entity_declaration_sha256": sha256(entities_path),
        "capture_metadata_sha256": sha256(bundle.role("capture_metadata")),
        "scope": "Capture time and native account classifications are recorded input evidence. Cohort counts are derived from supplied identity sets, not copied summary totals.",
    })
    return {"status": "declared_configuration_verified",
            "cohort_identities_checked": len(cohorts["historical"])}


def follow_ledger(document):
    if document.get("schema_version") != 1 or not isinstance(document.get("rows"), list):
        invalid("unsupported accepted-follow fact schema")
    rows, precise = [], []
    seen = set()
    required = (
        "trade_ts", "entry_ts", "oracle_price_ts", "leader_wallet", "conditionId",
        "outcome_side", "leader_price", "follower_mid_price", "price_source", "outcome",
        "resolution_ts",
    )
    forbidden = ("follower_return_pct", "follower_pnl", "follower_fill_price", "trade_brier")
    for source in document["rows"]:
        if any(key not in source for key in required) or any(key in source for key in forbidden):
            invalid("follow inputs contain missing primitives or a precomputed return/fill")
        row = dict(source)
        key = tuple(row[name] for name in ("trade_ts", "leader_wallet", "conditionId", "outcome_side"))
        if key in seen:
            invalid("duplicate frozen accepted-event identity")
        seen.add(key)
        mid = finite(row["follower_mid_price"], "follower_mid_price")
        exact = finite(row.pop("quote_mid_unrounded", mid), "quote_mid_unrounded")
        if abs(exact - mid) > 0.000000500001:
            invalid("unrounded quote and recorded six-place price disagree")
        payout = finite(row["outcome"], "outcome")
        if payout not in (0, 1) or not 0 <= exact <= .99:
            invalid("frozen accepted follow has inadmissible payout or fill support")
        if not row["trade_ts"] < row["entry_ts"] <= row["oracle_price_ts"] < row["resolution_ts"]:
            invalid("frozen accepted follow violates action/entry/observation/settlement ordering")
        fill = exact + .01
        pnl = 100.0 / fill * payout - 100.0
        value = 100.0 * pnl / 100.0
        row.update({
            "follower_fill_price": round(fill, 6),
            "follower_pnl": round(pnl, 4), "follower_return_pct": round(value, 4),
            "trade_brier": round((fill - payout)**2, 6),
            "oracle_lag_seconds": row["oracle_price_ts"] - row["entry_ts"],
        })
        rows.append(row)
        precise.append((row, exact, fill, value, pnl))
    if not rows:
        invalid("empty frozen accepted-event input")
    return rows, precise


def primary(bundle, metrics, out):
    from analysis.studies.d1_rebuild import (
        historical_oos_leader_audit as cross,
        leader_inference_audit as inference,
        oos_result_audit as concentration,
        oos_sqlite_study as sql,
        reviewer_revision_audit as reviewer,
        wi204_matched_execution_audit as execution,
    )
    ledgers, direct, paths = {}, {}, {}
    for arm, folder in FOLDERS.items():
        document = read_json(bundle.role("follows_" + arm))
        rows, precise = follow_ledger(document)
        for row in rows:
            if "cumvol_at_T_shares" not in row:
                invalid(f"{arm}: primary support cells require cumvol_at_T_shares")
            finite(row["cumvol_at_T_shares"], "cumvol_at_T_shares")
        name = "all_wallets_sensitivity" if arm == "random_all" else "complete_wallets"
        ledger_path = metrics / folder / (name + "_ledger.json.gz")
        write_json(ledger_path, {"run_id": name, "trades": rows})
        paths[arm] = ledger_path
        ledgers[arm] = {"trades": rows}
        direct[arm] = [row for row in rows if row["price_source"] == "oracle_history"]
        connection = sqlite3.connect(":memory:")
        connection.execute("""CREATE TABLE follow_trades(
            run_id TEXT, sequence INTEGER, leader_wallet TEXT, condition_id TEXT,
            price_source TEXT, follower_mid_price REAL, follower_fill_price REAL,
            cumvol_shares REAL, follower_return_pct REAL, follower_pnl REAL, row_json TEXT)""")
        connection.executemany("INSERT INTO follow_trades VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
            (name, index, row["leader_wallet"], row["conditionId"], row["price_source"],
             mid, fill, row["cumvol_at_T_shares"], value, pnl, "{}")
            for index, (row, mid, fill, value, pnl) in enumerate(precise, 1)
        ])
        summary = {
            "schema_version": 1, "generated_at": NOW, "run_id": name,
            "window": document["window"], "cells": sql.summarize_cells_sql(connection, name),
            "ledger": metric_ref(ledger_path, metrics), "ledger_sha256": sha256(ledger_path),
            "computational_scope": bundle.contract["components"]["primary"]["scope"],
        }
        if "wallets" in document:
            summary["event_store_counts"] = {
                "wallets": len(document["wallets"]),
                "complete_wallets": sum(bool(row["complete"]) for row in document["wallets"]),
                "incomplete_wallets": sum(not row["complete"] for row in document["wallets"]),
            }
        write_json(metrics / folder / (name + "_summary.json"), summary)
        connection.close()
        if arm in ("historical", "prospective"):
            execution.ROOT = out
            write_json(metrics / folder / "matched_execution_audit.json", execution.run_audit(ledger_path))
            result = concentration.run_audit(ledger_path)
            result["source_ledger"] = metric_ref(ledger_path, metrics)
            write_json(metrics / folder / "concentration_temporal_audit.json", result)

    inf = {"schema_version": 1, "generated_at": NOW}
    for arm, label, seed in (("historical", "historical", 20260712), ("prospective", "oos", 20260713)):
        value = inference.audit_ledger(paths[arm], bundle.contract["parameters"]["bootstrap_primary"], seed)
        value["source"] = metric_ref(paths[arm], metrics)
        inf[label] = value
    write_json(metrics / "leader_inference_audit_60d.json", inf)
    cross_result = cross.run_audit(paths["historical"], paths["prospective"])
    # This producer's source fields are descriptive metadata, not numeric inputs.
    for key in ("historical_ledger", "oos_ledger"):
        if key in cross_result.get("sources", {}):
            arm = "historical" if key == "historical_ledger" else "prospective"
            cross_result["sources"][key] = metric_ref(paths[arm], metrics)
    write_json(metrics / "historical_oos_leader_audit_60d.json", cross_result)
    transfer_path = metrics / "wi213_leaderboard_transfer_audit_60d.json"
    sources = {}
    for key, path in (("historical_ledger", paths["historical"]), ("oos_ledger", paths["prospective"]),
                      ("transfer_audit", transfer_path)):
        sources[key], sources[key + "_sha256"] = source_pair(path, metrics)
    review = {
        "schema_version": 1, "generated_at": NOW, "sources": sources,
        "boundary_price_contribution": {
            arm: reviewer.boundary_audit(direct[arm]) for arm in ("historical", "prospective")
        },
        "prospective_concentration": reviewer.concentration_audit(direct["prospective"]),
        "coverage": {
            "computed": ["boundary_price_contribution", "prospective_concentration"],
            "not_reproduced": ["maker_rebate_rank_deduction"],
        },
    }
    write_json(metrics / "reviewer_revision_audit_20260726.json", review)
    shutil.copyfile(metrics / FOLDERS["prospective"] / "matched_execution_audit.json",
                    metrics / "wi204_matched_execution_audit_60d.json")
    from verify_copy_trading_results import verify
    save_proof(metrics / "independent_primary_check_20261114.json", verify(out))
    return {"accepted_rows": {arm: len(doc["trades"]) for arm, doc in ledgers.items()}}


def matched(bundle, metrics, out):
    from analysis.studies.d1_rebuild import (
        leader_price_floor_audit as floor_audit,
        wi209_matched_pool_contrast as method,
    )
    leader = metrics / FOLDERS["historical"] / "complete_wallets_ledger.json.gz"
    for mode, name in (("complete", "complete_wallets"), ("all", "all_wallets_sensitivity")):
        random = metrics / "random_condition_map_sqlite" / (name + "_ledger.json.gz")
        result = method.run_audit(read_json(leader), read_json(random),
                                  bundle.contract["parameters"]["bootstrap_contrast"])
        result["source_ledgers"] = {
            "leader": metric_ref(leader, metrics), "leader_sha256": sha256(leader),
            "random": metric_ref(random, metrics), "random_sha256": sha256(random),
        }
        write_json(metrics / f"condition_map_matched_pool_contrast_{mode}_random.json", result)
    floor_summary = floor_audit.build_primary_floor_audit(
        metrics,
        premium=bundle.contract["parameters"]["premium"],
        n_bootstrap=bundle.contract["parameters"]["bootstrap_contrast"],
    )
    write_json(metrics / "leader_price_floor_primary_20261119.json", floor_summary)


def _persistence_profile(bundle, split_date, minimum, n_bootstrap):
    from analysis.studies.d1_rebuild import wi210_persistence_style_audit as method
    split = int(datetime.fromisoformat(split_date).replace(tzinfo=timezone.utc).timestamp())
    result = {
        "schema_version": 1, "generated_at": NOW,
        "split_date": split_date, "split_ts": split,
        "min_positions_per_half": minimum,
        "n_bootstrap": n_bootstrap,
        "computational_scope": bundle.contract["components"]["persistence"]["scope"], "pools": [],
    }
    for pool in ("leaderboard", "random"):
        wallets, bins = {}, defaultdict(lambda: [0.0, 0])
        counts = Counter()
        for item in json_lines(bundle.role("persistence_" + pool)):
            wallet = item["wallet"]
            if wallet in wallets:
                invalid(f"duplicate persistence wallet in {pool}")
            halves = [method.new_half(), method.new_half()]
            counts["wallets_seen"] += 1
            for position in item["positions"]:
                counts["positions_seen"] += 1
                if position is None:
                    counts["positions_missing_mapped_clock_or_outcome"] += 1
                    continue
                if not isinstance(position, list) or len(position) != 3:
                    invalid("invalid mapped-position tuple")
                stamp, price, payout = position
                finite(price, "position price")
                if type(stamp) is not int or payout not in (0, 1):
                    invalid("invalid position resolution clock/payout")
                loss = (price - payout)**2
                half = halves[stamp >= split]
                half["raw_sum"] += loss
                half["raw_n"] += 1
                if .15 <= price <= .85:
                    half["mid_sum"] += loss
                    half["mid_n"] += 1
                key = method.price_time_key(stamp, price)
                half["bins"][key][0] += loss
                half["bins"][key][1] += 1
                bins[key][0] += loss
                bins[key][1] += 1
                counts["resolved_positions"] += 1
            wallets[wallet] = halves
        record = {"pool": pool, **{key: counts[key] for key in (
            "wallets_seen", "positions_seen", "resolved_positions", "positions_missing_mapped_clock_or_outcome")},
                  "n_price_time_strata": len(bins), "metrics": {}}
        for index, metric in enumerate(("raw", "midrange", "price_time_residual")):
            pairs = method.metric_pairs(wallets, bins, metric, minimum)
            record["metrics"][metric] = {
                "split_half_spearman": method.bootstrap_spearman(
                    pairs, n_bootstrap, 20260710 + index),
                "top_decile_test": method.top_decile_test(pairs),
            }
        result["pools"].append(record)
    return result


def persistence(bundle, metrics, out):
    params = bundle.contract["parameters"]
    profiles = params["persistence_profiles"]
    for profile in profiles:
        LOG.info("Persistence split=%s minimum=%s", profile["split_date"], profile["min_positions"])
        result = _persistence_profile(
            bundle, profile["split_date"], profile["min_positions"],
            params["bootstrap_persistence"],
        )
        result["input_manifest_sha256"] = bundle.manifest_sha256
        result["producer_sha256"] = sha256(Path(__file__))
        result["mapped_fact_sha256"] = {
            pool: sha256(bundle.role("persistence_" + pool))
            for pool in ("leaderboard", "random")
        }
        write_json(metrics / "persistence_reanalysis_20261114" / profile["file"], result)
    return {"profiles_recomputed": len(profiles)}


def synthetic(bundle, metrics, out):
    from analysis.studies.d1_rebuild import (
        wi207_breakeven_prevalence_grid as method,
        wi207_breakeven_grid_audit as audit,
    )
    config = bundle.contract["parameters"]["synthetic"]
    seeds = list(range(config["seed_base"], config["seed_base"] + config["seed_count"]))
    params = {
        key: config[key] for key in ("prevalences", "conditional_edges", "n_traders", "n_markets", "markets_per_trader")
    }
    params["seeds"] = seeds
    params["simulator"] = {
        "k": 10, "lookback_days": 90, "min_resolved": 10, "warmup_days": 0,
        "score_prehistory_days": 90, "delta_seconds": 3600, "bid_ask_premium": .01,
        "fill_boundary": "unclamped; raw fill > 1 is infeasible",
    }
    raw = []
    for prevalence, edge, seed in itertools.product(config["prevalences"], config["conditional_edges"], seeds):
        tick = time.monotonic()
        raw.append(method.run_cell(seed, prevalence, edge, config["n_traders"],
                                   config["n_markets"], config["markets_per_trader"]))
        LOG.info("Synthetic run=%d prevalence=%g edge=%g seed=%d seconds=%.3f",
                 len(raw), prevalence, edge, seed, time.monotonic() - tick)
    result = {
        "generated_at": NOW, "params": params, "raw_results": raw,
        "n_cells_complete": len(raw), "n_cells_total": len(seeds) * len(config["prevalences"]) * len(config["conditional_edges"]),
        "summary": method.aggregate(raw, config["prevalences"], config["conditional_edges"]),
    }
    path = metrics / "wi207_breakeven_prevalence_grid.json"
    write_json(path, result)
    checked = audit.run_audit(result, bundle.contract["parameters"]["bootstrap_crossing"])
    checked["source"], checked["source_sha256"] = source_pair(path, metrics)
    write_json(metrics / "wi207_breakeven_prevalence_grid_audit.json", checked)
    return {"regenerated_policy_runs": len(raw)}


def scoring(bundle, metrics, out):
    from verify_copy_trading_scoring import read_item, verify
    from analysis.studies.d1_rebuild.source_semantics_audit import selected
    import ijson
    report = {"schema_version": 1, "generated_at": NOW, "arms": {},
              "scope": bundle.contract["components"]["scoring"]["scope"]}
    for arm in ("historical", "prospective"):
        path = bundle.role("scoring_" + arm)
        if read_item(path, "schema_version") != 1 or read_item(path, "arm") != arm:
            invalid("unsupported scoring series schema or arm")
        if read_item(path, "columns") != [
                "timestamps", "raw_losses", "clipped_losses", "valid_timestamps", "valid_losses"]:
            invalid("incompatible scoring series columns")
        histogram = read_item(path, "price_histogram")
        if (not histogram or any(len(row) != 2 or type(row[1]) is not int or row[1] <= 0
                                 or not math.isfinite(row[0]) for row in histogram)):
            invalid("invalid scoring price histogram")
        units = {}
        with gzip.open(path, "rb") as handle:
            for item in ijson.items(handle, "units.item", use_float=True):
                unit = item["unit"]
                if type(unit) is not int or unit <= 0 or unit in units or len(item["values"]) != 5:
                    invalid("invalid scoring unit")
                columns = tuple(array("q" if index in (0, 3) else "d", values)
                                for index, values in enumerate(item["values"]))
                if not (len(columns[0]) == len(columns[1]) == len(columns[2])
                        and len(columns[3]) == len(columns[4])):
                    invalid("scoring series lengths differ")
                if any(a > b for index in (0, 3) for a, b in zip(columns[index], columns[index][1:])):
                    invalid("unsorted scoring timestamps")
                if any(not math.isfinite(v) or v < 0 for index in (1, 2, 4) for v in columns[index]):
                    invalid("invalid scoring losses")
                units[unit] = columns
        times = read_item(path, "ranking_times")
        comparisons = {}
        for mode in ("clip", "exclude"):
            daily, changes, order_changes = [], 0, 0
            for timestamp in times:
                raw, alternative = selected(units, timestamp, "raw"), selected(units, timestamp, mode)
                union = set(raw) | set(alternative)
                if not union:
                    continue
                changes += set(raw) != set(alternative)
                order_changes += raw != alternative
                daily.append({
                    "ranking_ts": timestamp, "jaccard": len(set(raw) & set(alternative)) / len(union),
                    "raw_selection_sha256": hashlib.sha256(json.dumps(raw).encode()).hexdigest(),
                    "alternative_selection_sha256": hashlib.sha256(json.dumps(alternative).encode()).hexdigest(),
                })
            comparisons[mode] = {
                "days_with_leaders": len(daily), "days_changed": changes,
                "rank_order_changed": order_changes,
                "mean_daily_jaccard": statistics.fmean(row["jaccard"] for row in daily) if daily else None,
                "daily": daily,
            }
        output = metrics / f"scoring_source_inputs_{arm}_20261024.json.gz"
        shutil.copyfile(path, output)
        report["arms"][arm] = {
            "analysis_input": {"file": output.name, "bytes": output.stat().st_size, "sha256": sha256(output)},
            "counts": {
                "old_join_usable_in_score_window": sum(row[1] for row in histogram),
                "score_prices_below_zero": sum(n for price, n in histogram if price < 0),
                "score_prices_above_one": sum(n for price, n in histogram if price > 1),
            },
            "average_price_range": [min(row[0] for row in histogram), max(row[0] for row in histogram)],
            "ranking_sensitivity": {
                "scoring_rows_reconciled": sum(len(value[0]) for value in units.values()),
                "ranking_times": len(times), "ranking_timestamps": times, "comparisons": comparisons,
            },
        }
        if sum(row[1] for row in histogram) != sum(len(value[0]) for value in units.values()):
            invalid("scoring price population does not reconcile with unit series")
    write_json(metrics / "scoring_source_semantics_20261024.json", report)
    save_proof(metrics / "independent_scoring_check_20261114.json", verify(out))


def candidate(bundle, metrics, out):
    from analysis.studies.d1_rebuild import candidate_clock_audit as method
    facts = read_json(bundle.role("candidate_facts"))
    rows = facts["candidates"]
    if ([row["sequence"] for row in rows] != list(range(1, len(rows) + 1))
            or [(row["trade_ts"], row["store_event_id"]) for row in rows]
            != sorted((row["trade_ts"], row["store_event_id"]) for row in rows)):
        invalid("candidate facts not in original chronological sequence")
    result = method.summarize(facts)
    folder = metrics / "candidate_clock_20261025"
    evidence_path = folder / "candidate_clock_evidence_20261025.json.gz"
    write_json(evidence_path, facts)
    sample_path = folder / "candidate_clock_reference_sample_20261025.json"
    sample = method.reference_sample(rows, {
        "independent_reference_sample": {
            "groups_in_priority_order": ["changed_decision", "ambiguous_reference", "agreement"]}
    })
    write_json(sample_path, {"sample": sample})
    write_json(folder / "candidate_clock_audit_20261025.json", {
        "schema_version": 1, "run_status": "complete", "results": result,
        "producer_sha256": sha256(Path(method.__file__)),
        "specification_sha256": facts["specification_sha256"],
        "evidence": {"path": metric_ref(evidence_path, metrics), "sha256": sha256(evidence_path)},
        "reference_sample": {"path": metric_ref(sample_path, metrics), "sha256": sha256(sample_path)},
        "scope": bundle.contract["components"]["candidate"]["scope"],
    })
    from verify_candidate_clock_results import verify
    save_proof(folder / "independent_candidate_check_20261025.json", verify(folder))
    from analysis.studies.d1_rebuild import protocol_validation_audit as conformance
    from analysis.studies.d1_rebuild import schema_baseline_audit as schema
    benchmark = conformance.benchmark()
    if benchmark["contract_correct"] != benchmark["n_cases"]:
        invalid("validator conformance replay failed")
    write_json(metrics / "protocol_validation_20261024.json", {
        "schema_version": 1, "producer_sha256": sha256(Path(conformance.__file__)),
        "benchmark": benchmark,
        "coverage": {"computed": ["benchmark"],
                     "not_reproduced": ["raw_reference_panel", "candidate_replay", "dependence_checks"]},
    })
    schema_result = schema.evaluate()
    if not schema_result["all_contract_verdicts_correct"]:
        invalid("local-schema conformance replay failed")
    write_json(metrics / "schema_baseline_20261024.json", schema_result)


def accounting(bundle, metrics, out):
    from analysis.studies.d1_rebuild import wi213_leaderboard_transfer_audit as method
    document = read_json(bundle.role("accounting_endpoint_facts"))
    if document.get("schema_version") != 1:
        invalid("unsupported accounting endpoint fact schema")
    records = []
    for item in document["rows"]:
        components = item["endpoint_components"]
        required = (
            "leaderboard_before", "leaderboard_after", "closed_realized_pnl",
            "open_cash_pnl", "maker_rebate_usdc", "generic_reward_usdc",
            "closed_complete", "transfer_history_complete",
        )
        if set(components) != set(required):
            invalid("accounting endpoint facts are missing primitive components")
        records.append({**item.get("metadata", {}), "alias": item["alias"],
                        "accounting": method.classify_accounting(**components)})
    write_json(metrics / "wi213_leaderboard_transfer_audit_60d.json", {
        "schema_version": 1, "generated_at": NOW,
        "accounting": {"rows": records, "summary": method.aggregate_accounting(records)},
        "computational_scope": bundle.contract["components"]["accounting"]["scope"],
        "coverage": {"computed": ["accounting/rows", "accounting/summary"],
                     "not_reproduced": ["prospective_arm/activity_prevalence"],
                     "reason": "Frozen per-wallet per-type arm activity observations have not been recovered."},
    })


def churn(bundle, metrics, out):
    from analysis.studies.d1_rebuild import methods_expansion_churn as method
    from datetime import date, timedelta
    document = read_json(bundle.role("daily_rank_facts"))
    snapshots = document["snapshots"]
    if not snapshots:
        invalid("empty daily-rank facts")
    days = sorted(snapshots)
    start, stop = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    expected = [(start + timedelta(days=n)).isoformat() for n in range((stop - start).days + 1)]
    tabs = sorted({tab for daily in snapshots.values() for tab in daily["tabs"]})
    result = {
        "schema_version": 1, "status": "complete", "generated_at": NOW,
        "archive_count": len(snapshots), "first_date": days[0], "last_date": days[-1],
        "calendar_span_days": len(expected), "missing_calendar_dates": sorted(set(expected) - set(days)),
        "unclassified_prefixes": {
            day: row.get("unavailable_prefixes", {}) for day, row in snapshots.items()
            if row.get("unavailable_prefixes")},
        "tabs": {tab: method.tab_statistics(snapshots, tab) for tab in tabs},
        "scope": bundle.contract["components"]["churn"]["scope"],
    }
    write_json(metrics / "methods_expansion_20261112/d5_daily_leaderboard_churn_166d.json", result)


def expansion(bundle, metrics, out):
    from copy_trading_repro_expansion import run
    return run(bundle, metrics, out)


RUNNERS = {
    "protocol": protocol,
    "primary": primary, "matched": matched, "persistence": persistence,
    "synthetic": synthetic, "scoring": scoring, "candidate": candidate,
    "accounting": accounting, "churn": churn, "expansion": expansion,
}
