"""Independently verify expansion evidence, immutable inputs and number-level bindings."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import itertools
import json
import logging
import math
import platform
import sqlite3
import statistics
import sys
import tarfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path

import numpy as np
from scipy.stats import binomtest, t as student_t

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.methods_expansion_common import (
    atomic_json, canonical_hash, read_json, readonly, setup_logging, sha256_file, utc_now, write_gzip,
)
from analysis.studies.d1_rebuild.methods_expansion_evidence import capture_header, candidate_records, root_array
from analysis.studies.d1_rebuild.methods_expansion_corpus import ready_capture
from analysis.studies.d1_rebuild.oos_sqlite_study import load_condition_records, resolution_status

logger = logging.getLogger("methods_verification")
DAY = 86400
START, END60, END120, END150 = 1779494400, 1784678399, 1789862399, 1792454399
FILES = (
    "d1_extended_oos_120d_150d_summary.json", "d2_leader_identification_funnel.json",
    "d3_bounded_horizon_first_m_trades.json", "d4_execution_stage_grid.json",
    "d5_daily_leaderboard_churn_166d.json",
)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def compare(actual, expected, path="root"):
    if isinstance(expected, dict):
        require(isinstance(actual, dict), f"{path}: expected an object")
        for key, value in expected.items():
            require(key in actual, f"{path}: missing {key}")
            compare(actual[key], value, f"{path}/{key}")
    elif isinstance(expected, list):
        require(isinstance(actual, list) and len(actual) == len(expected), f"{path}: list length differs")
        for index, (left, right) in enumerate(zip(actual, expected, strict=True)):
            compare(left, right, f"{path}/{index}")
    elif type(expected) is float:
        require(isinstance(actual, (float, int)) and not isinstance(actual, bool)
                and math.isfinite(actual) and math.isclose(actual, expected, rel_tol=1e-10, abs_tol=1e-8),
                f"{path}: {actual!r} != {expected!r}")
    else:
        require(type(actual) is type(expected) and actual == expected,
                f"{path}: {actual!r} != {expected!r}")


def interval(values, units):
    n = len(values)
    if not n:
        return {"n": 0, "leaders": 0, "mean_pct": None, "ci95": [None, None]}
    center = math.fsum(values) / n
    residuals = defaultdict(list)
    for value, unit in zip(values, units, strict=True):
        residuals[unit].append(value - center)
    g = len(residuals)
    bounds = [None, None]
    if g >= 2:
        variance = (g / (g - 1)) * math.fsum(math.fsum(items) ** 2 for items in residuals.values()) / n ** 2
        radius = float(student_t.ppf(.975, g - 1)) * math.sqrt(variance)
        bounds = [center - radius, center + radius]
    return {"n": n, "leaders": g, "mean_pct": center, "ci95": bounds}


def returns(rows, field="return_pct"):
    values, units = [row[field] for row in rows], [row["unit"] for row in rows]
    result = interval(values, units)
    groups = defaultdict(list)
    for value, unit in zip(values, units, strict=True):
        groups[unit].append(value)
    if not groups:
        return {**result, "top_1_share": None, "top_2_share": None,
                "effective_hhi": None, "effective_entropy": None,
                "equal_leader": interval([], []), "drop_top_two": interval([], []),
                "leader_sign_test_p": None}
    sizes = sorted(groups, key=lambda unit: (-len(groups[unit]), unit))
    shares = [len(groups[unit]) / len(rows) for unit in sizes]
    leader_means = [math.fsum(groups[unit]) / len(groups[unit]) for unit in sorted(groups)]
    equal = interval(leader_means, list(range(len(leader_means))))
    if len(leader_means) >= 2:
        mean = math.fsum(leader_means) / len(leader_means)
        sample_variance = math.fsum((value - mean) ** 2 for value in leader_means) / (len(leader_means) - 1)
        radius = float(student_t.ppf(.975, len(leader_means) - 1)) * math.sqrt(sample_variance / len(leader_means))
        equal["ci95"] = [mean - radius, mean + radius]
    kept = [row for row in rows if row["unit"] not in sizes[:2]]
    positive = sum(value > 0 for value in leader_means)
    negative = sum(value < 0 for value in leader_means)
    result.update({
        "top_1_share": shares[0], "top_2_share": sum(shares[:2]),
        "effective_hhi": 1 / math.fsum(value * value for value in shares),
        "effective_entropy": math.exp(-math.fsum(value * math.log(value) for value in shares)),
        "equal_leader": equal,
        "drop_top_two": interval([row[field] for row in kept], [row["unit"] for row in kept]),
        "positive_leaders": positive, "negative_leaders": negative,
        "leader_sign_test_p": float(binomtest(positive, positive + negative, .5).pvalue)
        if positive + negative else None,
    })
    return result


def cells(rows):
    direct = [row for row in rows if row["source"] == "history"]
    lags = [row["observation_ts"] - row["target_ts"] for row in direct]
    return {
        "raw_accepted": len(rows), "price_sources": dict(Counter(row["source"] for row in rows)),
        "full_support": returns(direct),
        "interior": returns([row for row in direct if .01 <= row["mid"] <= .99]),
        "all_recorded_sources": returns(rows),
        "observation_lag": {"median_seconds": statistics.median(lags) if lags else None,
                            "maximum_seconds": max(lags) if lags else None},
    }


def gate(name, price, leader):
    limits = {
        "G0_ungated": True, "G1_fill_le_leader": price + .01 <= leader,
        "G2_mid_le_leader": price <= leader, "G3_drift_le_2c": price <= leader + .02,
        "G4_drift_le_5c": price <= leader + .05, "G5_flat_band": abs(price - leader) <= .005,
    }
    return limits[name]


def context_arm(arm):
    return "prospective150" if arm == "prospective120" else arm


def case_path(workspace, result):
    return workspace / "evidence" / context_arm(result["arm"]) / result["evidence_file"]


@lru_cache(maxsize=4)
def selection_input(path):
    return read_json(Path(path))


def selection_for(workspace, result):
    path = case_path(workspace, result)
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        first = handle.readline()
    marker = ',"candidate_records":[\n'
    if first.endswith(marker):
        identity = json.loads(first[:-len(marker)] + "}")["selection_id"]
    else:
        identity = read_json(path)["selection_id"]
    source = workspace / "contexts" / context_arm(result["arm"]) / f"selection_{identity}.json.gz"
    return selection_input(str(source))


def funnel(summary, counts, active_slots, accepted, start, end):
    slots = [row for row in summary["slots"] if start // DAY <= row["day"] <= end // DAY]
    selected = {row["unit"] for row in slots}
    direct_units = {row["unit"] for row in accepted if row["source"] == "history"}
    daily = [count for day, count in zip(summary["days"], summary["eligible_counts"], strict=True)
             if start // DAY <= day <= end // DAY]
    forward = [counts[unit] for unit in selected]

    def avg(values):
        return math.fsum(values) / len(values) if values else None

    def med(values):
        return statistics.median(values) if values else None

    observed = {
        "mean_daily_eligible_wallets": avg(daily),
        "distinct_selected_leaders": len(selected), "selected_leader_days": len(slots),
        "selection_window_activity": {},
        "forward_activity_survival": {
            "pct_selected_leaders_with_any_forward_buy": 100 * len(counts) / len(selected) if selected else None,
            "pct_selected_leader_days_with_buy": 100 * len(active_slots) / len(slots) if slots else None,
            "pct_selected_leaders_with_accepted_follow": 100 * len(direct_units) / len(selected) if selected else None,
            "mean_forward_candidate_buys_per_selected_leader": avg(forward),
            "median_forward_candidate_buys_per_selected_leader": med(forward),
        },
        "left_truncated_lookback_days_in_arm": summary["left_truncated_lookback_days"],
        "selected_slots_with_left_truncated_14d_buy_history": sum(
            row["rank_ts"] - 14 * DAY < summary["trade_history_start_ts"] for row in slots),
        "selected_slots_with_left_truncated_buy_lookback": sum(
            row["rank_ts"] - summary["config"]["lookback"] * DAY < summary["trade_history_start_ts"] for row in slots),
    }
    for name, field in (
        ("resolved_positions", "score_count"), ("prior_14d_buys", "buy_count"),
        ("trailing_lookback_buys", "trailing_buys"),
    ):
        values = [row[field] for row in slots]
        observed["selection_window_activity"][f"mean_{name}"] = avg(values)
        observed["selection_window_activity"][f"median_{name}"] = med(values)
    return observed


def collect_cases(value, result=None):
    found = {} if result is None else result
    if isinstance(value, dict):
        if all(key in value for key in ("case_id", "evidence_file", "first_exit")):
            identity = value["case_id"]
            if identity in found:
                require(found[identity]["evidence_sha256"] == value["evidence_sha256"],
                        f"case {identity}: inconsistent reused evidence")
            found[identity] = value
        for child in value.values():
            collect_cases(child, found)
    elif isinstance(value, list):
        for child in value:
            collect_cases(child, found)
    return found


def check_case(workspace, result):
    path = case_path(workspace, result)
    require(sha256_file(path) == result["evidence_sha256"], f"{path.name}: evidence changed")
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        first = handle.readline()
    marker = ',"candidate_records":[\n'
    header = json.loads(first[:-len(marker)] + "}") if first.endswith(marker) else read_json(path)
    require(canonical_hash(header["case"])[:24] == result["case_id"], "case signature differs")
    compare(result, header["case"], "case parameters")
    require(result["clock_overlay_sha256"] == sha256_file(workspace / "STRICT_CLOCK_RECONCILIATION.json"),
            "case did not use the frozen strict-clock overlay")
    if (workspace / "ENTITY_EXCLUSIONS.json").exists():
        require(result["entity_exclusions_sha256"] == sha256_file(workspace / "ENTITY_EXCLUSIONS.json"),
                "case did not apply the verified non-user entity exclusions")
    accepted, exits, counts, active_slots = [], Counter(), Counter(), set()
    proximity = 0
    seen = set()
    last_time = None
    for row in candidate_records(path):
        stamp = row["action_ts"], row["event_id"]
        require(last_time is None or stamp >= last_time, f"{path.name}: candidates not in source order")
        last_time = stamp
        require(result["start"] <= row["action_ts"] <= result["end"], f"{path.name}: outside window")
        require(row["side"] == "BUY" and row["rank_ts"] <= row["action_ts"], f"{path.name}: invalid candidate")
        require(row["target_ts"] == row["action_ts"] + result["execution"]["delay"], "nominal target differs")
        exits[row["first_exit"]] += 1
        counts[row["unit"]] += 1
        active_slots.add((row["day"], row["unit"]))
        proximity += int(row["resolution_ts"] is not None and row["target_ts"] >= row["resolution_ts"])
        if row["first_exit"] != "accepted":
            continue
        require(row["clock_source"] == "polygon_condition_resolution", "accepted row lacks Polygon clock")
        require(row["rank_ts"] <= row["action_ts"] < row["target_ts"]
                <= row["observation_ts"] < row["resolution_ts"], "four-clock inequality failed")
        require(row["payout"] in (0.0, 1.0) and 0 <= row["mid"] <= .99, "invalid payout/fill support")
        compare(row["fill"], row["mid"] + .01, "fill")
        compare(row["return_pct"], round(100 * (row["payout"] / row["fill"] - 1), 4), "return")
        expected_leader = 100 * (row["payout"] / row["leader_price"] - 1) if row["leader_price"] > 0 else None
        compare(row["leader_return_pct"], expected_leader, "leader return")
        require(gate(result["execution"]["gate"], row["mid"], row["leader_price"]), "accepted gate failure")
        key = row["unit"], row["conditionId"], row["label"]
        require(key not in seen, "leader-condition-side cap admits duplicate accepted events")
        seen.add(key)
        if result["execution"]["first_m"] is not None:
            field = "spell_follow_index" if result["execution"]["cap_scope"] == "spell" else "lifetime_follow_index"
            require(row[field] <= result["execution"]["first_m"], "first-M cap exceeded")
        horizon = result["execution"]["horizon_days"]
        require(horizon is None or row["action_ts"] < row["spell_start"] + horizon * DAY, "spell horizon exceeded")
        if row["source"] == "v2_history":
            require(result["execution"]["secondary_history"], "secondary source entered primary policy")
            proof = row["quote_provenance"]
            require(proof["observation_interval_start"] >= row["target_ts"], "secondary interval precedes target")
            require(proof["observation_interval_start"] + proof["resolution_seconds"] == row["observation_ts"],
                    "secondary availability upper bound differs")
            require(proof["resolution_seconds"] != 0 or proof["p"] not in (0.0, 1.0),
                    "possible synthetic settlement point admitted")
        accepted.append(row)
    compare(result["candidate_count"], sum(exits.values()), "candidate count")
    compare(result["first_exit"], dict(exits), "first exits")
    compare(result["candidate_settlement_proximity_before_cap"], proximity, "unconditional settlement proximity")
    compare(result, cells(accepted), "case summaries")
    complete = not any(exits[key] for key in (
        "quote_request_unavailable", "unknown_prior_follow_cap", "unknown_prior_horizon_state"))
    compare(result["policy_coverage_complete"], complete, "quote coverage")
    compare(result["selection_funnel"],
            funnel(selection_for(workspace, result), counts, active_slots, accepted, result["start"], result["end"]),
            "selection funnel")
    return {"candidate_rows": sum(exits.values()), "accepted_rows": len(accepted),
            "quote_coverage_complete": complete}


def accepted_rows(workspace, result):
    return [row for row in candidate_records(case_path(workspace, result)) if row["first_exit"] == "accepted"]


def check_view(workspace, view, parent):
    rows = (row for row in candidate_records(case_path(workspace, parent))
            if view["start"] <= row["action_ts"] <= view["end"])
    accepted, counts, slots, exits = [], Counter(), set(), Counter()
    for row in rows:
        counts[row["unit"]] += 1
        slots.add((row["day"], row["unit"]))
        exits[row["first_exit"]] += 1
        if row["first_exit"] == "accepted":
            accepted.append(row)
    compare(view, {"candidate_count": sum(exits.values()), "first_exit": dict(exits), **cells(accepted),
                   "calendar_days": (view["end"] - view["start"] + 1) // DAY}, "window")
    compare(view["selection_funnel"], funnel(selection_for(workspace, parent), counts, slots, accepted,
                                             view["start"], view["end"]), "window funnel")
    require(view["parent_evidence_sha256"] == parent["evidence_sha256"], "window evidence binding differs")


def check_sells(workspace, result):
    path = workspace / "evidence/historical" / result["evidence_file"]
    require(sha256_file(path) == result["evidence_sha256"], "exit evidence changed")
    rows = read_json(path)["records"]
    exact, recorded, lag, sources = [], [], [], Counter()
    for row in rows:
        status = row["sell_status"]
        if status in ("no_subsequent_sell", "sell_delay_not_before_settlement"):
            exact.append(row)
            recorded.append(row)
        if "leader_print_sensitivity_return_pct" in row:
            value = 100 * (max(0, row["leader_sell_price"] - .01) / row["fill"] - 1)
            compare(row["leader_print_sensitivity_return_pct"], value, "recorded sale sensitivity")
            recorded.append({**row, "return_pct": value})
        if status == "mirrored_quote":
            quote = row["exit_quote"]
            require(row["observation_ts"] < row["leader_sell_ts"]
                    < row["leader_sell_ts"] + 3600 <= quote["t"] < row["resolution_ts"],
                    "exit clock order failed")
            value = 100 * (max(0, quote["p"] - .01) / row["fill"] - 1)
            compare(row["mirrored_return_pct"], value, "mirrored exit return")
            exact.append({**row, "return_pct": value})
            sources[quote["source"]] += 1
            lag.append(quote["t"] - row["leader_sell_ts"] - 3600)
    with_sell = sum("leader_sell_ts" in row for row in rows)
    compare(result, {
        "follow_count": len(rows), "with_subsequent_leader_sell": with_sell,
        "pct_with_leader_sell": 100 * with_sell / len(rows) if rows else None,
        "sell_delay_before_settlement": sum(
            "leader_print_sensitivity_return_pct" in row for row in rows),
        "sell_tape_censored_before_settlement": sum(
            row["sell_status"] == "sell_tape_ends_before_settlement" for row in rows),
        "unclassified_exit_quotes": sum(row["sell_status"] in (
            "different_token_unclassified", "no_verified_pre_settlement_exit_quote") for row in rows),
        "exit_quote_sources": dict(sources),
        "median_exit_quote_lag_seconds": statistics.median(lag) if lag else None,
        "hold_to_settlement": cells(rows), "mirror_first_sell": cells(exact),
        "leader_print_minus_cent_sensitivity": cells(recorded),
    }, "historical exits")


def selection_tuple(row):
    return tuple(row[key] for key in ("metric", "lookback", "minimum", "top_k", "recent"))


def check_grids(documents, spec):
    expected = {
        (metric, 90, minimum, 10, False)
        for metric in spec["fixed_grids"]["ranking_metrics"]
        for minimum in (spec["fixed_grids"]["brier_minimum_counts"]
                        if metric == "brier" else spec["fixed_grids"]["minimum_counts"])
    }
    expected.update(itertools.product(
        spec["fixed_grids"]["sensitivity_metrics"], spec["fixed_grids"]["lookback_days"],
        spec["fixed_grids"]["sensitivity_minimum_counts"], spec["fixed_grids"]["top_k"], (False, True),
    ))
    required_arms = {"historical", "prospective60", "prospective120", "prospective150"}
    for document in documents[:4]:
        require(document["status"] == "complete" and set(document["arms"]) == required_arms,
                f"{document['deliverable']}: missing required arms")
    for arm in sorted(required_arms):
        rows = documents[1]["arms"][arm]["rows"]
        require(len(rows) == len(expected) and {selection_tuple(row["selection"]) for row in rows} == expected,
                f"{arm}: identification grid differs")
        observed = {
            (*selection_tuple(row["selection"]), row["execution"]["cap_scope"],
             row["execution"]["first_m"], row["execution"]["horizon_days"])
            for row in documents[2]["arms"][arm]["rows"]
        }
        bounded = set()
        for metric, minimum, lookback in itertools.product(("brier", "stake_roi"), (10, 25), (30, 90)):
            base = metric, lookback, minimum, 10, False
            bounded.update((*base, scope, first, None) for scope, first in itertools.product(
                ("spell", "lifetime"), spec["fixed_grids"]["first_m"]))
            bounded.update((*base, "none", None, horizon) for horizon in spec["fixed_grids"]["time_horizon_days"])
        require(len(documents[2]["arms"][arm]["rows"]) == len(bounded) and observed == bounded,
                f"{arm}: bounded-follow grid differs")
        execution = documents[3]["arms"][arm]
        require({row["execution"]["delay"] for row in execution["delays"]}
                == set(spec["fixed_grids"]["delay_seconds"]), "delay grid differs")
        require(len({row["candidate_count"] for row in execution["delays"]}) == 1,
                "delay grid is not on the same full candidate universe")
        require({row["gate"] for row in execution["price_gates"]}
                == set(spec["fixed_grids"]["price_gates"]), "price gate grid differs")
        for group in documents[2]["arms"][arm]["marginal_follow_order"]:
            for buckets in group["buckets"].values():
                require([[row["first_index"], row["last_index"]] for row in buckets]
                        == spec["fixed_grids"]["follow_order_buckets"], "marginal bucket boundaries differ")
        d1 = documents[0]["arms"][arm]
        if arm == "historical":
            expected_labels = {f"{first}..{last}" for first, last in spec["periods"]["historical_blocks"]}
        else:
            end = {"prospective60": END60, "prospective120": END120, "prospective150": END150}[arm]
            expected_labels = {f"cumulative_{n}d" for n, stamp in ((60, END60), (120, END120), (150, END150))
                               if stamp <= end}
            expected_labels.update(f"prospective_block_{index}" for index in range(1, (end - START + 1) // (30 * DAY) + 1))
            expected_labels.update(f"days61_to_{n}_{mode}_cap"
                                   for n, stamp in ((120, END120), (150, END150)) if stamp <= end
                                   for mode in ("carried", "reset"))
        require({row["label"] for row in d1["windows"]} == expected_labels
                and len(d1["windows"]) == len(expected_labels), "D1 calendar window grid differs")
    return {"leader_definitions_per_arm": len(expected), "bounded_follow_cases_per_arm": len(bounded),
            "arms": sorted(required_arms)}


def check_derived_views(documents, workspace, cases):
    views = marginal = partitions = 0
    for content in documents[0]["arms"].values():
        for window in content["windows"]:
            if "parent_case_id" in window:
                check_view(workspace, window, cases[window["parent_case_id"]])
                views += 1
    for content in documents[2]["arms"].values():
        for group in content["marginal_follow_order"]:
            parent = cases[group["parent_case_id"]]
            require(group["parent_evidence_sha256"] == parent["evidence_sha256"], "marginal parent differs")
            rows = accepted_rows(workspace, parent)
            for axis, field in (("lifetime", "lifetime_follow_index"), ("spell", "spell_follow_index")):
                for bucket in group["buckets"][axis]:
                    chosen = [row for row in rows if row["source"] == "history"
                              and row[field] >= bucket["first_index"]
                              and (bucket["last_index"] is None or row[field] <= bucket["last_index"])]
                    compare(bucket, {
                        "full_support": returns(chosen),
                        "interior": returns([row for row in chosen if .01 <= row["mid"] <= .99]),
                        "win_rate": statistics.fmean(row["payout"] for row in chosen) if chosen else None,
                        "mean_fill": statistics.fmean(row["fill"] for row in chosen) if chosen else None,
                    }, "follow-order bucket")
                    marginal += 1
    for content in documents[3]["arms"].values():
        parent = next(row for row in content["delays"] if row["execution"]["delay"] == 3600)
        rows = accepted_rows(workspace, parent)
        for group in content["price_gates"]:
            for label, desired in (("gate_pass", True), ("gate_reject", False)):
                chosen = [row for row in rows if row["source"] == "history"
                          and gate(group["gate"], row["mid"], row["leader_price"]) == desired]
                leader = [row for row in chosen if row["leader_return_pct"] is not None]
                compare(group["matched_ungated_event_partition"][label], {
                    "follower_full": returns(chosen),
                    "follower_interior": returns([row for row in chosen if .01 <= row["mid"] <= .99]),
                    "leader_full": returns(leader, "leader_return_pct"),
                    "leader_interior": returns(
                        [row for row in leader if .01 <= row["mid"] <= .99], "leader_return_pct"),
                    "unavailable_leader_return": len(chosen) - len(leader),
                }, "matched gate partition")
                partitions += 1
        if content["arm"] == "historical":
            check_sells(workspace, content["historical_sell_mirroring"])
    return {"window_views": views, "marginal_buckets": marginal, "matched_gate_partitions": partitions}


def verify_churn(workspace, output, archive_root):
    result = read_json(output / FILES[4])
    derived_path = workspace / "leaderboard_daily_derived.json"
    require(result["derived_daily_sets_sha256"] == sha256_file(derived_path), "daily source sets changed")
    snapshots = read_json(derived_path)["snapshots"]
    dates = sorted(snapshots)
    span = (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days + 1
    calendar = [(date.fromisoformat(dates[0]) + timedelta(days=index)).isoformat() for index in range(span)]
    compare(result, {"archive_count": len(dates), "calendar_span_days": span,
                     "missing_calendar_dates": sorted(set(calendar) - set(dates))}, "archive calendar")
    pair_checks = 0
    for tab, top_results in result["tabs"].items():
        for top, observed in top_results.items():
            k = int(top)
            samples = {
                day: set(row["tabs"][tab][:k]) for day, row in snapshots.items()
                if tab in row["tabs"] and len(row["tabs"][tab]) >= k
                and top not in row.get("unavailable_prefixes", {}).get(tab, {})
            }
            require(all(len(values) == k for values in samples.values()), "leaderboard prefix has repeated wallet")
            for lag, summary in observed["lags"].items():
                pairs = []
                for index in range(int(lag), len(calendar)):
                    earlier, later = calendar[index - int(lag)], calendar[index]
                    if earlier in samples and later in samples:
                        left, right = samples[earlier], samples[later]
                        pairs.append({"from": earlier, "to": later,
                                      "jaccard": len(left.intersection(right)) / len(left.union(right))})
                values = [row["jaccard"] for row in pairs]
                compare(summary, {
                    "calendar_pairs_available": len(pairs),
                    "calendar_pairs_unavailable": max(0, span - int(lag)) - len(pairs),
                    "calendar_pairs_total": max(0, span - int(lag)),
                    "mean": statistics.fmean(values) if values else None,
                    "median": statistics.median(values) if values else None, "pairs": pairs,
                }, f"churn {tab}/{top}/{lag}")
                pair_checks += len(pairs)
            spells, running = [], {}
            for day in calendar:
                today = samples.get(day, set())
                for wallet in list(running):
                    if wallet not in today:
                        spells.append(running.pop(wallet))
                for wallet in today:
                    running[wallet] = running.get(wallet, 0) + 1
            spells.extend(running.values())
            compare(observed, {
                "snapshot_count": len(samples), "observed_spell_count": len(spells),
                "median_consecutive_observed_days": statistics.median(spells) if spells else None,
                "unclassified_snapshot_dates": [day for day in dates if day not in samples],
            }, f"observed spells {tab}/{top}")
            for cohort in observed["cohort_retention"]:
                endpoints = sorted(day for day in samples if day.startswith(cohort["target_month"]))
                target = endpoints[-1] if endpoints else None
                cohort_size = len(samples[cohort["origin"]])
                overlap = len(samples[cohort["origin"]] & samples[target]) if target else None
                compare(cohort, {"target_date": target, "retained": overlap,
                                 "cohort_n": cohort_size,
                                 "retained_fraction": overlap / cohort_size if target else None}, "cohort")
    frozen = read_json(workspace / "FROZEN_INPUTS_BEFORE.json")
    raw_prefix_checks = 0
    for index, archive in enumerate(frozen["archives"], 1):
        manifest = read_json(archive_root / archive["manifest"]["path"])
        day = archive["path"].removesuffix(".tar.xz")
        raw = None
        with tarfile.open(archive_root / archive["path"], "r|xz") as tape:
            for member in tape:
                if member.name == "leaderboard.jsonl":
                    raw = tape.extractfile(member).read()
                    break
        require(raw is not None and hashlib.sha256(raw).hexdigest() == manifest["file_hashes"]["leaderboard.jsonl"],
                f"{day}: raw leaderboard member changed")
        ranks = defaultdict(lambda: defaultdict(set))
        for line in raw.splitlines():
            row = json.loads(line)
            tab = f"{row['_category']}/{row['_timePeriod']}"
            ranks[tab][int(row["rank"])].add(row["proxyWallet"].lower())
        for tab, rank_rows in ranks.items():
            for k in (10, 50):
                valid = all(len(rank_rows.get(rank, set())) == 1 for rank in range(1, k + 1))
                members = [next(iter(rank_rows[rank])) for rank in range(1, k + 1)] if valid else []
                valid = valid and len(set(members)) == k
                classified = str(k) not in snapshots[day].get("unavailable_prefixes", {}).get(tab, {})
                require(classified == valid, f"{day}/{tab}/{k}: prefix availability differs")
                if valid:
                    compare(snapshots[day]["tabs"][tab][:k], members, "native prefix members")
                raw_prefix_checks += 1
        if index % 25 == 0:
            logger.info("Independent native leaderboard checks=%d/%d", index, len(frozen["archives"]))
    return {"passed": True, "archives": len(dates), "raw_prefix_checks": raw_prefix_checks,
            "jaccard_pair_checks": pair_checks, "tabs": len(result["tabs"]),
            "missing_calendar_days": len(set(calendar) - set(dates))}


def identical_rows(left, right, label):
    digest, count = hashlib.sha256(), 0
    missing = object()
    for expected, observed in itertools.zip_longest(left, right, fillvalue=missing):
        require(expected is not missing and observed is not missing and expected == observed,
                f"{label}: source row differs at position {count}")
        digest.update(json.dumps(expected, separators=(",", ":"), allow_nan=False).encode() + b"\n")
        count += 1
        if count % 2000000 == 0:
            logger.info("Source equality %s rows=%d", label, count)
    return {"rows": count, "canonical_rows_sha256": digest.hexdigest(), "identical": True}


def verify_prefix(root, workspace):
    baseline = root / "analysis/data/oos_event_store_60d_v1.sqlite"
    expanded = workspace / "derived/oos_event_store_150d_v1.sqlite"
    result = {}
    with readonly(baseline) as source, readonly(expanded) as target:
        for table, primary, clock in (
            ("trade_events", "event_id", "ts"), ("resolution_events", "resolution_id", "resolution_ts"),
        ):
            last = source.execute(f"SELECT MAX({primary}) FROM {table}").fetchone()[0]
            result[table] = identical_rows(
                source.execute(f"SELECT * FROM {table} ORDER BY {primary}"),
                target.execute(f"SELECT * FROM {table} WHERE {primary}<=? ORDER BY {primary}", (last,)), table)
            new_early = target.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {primary}>? AND {clock}<=?", (last, END60),
            ).fetchone()[0]
            require(new_early == 0, f"{table}: extension inserted a pre-baseline-end event")
        compare(dict(target.execute("SELECT key,value FROM metadata"))["end_ts"], str(END150), "150-day end")
        wallet_columns = [row[1] for row in source.execute("PRAGMA table_info(source_wallets)")
                          if row[1] != "n_trades"]
        columns = ",".join(wallet_columns)
        result["wallet_metadata_except_trade_count"] = identical_rows(
            source.execute(f"SELECT {columns} FROM source_wallets ORDER BY wallet_id"),
            target.execute(f"SELECT {columns} FROM source_wallets ORDER BY wallet_id"), "locked wallet metadata")
    return result


def verify_extension_sources(root, workspace):
    def wallet_digests(rows, label):
        state = {}
        for count, row in enumerate(rows, 1):
            if row[0] not in state:
                state[row[0]] = [0, hashlib.sha256()]
            state[row[0]][0] += 1
            state[row[0]][1].update(json.dumps(row, separators=(",", ":"), allow_nan=False).encode() + b"\n")
            if count % 2000000 == 0:
                logger.info("Ordered source digest %s rows=%d", label, count)
        return {unit: {"rows": count, "canonical_rows_sha256": digest.hexdigest()}
                for unit, (count, digest) in state.items()}

    empty = {"rows": 0, "canonical_rows_sha256": hashlib.sha256().hexdigest()}
    capture = read_json(workspace / "COLLECTION_extension_final.json")
    totals, records = Counter(), []
    with readonly(root / "analysis/data/oos_event_store_60d_v1.sqlite") as baseline, \
            readonly(workspace / "derived/oos_event_store_150d_v1.sqlite") as extended, \
            readonly(workspace / "derived/condition_resolution_map_150d.sqlite") as conditions, \
            readonly(workspace / "derived/prospective_economics.sqlite") as old_economics, \
            readonly(workspace / "derived/prospective_150d_economics.sqlite") as economics:
        last_trade = baseline.execute("SELECT COALESCE(MAX(event_id),0) FROM trade_events").fetchone()[0]
        last_score = baseline.execute("SELECT COALESCE(MAX(resolution_id),0) FROM resolution_events").fetchone()[0]
        economic_prefix = identical_rows(
            old_economics.execute("SELECT * FROM score_economics ORDER BY resolution_id"),
            economics.execute("SELECT * FROM score_economics WHERE resolution_id<=? ORDER BY resolution_id",
                              (last_score,)), "original economic companion prefix")
        extended.execute("ATTACH DATABASE ? AS economics",
                         ((workspace / "derived/prospective_150d_economics.sqlite").resolve().as_uri() + "?mode=ro",))
        wallets = {row[0]: (row[1], row[2]) for row in baseline.execute(
            "SELECT wallet,wallet_id,n_trades FROM source_wallets")}
        actual_trades = wallet_digests(extended.execute("""
            SELECT wallet_id,ts,asset,condition_id,outcome_side,side,leader_price,leader_size,
                   resolution_status,resolution_ts,outcome,clock_source
            FROM trade_events WHERE event_id>? ORDER BY event_id
        """, (last_trade,)), "appended trades")
        actual_scores = wallet_digests(extended.execute("""
            SELECT r.wallet_id,r.resolution_ts,r.brier,r.won,r.return_per_dollar,
                   e.wallet_id,e.condition_id,e.asset,e.average_price,e.pnl_usdc,e.shares,
                   e.purchase_cost_proxy,e.source_kind
            FROM resolution_events r LEFT JOIN economics.score_economics e USING(resolution_id)
            WHERE r.resolution_id>? ORDER BY r.resolution_id
        """, (last_score,)), "appended scores and economics")
        expected_units = set()
        for index, item in enumerate(capture["records"], 1):
            unit, old_trade_count = wallets[item["wallet"]]
            require(unit not in expected_units, "duplicate captured extension wallet")
            expected_units.add(unit)
            path = Path(item["path"])
            require(sha256_file(path) == item["sha256"], "raw extension source changed")
            refs = load_condition_records(conditions, {
                row["conditionId"] for field in ("trades", "positions") for row in root_array(path, field)
            })

            def trades():
                for row in root_array(path, "trades"):
                    require(row["side"] == "BUY" and END60 < row["timestamp"] <= END150,
                            "raw extension trade violates the fixed window")
                    status = resolution_status(refs.get(row["conditionId"]), row["outcome"], row["outcomeIndex"])
                    yield (unit, row["timestamp"], row["asset"], row["conditionId"], row["outcome"],
                           row["side"], float(row["price"]), float(row["size"]), *status)

            trade_check = wallet_digests(trades(), "raw trades").get(unit, empty)
            require(trade_check == actual_trades.get(unit, empty), f"extension trade wallet {unit}: source rows differ")
            trade_check = {**trade_check, "identical": True}
            excluded = Counter()

            def scores():
                for row in root_array(path, "positions"):
                    if row.get("position_identity_ambiguous"):
                        excluded["ambiguous_lifecycle_economics"] += 1
                        continue
                    status, timestamp, payout, source = resolution_status(
                        refs.get(row["conditionId"]), row["outcome"], row["outcomeIndex"])
                    if status != 3:
                        excluded[f"condition_status_{status}"] += 1
                    elif source != "polygon_condition_resolution":
                        excluded["non_polygon_new_score_clock"] += 1
                    elif not END60 < timestamp <= END150:
                        excluded["outside_new_score_window"] += 1
                    elif not 0 <= row["avgPrice"] <= 1:
                        excluded["invalid_average_acquisition_price"] += 1
                    elif row["totalBought"] <= 0:
                        excluded["nonpositive_lifetime_bought_shares"] += 1
                    else:
                        average, pnl, shares = (float(row[field]) for field in ("avgPrice", "totalPnl", "totalBought"))
                        cost = average * shares if average > 0 else None
                        require(cost == row["purchase_cost_proxy_usdc"], "captured purchase-cost proxy differs")
                        won = 1.0 if pnl > 0 else 0.0 if pnl < 0 else payout
                        yield (unit, timestamp, (average - payout) ** 2, won, pnl / shares,
                               unit, row["conditionId"], row["asset"], average, pnl, shares, cost,
                               "v2_terminal_position")

            score_check = wallet_digests(scores(), "raw scores").get(unit, empty)
            require(score_check == actual_scores.get(unit, empty), f"extension score wallet {unit}: source rows differ")
            score_check = {**score_check, "identical": True}
            metadata = extended.execute("""SELECT source_sha256,trade_rows,score_rows,
                ambiguous_position_rows,excluded_scores_json FROM extension_wallets WHERE wallet_id=?""",
                                        (unit,)).fetchone()
            require(metadata is not None, "extension wallet has no append checkpoint")
            require(metadata[:4] == (item["sha256"], trade_check["rows"], score_check["rows"],
                                    excluded["ambiguous_lifecycle_economics"]),
                    "extension wallet checkpoint differs from raw source")
            require(json.loads(metadata[4]) == dict(excluded), "extension score exclusions differ from raw source")
            require(trade_check["rows"] == item["trades"], "captured trade count differs from appended source")
            require(extended.execute("SELECT n_trades FROM source_wallets WHERE wallet_id=?", (unit,)).fetchone()[0]
                    == old_trade_count + trade_check["rows"], "extended wallet trade count differs")
            totals["trades"] += trade_check["rows"]
            totals["scores"] += score_check["rows"]
            totals["excluded_positions"] += sum(excluded.values())
            records.append({"wallet_id": unit, "source_sha256": item["sha256"],
                            "trades": trade_check, "scores": score_check, "excluded_positions": dict(excluded)})
            if index % 50 == 0:
                logger.info("Raw-to-extension source checks wallets=%d/%d", index, len(capture["records"]))
        require({row[0] for row in extended.execute("SELECT wallet_id FROM extension_wallets")} == expected_units,
                "append checkpoints contain an uncaptured wallet")
        require((set(actual_trades) | set(actual_scores)) <= expected_units,
                "extended rows contain an uncaptured wallet")
        require(extended.execute("SELECT COUNT(*) FROM trade_events WHERE event_id>?", (last_trade,)).fetchone()[0]
                == totals["trades"], "extended store has uncaptured trade rows")
        require(extended.execute("SELECT COUNT(*) FROM resolution_events WHERE resolution_id>?",
                                 (last_score,)).fetchone()[0] == totals["scores"],
                "extended store has uncaptured scoring rows")
        require(economics.execute("SELECT COUNT(*) FROM score_economics WHERE resolution_id>?",
                                 (last_score,)).fetchone()[0] == totals["scores"],
                "extended economic companion has extra or missing source rows")
    return {"passed": True, "wallets": len(records), **dict(totals), "wallet_checks": records,
            "original_economic_prefix": economic_prefix,
            "method": "Each appended table is scanned once in primary-key order. Every reconstructed source row enters the corresponding ordered per-wallet SHA-256 digest; no row sampling or source-index mutation.",
            "scope": "Every new captured trade and eligible position compared with appended rows, score arithmetic, economic fields and exclusions. Shared condition label/clock normalization is used; append logic is not imported."}


def verify_baselines(root, workspace, document):
    results = {}
    for arm, content in document["arms"].items():
        historical = arm == "historical"
        folder = "historical_condition_map_sqlite" if historical else "oos_condition_map_sqlite_60d"
        path = root / "analysis/metrics_v2" / folder / "complete_wallets_ledger.json.gz"
        frozen = read_json(path)["trades"]
        source = (root / "analysis/data/historical_event_store_v2.sqlite" if historical
                  else root / "analysis/data/oos_event_store_60d_v1.sqlite")
        with readonly(source) as db:
            wallets = dict(db.execute("SELECT wallet_id,wallet FROM source_wallets"))
        rows = [row for row in accepted_rows(workspace, content["baseline"])
                if historical or row["action_ts"] <= END60]
        observed_keys = [(row["action_ts"], wallets[row["unit"]].lower(), row["conditionId"], row["label"])
                         for row in rows]
        expected_keys = [(int(row["trade_ts"]), str(row.get("leader_wallet", row.get("wallet"))).lower(),
                          row["conditionId"], row["outcome_side"]) for row in frozen]
        if not historical:
            require(observed_keys == expected_keys, f"{arm}: frozen event keys/order changed")
        else:
            reference = read_json(workspace / "before_protocol_entities/D1_historical.json")["baseline"]
            require(sha256_file(case_path(workspace, reference)) == reference["evidence_sha256"],
                    "pre-cleaning historical reference evidence changed")
            original_rows = accepted_rows(workspace, reference)
            original_keys = [(row["action_ts"], wallets[row["unit"]].lower(), row["conditionId"], row["label"])
                             for row in original_rows]
            require(original_keys == expected_keys, "the preserved original historical reference does not reproduce")
            require(not (set(expected_keys) - set(observed_keys)),
                    "entity-cleaned historical arm unexpectedly lost original follows")
        frozen_by_key = dict(zip(expected_keys, frozen, strict=True))
        pairs = [(row, frozen_by_key[key]) for key, row in zip(observed_keys, rows, strict=True) if key in frozen_by_key]
        differences = [abs(left["return_pct"] - float(right["follower_return_pct"])) for left, right in pairs]
        require(max(differences, default=0) <= .000100000001, f"{arm}: return serialization tolerance exceeded")
        if not historical:
            require(len(rows) == 1476 and sum(row["source"] == "history" for row in rows) == 1470,
                    f"{arm}: original 1476/1470 benchmark changed")
        results[arm] = {
            "passed": True, "raw_follows": len(rows),
            "direct_history_follows": sum(row["source"] == "history" for row in rows),
            "ordered_event_keys_sha256": canonical_hash(observed_keys),
            "maximum_recorded_serialization_return_difference_pp": max(differences, default=0.0),
            "frozen_reference_file": str(path.relative_to(root)), "frozen_reference_sha256": sha256_file(path),
            "current_event_keys_identical": observed_keys == expected_keys,
            "added_follow_keys": len(set(observed_keys) - set(expected_keys)),
            "removed_follow_keys": len(set(expected_keys) - set(observed_keys)),
            "original_reference_exactly_reproduced": True,
        }
        compare(content["baseline_parity"], {
            "source_keys_identical_in_order": observed_keys == expected_keys,
            "passed": observed_keys == expected_keys, "raw_follows": len(rows),
            "direct_history_follows": results[arm]["direct_history_follows"],
            "maximum_recorded_serialization_return_difference_pp": max(differences, default=0.0),
            "returns_equal_at_reported_two_decimals": all(
                format(row["return_pct"], ".2f") == format(float(old["follower_return_pct"]), ".2f")
                for row, old in pairs),
            "added_follow_keys": results[arm]["added_follow_keys"],
            "removed_follow_keys": results[arm]["removed_follow_keys"],
        }, "reported baseline reconciliation")
    return results


def context_sources(root, workspace, arm):
    if arm == "historical":
        return root / "analysis/data/historical_event_store_v2.sqlite", workspace / "derived/historical_economics.sqlite"
    if arm == "prospective60":
        return root / "analysis/data/oos_event_store_60d_v1.sqlite", workspace / "derived/prospective_economics.sqlite"
    return workspace / "derived/oos_event_store_150d_v1.sqlite", workspace / "derived/prospective_150d_economics.sqlite"


def verify_projection(root, workspace, arm):
    source_path, economic_path = context_sources(root, workspace, arm)
    path = workspace / "contexts" / arm / "simulation_context.sqlite"
    with readonly(source_path) as source, readonly(path) as projection:
        source.execute("ATTACH DATABASE ? AS economics", (economic_path.resolve().as_uri() + "?mode=ro",))
        source.execute("ATTACH DATABASE ? AS projected", (path.resolve().as_uri() + "?mode=ro",))
        overlay_path = workspace / "STRICT_CLOCK_RECONCILIATION.json"
        overlay = read_json(overlay_path)
        expected_conditions = sorted(
            (condition, row["resolution_ts"], row["clock_source"], int(row["usable"]))
            for condition, row in overlay["conditions"].items())
        require(projection.execute("SELECT * FROM strict_condition_overrides ORDER BY condition_id").fetchall()
                == expected_conditions, "condition-clock overlay differs from its frozen certificate")
        scoring_arm = "historical" if arm == "historical" else "prospective"
        expected_scores = sorted((row["resolution_id"], row["corrected_ts"], int(row["usable"]))
                                 for row in overlay["score_rows"][scoring_arm])
        require(projection.execute("SELECT * FROM strict_score_overrides ORDER BY resolution_id").fetchall()
                == expected_scores, "score-clock overlay differs from its frozen certificate")
        tables = {}
        tables["trades"] = identical_rows(source.execute("""
            SELECT event_id,wallet_id,ts,CAST(ts/86400 AS INTEGER),asset,t.condition_id,outcome_side,side,
                   leader_price,leader_size,
                   CASE WHEN c.condition_id IS NOT NULL AND c.usable=0 THEN 1 ELSE t.resolution_status END,
                   CASE WHEN c.condition_id IS NOT NULL THEN c.resolution_ts ELSE t.resolution_ts END,
                   CASE WHEN c.condition_id IS NOT NULL AND c.usable=0 THEN NULL ELSE t.outcome END,
                   CASE WHEN c.condition_id IS NOT NULL THEN c.clock_source ELSE t.clock_source END
            FROM trade_events t JOIN source_wallets USING(wallet_id)
            LEFT JOIN projected.strict_condition_overrides c ON c.condition_id=t.condition_id
            WHERE complete=1 ORDER BY event_id
        """), projection.execute("SELECT * FROM trades ORDER BY event_id"), f"{arm} trade projection")
        tables["score_facts"] = identical_rows(source.execute("""
            SELECT r.resolution_id,r.wallet_id,
                   CASE WHEN s.resolution_id IS NOT NULL THEN s.corrected_ts ELSE r.resolution_ts END,
                   r.brier,r.won,r.return_per_dollar,
                   e.pnl_usdc,e.purchase_cost_proxy
            FROM resolution_events r JOIN source_wallets w USING(wallet_id)
            LEFT JOIN economics.score_economics e USING(resolution_id)
            LEFT JOIN projected.strict_score_overrides s USING(resolution_id)
            WHERE w.complete=1 AND (s.resolution_id IS NULL OR s.usable=1) ORDER BY r.resolution_id
        """), projection.execute("SELECT * FROM score_facts ORDER BY resolution_id"), f"{arm} score projection")
        missing = source.execute("""
            SELECT COUNT(*) FROM resolution_events r JOIN source_wallets w USING(wallet_id)
            LEFT JOIN economics.score_economics e USING(resolution_id)
            WHERE w.complete=1 AND e.resolution_id IS NULL
        """).fetchone()[0]
        require(missing == 0, f"{arm}: unmatched economic companion rows")
        metadata = dict(projection.execute("SELECT key,value FROM metadata"))
        require(metadata["source_sha256"] == sha256_file(source_path), "indexed source hash differs")
        require(metadata["economics_sha256"] == sha256_file(economic_path), "indexed economic hash differs")
        require(metadata["clock_overlay_sha256"] == sha256_file(overlay_path), "indexed strict-clock overlay differs")
        require(projection.execute("""SELECT COUNT(*) FROM trades WHERE resolution_status=3
            AND (clock_source IS NULL OR clock_source<>'polygon_condition_resolution')""").fetchone()[0] == 0,
            "a usable target still has an uncertified clock")
        tables["missing_economic_matches"] = missing
    return tables


def independent_features(db, ranking, metric, lookback):
    where = ""
    if metric == "total_pnl":
        where = "AND pnl IS NOT NULL"
    elif metric == "stake_roi":
        where = "AND pnl IS NOT NULL AND cost IS NOT NULL AND cost>0"
    cursor = db.execute(f"""
        SELECT unit,ts,brier,won,legacy_roi,pnl,cost FROM score_facts
        WHERE ts>=? AND ts<? {where} ORDER BY unit,ts,resolution_id
    """, (ranking - lookback * DAY, ranking))
    result = {}
    for unit, group in itertools.groupby(cursor, key=lambda row: row[0]):
        values = np.array([row[1:] for row in group], dtype=float)
        n = len(values)
        if metric == "brier":
            score = sum(values[:, 1].tolist()) / n
        elif metric == "win_rate":
            score = -float(np.mean(values[:, 2]))
        elif metric == "equal_pos_roi":
            score = -float(np.mean(values[:, 3]))
        elif metric == "total_pnl":
            score = -float(np.sum(values[:, 4]))
        else:
            require(metric == "stake_roi", "unknown ranking metric")
            score = -float(np.sum(values[:, 4]) / np.sum(values[:, 5]))
        result[unit] = score, n
    return result


def buy_counts(db, ranking, days):
    first = ranking - days * DAY
    return dict(db.execute("""
        SELECT unit,COUNT(*) FROM trades WHERE side='BUY' AND day BETWEEN ? AND ?
        AND ts>=? AND ts<? GROUP BY unit
    """, (first // DAY, ranking // DAY, first, ranking)))


def verify_selection_sources(root, workspace, documents):
    results = {}
    for arm in ("historical", "prospective60", "prospective150"):
        source_path, _ = context_sources(root, workspace, arm)
        with readonly(source_path) as source, readonly(
                workspace / "contexts" / arm / "simulation_context.sqlite") as db:
            wallets = dict(source.execute("SELECT wallet_id,wallet FROM source_wallets WHERE complete=1"))
            excluded = read_json(workspace / "ENTITY_EXCLUSIONS.json")["excluded_wallets"]
            wallets = {unit: wallet for unit, wallet in wallets.items() if wallet not in excluded}
            require(all(wallet == wallet.lower() for wallet in wallets.values()), "wallet tie keys are not lowercase")
            excluded_units = [row[0] for row in source.execute("SELECT wallet_id,wallet FROM source_wallets")
                              if row[1] in excluded]
            if excluded_units:
                placeholders = ",".join("?" for _ in excluded_units)
                ranking_times = dict(db.execute(
                    f"SELECT day,MIN(ts) FROM trades WHERE unit NOT IN ({placeholders}) GROUP BY day", excluded_units))
            else:
                ranking_times = dict(db.execute("SELECT day,MIN(ts) FROM trades GROUP BY day"))
            features, activity = {}, {}
            checked_slots = source_days = 0
            for result in documents[1]["arms"][arm]["rows"]:
                summary = selection_for(workspace, result)
                config = result["selection"]
                roster = defaultdict(list)
                for slot in summary["slots"]:
                    roster[slot["day"]].append(slot)
                prior, spells, starts = set(), Counter(), {}
                for day in summary["days"]:
                    today = {row["unit"] for row in roster[day]}
                    ranking = ranking_times.get(day, day * DAY)
                    for row in roster[day]:
                        unit = row["unit"]
                        if unit not in prior:
                            spells[unit] += 1
                            starts[unit] = ranking
                        compare(row["rank_ts"], ranking, "daily ranking timestamp")
                        compare(row["spell"], spells[unit], "qualification spell index")
                        compare(row["spell_start"], starts[unit], "qualification spell entry")
                        checked_slots += 1
                    prior = today
                sample_days = sorted(set(summary["days"][index] for index in (0, len(summary["days"]) // 2, -1)))
                for day in sample_days:
                    ranking = ranking_times.get(day, day * DAY)
                    key = day, config["metric"], config["lookback"]
                    if key not in features:
                        features[key] = independent_features(db, ranking, config["metric"], config["lookback"])
                    for length in (14, config["lookback"]):
                        if (day, length) not in activity:
                            activity[day, length] = buy_counts(db, ranking, length)
                    recency, trailing = activity[day, 14], activity[day, config["lookback"]]
                    qualified = [
                        (score, wallets[unit], unit, n) for unit, (score, n) in features[key].items()
                        if unit in wallets and n >= config["minimum"] and (not config["recent"] or recency.get(unit, 0) >= 5)
                    ]
                    chosen = sorted(qualified)[:config["top_k"]]
                    compare(summary["eligible_counts"][summary["days"].index(day)], len(qualified), "eligible wallets")
                    compare([row["unit"] for row in roster[day]], [row[2] for row in chosen], "source-ranked top-K")
                    for row, (_, _, unit, n) in zip(roster[day], chosen, strict=True):
                        compare(row["score_count"], n, "strict-prior scoring count")
                        compare(row["buy_count"], recency.get(unit, 0), "prior 14-day BUY count")
                        compare(row["trailing_buys"], trailing.get(unit, 0), "trailing lookback BUY count")
                    source_days += 1
            results[arm] = {"all_selected_slots_clock_and_spell_checked": checked_slots,
                            "independently_ranked_configuration_days": source_days,
                            "day_sampling": "First, middle and last source-context dates, for every fixed D2 configuration."}
            logger.info("Independent source ranking completed arm=%s sampled_config_days=%d", arm, source_days)
    return results


def audit_migration(root, workspace):
    manifest_path = workspace / "COLLECTION_extension_final.json"
    capture = read_json(manifest_path)
    ready_capture(workspace)
    totals, clients, producers, stamps = Counter(), Counter(), Counter(), []
    raw_files = []
    for index, record in enumerate(capture["records"], 1):
        path = Path(record["path"])
        digest = sha256_file(path)
        require(digest == record["sha256"], f"{path.name}: captured wallet changed")
        header = capture_header(path)
        require(header["complete"] and header["wallet"] == record["wallet"], "wallet capture metadata differs")
        compare(header["trade_collection"]["rows"], record["trades"], "captured trade row count")
        compare(header["position_collection"]["unique_positions"], record["positions"], "captured position count")
        totals["trades"] += record["trades"]
        totals["positions"] += record["positions"]
        totals["requests"] += record["requests"]
        totals["raw_bytes"] += path.stat().st_size
        totals["removed_equal_field_trade_rows"] += header["trade_collection"]["duplicate_rows"]
        totals["ambiguous_position_identities"] += header["position_collection"]["ambiguous_position_identities"]
        totals["recorded_component_difference_counter"] += header["position_collection"]["pnl_component_differences_with_equal_total"]
        clients[header["client_sha256"]] += 1
        producers[header["producer_sha256"]] += 1
        stamps.append(header["captured_at"])
        position_count = 0
        for position in root_array(path, "positions"):
            position_count += 1
            summed = position["realizedPnl"] + position["unrealizedPnl"]
            require(math.isclose(summed, position["totalPnl"], rel_tol=1e-8, abs_tol=.001),
                    "terminal profit components do not reconcile within the captured API contract")
            totals["maximum_component_reconciliation_difference_usdc"] = max(
                totals["maximum_component_reconciliation_difference_usdc"], abs(summed - position["totalPnl"]))
            for variant in position.get("lifecycle_component_variants", []):
                totals["recalculated_equal_total_component_differences"] += int(
                    variant["totalPnl"] == position["totalPnl"]
                    and variant["realizedPnl"] != position["realizedPnl"])
            totals["positions_with_invalid_average"] += int(not 0 <= position["avgPrice"] <= 1)
            totals["positions_with_nonpositive_lifetime_bought_shares"] += int(position["totalBought"] <= 0)
        require(position_count == record["positions"], "position stream count differs")
        raw_files.append({"path": str(path.relative_to(workspace)), "sha256": digest, "bytes": path.stat().st_size})
        if index % 50 == 0:
            logger.info("Independent migration source audit wallets=%d/%d", index, len(capture["records"]))
    for key in ("trades", "positions", "requests", "raw_bytes"):
        compare(capture[key], totals[key], f"capture total {key}")
    require(totals["removed_equal_field_trade_rows"] == 0,
            "trade-value deduplication removed source rows; resolve multiplicity before using the extension")
    with readonly(root / "analysis/data/oos_event_store_60d_v1.sqlite") as db:
        incomplete = db.execute("SELECT COUNT(*) FROM source_wallets WHERE complete=0").fetchone()[0]
    atomic_json(workspace / "RAW_CAPTURE_INPUTS.json", {"records": raw_files,
                                                       "collection_manifest_sha256": sha256_file(manifest_path)})
    result = {
        "status": "complete_with_accounting_migration_limitation",
        "requested_wallets": capture["requested_wallets"], "completed_wallets": len(capture["records"]),
        **dict(totals), "collector_elapsed_seconds": capture["elapsed_seconds"],
        "client_versions": dict(clients), "collector_versions": dict(producers),
        "first_wallet_capture_at": min(stamps), "last_wallet_capture_at": max(stamps),
        "baseline_incomplete_wallets_not_promoted": incomplete,
        "protocol_entity_exclusions": read_json(workspace / "ENTITY_EXCLUSIONS.json"),
        "collection_manifest_sha256": sha256_file(manifest_path),
        "raw_capture_input_manifest_sha256": sha256_file(workspace / "RAW_CAPTURE_INPUTS.json"),
        "overlap_audit": read_json(workspace / "V2_POSITION_OVERLAP.json"),
        "benchmark": {key: value for key, value in read_json(workspace / "COLLECTION_benchmark_fresh.json").items()
                      if key not in ("records", "failures")},
        "request_scope": "Sum of successful wallet-artifact acquisition requests, including reused benchmark captures; elapsed time is the final collector invocation.",
        "accounting_comparability": "Current v2 and frozen v1 position fields do not match. The append preserves old scores and uses v2 only for later common resolutions. This is a measurement-version boundary, so temporal differences alone cannot establish skill decay or a change in genuine profitability.",
        "captured_data": "Preserved normalized API rows, lifecycle variants, request parameters and successful native-response hashes; not an unchanged archive of every native HTTP response body.",
    }
    atomic_json(workspace / "MIGRATION_DATA_QUALITY.json", result)
    return result


def frozen_inputs(root, archive_root, workspace):
    before_path = workspace / "FROZEN_INPUTS_BEFORE.json"
    before = read_json(before_path)
    records = []
    inputs = [(root / row["path"], row, "baseline") for row in before["sources"]]
    for row in before["archives"]:
        inputs.append((archive_root / row["path"], row, "archive"))
        inputs.append((archive_root / row["manifest"]["path"], row["manifest"], "archive_manifest"))
    for index, (path, expected, role) in enumerate(inputs, 1):
        after = sha256_file(path)
        size = path.stat().st_size
        record = {"role": role, "path": expected["path"], "before_sha256": expected["sha256"],
                  "after_sha256": after, "before_bytes": expected["bytes"], "after_bytes": size}
        records.append(record)
        require(after == expected["sha256"] and size == expected["bytes"], f"protected input mutated: {path}")
        if index % 100 == 0:
            logger.info("Protected post-run hashes=%d/%d", index, len(inputs))
    return {"pre_run_manifest_sha256": sha256_file(before_path), "files": records,
            "protected_baseline_files": len(before["sources"]), "archives": len(before["archives"]),
            "archive_manifests": len(before["archives"]), "changed_files": 0, "bytes_changed": 0}


def verify_economic_replay(workspace):
    replay_path = workspace / "economics_replay/BUILD_ECONOMICS.json"
    replay, original = read_json(replay_path), read_json(workspace / "BUILD_ECONOMICS.json")
    result = {}
    for arm in ("historical", "prospective"):
        first = workspace / f"derived/{arm}_economics.sqlite"
        second = workspace / f"economics_replay/derived/{arm}_economics.sqlite"
        with readonly(first) as left, readonly(second) as right:
            rows = identical_rows(
                left.execute("SELECT * FROM score_economics ORDER BY resolution_id"),
                right.execute("SELECT * FROM score_economics ORDER BY resolution_id"), f"{arm} economic replay")
            sources = identical_rows(
                left.execute("SELECT * FROM completed_wallets ORDER BY wallet_id"),
                right.execute("SELECT * FROM completed_wallets ORDER BY wallet_id"), f"{arm} economic source replay")
        before, after = sha256_file(first), sha256_file(second)
        require(before == original["results"][arm]["companion_sha256"], "original economic input changed")
        require(after == replay["results"][arm]["companion_sha256"], "replayed economic input changed")
        result[arm] = {"rows": rows, "source_bindings": sources, "byte_identical": before == after,
                       "original_sha256": before, "replayed_sha256": after}
    result["original_producer_sha256"] = original["producer_sha256"]
    result["replayed_producer_sha256"] = replay["producer_sha256"]
    atomic_json(workspace / "ECONOMIC_REPLAY_VERIFICATION.json", result)
    return result


def verify_offline_replay(workspace, cases):
    path = workspace / "OFFLINE_BASELINE_REPLAY.json"
    proof = read_json(path)
    require(proof["status"] == "verified", "offline baseline replay did not pass")
    require(proof["producer_sha256"] == sha256_file(Path(__file__).with_name("methods_expansion_replay.py")),
            "offline replay producer changed")
    require(proof["runner_sha256"] == sha256_file(Path(__file__).with_name("methods_expansion_runner.py")),
            "offline replay runner changed")
    for source, digest in proof["input_sha256"].items():
        require(sha256_file(Path(source)) == digest, "offline replay source input changed")
    require({row["arm"] for row in proof["reports"]} == {"prospective120", "prospective150"},
            "offline replay does not cover both extended horizons")
    expected = {}
    for row in proof["reports"]:
        report = workspace / row["source_report"]
        require(row["byte_identical"] is True and sha256_file(report) == row["sha256"],
                "offline replay report changed")
        document = read_json(report)
        for case in (document["baseline"], *(item for item in document["windows"] if "case_id" in item)):
            expected[case["case_id"]] = case["evidence_sha256"]
    require(proof["evidence_sha256"] == expected, "offline replay evidence coverage differs")
    for identity, digest in expected.items():
        require(identity in cases and cases[identity]["evidence_sha256"] == digest,
                "offline replay evidence differs from the final case set")
    inventory_path = workspace / proof["quote_input_manifest"]
    require(sha256_file(inventory_path) == proof["quote_input_manifest_sha256"],
            "offline replay quote inventory changed")
    inventory = read_json(inventory_path)
    require(sha256_file(inventory_path.parent / inventory["lookup_database_file"])
            == inventory["lookup_database_sha256"], "offline replay lookup database changed")
    original = read_json(workspace / "QUOTE_INPUTS_prospective150.json")
    require(inventory["quote_adapter_sha256"] == original["quote_adapter_sha256"]
            and inventory["dependency_fingerprint"] == original["dependency_fingerprint"],
            "offline replay used a different quote adapter")
    files = {(row["root_role"], row["filename"]): row for row in original["used_cache_files"]}
    for row in inventory["used_cache_files"]:
        require(files.get((row["root_role"], row["filename"])) == row,
                "offline replay quote source is absent or different in the original inventory")
    return {"passed": True, "reports": len(proof["reports"]), "fresh_evidence_cases": len(expected),
            "quote_sources_reused": len(inventory["used_cache_files"]),
            "proof_path": path.name, "proof_sha256": sha256_file(path)}


def verify_quote_inputs(root, workspace):
    frozen_roots = (
        root / "artifacts/rsos-investigations-20261025/supplemental_cache",
        root / "artifacts/cleanroom-validation-methods-v2-definitive", root,
    )
    expected, inventories = {}, []
    for arm in ("historical", "prospective60", "prospective150"):
        path = workspace / f"QUOTE_INPUTS_{arm}.json"
        manifest = read_json(path)
        database = workspace / manifest["lookup_database_file"]
        require(sha256_file(database) == manifest["lookup_database_sha256"], "quote lookup database changed")
        for row in manifest["used_cache_files"]:
            role = row["root_role"]
            if role.startswith("legacy_trade_root_"):
                base = frozen_roots[int(role.rsplit("_", 1)[1])] / "analysis/data/market_trades"
            elif role.startswith("legacy_root_"):
                base = frozen_roots[int(role.rsplit("_", 1)[1])] / "analysis/data/price_history"
            elif role in ("new_clob", "secondary_v2_history"):
                base = workspace / "new_quote_cache" / arm / "price_history"
            else:
                require(role == "new_v2_complete_condition_trades", f"unknown quote source role: {role}")
                base = workspace / "new_quote_cache" / arm / "market_trades"
            actual = base / row["filename"]
            if str(actual) in expected:
                require(expected[str(actual)]["sha256"] == row["sha256"], "one quote input has inconsistent hashes")
            expected[str(actual)] = row
        inventories.append({"path": path.name, "sha256": sha256_file(path),
                            "recorded_files": len(manifest["used_cache_files"]),
                            "lookup_database_file": manifest["lookup_database_file"],
                            "lookup_database_sha256": manifest["lookup_database_sha256"],
                            "quote_adapter_sha256": manifest["quote_adapter_sha256"],
                            "dependency_sha256": manifest["dependency_sha256"]})
    for index, (path, row) in enumerate(expected.items(), 1):
        require(sha256_file(Path(path)) == row["sha256"] and Path(path).stat().st_size == row["bytes"],
                f"quote response input changed: {path}")
        if index % 10000 == 0:
            logger.info("Post-run quote-input hashes=%d/%d", index, len(expected))
    return {"passed": True, "distinct_response_files": len(expected), "arm_inventories": inventories,
            "scope": "Inventory includes prefetches; each lookup database row records its actual response-file subset."}


def verify_event_index(workspace):
    directory = workspace / "condition_requests/polygon"
    window = read_json(directory / "EXTENSION_WINDOW.json")
    path = directory / "extension_event_index.sqlite"
    expected_events = {}
    with readonly(path) as db:
        require(dict(db.execute("SELECT key,value FROM metadata")).get("complete") == "1",
                "event census is not complete")
        next_block = window["from_block"]
        ranges = 0
        for first, last, source_json, count in db.execute(
                "SELECT first_block,last_block,source_json,event_count FROM ranges ORDER BY first_block"):
            require(first == next_block, "event census has a block gap or overlap")
            next_leaf, raw_count = first, 0
            for source in json.loads(source_json):
                require(source["first_block"] == next_leaf, "split event range has a gap")
                raw_path = directory / source["response_file"]
                require(sha256_file(raw_path) == source["sha256"], "native event response changed")
                events = read_json(raw_path)["response"]["result"]
                require(isinstance(events, list) and len(events) == source["raw_events"], "native event count differs")
                for event in events:
                    if event.get("removed", False):
                        continue
                    require(source["first_block"] <= int(event["blockNumber"], 16) <= source["last_block"],
                            "native event is outside its requested range")
                    identity = canonical_hash([event["blockHash"].lower(), event["transactionHash"].lower(),
                                               int(event["logIndex"], 16)])
                    expected_events[identity] = hashlib.sha256(
                        json.dumps(event, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                    raw_count += 1
                next_leaf = source["last_block"] + 1
            require(next_leaf == last + 1 and raw_count == count, "native event shard accounting differs")
            next_block, ranges = last + 1, ranges + 1
        require(next_block == window["head_block"] + 1, "event census does not reach frozen head")
        unique = len(expected_events)
        for identity, raw in db.execute("SELECT event_key,raw_json FROM events"):
            require(identity in expected_events, "event index contains an uncaptured event")
            require(hashlib.sha256(raw.encode()).hexdigest() == expected_events.pop(identity),
                    "event index differs from its native response")
        require(not expected_events, "event index omitted native captured events")
    return {"passed": True, "ranges": ranges, "unique_events": unique,
            "from_block": window["from_block"], "through_block": window["head_block"],
            "event_index_sha256": sha256_file(path)}


def quote_coverage(workspace, documents, cases):
    arms = {}
    for arm, content in documents[0]["arms"].items():
        baseline = content["baseline"]
        strata = defaultdict(list)
        for row in accepted_rows(workspace, baseline):
            month = datetime.fromtimestamp(row["target_ts"], timezone.utc).strftime("%Y-%m")
            strata[month, row["source"]].append(row["observation_ts"] - row["target_ts"])
        arms[arm] = {
            "baseline_case_id": baseline["case_id"], "baseline_evidence_sha256": baseline["evidence_sha256"],
            "baseline_policy_coverage_complete": baseline["policy_coverage_complete"],
            "accepted_clock_sources": dict(Counter(
                row["clock_source"] for row in accepted_rows(workspace, baseline))),
            "month_source_lag": [{
                "target_month_utc": month, "price_source": source, "n": len(values),
                "median_seconds": statistics.median(values), "maximum_seconds": max(values),
            } for (month, source), values in sorted(strata.items())],
        }
    incomplete = sorted(identity for identity, result in cases.items() if not result["policy_coverage_complete"])
    result = {"source_month_is": "Nominal target UTC month", "baseline_arms": arms,
              "unique_policy_cases": len(cases), "incomplete_policy_case_count": len(incomplete),
              "incomplete_policy_case_ids": incomplete,
              "interpretation": "Accepted rows are public-observation stubs, not demonstrated fills. Unknown inputs are propagated through caps; incomplete-policy means describe definitely accepted rows only."}
    atomic_json(workspace / "QUOTE_COVERAGE_DIAGNOSTICS.json", result)
    return result


def snapshot_sources(workspace):
    directory = workspace / "executed_source_snapshots"
    directory.mkdir(exist_ok=True)
    records = []
    for tree in ("source", "validation_source"):
        for path in sorted((workspace / tree / "analysis").rglob("*.py")):
            digest = sha256_file(path)
            output = directory / f"{digest}.py"
            if not output.exists():
                output.write_bytes(path.read_bytes())
            records.append({"tree": tree, "path": str(path.relative_to(workspace / tree)),
                            "sha256": digest, "blob": output.name})
    atomic_json(directory / "FINAL_SOURCES.json", {"records": records})
    return {"path": "executed_source_snapshots/FINAL_SOURCES.json",
            "sha256": sha256_file(directory / "FINAL_SOURCES.json"), "source_records": len(records)}


def number_rule(parts):
    if "selection" in parts or "execution" in parts:
        return "declared_policy_parameters"
    if "first_exit" in parts or parts[-1] in ("candidate_count", "raw_accepted", "n", "leaders"):
        return "count_derived_records_or_distinct_leaders"
    if "selection_funnel" in parts:
        return "daily_selection_and_forward_activity_aggregation"
    if "equal_leader" in parts:
        return "equal_leader_means_and_student_interval"
    if "drop_top_two" in parts:
        return "remove_two_largest_event_weight_leaders_then_cluster"
    if "ci95" in parts:
        return "leader_cluster_score_variance_student_critical"
    if parts[-1] in ("effective_hhi", "effective_entropy", "top_1_share", "top_2_share"):
        return "event_weight_leader_concentration"
    if parts[-1] == "leader_sign_test_p":
        return "exact_two_sided_leader_sign_test"
    if parts[-1] == "mean_pct":
        return "arithmetic_mean_of_recorded_returns"
    if "lags" in parts or "cohort_retention" in parts:
        return "calendar_endpoint_set_intersection_and_union"
    if "month_source_lag" in parts or "observation_lag" in parts:
        return "observation_timestamp_minus_nominal_target"
    return "source_bound_metadata_or_derived_evidence_aggregation"


def make_claim_map(workspace, output, documents, cases, provenance_hash):
    groups, claims = {}, []
    input_audits = {
        "economics": "BUILD_ECONOMICS.json", "condition_mapping": "BUILD_CONDITIONS.json",
        "extended_store": "BUILD_APPEND.json", "migration_audit": "MIGRATION_DATA_QUALITY.json",
    }

    def walk(value, parts, binding, filename, document, arm=None):
        if isinstance(value, dict):
            if value.get("arm") in ("historical", "prospective60", "prospective120", "prospective150"):
                arm = value["arm"]
            if all(key in value for key in ("case_id", "evidence_file", "first_exit")):
                binding = f"case:{value['case_id']}"
            elif "baseline" in value and "baseline_parity" in value:
                parent = value["baseline"]
                binding = f"baseline-arm:{arm}"
                groups[binding] = {"kind": "baseline_and_reference_reconciliation",
                                   "parent_case_id": parent["case_id"],
                                   "evidence_sha256": parent["evidence_sha256"],
                                   "reference": "BASELINE_RECONCILIATION.json",
                                   "reference_sha256": sha256_file(workspace / "BASELINE_RECONCILIATION.json")}
            elif "baseline_case_id" in value and "baseline_evidence_sha256" in value:
                binding = f"quote-coverage:{value['baseline_case_id']}"
                groups[binding] = {"kind": "accepted_month_source_lags",
                                   "parent_case_id": value["baseline_case_id"],
                                   "evidence_sha256": value["baseline_evidence_sha256"]}
            elif "parent_case_id" in value:
                binding = f"derived:{canonical_hash([filename, parts])[:20]}"
                parent = cases[value["parent_case_id"]]
                groups[binding] = {
                    "kind": "derived_case_view", "parent_case_id": parent["case_id"],
                    "evidence_sha256": parent["evidence_sha256"],
                    "filter": {key: value[key] for key in ("start", "end", "label", "selection") if key in value},
                }
            if len(parts) == 2 and parts[0] == "source_quality" and parts[1] in input_audits:
                path = workspace / input_audits[parts[1]]
                binding = f"input-audit:{path.name}"
                groups[binding] = {"kind": "input_audit", "path": path.name, "sha256": sha256_file(path)}
            if filename == FILES[4] and len(parts) == 3 and parts[0] == "tabs":
                binding = "churn:" + canonical_hash(parts[1:])[:20]
                groups[binding] = {"kind": "calendar_rank_sets", "tab": parts[1], "top_k": int(parts[2]),
                                   "source": "leaderboard_daily_derived.json",
                                   "sha256": document["derived_daily_sets_sha256"]}
            for key, child in value.items():
                child_binding = binding
                if key == "matched_ungated_event_partition":
                    parent = next(row for row in document["arms"][arm]["delays"]
                                  if row["execution"]["delay"] == 3600)
                    child_binding = f"gate:{canonical_hash([filename, parts])[:20]}"
                    groups[child_binding] = {"kind": "matched_ungated_partition",
                                             "parent_case_id": parent["case_id"],
                                             "evidence_sha256": parent["evidence_sha256"], "gate": value["gate"]}
                if key == "historical_sell_mirroring" and isinstance(child, dict) and "evidence_file" in child:
                    child_binding = "historical-sells"
                    groups[child_binding] = {"kind": "historical_sell_comparison",
                                             "path": "evidence/historical/" + child["evidence_file"],
                                             "sha256": child["evidence_sha256"]}
                walk(child, parts + [key], child_binding, filename, document, arm)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                walk(child, parts + [str(index)], binding, filename, document, arm)
        elif type(value) in (int, float):
            require(math.isfinite(value), "nonfinite numeric summary field")
            pointer = "/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in parts)
            claims.append([filename, pointer, value, binding, number_rule(parts)])

    for identity, result in cases.items():
        path = case_path(workspace, result)
        groups[f"case:{identity}"] = {
            "kind": "simulation_case", "case_id": identity,
            "evidence_file": str(path.relative_to(workspace)), "evidence_sha256": result["evidence_sha256"],
            "source_store_sha256": result["source_store_sha256"],
            "economic_inputs_sha256": result["economic_inputs_sha256"],
            "engine_sha256": result["engine_sha256"], "quote_producer_sha256": result["quote_producer_sha256"],
            "clock_overlay_sha256": result["clock_overlay_sha256"],
            "entity_exclusions_sha256": result["entity_exclusions_sha256"],
        }
    files = []
    for filename, document in zip(FILES, documents, strict=True):
        binding = f"document:{filename}"
        digest = sha256_file(output / filename)
        groups[binding] = {"kind": "document_metadata",
                            "specification_file": "METHODS_EXPANSION_SPEC_20261112.json",
                            "source_dataset": "leaderboard_daily_derived.json" if filename == FILES[4] else "case groups",
                            "summary_sha256": digest}
        files.append({"path": filename, "sha256": digest})
        walk(document, [], binding, filename, document)
    require(all(row[3] in groups for row in claims), "an unbound numerical field remains")
    result = {
        "schema_version": 1, "provenance_sha256": provenance_hash, "summary_files": files,
        "numeric_field_count": len(claims), "columns": ["file", "json_pointer", "value", "binding", "calculation"],
        "groups": groups, "claims": claims,
        "scope": "Every numeric scalar in the five summary JSONs. Protocol and capture metadata are distinguished from scientific estimates by their bindings; null/unavailable cells are retained in the source files.",
    }
    path = output / "CLAIM_MAP.json.gz"
    write_gzip(path, result)
    return {"path": path.name, "sha256": sha256_file(path), "numeric_fields": len(claims), "binding_groups": len(groups)}


def finalize(root, workspace, output, archive_root):
    spec_path = workspace / "METHODS_EXPANSION_SPEC_20261112.json"
    require(sha256_file(spec_path) == "4d44785a64c200674c6c34d00df1deb7cfe95c78f1b587c93f18f4aabd433c66",
            "original fixed specification changed")
    spec = read_json(spec_path)
    built_artifacts = []
    for relative, report, key in (
        ("derived/condition_resolution_map_150d.sqlite", "BUILD_CONDITIONS.json", "condition_store_sha256"),
        ("derived/oos_event_store_150d_v1.sqlite", "BUILD_APPEND.json", "store_sha256"),
        ("derived/prospective_150d_economics.sqlite", "BUILD_APPEND.json", "economics_sha256"),
    ):
        path = workspace / relative
        expected = read_json(workspace / report)["results"][key]
        require(sha256_file(path) == expected, f"completed derived input changed: {relative}")
        built_artifacts.append({"path": relative, "sha256": expected, "bytes": path.stat().st_size,
                                "build_report": report, "report_field": key})
    migration = audit_migration(root, workspace)
    from analysis.studies.d1_rebuild.methods_expansion_runner import combine
    combine(workspace, output, spec)
    documents = [read_json(output / name) for name in FILES]
    grids = check_grids(documents, spec)
    cases = collect_cases(documents[:4])
    require(cases, "no diagnostic case evidence found")
    checked = {}
    for index, (identity, result) in enumerate(sorted(cases.items()), 1):
        checked[identity] = check_case(workspace, result)
        if index % 20 == 0:
            logger.info("Independent case recalculation=%d/%d", index, len(cases))
    views = check_derived_views(documents, workspace, cases)
    baselines = verify_baselines(root, workspace, documents[0])
    atomic_json(workspace / "BASELINE_RECONCILIATION.json", baselines)
    prefix = verify_prefix(root, workspace)
    extension_sources = verify_extension_sources(root, workspace)
    atomic_json(workspace / "EXTENSION_SOURCE_VERIFICATION.json", extension_sources)
    projections = {arm: verify_projection(root, workspace, arm)
                   for arm in ("historical", "prospective60", "prospective150")}
    selection = verify_selection_sources(root, workspace, documents)
    replay = verify_economic_replay(workspace)
    churn = verify_churn(workspace, output, archive_root)
    atomic_json(workspace / "CHURN_INDEPENDENT_VERIFICATION.json", churn)
    quotes = verify_quote_inputs(root, workspace)
    offline_replay = verify_offline_replay(workspace, cases)
    event_index = verify_event_index(workspace)
    protected = frozen_inputs(root, archive_root, workspace)
    atomic_json(output / "FROZEN_INPUTS_AFTER.json", protected)
    coverage = quote_coverage(workspace, documents, cases)
    documents[0]["quote_coverage_diagnostics"] = coverage
    documents[0]["finalizer_sha256"] = sha256_file(Path(__file__))
    atomic_json(output / FILES[0], documents[0])
    tests_path = workspace / "TEST_RESULTS_VM.json"
    tests = read_json(tests_path)
    require(tests["tests"] > 0 and tests["failures"] == tests["errors"] == tests["skipped"] == 0,
            "focused VM tests have not all passed")
    local_tests = read_json(workspace / "TEST_RESULTS_LOCAL.json")
    require(local_tests["tests"] == tests["tests"]
            and local_tests["failures"] == local_tests["errors"] == local_tests["skipped"] == 0,
            "focused local tests have not all passed")
    require(sha256_file(workspace / "TEST_LOCAL_20261112.log") == local_tests["log_sha256"],
            "local test proof log changed")
    sources = snapshot_sources(workspace)
    auxiliary = (
        "MIGRATION_DATA_QUALITY.json", "STRICT_CLOCK_RECONCILIATION.json",
        "BASELINE_RECONCILIATION.json", "ECONOMIC_REPLAY_VERIFICATION.json",
        "CHURN_INDEPENDENT_VERIFICATION.json", "QUOTE_COVERAGE_DIAGNOSTICS.json",
        "TEST_RESULTS_VM.json",
        "TEST_RESULTS_LOCAL.json",
        "ENTITY_EXCLUSIONS.json", "SOURCE_READINESS.json",
        "EXTENSION_SOURCE_VERIFICATION.json",
        "OFFLINE_BASELINE_REPLAY.json",
    )
    for name in auxiliary:
        (output / name).write_bytes((workspace / name).read_bytes())
    (output / "EXECUTED_SOURCES.json").write_bytes(
        (workspace / "executed_source_snapshots/FINAL_SOURCES.json").read_bytes())
    evidence_index = [{
        "case_id": identity, "path": str(case_path(workspace, result).relative_to(workspace)),
        "sha256": result["evidence_sha256"], "arm": result["arm"],
        "candidate_rows": result["candidate_count"],
    } for identity, result in sorted(cases.items())]
    inputs = []
    for name in (
        "FROZEN_INPUTS_BEFORE.json", "SPECIFICATION_FREEZE.json",
        "COLLECTION_extension_final.json", "RAW_CAPTURE_INPUTS.json", "BUILD_ECONOMICS.json",
        "BUILD_CONDITIONS.json", "BUILD_APPEND.json", "LEGACY_CONDITION_CLOCK_CERTIFICATION.json",
        "LEGACY_CONDITION_MAP_REPAIR.json",
        "BUILD_LOG-INDEX.json", "condition_requests/polygon/EXTENSION_WINDOW.json",
        "ENTITY_EXCLUSIONS.json", "SOURCE_READINESS.json", "CAPTURE_REMAINING_ERROR_DETAILS.json",
    ):
        path = workspace / name
        inputs.append({"path": name, "sha256": sha256_file(path), "bytes": path.stat().st_size})
    for path in sorted(workspace.glob("METHODS_EXPANSION_*.json")):
        inputs.append({"path": path.name, "sha256": sha256_file(path), "bytes": path.stat().st_size})
    code = []
    indexed = read_json(workspace / sources["path"])["records"]
    needed = {row["sha256"] for row in indexed}
    needed.update(path.stem for path in (workspace / "executed_source_snapshots").glob("*.py"))
    needed.update(result["engine_sha256"] for result in cases.values())
    needed.update(result["quote_producer_sha256"] for result in cases.values())
    for inventory in quotes["arm_inventories"]:
        needed.add(inventory["quote_adapter_sha256"])
        needed.update(inventory["dependency_sha256"].values())
    needed.update(migration["client_versions"])
    needed.update(migration["collector_versions"])
    needed.add(replay["original_producer_sha256"])
    needed.add(replay["replayed_producer_sha256"])
    manifests = sorted((workspace / "executed_source_snapshots").glob("*.json"))
    archive_path = output / "EXECUTED_CODE.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        for digest in sorted(needed):
            path = workspace / "executed_source_snapshots" / f"{digest}.py"
            require(path.exists() and sha256_file(path) == digest, f"executed producer bytes missing: {digest}")
            archive.add(path, arcname=f"{digest}.py", recursive=False)
            code.append({"sha256": digest, "blob": f"{digest}.py"})
        for path in manifests:
            archive.add(path, arcname=f"manifests/{path.name}", recursive=False)
    provenance = {
        "schema_version": 1, "generated_at": utc_now(), "verifier_sha256": sha256_file(Path(__file__)),
        "scope": spec["status"], "specification_sha256": sha256_file(spec_path),
        "roots": {"project": str(root), "workspace": str(workspace), "archives": str(archive_root)},
        "input_manifests": inputs, "built_artifacts": built_artifacts,
        "source_snapshots": sources, "executed_code": code,
        "executed_code_archive_sha256": sha256_file(archive_path),
        "original_economic_producer_and_verified_reproducer": {
            "original_sha256": replay["original_producer_sha256"],
            "verified_reproducer_sha256": replay["replayed_producer_sha256"],
            "verification_file": "ECONOMIC_REPLAY_VERIFICATION.json",
        },
        "quote_inputs": quotes, "case_evidence": evidence_index,
        "event_index": event_index,
        "extension_sources": extension_sources,
        "offline_baseline_replay": offline_replay,
        "runtime": {"python": sys.version, "platform": platform.platform(),
                    "sqlite": sqlite3.sqlite_version,
                    "packages": {name: version(name) for name in ("numpy", "scipy", "requests", "pytest", "ijson")}},
        "outputs": [{"path": name, "sha256": sha256_file(output / name)}
                    for name in (*FILES, *auxiliary, "FROZEN_INPUTS_AFTER.json", "EXECUTED_SOURCES.json")],
        "data_availability": "Raw normalized captures, SQLite stores, minimized candidate evidence, quote response inventories and cached HTTP/RPC responses remain on the VM. They are required for raw reconstruction; no raw histories or environments are synchronized locally.",
        "claim_map": "CLAIM_MAP.json.gz", "verification_summary": "VERIFICATION_SUMMARY.json",
        "no_checksum_cycle": "The verification summary binds this manifest and the claim map; neither is included in this manifest's output hashes.",
    }
    atomic_json(output / "PROVENANCE.json", provenance)
    claim_map = make_claim_map(workspace, output, documents, cases, sha256_file(output / "PROVENANCE.json"))
    result = {
        "schema_version": 1,
        "status": "verified" if not coverage["incomplete_policy_case_count"] else "verified_with_explicit_quote_coverage_limits",
        "numerical_verification_passed": True, "verified_at": utc_now(),
        "verifier_sha256": sha256_file(Path(__file__)),
        "grids": grids, "case_results": checked, "derived_views": views,
        "baseline_reconciliation": baselines, "original_store_prefix": prefix,
        "extension_sources": extension_sources,
        "built_artifacts": built_artifacts,
        "offline_baseline_replay": offline_replay,
        "source_projections": projections, "selection_source_checks": selection,
        "economic_replay": replay, "leaderboard": churn, "quote_inputs": quotes,
        "event_index": event_index,
        "protected_inputs": protected, "quote_policy_coverage": coverage, "tests_vm": tests,
        "tests_local": local_tests,
        "claim_map": claim_map, "provenance_sha256": sha256_file(output / "PROVENANCE.json"),
        "scope": "All numeric summary cells and accepted-event clocks/returns are recalculated from preserved derived evidence. All source projections and original prefixes are compared row by row. Independent top-K source re-ranking uses declared first/middle/last context dates; every stored selection spell and ranking timestamp is checked.",
    }
    atomic_json(output / "VERIFICATION_SUMMARY.json", result)
    logger.info("Final verification passed cases=%d numerical_fields=%d protected_files=%d",
                len(cases), claim_map["numeric_fields"], len(protected["files"]))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--archive-root", type=Path, required=True)
    parser.add_argument("--stage", choices=("migration", "prefix", "extension", "economic-replay", "churn", "final"), default="final")
    args = parser.parse_args()
    setup_logging(args.workspace / f"verification_{args.stage}.log")
    try:
        if args.stage == "migration":
            audit_migration(args.root, args.workspace)
        elif args.stage == "prefix":
            atomic_json(args.workspace / "BASELINE_PREFIX_VERIFICATION.json", verify_prefix(args.root, args.workspace))
        elif args.stage == "extension":
            atomic_json(args.workspace / "EXTENSION_SOURCE_VERIFICATION.json",
                        verify_extension_sources(args.root, args.workspace))
        elif args.stage == "economic-replay":
            verify_economic_replay(args.workspace)
        elif args.stage == "churn":
            atomic_json(args.workspace / "CHURN_INDEPENDENT_VERIFICATION.json",
                        verify_churn(args.workspace, args.output, args.archive_root))
        else:
            finalize(args.root, args.workspace, args.output, args.archive_root)
    except (AssertionError, ValueError, OSError, KeyError) as error:
        logger.exception("Expansion verification failed stage=%s", args.stage)
        atomic_json(args.workspace / f"VERIFICATION_FAILURE_{args.stage}.json",
                    {"stage": args.stage, "status": "failed", "error": f"{type(error).__name__}: {error}",
                     "verifier_sha256": sha256_file(Path(__file__)), "at": utc_now()})
        raise


if __name__ == "__main__":
    main()
