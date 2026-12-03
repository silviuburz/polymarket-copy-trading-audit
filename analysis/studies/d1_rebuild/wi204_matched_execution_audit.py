"""WI-204: matched-event execution and price-filter audit.

This script leaves leader selection and follow events fixed and recomputes
returns from the recorded historical mid. It separates:

* the recorded implementation, while diagnosing any legacy clamp subsidy;
* zero-cent and one-cent fills on the same economically feasible events; and
* the manuscript's one-sided favorite cutoff from symmetric price bands.

The audit is post-hoc and descriptive. It does not replace a quote/depth
reconstruction, but it can determine whether the current headline is driven by
the premium, the 0.99 clamp, or asymmetric sample selection.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import math
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from scipy.stats import t as student_t


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_LEDGER = (
    ROOT
    / "analysis"
    / "metrics_v2"
    / "sweep_fullcorpus_headline"
    / "sweep_cell_d3600_p0.01_k10_mbrier.json"
)
DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "wi204_matched_execution_audit.json"
DEFAULT_LOG = ROOT / "analysis" / "metrics_v2" / "wi204_matched_execution_audit.log"
PRICE_SOURCE = "oracle_history"
PREMIUM = 0.01

logger = logging.getLogger("wi204")


def setup_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_path, mode="w", encoding="utf-8"),
        ],
        force=True,
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_ledger(path: Path) -> dict:
    if path.name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as file:
            return json.load(file)
    return json.loads(path.read_text(encoding="utf-8"))


def feasible_fill(mid_price: float, premium: float) -> float | None:
    """Return an unclamped fill, or None when the cost exceeds the payout."""
    fill = mid_price + premium
    if mid_price <= 0 or fill <= 0 or fill > 1:
        return None
    return fill


def modeled_return_pct(outcome: float, fill_price: float) -> float:
    """Per-dollar hold-to-resolution return in percentage units."""
    if fill_price <= 0:
        raise ValueError("fill_price must be positive")
    return 100.0 * (outcome - fill_price) / fill_price


def cluster_mean_ci(values: list[float], groups: list[object]) -> dict:
    """One-way cluster-robust mean interval with a finite-G correction."""
    if len(values) != len(groups):
        raise ValueError("values and groups must have equal length")
    if not values:
        return {"n": 0, "n_clusters": 0, "mean_pct": None, "se_pp": None, "ci95": [None, None]}

    n = len(values)
    mean = statistics.fmean(values)
    by_group: dict[object, float] = defaultdict(float)
    for value, group in zip(values, groups):
        by_group[group] += value - mean
    n_clusters = len(by_group)
    if n_clusters < 2:
        return {
            "n": n,
            "n_clusters": n_clusters,
            "mean_pct": round(mean, 6),
            "se_pp": None,
            "ci95": [None, None],
        }

    correction = n_clusters / (n_clusters - 1)
    variance = correction * sum(total * total for total in by_group.values()) / (n * n)
    se = math.sqrt(max(variance, 0.0))
    critical_value = float(student_t.ppf(0.975, df=n_clusters - 1))
    half_width = critical_value * se
    return {
        "n": n,
        "n_clusters": n_clusters,
        "mean_pct": round(mean, 6),
        "se_pp": round(se, 6),
        "critical_value": round(critical_value, 6),
        "ci95": [round(mean - half_width, 6), round(mean + half_width, 6)],
    }


def summarize_returns(named_returns: Iterable[tuple[dict, float]]) -> dict:
    pairs = list(named_returns)
    values = [value for _, value in pairs]
    leaders = [trade.get("leader_wallet") for trade, _ in pairs]
    markets = [trade.get("conditionId") for trade, _ in pairs]
    if not values:
        return {
            "n": 0,
            "mean_pct": None,
            "median_pct": None,
            "leader_clustered": cluster_mean_ci([], []),
            "market_clustered": cluster_mean_ci([], []),
        }
    return {
        "n": len(values),
        "mean_pct": round(statistics.fmean(values), 6),
        "median_pct": round(statistics.median(values), 6),
        "leader_clustered": cluster_mean_ci(values, leaders),
        "market_clustered": cluster_mean_ci(values, markets),
    }


def returns_under_fill(
    trades: Iterable[dict],
    fill_fn: Callable[[dict], float | None],
) -> list[tuple[dict, float]]:
    rows: list[tuple[dict, float]] = []
    for trade in trades:
        fill = fill_fn(trade)
        if fill is None:
            continue
        outcome = float(trade["outcome"])
        rows.append((trade, modeled_return_pct(outcome, fill)))
    return rows


def in_symmetric_band(trade: dict, lower: float) -> bool:
    mid = float(trade["follower_mid_price"])
    return lower <= mid <= 1.0 - lower


def run_audit(ledger_path: Path) -> dict:
    ledger = load_ledger(ledger_path)
    all_trades = ledger.get("trades", [])
    history = [
        trade
        for trade in all_trades
        if trade.get("price_source") == PRICE_SOURCE
        and trade.get("follower_mid_price") is not None
        and trade.get("outcome") is not None
    ]
    logger.info("Loaded %d total follows; %d oracle-history follows", len(all_trades), len(history))

    clamp_rows = []
    for trade in history:
        mid = float(trade["follower_mid_price"])
        observed = float(trade["follower_fill_price"])
        raw = mid + PREMIUM
        if observed + 1e-12 < raw:
            clamp_rows.append((trade, raw - observed))

    exact_boundary = {
        "mid_eq_0": sum(float(trade["follower_mid_price"]) == 0 for trade in history),
        "mid_eq_1": sum(float(trade["follower_mid_price"]) == 1 for trade in history),
        "mid_ge_0_99": sum(float(trade["follower_mid_price"]) >= 0.99 for trade in history),
        "mid_le_0_01": sum(float(trade["follower_mid_price"]) <= 0.01 for trade in history),
    }

    observed = returns_under_fill(history, lambda trade: float(trade["follower_fill_price"]))
    zero_cent = returns_under_fill(
        history,
        lambda trade: feasible_fill(float(trade["follower_mid_price"]), 0.0),
    )
    one_cent = returns_under_fill(
        history,
        lambda trade: feasible_fill(float(trade["follower_mid_price"]), PREMIUM),
    )

    matched = [
        trade
        for trade in history
        if feasible_fill(float(trade["follower_mid_price"]), PREMIUM) is not None
    ]
    matched_zero = returns_under_fill(
        matched,
        lambda trade: feasible_fill(float(trade["follower_mid_price"]), 0.0),
    )
    matched_one = returns_under_fill(
        matched,
        lambda trade: feasible_fill(float(trade["follower_mid_price"]), PREMIUM),
    )
    premium_effects = [one - zero for (_, zero), (_, one) in zip(matched_zero, matched_one)]

    current_b = [
        trade for trade in history if float(trade["follower_fill_price"]) <= 0.97
    ]
    band_rows = []
    for lower in (0.0, 0.01, 0.02, 0.03, 0.05, 0.10):
        band = [trade for trade in history if in_symmetric_band(trade, lower)]
        band_returns = returns_under_fill(
            band,
            lambda trade: feasible_fill(float(trade["follower_mid_price"]), PREMIUM),
        )
        band_rows.append({
            "mid_band": [lower, 1.0 - lower],
            "n_before_fill_feasibility": len(band),
            "one_cent_unclamped": summarize_returns(band_returns),
        })

    current_b_returns = returns_under_fill(
        current_b,
        lambda trade: float(trade["follower_fill_price"]),
    )
    clamp_subsidy = [amount for _, amount in clamp_rows]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_ledger": str(ledger_path.relative_to(ROOT)),
        "source_sha256": sha256_file(ledger_path),
        "source_params": ledger.get("params", {}),
        "definitions": {
            "observed": "recorded follower_fill_price; compare with mid + 0.01 to diagnose any legacy clamp",
            "unclamped": "mid + premium; observations with fill > 1 are economically infeasible and excluded",
            "matched": "same oracle-history follow events feasible under both zero- and one-cent fills",
        },
        "counts": {
            "all_emitted": len(all_trades),
            "oracle_history": len(history),
            "clamp_affected": len(clamp_rows),
            **exact_boundary,
        },
        "clamp": {
            "total_price_subsidy": round(sum(clamp_subsidy), 6),
            "mean_price_subsidy_when_affected": (
                round(statistics.fmean(clamp_subsidy), 6) if clamp_subsidy else 0.0
            ),
            "max_price_subsidy": round(max(clamp_subsidy), 6) if clamp_subsidy else 0.0,
        },
        "cells": {
            "observed_clamped_A": summarize_returns(observed),
            "zero_cent_unclamped_A": summarize_returns(zero_cent),
            "one_cent_unclamped_A": summarize_returns(one_cent),
            "matched_zero_cent": summarize_returns(matched_zero),
            "matched_one_cent": summarize_returns(matched_one),
            "current_one_sided_B_observed": summarize_returns(current_b_returns),
        },
        "matched_premium_effect": {
            "n": len(premium_effects),
            "mean_change_pp": round(statistics.fmean(premium_effects), 6),
            "median_change_pp": round(statistics.median(premium_effects), 6),
        },
        "symmetric_mid_bands": band_rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    args = parser.parse_args()

    setup_logging(args.log)
    logger.info("Starting WI-204 matched execution audit")
    result = run_audit(args.ledger.resolve())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")

    logger.info("Clamp affected %d of %d oracle-history events", result["counts"]["clamp_affected"], result["counts"]["oracle_history"])
    for name, cell in result["cells"].items():
        logger.info("%-32s n=%6d mean=%s leader_ci=%s", name, cell["n"], cell["mean_pct"], cell["leader_clustered"]["ci95"])
    logger.info("Matched one-cent minus zero-cent mean change: %+.4f pp", result["matched_premium_effect"]["mean_change_pp"])
    logger.info("Wrote %s", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())