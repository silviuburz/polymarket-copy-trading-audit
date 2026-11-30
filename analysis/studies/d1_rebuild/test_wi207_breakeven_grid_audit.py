from __future__ import annotations

import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from wi207_breakeven_grid_audit import (  # type: ignore[import-not-found]  # noqa: E402
    linear_crossing,
    paired_bootstrap,
    selected_count_share_benchmark_crossing,
    zero_crossings,
)


def test_zero_crossings_reports_nonmonotone_multiple_crossings():
    assert zero_crossings([(0, -1), (1, 1), (2, -1)]) == [0.5, 1.5]


def test_linear_crossing_reports_fit():
    result = linear_crossing([(0, -2), (2, 0), (4, 2)])

    assert result["crossing_pp"] == 2.0
    assert result["slope_return_pp_per_edge_pp"] == 1.0
    assert result["r_squared"] == 1.0


def test_selected_count_share_benchmark_uses_observed_selection_rate():
    cells = [
        {
            "conditional_edge_pp": 2.0,
            "selected_skilled_share": {"mean": 0.25},
        },
        {
            "conditional_edge_pp": 6.0,
            "selected_skilled_share": {"mean": 0.25},
        },
    ]
    assert selected_count_share_benchmark_crossing(cells, premium=0.01) == 4.0


def test_paired_bootstrap_preserves_complete_seed_curves():
    raw = []
    for seed, values in ((1, (-1.0, 1.0)), (2, (-2.0, 2.0))):
        for edge, value in zip((0.0, 0.1), values):
            raw.append({
                "seed": seed,
                "prevalence": 0.5,
                "conditional_edge": edge,
                "mean_return_pct": value,
            })
    payload = {
        "params": {"conditional_edges": [0.0, 0.1]},
        "raw_results": raw,
    }

    result = paired_bootstrap(payload, 0.5, n_bootstrap=100, seed=3)

    assert result["n_complete_seeds"] == 2
    assert result["share_without_crossing"] == 0.0
    assert result["first_crossing_ci95_pp"] == [5.0, 5.0]