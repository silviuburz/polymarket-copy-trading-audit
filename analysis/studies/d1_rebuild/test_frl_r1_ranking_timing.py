import pytest

from analysis.studies.d1_rebuild.frl_r1_ranking_timing import DAY, LOOKBACK, compare, top_ten


def test_top_ten_uses_rows_settled_in_the_lookback_with_a_minimum_of_ten():
    t = 200 * DAY
    rows = [(t - DAY - i, "a", 0.01) for i in range(10)]
    rows += [(t - DAY - i, "b", 0.20) for i in range(10)]
    rows += [(t - DAY - i, "c", 0.00) for i in range(9)]
    rows += [(t - LOOKBACK - 1 - i, "d", 0.00) for i in range(10)]
    rows += [(t - DAY - i, f"w{k}", 0.05 + k / 100) for k in range(12) for i in range(10)]
    (chosen,) = top_ten(rows, [t])
    assert "a" in chosen and "c" not in chosen and "d" not in chosen
    assert len(chosen) == 10 and "b" not in chosen


def test_compare_counts_pairs_seen_in_an_earlier_capture_and_equal_prices():
    np = pytest.importorskip("numpy")
    t = 100 * DAY
    scored = {"key": np.array([3, 2, 1, 4], dtype=np.int64), "wallet": np.array([1, 0, 0, 1], dtype=np.int32),
              "resolution_ts": np.array([t - 30, t - 20, t - 10, t + 5], dtype=np.int64),
              "price": np.array([0.9, 0.7, 0.5, 0.9])}
    captures = {1: [(t - 100, 0.4), (t - 50, 0.5), (t + 10, 0.6)], 2: [(t + 1, 0.7)], 3: [(t - 40, 0.9)]}
    totals = compare(scored, captures, [t])["totals"]
    assert (totals["pairs"], totals["seen_before"], totals["equal"]) == (3, 2, 2)
    only_first = compare(scored, captures, [t], [{0}])["totals"]
    assert (only_first["pairs"], only_first["seen_before"], only_first["equal"]) == (2, 1, 1)
