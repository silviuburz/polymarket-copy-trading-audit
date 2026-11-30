from __future__ import annotations

from analysis.studies.d1_rebuild.oos_result_audit import gini_counts


def test_gini_follow_counts_handles_equal_and_concentrated_samples():
    assert gini_counts([1, 1, 1]) == 0.0
    assert gini_counts([0, 0, 3]) > 0.6
    assert gini_counts([]) is None