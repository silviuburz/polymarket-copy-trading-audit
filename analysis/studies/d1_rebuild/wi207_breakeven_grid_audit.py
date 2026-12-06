"""Paired-seed uncertainty audit for the corrected WI-207 breakeven grid."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_INPUT = (
    ROOT / "analysis" / "metrics_v2" / "wi207_breakeven_prevalence_grid.json"
)
DEFAULT_OUT = (
    ROOT
    / "analysis"
    / "metrics_v2"
    / "wi207_breakeven_prevalence_grid_audit.json"
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def zero_crossings(curve: list[tuple[float, float]]) -> list[float]:
    ordered = sorted(curve)
    crossings = []
    for (x0, y0), (x1, y1) in zip(ordered, ordered[1:]):
        if y0 == 0:
            crossings.append(x0)
        if (y0 < 0 < y1) or (y1 < 0 < y0):
            crossings.append(x0 - y0 * (x1 - x0) / (y1 - y0))
    if ordered and ordered[-1][1] == 0:
        crossings.append(ordered[-1][0])
    return crossings


def linear_crossing(curve: list[tuple[float, float]]) -> dict:
    if len(curve) < 2:
        return {"crossing_pp": None, "slope": None, "r_squared": None}
    xs = [float(row[0]) for row in curve]
    ys = [float(row[1]) for row in curve]
    mean_x = statistics.fmean(xs)
    mean_y = statistics.fmean(ys)
    denominator = sum((value - mean_x) ** 2 for value in xs)
    slope = sum(
        (x - mean_x) * (y - mean_y)
        for x, y in zip(xs, ys)
    ) / denominator
    intercept = mean_y - slope * mean_x
    fitted = [intercept + slope * x for x in xs]
    residual = sum((y - estimate) ** 2 for y, estimate in zip(ys, fitted))
    total = sum((y - mean_y) ** 2 for y in ys)
    crossing = -intercept / slope if slope else None
    return {
        "crossing_pp": round(crossing, 6) if crossing is not None else None,
        "slope_return_pp_per_edge_pp": round(slope, 6),
        "intercept_return_pct": round(intercept, 6),
        "r_squared": round(1.0 - residual / total, 6) if total else None,
    }


def selected_count_share_benchmark_crossing(
    cells: list[dict],
    premium: float,
) -> float | None:
    curve = []
    for cell in cells:
        share = cell["selected_skilled_share"].get("mean")
        if share is None or share <= 0:
            continue
        edge_pp = float(cell["conditional_edge_pp"])
        identity_gap = edge_pp - 100.0 * premium / float(share)
        curve.append((edge_pp, identity_gap))
    crossings = zero_crossings(curve)
    return crossings[0] if crossings else None


def prevalence_matrix(payload: dict, prevalence: float) -> tuple[list[float], dict]:
    edges = sorted(float(value) for value in payload["params"]["conditional_edges"])
    matrix: dict[int, dict[float, dict]] = defaultdict(dict)
    for row in payload.get("raw_results", []):
        if not math.isclose(float(row["prevalence"]), prevalence):
            continue
        matrix[int(row["seed"])][float(row["conditional_edge"])] = row
    complete = {
        seed: rows
        for seed, rows in matrix.items()
        if all(edge in rows for edge in edges)
    }
    return edges, complete


def paired_bootstrap(
    payload: dict,
    prevalence: float,
    n_bootstrap: int,
    seed: int,
) -> dict:
    edges, matrix = prevalence_matrix(payload, prevalence)
    seeds = sorted(matrix)
    if not seeds:
        return {
            "n_complete_seeds": 0,
            "n_bootstrap": n_bootstrap,
            "first_crossing_ci95_pp": [None, None],
        }
    rng = random.Random(seed)
    first_crossings = []
    crossing_counts = []
    for _ in range(n_bootstrap):
        sampled = [seeds[rng.randrange(len(seeds))] for _ in seeds]
        curve = [
            (
                100.0 * edge,
                statistics.fmean(
                    float(matrix[sampled_seed][edge]["mean_return_pct"])
                    for sampled_seed in sampled
                ),
            )
            for edge in edges
        ]
        crossings = zero_crossings(curve)
        crossing_counts.append(len(crossings))
        if crossings:
            first_crossings.append(crossings[0])
    first_crossings.sort()
    if first_crossings:
        lower = first_crossings[int(0.025 * (len(first_crossings) - 1))]
        upper = first_crossings[int(0.975 * (len(first_crossings) - 1))]
        median = statistics.median(first_crossings)
    else:
        lower = upper = median = None
    return {
        "n_complete_seeds": len(seeds),
        "n_bootstrap": n_bootstrap,
        "rng_seed": seed,
        "n_with_crossing": len(first_crossings),
        "share_without_crossing": round(
            sum(count == 0 for count in crossing_counts) / n_bootstrap,
            6,
        ),
        "share_with_multiple_crossings": round(
            sum(count > 1 for count in crossing_counts) / n_bootstrap,
            6,
        ),
        "first_crossing_median_pp": (
            round(median, 6) if median is not None else None
        ),
        "first_crossing_ci95_pp": (
            [round(lower, 6), round(upper, 6)]
            if lower is not None
            else [None, None]
        ),
    }


def run_audit(payload: dict, n_bootstrap: int) -> dict:
    premium = float(payload["params"]["simulator"]["bid_ask_premium"])
    aggregate_by_prevalence = {
        float(row["prevalence"]): row
        for row in payload.get("summary", [])
    }
    rows = []
    for index, prevalence in enumerate(payload["params"]["prevalences"]):
        prevalence = float(prevalence)
        summary = aggregate_by_prevalence[prevalence]
        mean_curve = [
            (
                float(cell["conditional_edge_pp"]),
                float(cell["returns"]["mean"]),
            )
            for cell in summary["cells"]
            if cell["returns"].get("mean") is not None
        ]
        mean_crossings = zero_crossings(mean_curve)
        rows.append({
            "prevalence": prevalence,
            "prevalence_pct": 100.0 * prevalence,
            "mean_curve_crossings_pp": [round(value, 6) for value in mean_crossings],
            "mean_curve_is_monotone_nondecreasing": all(
                y1 >= y0 for (_, y0), (_, y1) in zip(mean_curve, mean_curve[1:])
            ),
            "global_linear_fit": linear_crossing(mean_curve),
            "random_selection_benchmark_crossing_pp": (
                round(100.0 * premium / prevalence, 6)
                if prevalence > 0
                else None
            ),
            "selected_count_share_benchmark_crossing_pp": (
                round(value, 6)
                if (
                    value := selected_count_share_benchmark_crossing(
                        summary["cells"],
                        premium,
                    )
                ) is not None
                else None
            ),
            "paired_seed_bootstrap": paired_bootstrap(
                payload,
                prevalence,
                n_bootstrap,
                seed=20260712 + index,
            ),
        })
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "definitions": {
            "reported_crossing": "first adjacent sign crossing of the prevalence-specific mean curve",
            "uncertainty": "paired-seed bootstrap resamples complete seeds and preserves all edge cells within a seed",
            "count_share_benchmark": "premium divided by selected-skilled event share; exact only if skill status and fill-price support factor independently of dynamic leader selection",
            "global_linear_fit": "OLS line through all prevalence-specific mean cells; descriptive when the curve is nonlinear",
        },
        "n_bootstrap": n_bootstrap,
        "prevalence_audits": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--bootstrap", type=int, default=10_000)
    args = parser.parse_args()
    payload = json.loads(args.input.read_text(encoding="utf-8"))
    result = run_audit(payload, args.bootstrap)
    result["source"] = str(args.input)
    result["source_sha256"] = sha256_file(args.input)
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result["prevalence_audits"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())