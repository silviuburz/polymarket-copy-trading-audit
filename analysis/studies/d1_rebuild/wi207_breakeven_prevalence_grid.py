"""WI-207: prevalence-by-conditional-edge synthetic breakeven grid.

The earlier sweep fixed the skilled population share at 30% and called its
conditional choice advantage a population skill edge. This experiment varies
both quantities independently and records the share of followed events that
actually comes from skilled traders.

Common random numbers are used within each seed: market outcomes, trader market
assignments, and per-trader random draws are stable across prevalence/edge
cells. Skilled sets are nested as prevalence increases.

The default grid is compute-heavy but resumable. Results are written after
every cell.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import random
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from scipy.stats import t as student_t


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "analysis"))

from studies.d1_rebuild import synthetic_fixture_heteroskill as fixture  # noqa: E402
from studies.d1_rebuild.simulator_v2 import SimulatorV2  # noqa: E402
from studies.d1_rebuild.wi206_breakeven_parameter_audit import interpolate_zero  # noqa: E402


DEFAULT_OUT = ROOT / "analysis" / "metrics_v2" / "wi207_breakeven_prevalence_grid.json"
DEFAULT_LOG = ROOT / "analysis" / "metrics_v2" / "wi207_breakeven_prevalence_grid.log"

logger = logging.getLogger("wi207")


def parse_csv_floats(value: str) -> list[float]:
    return [float(item.strip()) for item in value.split(",") if item.strip()]


def nested_skilled_indices(n_traders: int, prevalence: float, seed: int) -> set[int]:
    if not 0 <= prevalence <= 1:
        raise ValueError("prevalence must lie in [0, 1]")
    order = list(range(n_traders))
    random.Random(seed ^ 0x5A17C0DE).shuffle(order)
    count = int(round(n_traders * prevalence))
    return set(order[:count])


def build_fixture(
    seed: int,
    prevalence: float,
    conditional_edge: float,
    n_traders: int,
    n_markets: int,
    markets_per_trader: int,
) -> list[dict]:
    candidate_start_ts = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
    score_start_ts = candidate_start_ts - 90 * 86400
    end_ts = int(datetime(2025, 12, 31, tzinfo=timezone.utc).timestamp())
    market_rng = random.Random(seed * 1_000_003 + 17)
    markets = fixture.generate_market_pool(
        market_rng,
        n_markets,
        score_start_ts,
        end_ts,
    )
    skilled = nested_skilled_indices(n_traders, prevalence, seed)

    traders = []
    for wallet_index in range(n_traders):
        trader_rng = random.Random(seed * 10_000_019 + wallet_index * 104_729 + 31)
        trader = fixture.generate_trader(
                wallet_idx=wallet_index,
                is_skilled=wallet_index in skilled,
                skill_edge=conditional_edge,
                rng=trader_rng,
                markets_per_trader=markets_per_trader,
                market_pool=markets,
                start_ts=score_start_ts,
        )
        trader["trades"] = [
            trade
            for trade in trader["trades"]
            if int(trade["timestamp"]) >= candidate_start_ts
        ]
        trader["trades_count"] = len(trader["trades"])
        trader["_candidate_start_ts"] = candidate_start_ts
        trader["_score_start_ts"] = score_start_ts
        traders.append(trader)
    return traders


def make_simulator() -> SimulatorV2:
    return SimulatorV2(
        k=10,
        lookback_days=90,
        min_resolved=10,
        warmup_days=0,
        delta_seconds=3600,
        bid_ask_premium=0.01,
        position_size=100.0,
    )


def run_cell(
    seed: int,
    prevalence: float,
    conditional_edge: float,
    n_traders: int,
    n_markets: int,
    markets_per_trader: int,
) -> dict:
    traders = build_fixture(
        seed,
        prevalence,
        conditional_edge,
        n_traders,
        n_markets,
        markets_per_trader,
    )
    simulator = make_simulator()
    result = simulator.run(traders, price_oracle=None)
    return {
        "seed": seed,
        "prevalence": prevalence,
        "conditional_edge": conditional_edge,
        "n_follow_trades": result["n_follow_trades"],
        "mean_return_pct": result["mean_return_pct"],
        "fraction_followed_were_skilled": result.get("fraction_followed_were_skilled"),
        "n_with_skill_ground_truth": result.get("n_with_skill_ground_truth"),
        "win_rate": result.get("win_rate"),
    }


def summarize(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "mean": None, "ci95": [None, None]}
    mean = statistics.fmean(values)
    if len(values) == 1:
        return {"n": 1, "mean": round(mean, 6), "sd": None, "se": None, "ci95": [None, None]}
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


def aggregate(raw_results: list[dict], prevalences: list[float], edges: list[float]) -> list[dict]:
    rows = []
    for prevalence in prevalences:
        curve = []
        cell_rows = []
        for edge in edges:
            matches = [
                row
                for row in raw_results
                if math.isclose(row["prevalence"], prevalence)
                and math.isclose(row["conditional_edge"], edge)
            ]
            return_summary = summarize([float(row["mean_return_pct"]) for row in matches])
            selected_summary = summarize([
                float(row["fraction_followed_were_skilled"])
                for row in matches
                if row.get("fraction_followed_were_skilled") is not None
            ])
            cell = {
                "conditional_edge": edge,
                "conditional_edge_pp": edge * 100,
                "returns": return_summary,
                "selected_skilled_share": selected_summary,
                "mean_n_follow_trades": (
                    round(statistics.fmean(row["n_follow_trades"] for row in matches), 3)
                    if matches else None
                ),
            }
            cell_rows.append(cell)
            if return_summary["mean"] is not None:
                curve.append((edge * 100, float(return_summary["mean"])))
        crossing = interpolate_zero(curve)
        rows.append({
            "prevalence": prevalence,
            "prevalence_pct": prevalence * 100,
            "random_selection_identity_crossing_pp": (
                1.0 / prevalence if prevalence > 0 else None
            ),
            "observed_mean_curve_crossing_pp": round(crossing, 6) if crossing is not None else None,
            "cells": cell_rows,
        })
    return rows


def setup_logging(path: Path) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        handlers=[logging.StreamHandler(), logging.FileHandler(path, mode="a", encoding="utf-8")],
        force=True,
    )


def save(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def validate_resume_params(previous: dict, current: dict) -> None:
    if previous != current:
        raise RuntimeError(
            "resume artifact parameters do not match this WI-207 invocation"
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prevalences", default="0.1,0.3,0.5,1.0")
    parser.add_argument("--edges", default="0,0.01,0.02,0.03,0.05,0.07,0.10,0.15")
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--seed-base", type=int, default=3000)
    parser.add_argument("--n-traders", type=int, default=200)
    parser.add_argument("--n-markets", type=int, default=1000)
    parser.add_argument("--markets-per-trader", type=int, default=200)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    prevalences = parse_csv_floats(args.prevalences)
    edges = parse_csv_floats(args.edges)
    seeds = list(range(args.seed_base, args.seed_base + args.seeds))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    setup_logging(args.log)

    params = {
        "prevalences": prevalences,
        "conditional_edges": edges,
        "seeds": seeds,
        "n_traders": args.n_traders,
        "n_markets": args.n_markets,
        "markets_per_trader": args.markets_per_trader,
        "simulator": {
            "k": 10,
            "lookback_days": 90,
            "min_resolved": 10,
            "warmup_days": 0,
            "score_prehistory_days": 90,
            "delta_seconds": 3600,
            "bid_ask_premium": 0.01,
            "fill_boundary": "unclamped; raw fill > 1 is infeasible",
        },
    }
    if args.resume and args.out.exists():
        payload = json.loads(args.out.read_text(encoding="utf-8"))
        validate_resume_params(payload.get("params", {}), params)
        raw_results = payload.get("raw_results", [])
    else:
        raw_results = []
    completed = {
        (int(row["seed"]), float(row["prevalence"]), float(row["conditional_edge"]))
        for row in raw_results
    }
    total = len(seeds) * len(prevalences) * len(edges)
    logger.info("WI-207 grid: %d cells (%d already complete)", total, len(completed))

    started = time.monotonic()
    for prevalence in prevalences:
        for edge in edges:
            for seed in seeds:
                key = (seed, prevalence, edge)
                if key in completed:
                    continue
                cell_started = time.monotonic()
                row = run_cell(
                    seed,
                    prevalence,
                    edge,
                    args.n_traders,
                    args.n_markets,
                    args.markets_per_trader,
                )
                row["elapsed_seconds"] = round(time.monotonic() - cell_started, 3)
                raw_results.append(row)
                completed.add(key)
                payload = {
                    "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "params": params,
                    "n_cells_total": total,
                    "n_cells_complete": len(completed),
                    "elapsed_seconds_this_run": round(time.monotonic() - started, 3),
                    "raw_results": raw_results,
                    "summary": aggregate(raw_results, prevalences, edges),
                }
                save(args.out, payload)
                logger.info(
                    "%d/%d f=%.2f edge=%.3f seed=%d n=%d return=%+.3f selected=%.3f elapsed=%.2fs",
                    len(completed),
                    total,
                    prevalence,
                    edge,
                    seed,
                    row["n_follow_trades"],
                    row["mean_return_pct"],
                    row["fraction_followed_were_skilled"] or 0.0,
                    row["elapsed_seconds"],
                )

    logger.info("Grid complete: %s", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())