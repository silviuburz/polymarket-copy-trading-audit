"""WI-206: audit the parameter identified by the synthetic breakeven sweep.

In the V3 generator, only a fraction of traders receives ``skill_edge``. For
an idealized fixture market with probability ``p``, premium ``c``, conditional
edge ``pi``, and share ``s`` of followed events from skilled traders, expected
return is

    (s * pi - c) * (p / (p + c) + (1 - p) / (1 - p + c)).

The boundary factor scales signal and cost equally; the zero crossing is
``pi = c / s``. This script compares that identity with WI-115 and bootstraps
the ten paired seeds to show uncertainty in the interpolated crossing.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_INPUT = ROOT / "analysis" / "metrics_v2" / "wi115_breakeven_multiseed.json"
DEFAULT_OUTPUT = ROOT / "analysis" / "metrics_v2" / "wi206_breakeven_parameter_audit.json"


def boundary_factor(p: float, premium: float) -> float:
    if not 0 < p < 1:
        raise ValueError("p must lie strictly between zero and one")
    if premium < 0:
        raise ValueError("premium must be non-negative")
    return p / (p + premium) + (1.0 - p) / (1.0 - p + premium)


def idealized_expected_return(
    p: float,
    premium: float,
    conditional_edge: float,
    selected_skilled_share: float,
) -> float:
    if not 0 <= selected_skilled_share <= 1:
        raise ValueError("selected_skilled_share must lie in [0, 1]")
    return (
        selected_skilled_share * conditional_edge - premium
    ) * boundary_factor(p, premium)


def interpolate_zero(rows: list[tuple[float, float]]) -> float | None:
    ordered = sorted(rows)
    for (x0, y0), (x1, y1) in zip(ordered, ordered[1:]):
        if y0 == 0:
            return x0
        if y0 <= 0 <= y1 or y1 <= 0 <= y0:
            if y1 == y0:
                return 0.5 * (x0 + x1)
            return x0 - y0 * (x1 - x0) / (y1 - y0)
    if ordered and ordered[-1][1] == 0:
        return ordered[-1][0]
    return None


def paired_seed_matrix(payload: dict) -> tuple[list[float], dict[int, dict[float, float]]]:
    matrix: dict[int, dict[float, float]] = defaultdict(dict)
    skills = sorted(float(value) for value in payload["params"]["skill_grid_pp"])
    for row in payload.get("raw_results", []):
        matrix[int(row["seed"])][float(row["skill_pp"])] = float(row["return_pct"])
    complete = {
        seed: values
        for seed, values in matrix.items()
        if all(skill in values for skill in skills)
    }
    return skills, complete


def bootstrap_crossing(
    payload: dict,
    n_resamples: int = 10_000,
    seed: int = 20260710,
) -> dict:
    skills, matrix = paired_seed_matrix(payload)
    seeds = sorted(matrix)
    if not seeds:
        return {"n_complete_seeds": 0, "n_resamples": n_resamples, "crossings_pp": None}

    rng = random.Random(seed)
    crossings: list[float] = []
    no_crossing = 0
    for _ in range(n_resamples):
        sampled = [seeds[rng.randrange(len(seeds))] for _ in seeds]
        mean_curve = [
            (skill, statistics.fmean(matrix[sampled_seed][skill] for sampled_seed in sampled))
            for skill in skills
        ]
        crossing = interpolate_zero(mean_curve)
        if crossing is None:
            no_crossing += 1
        else:
            crossings.append(crossing)

    crossings.sort()
    if crossings:
        lower = crossings[int(0.025 * (len(crossings) - 1))]
        upper = crossings[int(0.975 * (len(crossings) - 1))]
        median = statistics.median(crossings)
    else:
        lower = upper = median = None
    per_seed_crossings = {
        str(seed_value): interpolate_zero(
            [(skill, matrix[seed_value][skill]) for skill in skills]
        )
        for seed_value in seeds
    }
    return {
        "n_complete_seeds": len(seeds),
        "n_resamples": n_resamples,
        "rng_seed": seed,
        "n_with_crossing": len(crossings),
        "n_without_crossing": no_crossing,
        "share_without_crossing": round(no_crossing / n_resamples, 6),
        "crossing_median_pp": round(median, 6) if median is not None else None,
        "crossing_percentile_ci95_pp": (
            [round(lower, 6), round(upper, 6)] if lower is not None else [None, None]
        ),
        "per_seed_crossings_pp": per_seed_crossings,
    }


def linear_fit(rows: list[dict]) -> dict:
    xs = [float(row["skill_pp"]) for row in rows]
    ys = [float(row["mean_return_pct"]) for row in rows]
    mean_x = statistics.fmean(xs)
    mean_y = statistics.fmean(ys)
    denominator = sum((x - mean_x) ** 2 for x in xs)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denominator
    intercept = mean_y - slope * mean_x
    fitted = [intercept + slope * x for x in xs]
    residual_ss = sum((y - yhat) ** 2 for y, yhat in zip(ys, fitted))
    total_ss = sum((y - mean_y) ** 2 for y in ys)
    crossing = -intercept / slope if slope else None
    return {
        "intercept_return_pct": round(intercept, 6),
        "slope_return_pp_per_skill_pp": round(slope, 6),
        "r_squared": round(1.0 - residual_ss / total_ss, 6) if total_ss else None,
        "implied_zero_crossing_pp": round(crossing, 6) if crossing is not None else None,
    }


def run_audit(payload: dict, n_bootstrap: int) -> dict:
    premium = float(payload["params"]["sim_params"]["bid_ask_premium"])
    population_share = float(payload["params"]["fixture_params"]["frac_skilled"])
    reported_crossing = float(payload["pi_star_estimate"]["pi_star_pp"])
    mixture_crossing_pp = 100.0 * premium / population_share
    implied_selected_share = 100.0 * premium / reported_crossing

    rows = payload["rows"]
    local_crossing = interpolate_zero(
        [(float(row["skill_pp"]), float(row["mean_return_pct"])) for row in rows]
    )
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_definition": {
            "premium": premium,
            "population_skilled_share": population_share,
            "reported_crossing_pp": reported_crossing,
        },
        "analytic_identity": {
            "expected_return": "(s*pi-c)*(p/(p+c)+(1-p)/(1-p+c))",
            "breakeven": "pi_star=c/s",
            "interpretation": (
                "The boundary factor multiplies both conditional-edge benefit and premium cost; "
                "it changes return magnitude but not the idealized zero crossing."
            ),
            "population_mixture_crossing_pp_if_selection_is_random": round(mixture_crossing_pp, 6),
            "reported_crossing_implied_selected_skilled_share": round(implied_selected_share, 6),
        },
        "curve_checks": {
            "adjacent_mean_interpolation_pp": round(local_crossing, 6) if local_crossing is not None else None,
            "global_linear_fit": linear_fit(rows),
        },
        "paired_seed_bootstrap": bootstrap_crossing(payload, n_resamples=n_bootstrap),
        "limitations": [
            "The analytic identity omits the generator's probability clamps, trade-price noise, and simulator fill clamp.",
            "The reported artifact does not record selected-skilled share, so s is inferred rather than observed.",
            "Ten paired seeds are too few for a precise nonlinear threshold estimate.",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--bootstrap", type=int, default=10_000)
    args = parser.parse_args()

    payload = json.loads(args.input.read_text(encoding="utf-8"))
    result = run_audit(payload, args.bootstrap)
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({
        "reported_crossing_pp": result["source_definition"]["reported_crossing_pp"],
        "random_selection_mixture_crossing_pp": result["analytic_identity"]["population_mixture_crossing_pp_if_selection_is_random"],
        "implied_selected_skilled_share": result["analytic_identity"]["reported_crossing_implied_selected_skilled_share"],
        "global_linear_crossing_pp": result["curve_checks"]["global_linear_fit"]["implied_zero_crossing_pp"],
        "bootstrap_crossing_ci95_pp": result["paired_seed_bootstrap"]["crossing_percentile_ci95_pp"],
        "bootstrap_share_without_crossing": result["paired_seed_bootstrap"]["share_without_crossing"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())