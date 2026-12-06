"""WI-208: isolate resolution-time leader-scoring leakage.

The previous RTL result compared two different simulators, event clocks, fill
fields, and sample sizes. This experiment uses one BUY-event tape and one fill
rule. Only the score clock changes:

* strict: leaders are scored with resolutions available before the first BUY
  event of that UTC day;
* resolution-day leak: each candidate event uses the leader set that would be
  available at the start of that candidate position's future resolution day.

The second mode is deliberately invalid but mirrors the legacy resolution-day
selection clock. Its difference from strict is attributable to scoring-time
information availability, not event-time or entry-price substitutions.
"""

from __future__ import annotations

import argparse
import bisect
import json
import logging
import math
import statistics
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from scipy.stats import t as student_t


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "analysis"))

from studies.d1_rebuild.wi207_breakeven_prevalence_grid import build_fixture  # noqa: E402


DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "wi208_rtl_component_isolation.json"
DEFAULT_LOG = ROOT / "analysis" / "metrics_v2" / "wi208_rtl_component_isolation.log"

logger = logging.getLogger("wi208")


def build_score_index(traders: list[dict]) -> dict[str, tuple[list[int], list[float], list[float]]]:
    index = {}
    for trader in traders:
        rows = []
        for position in trader.get("closed_positions", []):
            try:
                timestamp = int(position["timestamp"])
                price = float(position["avgPrice"])
                outcome = 1.0 if float(position["curPrice"]) >= 0.95 else 0.0
            except (KeyError, TypeError, ValueError):
                continue
            rows.append((timestamp, (price - outcome) ** 2))
        rows.sort()
        timestamps = [row[0] for row in rows]
        briers = [row[1] for row in rows]
        prefix = [0.0]
        for value in briers:
            prefix.append(prefix[-1] + value)
        index[trader["wallet"]] = (timestamps, briers, prefix)
    return index


def score_leaders_at(
    score_index: dict[str, tuple[list[int], list[float], list[float]]],
    cutoff_ts: int,
    lookback_days: int,
    min_resolved: int,
    k: int,
) -> set[str]:
    lower = cutoff_ts - lookback_days * 86400
    scores = []
    for wallet, (timestamps, _briers, prefix) in score_index.items():
        start = bisect.bisect_left(timestamps, lower)
        end = bisect.bisect_left(timestamps, cutoff_ts)
        count = end - start
        if count < min_resolved:
            continue
        mean_brier = (prefix[end] - prefix[start]) / count
        scores.append((mean_brier, wallet))
    scores.sort()
    return {wallet for _, wallet in scores[:k]}


def prepare_events(traders: list[dict]) -> tuple[list[dict], dict[str, bool]]:
    resolutions = {}
    skill = {}
    for trader in traders:
        wallet = trader["wallet"]
        if "_is_skilled" in trader:
            skill[wallet] = bool(trader["_is_skilled"])
        for position in trader.get("closed_positions", []):
            try:
                key = (wallet, position["conditionId"], position.get("outcome", ""))
                resolutions[key] = {
                    "timestamp": int(position["timestamp"]),
                    "outcome": 1.0 if float(position["curPrice"]) >= 0.95 else 0.0,
                }
            except (KeyError, TypeError, ValueError):
                continue

    events = []
    for trader in traders:
        wallet = trader["wallet"]
        for trade in trader.get("trades", []):
            if trade.get("side") != "BUY":
                continue
            key = (wallet, trade.get("conditionId"), trade.get("outcome", ""))
            resolution = resolutions.get(key)
            if resolution is None:
                continue
            try:
                events.append({
                    "trade_ts": int(trade["timestamp"]),
                    "resolution_ts": resolution["timestamp"],
                    "wallet": wallet,
                    "conditionId": trade["conditionId"],
                    "outcome_side": trade.get("outcome", ""),
                    "leader_price": float(trade["price"]),
                    "outcome": resolution["outcome"],
                })
            except (KeyError, TypeError, ValueError):
                continue
    events.sort(key=lambda event: (
        event["trade_ts"],
        event["wallet"],
        event["conditionId"],
        event["outcome_side"],
    ))
    return events, skill


def run_variant(
    traders: list[dict],
    mode: str,
    premium: float = 0.01,
    k: int = 10,
    lookback_days: int = 90,
    min_resolved: int = 10,
    warmup_days: int = 90,
) -> dict:
    if mode not in {"strict", "resolution_day_leak"}:
        raise ValueError(mode)
    score_index = build_score_index(traders)
    events, skill = prepare_events(traders)
    if not events:
        return {"mode": mode, "n": 0, "mean_return_pct": None}
    warmup_cutoff = events[0]["trade_ts"] + warmup_days * 86400

    strict_cutoffs: dict[int, int] = {}
    for event in events:
        day = event["trade_ts"] // 86400
        strict_cutoffs[day] = min(strict_cutoffs.get(day, event["trade_ts"]), event["trade_ts"])
    strict_cache = {
        day: score_leaders_at(score_index, cutoff, lookback_days, min_resolved, k)
        for day, cutoff in strict_cutoffs.items()
    }
    resolution_days = {event["resolution_ts"] // 86400 for event in events}
    leaked_cache = {
        day: score_leaders_at(score_index, day * 86400, lookback_days, min_resolved, k)
        for day in resolution_days
    }

    followed = set()
    returns = []
    selected_skill = []
    selected_events = []
    for event in events:
        if event["trade_ts"] < warmup_cutoff:
            continue
        if mode == "strict":
            leaders = strict_cache[event["trade_ts"] // 86400]
        else:
            leaders = leaked_cache[event["resolution_ts"] // 86400]
        if event["wallet"] not in leaders:
            continue
        market_key = (event["conditionId"], event["outcome_side"])
        if market_key in followed:
            continue
        fill = event["leader_price"] + premium
        if fill <= 0 or fill > 1:
            continue
        return_pct = 100.0 * (event["outcome"] - fill) / fill
        returns.append(return_pct)
        selected_skill.append(bool(skill.get(event["wallet"], False)))
        selected_events.append((
            event["trade_ts"],
            event["wallet"],
            event["conditionId"],
            event["outcome_side"],
        ))
        followed.add(market_key)

    return {
        "mode": mode,
        "n": len(returns),
        "mean_return_pct": round(statistics.fmean(returns), 6) if returns else None,
        "fraction_followed_were_skilled": (
            round(sum(selected_skill) / len(selected_skill), 6) if selected_skill else None
        ),
        "selected_event_keys": selected_events,
    }


def summarize(values: list[float]) -> dict:
    mean = statistics.fmean(values)
    if len(values) == 1:
        return {"n": 1, "mean": round(mean, 6), "ci95": [None, None]}
    sd = statistics.stdev(values)
    se = sd / math.sqrt(len(values))
    critical = float(student_t.ppf(0.975, df=len(values) - 1))
    return {
        "n": len(values),
        "mean": round(mean, 6),
        "sd": round(sd, 6),
        "se": round(se, 6),
        "ci95": [round(mean - critical * se, 6), round(mean + critical * se, 6)],
    }


def run_seed(seed: int, conditional_edge: float) -> dict:
    traders = build_fixture(
        seed=seed,
        prevalence=0.30,
        conditional_edge=conditional_edge,
        n_traders=200,
        n_markets=1000,
        markets_per_trader=200,
    )
    strict = run_variant(traders, "strict")
    leaked = run_variant(traders, "resolution_day_leak")
    strict_keys = set(map(tuple, strict.pop("selected_event_keys")))
    leaked_keys = set(map(tuple, leaked.pop("selected_event_keys")))
    return {
        "seed": seed,
        "conditional_edge": conditional_edge,
        "strict": strict,
        "resolution_day_leak": leaked,
        "delta_leak_minus_strict_pp": round(
            leaked["mean_return_pct"] - strict["mean_return_pct"], 6
        ),
        "selected_event_overlap": {
            "n_intersection": len(strict_keys & leaked_keys),
            "n_union": len(strict_keys | leaked_keys),
            "jaccard": round(len(strict_keys & leaked_keys) / len(strict_keys | leaked_keys), 6)
            if strict_keys | leaked_keys else None,
        },
    }


def setup_logging(path: Path) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        handlers=[logging.StreamHandler(), logging.FileHandler(path, mode="w", encoding="utf-8")],
        force=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeds", type=int, default=30)
    parser.add_argument("--seed-base", type=int, default=4000)
    parser.add_argument("--edges", default="0,0.05")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    args = parser.parse_args()
    edges = [float(value) for value in args.edges.split(",")]
    seeds = range(args.seed_base, args.seed_base + args.seeds)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    setup_logging(args.log)

    raw = []
    started = time.monotonic()
    for edge in edges:
        for seed in seeds:
            row = run_seed(seed, edge)
            raw.append(row)
            logger.info(
                "edge=%.3f seed=%d strict=%+.3f leak=%+.3f delta=%+.3f overlap=%.3f",
                edge,
                seed,
                row["strict"]["mean_return_pct"],
                row["resolution_day_leak"]["mean_return_pct"],
                row["delta_leak_minus_strict_pp"],
                row["selected_event_overlap"]["jaccard"] or 0.0,
            )

    summaries = []
    for edge in edges:
        matches = [row for row in raw if math.isclose(row["conditional_edge"], edge)]
        summaries.append({
            "conditional_edge": edge,
            "conditional_edge_pp": edge * 100,
            "strict_return_pct": summarize([row["strict"]["mean_return_pct"] for row in matches]),
            "leaked_return_pct": summarize([
                row["resolution_day_leak"]["mean_return_pct"] for row in matches
            ]),
            "paired_delta_leak_minus_strict_pp": summarize([
                row["delta_leak_minus_strict_pp"] for row in matches
            ]),
            "selected_event_jaccard": summarize([
                row["selected_event_overlap"]["jaccard"] for row in matches
                if row["selected_event_overlap"]["jaccard"] is not None
            ]),
        })
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "params": {
            "n_seeds": args.seeds,
            "seed_base": args.seed_base,
            "conditional_edges": edges,
            "prevalence": 0.30,
            "k": 10,
            "lookback_days": 90,
            "min_resolved": 10,
            "warmup_days": 90,
            "premium": 0.01,
            "fill_rule": "leader trade price + premium; fills > 1 excluded",
        },
        "comparison": (
            "Same BUY-event tape, outcomes, fill rule, follow cap, and warmup. "
            "Only the leader-score cutoff changes."
        ),
        "raw_results": raw,
        "summaries": summaries,
    }
    args.out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps(summaries, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())