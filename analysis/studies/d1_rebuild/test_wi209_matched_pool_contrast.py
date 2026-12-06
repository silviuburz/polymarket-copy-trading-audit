from __future__ import annotations

import math
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from wi209_matched_pool_contrast import (  # noqa: E402
    exact_market_side_match,
    load_ledger,
    modeled_return,
    standardized_contrast,
)


def _row(pool: str, cid: str, side: str, mid: float, outcome: float, ts: int) -> dict:
    return {
        "leader_wallet": f"{pool}-{cid}",
        "conditionId": cid,
        "outcome_side": side,
        "follower_mid_price": mid,
        "outcome": outcome,
        "entry_ts": ts,
        "modeled_return_pct": modeled_return({"follower_mid_price": mid, "outcome": outcome}),
    }


def test_modeled_return_rejects_infeasible_premium_fill():
    assert modeled_return({"follower_mid_price": 0.995, "outcome": 1}) is None
    assert math.isclose(modeled_return({"follower_mid_price": 0.49, "outcome": 1}), 100.0)


def test_exact_match_uses_market_and_side():
    leaders = [
        _row("l", "a", "Yes", 0.49, 1, 1700000000),
        _row("l", "b", "No", 0.49, 0, 1700000000),
    ]
    randoms = [
        _row("r", "a", "Yes", 0.59, 1, 1700003600),
        _row("r", "b", "Yes", 0.49, 0, 1700003600),
    ]
    result = exact_market_side_match(leaders, randoms)
    assert result["n_pairs"] == 1
    assert result["paired_difference_leader_minus_random_pp"]["mean"] > 0


def test_exact_match_retains_duplicate_per_leader_events():
    leaders = [
        _row("l1", "a", "Yes", 0.49, 1, 1700000000),
        _row("l2", "a", "Yes", 0.59, 1, 1700003600),
    ]
    randoms = [
        _row("r", "a", "Yes", 0.69, 1, 1700007200),
    ]

    result = exact_market_side_match(leaders, randoms)

    assert result["n_pairs"] == 1
    assert result["leader_observations_on_common_support"] == 2
    assert result["random_observations_on_common_support"] == 1
    assert result["duplicate_rows_beyond_first"]["leader"] == 1
    assert result["paired_difference_leader_minus_random_pp"]["mean"] > 0


def test_standardization_uses_leader_stratum_weights():
    ts = 1704067200
    leaders = [
        _row("l1", "a", "Yes", 0.11, 1, ts),
        _row("l2", "b", "Yes", 0.11, 1, ts),
        _row("l3", "c", "Yes", 0.51, 0, ts),
    ]
    randoms = [
        _row("r1", "d", "Yes", 0.11, 0, ts),
        _row("r2", "e", "Yes", 0.51, 0, ts),
        _row("r3", "f", "Yes", 0.51, 0, ts),
    ]
    result = standardized_contrast(leaders, randoms)
    assert result["n_common_strata"] == 2
    assert math.isclose(sum(row["leader_weight"] for row in result["strata"]), 1.0)


def test_load_ledger_reads_gzip(tmp_path):
    import gzip
    import json

    path = tmp_path / "ledger.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as file:
        json.dump({"trades": [{"value": 1}]}, file)

    assert load_ledger(path) == {"trades": [{"value": 1}]}