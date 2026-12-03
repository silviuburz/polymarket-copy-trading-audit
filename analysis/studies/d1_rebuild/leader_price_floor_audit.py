"""Fixed-event leader-price floor audit for the baseline copy-trading follows.

The baseline execution stub fills a delayed follow at the first public
exact-token price observation ``m`` after the requested entry, plus a one-cent
premium ``c``. In the prospective sample, ``m`` is often below the price that the
copied leader itself paid shortly before. This audit reprices the same accepted
direct-history follows so that the follower never pays less than the leader's
own recorded execution price ``p``:

* ``leader_fill_floor`` (primary): ``fill = max(m + c, p)``. The premium applies
  to the public observation only, because ``p`` is already an executed price.
* ``leader_fill_floor_plus_premium`` (conservative): ``fill = max(m, p) + c``.

A fill above 1 cannot pay off and the follow is dropped, as under the baseline
ceiling. The audit is a fixed-event price-source sensitivity: it is not a
policy rerun (a dropped follow does not free its follow-cap key for a later
candidate) and it is not an executable quote.

``--cases`` applies the same floors to every case and window recorded in the
D1-D4 methods-expansion summaries. Each case must first reproduce its recorded
direct-history ``full_support`` count and mean from its hash-checked evidence.
The baseline mode also reports observed-price bands (Supplement S4), the two
most-followed leaders, the wi212 fixed-event delay audit, and the
leader-minus-random-pool contrast under each rule, each after reproducing its
recorded baseline (the contrast uses the published wi209 definitions and seed).
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import math
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.methods_expansion_common import (
    atomic_json, read_json, setup_logging, sha256_file, utc_now,
)
from analysis.studies.d1_rebuild.methods_expansion_evidence import ARRAY_MARKER, candidate_records
from analysis.studies.d1_rebuild.methods_expansion_simulator import mean_interval, return_summary

logger = logging.getLogger("leader_price_floor_audit")

PREMIUM = 0.01
RULES = ("leader_fill_floor", "leader_fill_floor_plus_premium")
HOLDING_BUCKETS_HOURS = ((0.0, 1.0), (1.0, 6.0), (6.0, 24.0), (24.0, math.inf))
METRICS = ROOT / "analysis" / "metrics_v2"
HISTORICAL = METRICS / "historical_condition_map_sqlite"
PROSPECTIVE_60D = METRICS / "oos_condition_map_sqlite_60d"
RANDOM_POOL = METRICS / "random_condition_map_sqlite"
RECORDED_CONTRASTS = {
    "complete_wallets": (RANDOM_POOL / "complete_wallets_ledger.json.gz",
                         METRICS / "condition_map_matched_pool_contrast_complete_random.json"),
    "all_wallets": (RANDOM_POOL / "all_wallets_sensitivity_ledger.json.gz",
                    METRICS / "condition_map_matched_pool_contrast_all_random.json"),
}
LATENCY = METRICS / "wi212_latency_decay_audit_60d.json"
LATENCY_LEDGER = METRICS / "wi212_latency_decay_audit_60d_ledger.json.gz"
# wi209's published bootstrap seed, so floored intervals use the same resamples.
CONTRAST_SEED = 20260710
PRICE_BANDS = ((0.01, 0.99), (0.02, 0.98), (0.03, 0.97), (0.05, 0.95), (0.10, 0.90))
EXPANSION_SUMMARY = METRICS / "methods_expansion_20261112" / "d1_extended_oos_120d_150d_summary.json"
EVIDENCE_DIRECTORY = ROOT / "analysis" / "data" / "methods_expansion_20261112" / "evidence" / "prospective150"
OUTPUT = METRICS / "leader_price_floor_audit_20261119.json"
PRIMARY_OUTPUT = METRICS / "leader_price_floor_primary_20261119.json"
EVIDENCE_WINDOWS = {
    "prospective_days_1_60_expansion_store": "cumulative_60d",
    "prospective_days_1_150": "cumulative_150d",
    "prospective_days_61_150": "days61_to_150_carried_cap",
}
# The 150-day summary is computed from the same rounded per-event returns; the
# frozen ledgers' summaries are rounded to six decimals.
PARITY_TOLERANCE_PP = 1e-5
SUMMARY_DIRECTORY = METRICS / "methods_expansion_20261112"
SUMMARY_FILES = (
    "d1_extended_oos_120d_150d_summary.json", "d2_leader_identification_funnel.json",
    "d3_bounded_horizon_first_m_trades.json", "d4_execution_stage_grid.json",
)
EVIDENCE_ROOT = ROOT / "analysis" / "data" / "methods_expansion_20261112" / "evidence"
CHECKPOINTS = METRICS / "methods_expansion_20261114" / "d1_cumulative_checkpoints.json"
CASES_OUTPUT = METRICS / "leader_price_floor_cases_20261119.json"
ACCEPTED_MARKER = '"first_exit":"accepted"'
ARM_IN_LOCATION = re.compile(r"\.arms\.([a-z0-9]+)")
FOLLOW_ORDER_FIELDS = {"lifetime": "lifetime_follow_index", "spell": "spell_follow_index"}


def usable_price(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and 0 <= value <= 1)


def floor_fill(mid: float, leader_price, rule: str, premium: float = PREMIUM) -> float | None:
    """Return the floored fill, or None when the leader price is unusable."""
    if rule not in RULES:
        raise ValueError(f"unknown floor rule: {rule}")
    if not usable_price(mid):
        raise ValueError(f"observed price outside [0, 1]: {mid!r}")
    if not usable_price(leader_price):
        return None
    if rule == "leader_fill_floor":
        return max(mid + premium, leader_price)
    return max(mid, leader_price) + premium


def ledger_rows(path: Path) -> list[dict]:
    """Direct-history follows from a frozen baseline ledger, in a common layout."""
    return [{
        "unit": row["leader_wallet"], "conditionId": row["conditionId"],
        "outcome_side": row["outcome_side"], "entry_ts": int(row["entry_ts"]),
        "mid": float(row["follower_mid_price"]), "fill": float(row["follower_fill_price"]),
        "leader_price": row.get("leader_price"), "payout": float(row["outcome"]),
        "action_ts": int(row["trade_ts"]), "observation_ts": int(row["oracle_price_ts"]),
        "resolution_ts": int(row["resolution_ts"]), "return_pct": float(row["follower_return_pct"]),
    } for row in frozen_trades(path) if row["price_source"] == "oracle_history"]


def frozen_trades(path: Path) -> list[dict]:
    # Imported here so that --cases runs without the frozen-ledger dependencies.
    from analysis.studies.d1_rebuild.follow_cap_binding_audit import load_trades

    return load_trades(path)


def accepted_records(path: Path):
    """Accepted candidate records, parsing only lines that can be accepted rows."""
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        if handle.readline().endswith(ARRAY_MARKER):
            for line in handle:
                if ACCEPTED_MARKER in line:
                    row = json.loads(line.strip().removesuffix(","))
                    if row["first_exit"] == "accepted":
                        yield row
            return
    yield from (row for row in candidate_records(path) if row["first_exit"] == "accepted")


def evidence_rows(path: Path) -> list[dict]:
    """Direct-history accepted follows from a methods-expansion evidence file."""
    return [{
        "unit": row["unit"], "mid": float(row["mid"]), "leader_price": row.get("leader_price"),
        "payout": float(row["payout"]), "action_ts": int(row["action_ts"]),
        "observation_ts": int(row["observation_ts"]), "resolution_ts": int(row["resolution_ts"]),
        "return_pct": float(row["return_pct"]),
        "lifetime_follow_index": row.get("lifetime_follow_index"),
        "spell_follow_index": row.get("spell_follow_index"),
    } for row in accepted_records(path) if row["source"] == "history"]


def parity(summary: dict, expected_n: int, expected_mean: float | None) -> dict:
    result = {"expected_n": expected_n, "expected_mean_pct": expected_mean,
              "observed_n": summary["n"], "observed_mean_pct": summary["mean_pct"],
              "tolerance_pp": PARITY_TOLERANCE_PP}
    if expected_mean is None or summary["mean_pct"] is None:
        means_match = expected_mean is None and summary["mean_pct"] is None
    else:
        means_match = abs(summary["mean_pct"] - expected_mean) <= PARITY_TOLERANCE_PP
    result["passed"] = summary["n"] == expected_n and means_match
    return result


def check_parity(label: str, summary: dict, expected_n: int, expected_mean: float) -> dict:
    result = parity(summary, expected_n, expected_mean)
    if not result["passed"]:
        raise ValueError(f"{label}: baseline does not reproduce the recorded result: {result}")
    return result


def price_gap(rows: list[dict]) -> dict:
    paired = [row for row in rows if usable_price(row["leader_price"])]
    if not paired:
        return {"n": 0}
    return {
        "n": len(paired),
        "pct_observed_below_leader_price": 100 * sum(r["mid"] < r["leader_price"] for r in paired) / len(paired),
        "median_leader_price": statistics.median(r["leader_price"] for r in paired),
        "median_observed_price": statistics.median(r["mid"] for r in paired),
        "median_gap_cents": 100 * statistics.median(r["leader_price"] - r["mid"] for r in paired),
    }


def apply_floor(rows: list[dict], rule: str, premium: float) -> tuple[list[dict], Counter]:
    priced, exits = [], Counter()
    for row in rows:
        fill = floor_fill(row["mid"], row["leader_price"], rule, premium)
        if fill is None:
            exits["unusable_leader_price"] += 1
        elif fill > 1:
            exits["fill_above_one_after_floor"] += 1
        else:
            exits["priced"] += 1
            priced.append({**row, "fill": fill, "return_pct": 100 * (row["payout"] / fill - 1)})
    return priced, exits


def audit_rows(rows: list[dict], premium: float = PREMIUM) -> dict:
    total = len(rows)
    baseline = return_summary(rows)
    leader_rows = [{**row, "leader_return_pct": 100 * (row["payout"] / row["leader_price"] - 1)}
                   for row in rows if usable_price(row["leader_price"]) and row["leader_price"] > 0]
    floors = {}
    for rule in RULES:
        priced, exits = apply_floor(rows, rule, premium)
        floors[rule] = {
            "first_exit": dict(exits),
            "pct_dropped": 100 * (total - len(priced)) / total if total else None,
            "repriced_above_observed": sum(row["fill"] > row["mid"] + premium for row in priced),
            "summary": return_summary(priced),
        }
    hours = sorted((row["resolution_ts"] - row["observation_ts"]) / 3600 for row in rows)
    bands = []
    for low, high in PRICE_BANDS:
        members = [row for row in rows if low <= row["mid"] <= high]
        bands.append({"observed_price_from": low, "observed_price_to": high,
                      "baseline": compact(return_summary(members)),
                      **{rule: compact(return_summary(apply_floor(members, rule, premium)[0])) for rule in RULES}})
    buckets = []
    for low, high in HOLDING_BUCKETS_HOURS:
        members = [row for row in rows if low <= (row["resolution_ts"] - row["observation_ts"]) / 3600 < high]
        entry = {"hours_from": low, "hours_to": None if math.isinf(high) else high, "n": len(members)}
        if members:
            mean = statistics.fmean(row["return_pct"] for row in members)
            entry.update({
                "pct_of_follows": 100 * len(members) / total,
                "baseline_mean_pct": mean,
                "baseline_contribution_pp": mean * len(members) / total,
                "pct_paying_out": 100 * sum(row["payout"] == 1.0 for row in members) / len(members),
                "price_gap": price_gap(members),
            })
            for rule in RULES:
                priced, _ = apply_floor(members, rule, premium)
                entry[rule] = {"priced": len(priced),
                               "mean_pct": statistics.fmean(r["return_pct"] for r in priced) if priced else None}
        buckets.append(entry)
    return {
        "baseline": baseline,
        "leader_own_return_same_events": return_summary(leader_rows, "leader_return_pct"),
        "price_gap": price_gap(rows),
        "holding_hours": {
            "median": statistics.median(hours) if hours else None,
            "p10": hours[int(0.1 * (len(hours) - 1))] if hours else None,
            "p90": hours[int(0.9 * (len(hours) - 1))] if hours else None,
        },
        "by_holding_time": buckets,
        "by_observed_price_band": bands,
        "zero_premium_floor_sensitivity": compact(return_summary(apply_floor(rows, "leader_fill_floor", 0.0)[0])),
        "top_two_leaders": [{
            "leader_rank": rank, "n": count,
            "baseline_mean_pct": statistics.fmean(row["return_pct"] for row in rows if row["unit"] == unit),
            **{rule: return_summary(apply_floor([row for row in rows if row["unit"] == unit], rule,
                                                premium)[0])["mean_pct"] for rule in RULES},
        } for rank, (unit, count) in enumerate(Counter(row["unit"] for row in rows).most_common(2), 1)],
        "floors": floors,
    }


def floored_contrast_rows(rows: list[dict], rule: str, premium: float) -> list[dict]:
    """wi209-prepared rows repriced under a floor; the observed price is kept for strata."""
    result = []
    for row in rows:
        fill = floor_fill(float(row["follower_mid_price"]), row.get("leader_price"), rule, premium)
        if fill is not None and fill <= 1:
            result.append({**row, "fill": fill,
                           "modeled_return_pct": 100 * (float(row["outcome"]) - fill) / fill})
    return result


def matched_pool_contrast(leader_ledger: Path, random_ledger: Path, recorded_path: Path,
                          premium: float, n_bootstrap: int) -> dict:
    """Leader-minus-random-pool contrast (wi209 definitions) under each price rule."""
    from analysis.studies.d1_rebuild import wi209_matched_pool_contrast as wi209

    leaders = wi209.prepare(wi209.load_ledger(leader_ledger))
    randoms = wi209.prepare(wi209.load_ledger(random_ledger))

    def summarize(leader_rows: list[dict], random_rows: list[dict]) -> dict:
        leader_mean = statistics.fmean(row["modeled_return_pct"] for row in leader_rows)
        random_mean = statistics.fmean(row["modeled_return_pct"] for row in random_rows)
        standardized = wi209.standardized_contrast(leader_rows, random_rows)
        exact = wi209.exact_market_side_match(leader_rows, random_rows)
        return {
            "leader_n": len(leader_rows), "random_n": len(random_rows),
            "leader_mean_pct": leader_mean, "random_mean_pct": random_mean,
            "raw_difference_pp": leader_mean - random_mean,
            "wallet_cluster_bootstrap": wi209.cluster_bootstrap_difference(
                leader_rows, random_rows, n_bootstrap=n_bootstrap, seed=CONTRAST_SEED),
            "exact_market_side_pairs": exact["n_pairs"],
            "exact_market_side_difference_pp": exact["paired_difference_leader_minus_random_pp"]["mean"],
            "exact_market_side_ci95_pp": exact["paired_difference_leader_minus_random_pp"]["ci95"],
            "standardized_difference_pp": standardized["standardized_difference_leader_minus_random_pp"],
            "leader_common_support_share": standardized["leader_common_support_share"],
        }

    result = {"baseline": summarize(leaders, randoms)}
    recorded = read_json(recorded_path)
    for field, expected in (
            ("raw_difference_pp", recorded["raw_unclamped"]["difference_leader_minus_random_pp"]),
            ("exact_market_side_difference_pp",
             recorded["exact_market_side"]["paired_difference_leader_minus_random_pp"]["mean"]),
            ("standardized_difference_pp",
             recorded["month_price_standardized"]["standardized_difference_leader_minus_random_pp"])):
        if abs(result["baseline"][field] - expected) > PARITY_TOLERANCE_PP:
            raise ValueError(f"{recorded_path.name} does not reproduce {field}: {result['baseline'][field]}")
    for rule in RULES:
        leader_rows = floored_contrast_rows(leaders, rule, premium)
        random_rows = floored_contrast_rows(randoms, rule, premium)
        entry = summarize(leader_rows, random_rows)
        # Sensitivity: strata on the implied pre-premium entry price instead of the observation.
        implied = [[{**row, "follower_mid_price": row["fill"] - premium} for row in rows]
                   for rows in (leader_rows, random_rows)]
        entry["standardized_on_fill_strata_pp"] = wi209.standardized_contrast(*implied)[
            "standardized_difference_leader_minus_random_pp"]
        result[rule] = entry
    return result


def latency_floor(premium: float) -> dict:
    """wi212 fixed-event delay audit on all-delay common support under each price rule.

    The delay ledger has no leader price and the frozen ledgers pseudonymize
    wallets, so each event is joined to its frozen baseline row by (condition,
    side, leader trade time); keys without exactly one leader price are counted.
    """
    recorded = read_json(LATENCY)
    with gzip.open(LATENCY_LEDGER, "rt", encoding="utf-8") as handle:
        events = json.load(handle)["rows"]
    result = {}
    for arm, folder in (("historical", HISTORICAL), ("prospective", PROSPECTIVE_60D)):
        prices = defaultdict(set)
        for row in frozen_trades(folder / "complete_wallets_ledger.json.gz"):
            prices[(row["conditionId"], row["outcome_side"], int(row["trade_ts"]))].add(row.get("leader_price"))
        by_delay, ambiguous = defaultdict(list), 0
        for row in events:
            if row["arm"] != arm or not row["on_all_delay_common_support"]:
                continue
            matches = prices.get((row["conditionId"], row["outcome_side"], int(row["trade_ts"])), set())
            ambiguous += len(matches) != 1
            by_delay[row["delay_seconds"]].append({
                "unit": row["leader_wallet"], "mid": float(row["follower_mid_price"]),
                "leader_price": next(iter(matches)) if len(matches) == 1 else None,
                "payout": float(row["outcome"]), "return_pct": float(row["follower_return_pct"])})
        expected = {item["delay_seconds"]: item["common_support_summary"] for item in recorded[arm]["delays"]}
        delays = []
        for delay in sorted(by_delay):
            baseline = return_summary(by_delay[delay])
            delays.append({
                "delay_seconds": delay,
                "parity": parity(baseline, expected[delay]["n"], expected[delay]["event_weighted_mean_pct"]),
                "baseline": compact(baseline),
                **{rule: compact(return_summary(apply_floor(by_delay[delay], rule, premium)[0]))
                   for rule in RULES}})
            if not delays[-1]["parity"]["passed"]:
                raise ValueError(f"wi212 {arm} delay {delay}s does not reproduce: {delays[-1]['parity']}")
        result[arm] = {"events_without_unique_leader_price": ambiguous, "delays": delays}
    return result


def file_entry(role: str, path: Path) -> dict:
    try:
        shown = path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        shown = str(path)
    return {"role": role, "path": shown, "sha256": sha256_file(path)}


def iso_entry_week(entry_ts: int) -> str:
    year, week, _ = datetime.fromtimestamp(int(entry_ts), tz=timezone.utc).isocalendar()
    return f"{year}-W{week:02d}"


def reviewer_rows(rows: list[dict]) -> list[dict]:
    return [{
        "leader_wallet": row["unit"],
        "conditionId": row["conditionId"],
        "outcome_side": row["outcome_side"],
        "outcome": row["payout"],
        "follower_mid_price": row["mid"],
        "follower_fill_price": row["fill"],
        "follower_return_pct": row["return_pct"],
    } for row in rows]


def alternative_clustering(rows: list[dict], premium: float = PREMIUM) -> dict:
    floored, _ = apply_floor(rows, "leader_fill_floor", premium)
    return {
        "condition": {
            "baseline": mean_interval([r["return_pct"] for r in rows], [r["conditionId"] for r in rows]),
            "leader_fill_floor": mean_interval(
                [r["return_pct"] for r in floored], [r["conditionId"] for r in floored]),
        },
        "entry_week": {
            "baseline": mean_interval(
                [r["return_pct"] for r in rows], [iso_entry_week(r["entry_ts"]) for r in rows]),
            "leader_fill_floor": mean_interval(
                [r["return_pct"] for r in floored], [iso_entry_week(r["entry_ts"]) for r in floored]),
        },
    }


def summarize_a1_clock_floor(enriched: dict, premium: float = PREMIUM) -> dict:
    """Table 4 candidate-frame clock comparison under the baseline stub and leader-price floors."""
    from analysis.studies.d1_rebuild import candidate_clock_audit as cca

    rows = enriched["candidates"]
    paired = [row for row in rows if all(cca.record_decision(row, clock) is not None
                                        for clock in ("common", "wallet"))]

    def row_return(row: dict, mode: str) -> float | None:
        mid = float(row["quote"]["price"])
        payout = float(row["store_outcome"])
        if mode == "baseline":
            return round(100.0 * (payout / (mid + premium) - 1.0), 4)
        fill = floor_fill(mid, row.get("leader_price"), mode, premium)
        if fill is None or fill > 1.0:
            return None
        return 100.0 * (payout / fill - 1.0)

    def path_block(subset: list[dict], outcomes: list[dict], mode: str) -> dict:
        accepted = [row for row, outcome in zip(subset, outcomes, strict=True)
                    if outcome["status"] == "accepted"]
        priced_raw = [val for row in accepted if (val := row_return(row, mode)) is not None]
        direct = [row for row in accepted if row["quote"]["source"] == "history"]
        priced_direct = [val for row in direct if (val := row_return(row, mode)) is not None]
        return {
            "accepted": len(accepted),
            "priced_raw": len(priced_raw),
            "direct_history": len(direct),
            "priced_direct": len(priced_direct),
            "mean_pct": statistics.fmean(priced_raw) if priced_raw else None,
            "direct_mean_pct": statistics.fmean(priced_direct) if priced_direct else None,
            "accepted_sequences": [row["sequence"] for row in accepted],
        }

    full_outcomes = {clock: cca.path_outcomes(rows, clock) for clock in ("common", "wallet")}
    cond_outcomes = {clock: cca.path_outcomes(paired, clock) for clock in ("common", "wallet")}
    modes = {}
    for mode in ("baseline", *RULES):
        full = {clock: path_block(rows, full_outcomes[clock], mode) for clock in ("common", "wallet")}
        conditional = {clock: path_block(paired, cond_outcomes[clock], mode) for clock in ("common", "wallet")}
        common_ids = set(conditional["common"]["accepted_sequences"])
        wallet_ids = set(conditional["wallet"]["accepted_sequences"])
        both = common_ids & wallet_ids
        for clock in ("common", "wallet"):
            full[clock].pop("accepted_sequences")
            conditional[clock].pop("accepted_sequences")
        conditional["overlap"] = {
            "both": len(both),
            "common_only": len(common_ids - wallet_ids),
            "wallet_only": len(wallet_ids - common_ids),
            "neither": len(paired) - len(common_ids | wallet_ids),
            "mean_difference_wallet_minus_common_pp": (
                conditional["wallet"]["mean_pct"] - conditional["common"]["mean_pct"]
                if conditional["common"]["mean_pct"] is not None
                and conditional["wallet"]["mean_pct"] is not None else None
            ),
            "direct_mean_difference_wallet_minus_common_pp": (
                conditional["wallet"]["direct_mean_pct"] - conditional["common"]["direct_mean_pct"]
                if conditional["common"]["direct_mean_pct"] is not None
                and conditional["wallet"]["direct_mean_pct"] is not None else None
            ),
        }
        conditional["composition"] = {}
        for name, indices in (("both", both), ("common_only", common_ids - wallet_ids),
                              ("wallet_only", wallet_ids - common_ids)):
            selected = [row for row in paired if row["sequence"] in indices]
            raw_vals = [val for row in selected if (val := row_return(row, mode)) is not None]
            direct_rows = [row for row in selected if row["quote"]["source"] == "history"]
            direct_vals = [val for row in direct_rows if (val := row_return(row, mode)) is not None]
            conditional["composition"][name] = {
                "n": len(selected),
                "priced_n": len(raw_vals),
                "mean_pct": statistics.fmean(raw_vals) if raw_vals else None,
                "direct_n": len(direct_rows),
                "priced_direct_n": len(direct_vals),
                "direct_mean_pct": statistics.fmean(direct_vals) if direct_vals else None,
            }
        modes[mode] = {"full": full, "conditional": conditional}
    return {
        "schema_version": 1,
        "rules": {
            "baseline": "round(100 * (payout / (m + c) - 1), 4)",
            "leader_fill_floor": "100 * (payout / max(m + c, p_leader) - 1); primary",
            "leader_fill_floor_plus_premium": "100 * (payout / (max(m, p_leader) + c) - 1); conservative",
            "premium_c": premium,
        },
        "scope": "Table 4 (A1) 14,400-candidate clock comparison repriced under leader-price floors.",
        "modes": modes,
    }


def summarize_a2_accepted_floor(accepted_by_policy: dict[str, list[dict]],
                                leader_prices: dict[int, float],
                                premium: float = PREMIUM) -> dict:
    """Section 4.6 (A2) 60-day wallet-clock reranking policies repriced under leader-price floors."""
    policies = {}
    for policy, accepted in accepted_by_policy.items():
        enriched = []
        for row in accepted:
            if row["event_id"] not in leader_prices:
                raise ValueError(f"missing leader_price for A2 event_id={row['event_id']}")
            enriched.append({**row, "leader_price": leader_prices[row["event_id"]]})
        direct_base = [row for row in enriched if row["source"] == "history"]
        policy_out = {
            "baseline": {
                "raw_accepted": len(enriched),
                "direct_accepted": len(direct_base),
                "raw_mean_pct": statistics.fmean(r["return_pct"] for r in enriched),
                "direct_mean_pct": statistics.fmean(r["return_pct"] for r in direct_base),
                "leaders": len({r["unit"] for r in direct_base}),
                "direct_summary": compact(return_summary(direct_base)),
            },
        }
        for rule in RULES:
            priced_raw, raw_exits = apply_floor(enriched, rule, premium)
            priced_direct = [r for r in priced_raw if r["source"] == "history"]
            policy_out[rule] = {
                "first_exit_raw": dict(raw_exits),
                "raw_accepted": len(priced_raw),
                "direct_accepted": len(priced_direct),
                "raw_mean_pct": statistics.fmean(r["return_pct"] for r in priced_raw) if priced_raw else None,
                "direct_mean_pct": (statistics.fmean(r["return_pct"] for r in priced_direct)
                                    if priced_direct else None),
                "leaders": len({r["unit"] for r in priced_direct}),
                "direct_summary": compact(return_summary(priced_direct)),
            }
        policies[policy] = policy_out
    return {
        "schema_version": 1,
        "rules": {
            "leader_fill_floor": "fill = max(m + c, p_leader); primary",
            "leader_fill_floor_plus_premium": "fill = max(m, p_leader) + c; conservative",
            "premium_c": premium,
        },
        "scope": "Section 4.6 (A2) 60-day wallet-clock reranking policies repriced under leader-price floors.",
        "policies": policies,
    }


def cross_arm_dominant_leaders(historical_rows: list[dict], prospective_rows: list[dict],
                               premium: float = PREMIUM) -> list[dict]:
    hist_floor, _ = apply_floor(historical_rows, "leader_fill_floor", premium)
    prosp_floor, _ = apply_floor(prospective_rows, "leader_fill_floor", premium)
    hist_base_by = defaultdict(list)
    hist_floor_by = defaultdict(list)
    prosp_base_by = defaultdict(list)
    prosp_floor_by = defaultdict(list)
    for row in historical_rows:
        hist_base_by[row["unit"]].append(row["return_pct"])
    for row in hist_floor:
        hist_floor_by[row["unit"]].append(row["return_pct"])
    for row in prospective_rows:
        prosp_base_by[row["unit"]].append(row["return_pct"])
    for row in prosp_floor:
        prosp_floor_by[row["unit"]].append(row["return_pct"])
    top_units = [unit for unit, _ in Counter(row["unit"] for row in prospective_rows).most_common(2)]
    leaders = []
    for rank, unit in enumerate(top_units, 1):
        hb, hf = hist_base_by[unit], hist_floor_by[unit]
        pb, pf = prosp_base_by[unit], prosp_floor_by[unit]
        leaders.append({
            "prospective_rank": rank,
            "prospective_n": len(pb),
            "prospective_baseline_mean_pct": statistics.fmean(pb),
            "prospective_leader_fill_floor_mean_pct": statistics.fmean(pf),
            "historical_n": len(hb),
            "historical_baseline_mean_pct": statistics.fmean(hb) if hb else None,
            "historical_leader_fill_floor_mean_pct": statistics.fmean(hf) if hf else None,
        })
    return leaders


def build_primary_floor_audit(metrics_dir: Path, premium: float = PREMIUM,
                              n_bootstrap: int = 10_000) -> dict:
    """Recompute all primary, concentration, clustering, and matched-pool floor summaries."""
    from analysis.studies.d1_rebuild import reviewer_revision_audit as reviewer

    hist_folder = metrics_dir / "historical_condition_map_sqlite"
    prosp_folder = metrics_dir / "oos_condition_map_sqlite_60d"
    rand_folder = metrics_dir / "random_condition_map_sqlite"
    arms, arm_rows, inputs = {}, {}, []
    for label, folder in (("historical", hist_folder), ("prospective_days_1_60", prosp_folder)):
        ledger = folder / "complete_wallets_ledger.json.gz"
        summary_path = folder / "complete_wallets_summary.json"
        inputs += [file_entry(f"{label}_ledger", ledger), file_entry(f"{label}_summary", summary_path)]
        rows = ledger_rows(ledger)
        arm_rows[label] = rows
        result = audit_rows(rows, premium)
        expected = read_json(summary_path)["cells"]["A_oracle_history"]
        result["baseline_parity"] = check_parity(label, result["baseline"], expected["n"], expected["mean_pct"])
        floored_primary, _ = apply_floor(rows, "leader_fill_floor", premium)
        result["boundary_price_contribution"] = {
            "baseline": reviewer.boundary_audit(reviewer_rows(rows)),
            "leader_fill_floor": reviewer.boundary_audit(reviewer_rows(floored_primary)),
        }
        result["alternative_clustering"] = alternative_clustering(rows, premium)
        if label == "prospective_days_1_60":
            result["prospective_concentration_floor"] = reviewer.concentration_audit(
                reviewer_rows(floored_primary))
        result["source"] = "frozen baseline ledger (direct-history follows)"
        arms[label] = result
        log_arm(label, result)
    contrasts = {
        "complete_wallets": (rand_folder / "complete_wallets_ledger.json.gz",
                             metrics_dir / "condition_map_matched_pool_contrast_complete_random.json"),
        "all_wallets": (rand_folder / "all_wallets_sensitivity_ledger.json.gz",
                        metrics_dir / "condition_map_matched_pool_contrast_all_random.json"),
    }
    contrast = {}
    for pool, (random_ledger, recorded_path) in contrasts.items():
        inputs += [file_entry(f"random_pool_{pool}_ledger", random_ledger),
                   file_entry(f"recorded_matched_pool_contrast_{pool}", recorded_path)]
        contrast[pool] = matched_pool_contrast(
            hist_folder / "complete_wallets_ledger.json.gz", random_ledger, recorded_path,
            premium, n_bootstrap)
    return {
        "schema_version": 1, "generated_at": utc_now(),
        "producer": {"path": Path(__file__).resolve().relative_to(ROOT.resolve()).as_posix(),
                     "sha256": sha256_file(Path(__file__))},
        "rules": {
            "leader_fill_floor": "fill = max(m + c, p_leader); primary",
            "leader_fill_floor_plus_premium": "fill = max(m, p_leader) + c; conservative",
            "premium_c": premium,
            "ceiling": "follows with fill > 1 are dropped, as in the baseline",
            "applies_to": "accepted direct-history follows of the baseline Brier top-ten policy",
        },
        "scope": ("Fixed-event price-source sensitivity on the primary historical, Days 1-60 "
                  "prospective, and non-leaderboard random-pool ledgers. Under leader_fill_floor, "
                  "every accepted event remains priced <= 1 and follow-cap state is preserved."),
        "inputs": inputs,
        "arms": arms,
        "cross_arm_dominant_leaders": cross_arm_dominant_leaders(
            arm_rows["historical"], arm_rows["prospective_days_1_60"], premium),
        "matched_pool_contrast": contrast,
    }


def log_arm(label: str, result: dict) -> None:
    base = result["baseline"]
    logger.info("%s baseline n=%d mean=%+.4f%% leaders=%d top2_share=%.4f leader_own_mean=%s",
                label, base["n"], base["mean_pct"], base["leaders"], base["top_2_share"],
                result["leader_own_return_same_events"]["mean_pct"])
    for rule, floor in result["floors"].items():
        summary = floor["summary"]
        equal = summary["equal_leader"]["mean_pct"] if summary["n"] else None
        logger.info("%s %s exits=%s mean=%s ci95=%s equal_leader=%s leaders=%s",
                    label, rule, floor["first_exit"], summary["mean_pct"], summary["ci95"], equal,
                    summary["leaders"])


def run(evidence_path: Path | None, premium: float, n_bootstrap: int = 10_000) -> dict:
    expansion = read_json(EXPANSION_SUMMARY)["arms"]["prospective150"]
    inputs = [file_entry("expansion_summary", EXPANSION_SUMMARY)]
    arms = {}
    for label, folder in (("historical", HISTORICAL), ("prospective_days_1_60", PROSPECTIVE_60D)):
        ledger = folder / "complete_wallets_ledger.json.gz"
        summary_path = folder / "complete_wallets_summary.json"
        inputs += [file_entry(f"{label}_ledger", ledger), file_entry(f"{label}_summary", summary_path)]
        rows = ledger_rows(ledger)
        result = audit_rows(rows, premium)
        expected = read_json(summary_path)["cells"]["A_oracle_history"]
        result["baseline_parity"] = check_parity(label, result["baseline"], expected["n"], expected["mean_pct"])
        result["source"] = "frozen baseline ledger (direct-history follows)"
        arms[label] = result
        log_arm(label, result)
    contrast = {}
    for pool, (random_ledger, recorded_path) in RECORDED_CONTRASTS.items():
        inputs += [file_entry(f"random_pool_{pool}_ledger", random_ledger),
                   file_entry(f"recorded_matched_pool_contrast_{pool}", recorded_path)]
        contrast[pool] = matched_pool_contrast(HISTORICAL / "complete_wallets_ledger.json.gz",
                                               random_ledger, recorded_path, premium, n_bootstrap)
        for rule, entry in contrast[pool].items():
            logger.info("matched-pool contrast %s %s raw=%+.3f pp exact=%+.3f pp standardized=%+.3f pp",
                        pool, rule, entry["raw_difference_pp"], entry["exact_market_side_difference_pp"],
                        entry["standardized_difference_pp"])
    inputs += [file_entry("latency_audit", LATENCY), file_entry("latency_ledger", LATENCY_LEDGER)]
    latency = latency_floor(premium)
    for arm, entry in latency.items():
        logger.info("delay audit %s: %s", arm, ", ".join(
            f"{item['delay_seconds']}s {item['baseline']['mean_pct']:+.2f}%->{item['leader_fill_floor']['mean_pct']:+.2f}%"
            for item in entry["delays"]))
    baseline_case = expansion["baseline"]
    if evidence_path is None:
        evidence_path = EVIDENCE_DIRECTORY / baseline_case["evidence_file"]
    if not evidence_path.exists():
        logger.warning("Days 1-150 evidence not found at %s; 150-day arms not run", evidence_path)
        for label in EVIDENCE_WINDOWS:
            arms[label] = {"status": "not_run", "reason": f"baseline evidence file not found: {evidence_path}"}
    else:
        digest = sha256_file(evidence_path)
        if digest != baseline_case["evidence_sha256"]:
            raise ValueError(f"evidence file differs from the recorded baseline case: {digest}")
        inputs.append(file_entry("prospective_days_1_150_baseline_evidence", evidence_path))
        rows = evidence_rows(evidence_path)
        windows = {window["label"]: window for window in expansion["windows"]}
        for label, window_label in EVIDENCE_WINDOWS.items():
            window = windows[window_label]
            members = [row for row in rows if window["start"] <= row["action_ts"] <= window["end"]]
            result = audit_rows(members, premium)
            result["baseline_parity"] = check_parity(
                label, result["baseline"], window["full_support"]["n"], window["full_support"]["mean_pct"])
            result["source"] = (f"methods-expansion baseline case {baseline_case['case_id']}, "
                                f"window {window_label} (carried follow-cap state)")
            arms[label] = result
            log_arm(label, result)
    return {
        "schema_version": 1, "generated_at": utc_now(),
        "producer": {"path": Path(__file__).resolve().relative_to(ROOT.resolve()).as_posix(),
                     "sha256": sha256_file(Path(__file__))},
        "rules": {
            "leader_fill_floor": "fill = max(m + c, p_leader); primary",
            "leader_fill_floor_plus_premium": "fill = max(m, p_leader) + c; conservative",
            "premium_c": premium,
            "ceiling": "follows with fill > 1 are dropped, as in the baseline",
            "applies_to": "accepted direct-history follows of the baseline Brier top-ten policy",
        },
        "scope": ("Fixed-event price-source sensitivity on the published baseline follows. Not a policy "
                  "rerun: dropped follows do not free follow-cap keys for later candidates. Not an "
                  "executable quote. The leader price is the leader's own recorded fill."),
        "inputs": inputs,
        "arms": arms,
        "matched_pool_contrast": contrast,
        "latency_delay_audit": latency,
    }


def summary_entries_from_documents(
    documents: dict[str, dict],
    checkpoints_doc: dict | None = None,
    checkpoints_stem: str = "d1_cumulative_checkpoints",
) -> tuple[list[dict], list[dict]]:
    """Cases, window views, and follow-order nodes from parsed D1-D4 documents."""
    entries: dict[tuple, dict] = {}
    views: list[tuple[str, dict]] = []
    follow_order: list[tuple[str, dict]] = []

    def add(key: tuple, case: dict, location: str) -> None:
        entry = entries.setdefault(key, {"case": case, "locations": []})
        if not parity(case["full_support"], entry["case"]["full_support"]["n"],
                      entry["case"]["full_support"]["mean_pct"])["passed"]:
            raise ValueError(f"{location}: case {key} differs from {entry['locations'][0]}")
        entry["locations"].append(location)

    def walk(node, location: str) -> None:
        if isinstance(node, dict):
            if "case_id" in node and "evidence_file" in node:
                add((node["case_id"], node["start"], node["end"]), node, location)
                return
            if "parent_case_id" in node and "cap_mode" in node and "full_support" in node:
                views.append((location, node))
                return
            if "parent_case_id" in node and "buckets" in node:
                follow_order.append((location, node))
                return
            for key, value in node.items():
                walk(value, f"{location}.{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{location}[{index}]")

    for stem, doc in documents.items():
        walk(doc, stem)
    if checkpoints_doc is not None:
        walk(checkpoints_doc, checkpoints_stem)
    cases = {entry["case"]["case_id"]: entry["case"] for entry in entries.values()}
    d1_stem = SUMMARY_FILES[0].removesuffix(".json")
    baselines = documents[d1_stem]["arms"]

    def parent_of(location: str, node: dict, fallback: bool) -> dict:
        parent = cases.get(node["parent_case_id"])
        if parent is None and fallback:
            return cases[baselines[ARM_IN_LOCATION.search(location).group(1)]["baseline"]["case_id"]]
        if parent is None or parent["evidence_sha256"] != node["parent_evidence_sha256"]:
            raise ValueError(f"{location}: parent case or evidence hash does not match")
        return parent

    for location, node in views:
        parent = parent_of(location, node, fallback=checkpoints_doc is not None
                           and location.startswith(checkpoints_stem))
        view = {**parent, "case_id": f"{parent['case_id']}:{node['label']}", "label": node["label"],
                "start": node["start"], "end": node["end"], "carry_from": None,
                "full_support": node["full_support"], "view_of": parent["case_id"],
                "recorded_parent_case_id": node["parent_case_id"]}
        add((view["case_id"], view["start"], view["end"]), view, location)
    orders = [{"parent": parent_of(location, node, fallback=False), "node": node, "location": location}
              for location, node in follow_order]
    return list(entries.values()), orders


def summary_entries(directory: Path, checkpoints: Path | None = None) -> tuple[list[dict], list[dict]]:
    """Cases, window views, and follow-order nodes in the D1-D4 summaries."""
    docs = {name.removesuffix(".json"): read_json(directory / name) for name in SUMMARY_FILES}
    cp_doc = read_json(checkpoints) if checkpoints is not None else None
    cp_stem = checkpoints.stem if checkpoints is not None else "d1_cumulative_checkpoints"
    return summary_entries_from_documents(docs, cp_doc, cp_stem)


def audit_arm_documents(documents: dict[str, dict], checkpoints_doc: dict | None,
                        evidence_dir: Path, premium: float = PREMIUM) -> tuple[list[dict], list[dict], dict | None, int, int]:
    """Audit one completed expansion storage arm while its transient traces are on disk."""
    entries, orders = summary_entries_from_documents(documents, checkpoints_doc)
    d1_arms = documents[SUMMARY_FILES[0].removesuffix(".json")]["arms"]
    baseline_150_id = d1_arms["prospective150"]["baseline"]["case_id"] if "prospective150" in d1_arms else None
    windows_150 = ({w["label"]: w for w in d1_arms["prospective150"]["windows"]}
                   if "prospective150" in d1_arms else None)
    groups: dict[tuple, list[dict]] = defaultdict(list)
    order_groups: dict[tuple, list[dict]] = defaultdict(list)
    for entry in entries:
        case = entry["case"]
        groups[(case["evidence_file"], case["evidence_sha256"])].append(entry)
    for order in orders:
        parent = order["parent"]
        order_groups[(parent["evidence_file"], parent["evidence_sha256"])].append(order)
    results, follow_order, diagnostics_150 = [], [], None
    for (name, digest), members in sorted(groups.items()):
        path = evidence_dir / name
        if not path.is_file() or sha256_file(path) != digest:
            raise ValueError(f"missing or modified transient expansion trace: {path}")
        rows = evidence_rows(path)
        if baseline_150_id is not None and any(
                m["case"]["arm"] == "prospective150" and m["case"]["case_id"] == baseline_150_id
                for m in members):
            diagnostics_150 = prospective_150_window_diagnostics(rows, windows_150, premium)
        for entry in members:
            results.append(audit_case(entry, rows, premium))
        for order in order_groups.get((name, digest), []):
            follow_order.append(audit_follow_order(order, rows, premium))
    return results, follow_order, diagnostics_150, len(entries), len(orders)


def evidence_location(root: Path, arm: str, name: str) -> Path:
    # The runner stores prospective120 cases with the prospective150 evidence.
    return root / ("prospective150" if arm == "prospective120" else arm) / name


def compact(summary: dict) -> dict:
    result = {key: summary.get(key) for key in (
        "n", "leaders", "mean_pct", "ci95", "top_2_share", "effective_hhi",
        "positive_leaders", "negative_leaders")}
    result["equal_leader"] = {key: summary["equal_leader"].get(key) for key in ("mean_pct", "ci95")}
    return result


def audit_case(entry: dict, rows: list[dict], premium: float = PREMIUM) -> dict:
    case = entry["case"]
    members = [row for row in rows if case["start"] <= row["action_ts"] <= case["end"]]
    baseline = return_summary(members)
    leader_rows = [{**row, "leader_return_pct": 100 * (row["payout"] / row["leader_price"] - 1)}
                   for row in members if usable_price(row["leader_price"]) and row["leader_price"] > 0]
    floors = {}
    for rule in RULES:
        priced, exits = apply_floor(members, rule, premium)
        floors[rule] = {"first_exit": dict(exits), "summary": compact(return_summary(priced))}
    return {
        "case_id": case["case_id"], "arm": case["arm"], "label": case.get("label"),
        "start": case["start"], "end": case["end"], "carry_from": case.get("carry_from"),
        "view_of": case.get("view_of"), "recorded_parent_case_id": case.get("recorded_parent_case_id"),
        "selection": case["selection"], "execution": case["execution"],
        "locations": entry["locations"],
        "parity": parity(baseline, case["full_support"]["n"], case["full_support"]["mean_pct"]),
        "baseline": compact(baseline),
        "leader_own_return_same_events": compact(return_summary(leader_rows, "leader_return_pct")),
        "price_gap": price_gap(members),
        "floors": floors,
    }


def audit_follow_order(order: dict, rows: list[dict], premium: float = PREMIUM) -> dict:
    """Floors within the recorded lifetime and spell follow-order buckets."""
    buckets = []
    for axis, recorded in order["node"]["buckets"].items():
        field = FOLLOW_ORDER_FIELDS[axis]
        for bucket in recorded:
            low, high = bucket["first_index"], bucket["last_index"]
            members = [row for row in rows if row[field] >= low and (high is None or row[field] <= high)]
            summary = return_summary(members)
            buckets.append({
                "axis": axis, "first_index": low, "last_index": high,
                "parity": parity(summary, bucket["full_support"]["n"], bucket["full_support"]["mean_pct"]),
                "baseline": compact(summary),
                "floors": {rule: compact(return_summary(apply_floor(members, rule, premium)[0]))
                           for rule in RULES},
            })
    parent = order["parent"]
    return {"parent_case_id": parent["case_id"], "arm": parent["arm"], "selection": parent["selection"],
            "location": order["location"], "buckets": buckets}


def ci_above_zero(summary: dict) -> bool:
    low = summary["ci95"][0] if summary.get("ci95") else None
    return low is not None and low > 0


def grid_overview(results: list[dict]) -> dict:
    """Per-arm counts of positive and interval-positive cases under each price rule (views excluded)."""
    overview = {}
    results = [result for result in results if result.get("view_of") is None]
    for arm in sorted({result["arm"] for result in results}):
        members = [result for result in results if result["arm"] == arm]
        arm_view = {"entries": len(members)}
        for rule in ("baseline", *RULES):
            summaries = [result["baseline"] if rule == "baseline" else result["floors"][rule]["summary"]
                         for result in members]
            positive_ci = [summary for summary in summaries if ci_above_zero(summary)]
            arm_view[rule] = {
                "nonempty": sum(summary["n"] > 0 for summary in summaries),
                "mean_above_zero": sum(summary["n"] > 0 and summary["mean_pct"] > 0 for summary in summaries),
                "ci95_above_zero": len(positive_ci),
                "max_effective_hhi_with_ci95_above_zero": max(
                    (summary["effective_hhi"] for summary in positive_ci), default=None),
                "equal_leader_mean_above_zero": sum(
                    summary["equal_leader"]["mean_pct"] is not None and summary["equal_leader"]["mean_pct"] > 0
                    for summary in summaries),
            }
        overview[arm] = arm_view
    return overview


def canonical_case_sort_key(result: dict) -> tuple:
    return (
        result["arm"],
        1 if result.get("view_of") else 0,
        json.dumps(result["selection"], sort_keys=True, separators=(",", ":")),
        json.dumps(result["execution"], sort_keys=True, separators=(",", ":")),
        int(result["start"]),
        int(result["end"]),
        -1 if result.get("carry_from") is None else int(result["carry_from"]),
        result.get("label") or "",
    )


def canonical_order_sort_key(order: dict) -> tuple:
    return (
        order["arm"],
        json.dumps(order["selection"], sort_keys=True, separators=(",", ":")),
    )


def prospective_150_window_diagnostics(rows: list[dict], windows_by_label: dict[str, dict],
                                       premium: float = PREMIUM) -> dict:
    diagnostics = {}
    for label, window_label in EVIDENCE_WINDOWS.items():
        window = windows_by_label[window_label]
        members = [row for row in rows if window["start"] <= row["action_ts"] <= window["end"]]
        result = audit_rows(members, premium)
        result["baseline_parity"] = check_parity(
            label, result["baseline"], window["full_support"]["n"], window["full_support"]["mean_pct"])
        diagnostics[label] = result
    return diagnostics


def build_cases_floor_report(results: list[dict], follow_order: list[dict], *,
                             entries_count: int, orders_count: int,
                             prospective_150_diagnostics: dict | None = None,
                             inputs: list[dict] | None = None,
                             missing: list[dict] | None = None,
                             premium: float = PREMIUM) -> dict:
    ordered_results = sorted(results, key=canonical_case_sort_key)
    ordered_orders = sorted(follow_order, key=canonical_order_sort_key)
    failures = [result["case_id"] for result in ordered_results if not result["parity"]["passed"]]
    failures += [f"{order['parent_case_id']}:{bucket['axis']}:{bucket['first_index']}"
                 for order in ordered_orders for bucket in order["buckets"] if not bucket["parity"]["passed"]]
    if failures:
        logger.error("%d entries failed baseline parity: %s", len(failures), failures[:20])
    payload = {
        "schema_version": 1, "generated_at": utc_now(),
        "producer": {"path": Path(__file__).resolve().relative_to(ROOT.resolve()).as_posix(),
                     "sha256": sha256_file(Path(__file__))},
        "rules": {
            "leader_fill_floor": "fill = max(m + c, p_leader); primary",
            "leader_fill_floor_plus_premium": "fill = max(m, p_leader) + c; conservative",
            "premium_c": premium,
            "applies_to": ("accepted direct-history follows of every D1-D4 case, window view, "
                           "and follow-order bucket"),
        },
        "scope": ("Fixed-event price-source sensitivity on each recorded case. Under "
                  "leader_fill_floor, fill <= 1 holds identically and the accepted set equals "
                  "the full policy rerun."),
        "inputs": inputs or [],
        "entries": entries_count, "evaluated": len(ordered_results),
        "follow_order_nodes": orders_count, "follow_order_evaluated": len(ordered_orders),
        "missing_evidence": missing or [], "parity_failures": failures,
        "overview": grid_overview(ordered_results),
        "cases": ordered_results,
        "follow_order": ordered_orders,
    }
    if prospective_150_diagnostics is not None:
        payload["prospective_150_baseline_diagnostics"] = prospective_150_diagnostics
    return payload


def run_cases(summary_directory: Path, evidence_root: Path, premium: float,
              checkpoints: Path | None = None) -> dict:
    entries, orders = summary_entries(summary_directory, checkpoints)
    d1_150 = read_json(summary_directory / SUMMARY_FILES[0])["arms"]["prospective150"]
    baseline_150_id = d1_150["baseline"]["case_id"]
    windows_150 = {w["label"]: w for w in d1_150["windows"]}
    groups: dict[tuple, list[dict]] = defaultdict(list)
    order_groups: dict[tuple, list[dict]] = defaultdict(list)
    for entry in entries:
        case = entry["case"]
        groups[(case["arm"], case["evidence_file"], case["evidence_sha256"])].append(entry)
    for order in orders:
        parent = order["parent"]
        order_groups[(parent["arm"], parent["evidence_file"], parent["evidence_sha256"])].append(order)
    logger.info("Case mode: %d entries (%d window views) and %d follow-order nodes over %d evidence files",
                len(entries), sum("view_of" in entry["case"] for entry in entries), len(orders), len(groups))
    results, follow_order, missing = [], [], []
    diagnostics_150 = None
    for index, ((arm, name, digest), members) in enumerate(sorted(groups.items()), 1):
        path = evidence_location(evidence_root, arm, name)
        if not path.exists():
            missing.append({"arm": arm, "evidence_file": name, "reason": "not found"})
            logger.error("[%d/%d] %s %s: evidence not found at %s", index, len(groups), arm, name, path)
            continue
        observed = sha256_file(path)
        if observed != digest:
            missing.append({"arm": arm, "evidence_file": name, "reason": f"sha256 {observed} != {digest}"})
            logger.error("[%d/%d] %s %s: evidence hash differs", index, len(groups), arm, name)
            continue
        rows = evidence_rows(path)
        if arm == "prospective150" and any(m["case"]["case_id"] == baseline_150_id for m in members):
            diagnostics_150 = prospective_150_window_diagnostics(rows, windows_150, premium)
        for entry in members:
            result = audit_case(entry, rows, premium)
            results.append(result)
            primary = result["floors"]["leader_fill_floor"]["summary"]
            logger.info("[%d/%d] %s %s n=%d parity=%s base=%s floor=%s", index, len(groups), arm,
                        result["case_id"], result["baseline"]["n"], result["parity"]["passed"],
                        result["baseline"]["mean_pct"], primary["mean_pct"])
        for order in order_groups.get((arm, name, digest), []):
            follow_order.append(audit_follow_order(order, rows, premium))
            logger.info("[%d/%d] %s follow-order buckets of %s parity=%s", index, len(groups), arm,
                        order["parent"]["case_id"],
                        all(bucket["parity"]["passed"] for bucket in follow_order[-1]["buckets"]))
    inputs = [file_entry(f"summary_{name.split('_')[0]}", summary_directory / name) for name in SUMMARY_FILES]
    if checkpoints is not None:
        inputs.append(file_entry("cumulative_checkpoints", checkpoints))
    return build_cases_floor_report(
        results, follow_order, entries_count=len(entries), orders_count=len(orders),
        prospective_150_diagnostics=diagnostics_150, inputs=inputs, missing=missing, premium=premium)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--evidence-150", type=Path, default=None,
                        help="Days 1-150 baseline evidence (*.json.gz); default looks under analysis/data/")
    parser.add_argument("--cases", action="store_true",
                        help="apply the floors to every D1-D4 case instead of the baseline arms")
    parser.add_argument("--primary-only", action="store_true",
                        help="write the primary/matched floor summary from --metrics-dir")
    parser.add_argument("--metrics-dir", type=Path, default=METRICS)
    parser.add_argument("--summaries", type=Path, default=SUMMARY_DIRECTORY)
    parser.add_argument("--checkpoints", type=Path, default=CHECKPOINTS,
                        help="cumulative-cutoff checkpoints (S13); pass an empty string to skip")
    parser.add_argument("--evidence-root", type=Path, default=EVIDENCE_ROOT)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--premium", type=float, default=PREMIUM)
    parser.add_argument("--bootstrap", type=int, default=10_000,
                        help="wallet-cluster bootstrap draws for the matched-pool contrast")
    args = parser.parse_args(argv)
    out = args.out or (
        CASES_OUTPUT if args.cases else PRIMARY_OUTPUT if args.primary_only else OUTPUT)
    setup_logging(out.with_suffix(".log"))
    mode = "cases" if args.cases else "primary" if args.primary_only else "baseline"
    logger.info("Leader-price floor audit started; mode=%s premium=%.4f output=%s",
                mode, args.premium, out)
    if args.cases:
        checkpoints = args.checkpoints if str(args.checkpoints) not in ("", ".") else None
        result = run_cases(args.summaries, args.evidence_root, args.premium, checkpoints)
    elif args.primary_only:
        result = build_primary_floor_audit(args.metrics_dir, args.premium, args.bootstrap)
    else:
        result = run(args.evidence_150, args.premium, args.bootstrap)
    atomic_json(out, result)
    logger.info("Wrote %s", out)
    if args.cases and (result["missing_evidence"] or result["parity_failures"]):
        logger.error("Case mode incomplete: %d missing evidence files, %d parity failures",
                     len(result["missing_evidence"]), len(result["parity_failures"]))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
