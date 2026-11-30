from __future__ import annotations

import math
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from wi206_breakeven_parameter_audit import (  # noqa: E402
    boundary_factor,
    idealized_expected_return,
    interpolate_zero,
)


def test_boundary_factor_is_symmetric():
    assert math.isclose(boundary_factor(0.2, 0.01), boundary_factor(0.8, 0.01))


def test_idealized_breakeven_is_premium_over_selected_share_at_every_price():
    premium = 0.01
    selected_share = 0.25
    edge = premium / selected_share
    for price in (0.05, 0.2, 0.5, 0.8, 0.95):
        assert math.isclose(
            idealized_expected_return(price, premium, edge, selected_share),
            0.0,
            abs_tol=1e-12,
        )


def test_boundary_factor_changes_magnitude_not_sign():
    low = idealized_expected_return(0.05, 0.01, 0.06, 0.25)
    middle = idealized_expected_return(0.5, 0.01, 0.06, 0.25)
    assert low > 0
    assert middle > 0
    assert not math.isclose(low, middle)


def test_interpolate_zero_uses_adjacent_bracketing_points():
    crossing = interpolate_zero([(0.0, -2.0), (2.0, -1.0), (5.0, 2.0)])
    assert math.isclose(crossing, 3.0)


def test_interpolate_zero_returns_none_without_bracket():
    assert interpolate_zero([(0.0, -2.0), (2.0, -1.0)]) is None