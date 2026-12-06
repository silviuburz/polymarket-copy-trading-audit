from __future__ import annotations

import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from wi207_breakeven_prevalence_grid import (  # noqa: E402
    build_fixture,
    make_simulator,
    nested_skilled_indices,
    validate_resume_params,
)
import pytest


def test_skilled_sets_are_nested_by_prevalence():
    low = nested_skilled_indices(100, 0.1, seed=42)
    middle = nested_skilled_indices(100, 0.3, seed=42)
    high = nested_skilled_indices(100, 1.0, seed=42)
    assert len(low) == 10
    assert len(middle) == 30
    assert low < middle < high


def test_common_random_fixture_keeps_market_assignments_across_edge_values():
    low_edge = build_fixture(7, 0.3, 0.01, 10, 30, 10)
    high_edge = build_fixture(7, 0.3, 0.05, 10, 30, 10)
    for low_trader, high_trader in zip(low_edge, high_edge):
        assert low_trader["wallet"] == high_trader["wallet"]
        assert low_trader["_is_skilled"] == high_trader["_is_skilled"]
        assert [position["conditionId"] for position in low_trader["closed_positions"]] == [
            position["conditionId"] for position in high_trader["closed_positions"]
        ]
        assert [trade["timestamp"] for trade in low_trader["trades"]] == [
            trade["timestamp"] for trade in high_trader["trades"]
        ]


def test_fixture_uses_prehistory_without_candidate_blackout():
    traders = build_fixture(11, 0.3, 0.03, 20, 300, 200)
    candidate_start = traders[0]["_candidate_start_ts"]

    assert all(
        int(trade["timestamp"]) >= candidate_start
        for trader in traders
        for trade in trader["trades"]
    )
    assert any(
        int(position["timestamp"]) < candidate_start
        for trader in traders
        for position in trader["closed_positions"]
    )
    assert make_simulator()._params()["warmup_days"] == 0


def test_prehistory_enables_first_ninety_day_follows():
    traders = build_fixture(13, 0.3, 0.03, 20, 300, 200)
    candidate_start = traders[0]["_candidate_start_ts"]

    result = make_simulator().run(traders, price_oracle=None)

    assert result["n_follow_trades"] > 0
    assert min(row["trade_ts"] for row in result["trades"]) < (
        candidate_start + 90 * 86400
    )


def test_resume_rejects_mixed_experiment_parameters():
    validate_resume_params({"seeds": [1], "n_traders": 200}, {"seeds": [1], "n_traders": 200})
    with pytest.raises(RuntimeError, match="parameters do not match"):
        validate_resume_params(
            {"seeds": [1], "n_traders": 200},
            {"seeds": [1, 2], "n_traders": 200},
        )