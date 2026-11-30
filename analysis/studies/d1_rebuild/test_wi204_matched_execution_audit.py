from __future__ import annotations

import math
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from wi204_matched_execution_audit import (  # noqa: E402
    cluster_mean_ci,
    feasible_fill,
    in_symmetric_band,
    load_ledger,
    modeled_return_pct,
)


def test_feasible_fill_does_not_subsidize_boundary_prices():
    assert feasible_fill(0.98, 0.01) == 0.99
    assert feasible_fill(0.99, 0.01) == 1.0
    assert feasible_fill(0.995, 0.01) is None
    assert feasible_fill(1.0, 0.01) is None


def test_modeled_return_uses_fill_as_cost_basis():
    assert modeled_return_pct(1.0, 0.5) == 100.0
    assert modeled_return_pct(0.0, 0.5) == -100.0
    assert modeled_return_pct(1.0, 1.0) == 0.0


def test_symmetric_band_treats_both_tails_equally():
    assert in_symmetric_band({"follower_mid_price": 0.05}, 0.05)
    assert in_symmetric_band({"follower_mid_price": 0.95}, 0.05)
    assert not in_symmetric_band({"follower_mid_price": 0.049}, 0.05)
    assert not in_symmetric_band({"follower_mid_price": 0.951}, 0.05)


def test_cluster_interval_counts_groups_and_applies_finite_g_correction():
    result = cluster_mean_ci([1.0, 3.0, 5.0, 7.0], ["a", "a", "b", "b"])
    assert result["n"] == 4
    assert result["n_clusters"] == 2
    assert result["mean_pct"] == 4.0
    assert result["se_pp"] is not None
    assert math.isclose(result["se_pp"], 2.0, rel_tol=1e-6)
    assert result["ci95"][0] < 0 < result["ci95"][1]


def test_load_ledger_reads_gzip(tmp_path):
    import gzip
    import json

    path = tmp_path / "ledger.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as file:
        json.dump({"trades": [{"value": 1}]}, file)

    assert load_ledger(path) == {"trades": [{"value": 1}]}