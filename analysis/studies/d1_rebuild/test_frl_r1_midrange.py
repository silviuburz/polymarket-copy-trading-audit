import numpy as np
import pytest

pytest.importorskip("scipy")
from analysis.studies.d1_rebuild.frl_r1_midrange import METRIC, MidrangeContext  # noqa: E402
from analysis.studies.d1_rebuild.methods_expansion_simulator import DAY  # noqa: E402


def context(rows: list[tuple[int, float]], prices: list[float]) -> MidrangeContext:
    ctx = object.__new__(MidrangeContext)
    ctx.days = [100]
    ctx.times = np.array([100 * DAY], dtype=np.int64)
    ctx.wallets = {1: "0xa"}
    ctx.score_columns = {1: np.array([[ts, brier, 0, 0, np.nan, np.nan] for ts, brier in rows], dtype=float)}
    ctx.average_prices = {1: np.array(prices, dtype=float)}
    ctx.buy_times = {1: np.array([], dtype=np.int64)}
    return ctx


def test_midrange_score_keeps_only_positions_priced_in_the_band_before_the_ranking_time():
    day = 100 * DAY
    rows = [(day - 91 * DAY, 0.09), (day - 40, 0.5), (day - 30, 0.0001), (day - 20, 0.36), (day - 10, 0.04), (day, 0.25)]
    prices = [0.30, np.nan, 0.99, 0.60, 0.20, 0.50]
    (score, wallet, unit, count, _, _), = context(rows, prices)._features(METRIC, 90)[0]
    assert (wallet, unit, count) == ("0xa", 1, 2)
    assert score == pytest.approx((0.04 + 0.36) / 2)


def test_midrange_band_edges_are_inclusive_and_other_metrics_use_the_base_rule():
    ctx = context([(100 * DAY - 3, 0.01), (100 * DAY - 2, 0.0225), (100 * DAY - 1, 0.7225)], [0.90, 0.85, 0.15])
    assert ctx._features(METRIC, 90)[0][0][3] == 2
    assert ctx._features("brier", 90)[0][0][3] == 3
