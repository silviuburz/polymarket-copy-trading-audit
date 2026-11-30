from __future__ import annotations

import pytest

from analysis.studies.d1_rebuild.follow_cap_binding_audit import (
    canonical_trade_hash,
    compare_ledgers,
    make_ledger_oracle,
)


def trade(timestamp: int = 100) -> dict:
    return {
        "trade_ts": timestamp,
        "leader_wallet": "0xabc",
        "conditionId": "condition",
        "outcome_side": "Yes",
        "follower_mid_price": 0.4,
        "oracle_price_ts": timestamp + 3601,
        "price_source": "oracle_history",
    }


def test_ledger_oracle_matches_simulator_event() -> None:
    frozen = trade()
    oracle = make_ledger_oracle([frozen])
    event = {
        "trade_ts": 100,
        "wallet": "0xABC",
        "conditionId": "condition",
        "outcome_side": "Yes",
    }

    assert oracle(event, 3700) == {
        "p": 0.4,
        "t": 3701,
        "source": "oracle_history",
    }


def test_ledger_oracle_rejects_duplicate_event_identity() -> None:
    with pytest.raises(ValueError, match="not unique"):
        make_ledger_oracle([trade(), trade()])


def test_canonical_hash_ignores_mapping_order() -> None:
    left = [{"a": 1, "b": 2}]
    right = [{"b": 2, "a": 1}]
    assert canonical_trade_hash(left) == canonical_trade_hash(right)


def test_compare_ledgers_allows_only_derived_rounding_difference() -> None:
    frozen = trade() | {"follower_pnl": 17.5365, "follower_return_pct": 17.5365}
    reproduced = trade() | {"follower_pnl": 17.5364, "follower_return_pct": 17.5364}

    result = compare_ledgers([frozen], [reproduced])

    assert result["event_keys_identical_in_order"] is True
    assert result["rounding_only"] is True
    assert result["equivalent"] is True


def test_compare_ledgers_rejects_execution_field_difference() -> None:
    frozen = trade() | {"follower_mid_price": 0.4}
    reproduced = trade() | {"follower_mid_price": 0.41}
    assert compare_ledgers([frozen], [reproduced])["equivalent"] is False