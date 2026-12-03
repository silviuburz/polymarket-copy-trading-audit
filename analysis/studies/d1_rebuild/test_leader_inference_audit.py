import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from leader_inference_audit import (  # type: ignore[import-not-found]  # noqa: E402
    cluster_bootstrap,
    equal_leader_summary,
)


def test_equal_leader_weighting_differs_from_event_weighting():
    clusters = {"large": [10.0, 10.0, 10.0], "small": [-10.0]}

    result = equal_leader_summary(clusters)

    assert result["mean_pct"] == 0.0
    assert result["n_leaders"] == 2


def test_cluster_bootstrap_is_reproducible():
    clusters = {"a": [1.0, 2.0], "b": [-1.0], "c": [3.0]}

    first = cluster_bootstrap(clusters, n_bootstrap=100, seed=9)
    second = cluster_bootstrap(clusters, n_bootstrap=100, seed=9)

    assert first == second