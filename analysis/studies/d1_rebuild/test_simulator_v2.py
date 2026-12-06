"""
Unit tests for simulator_v2.

Focus on the invariants that matter for paper readiness:
  - No look-ahead in leader selection
  - Brier-filtered eligibility filter applied correctly
  - leader_metric switching produces different leader pools
  - Random-pool diagnostic emits when callable provided
  - Resolution-cursor advances correctly

Run from repo root:
    python -m pytest analysis/studies/d1_rebuild/test_simulator_v2.py -v

Or directly:
    python analysis/studies/d1_rebuild/test_simulator_v2.py
"""
import sys
from pathlib import Path

import pytest

# Allow importing simulator_v2 from sibling
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from simulator_v2 import (  # noqa: E402
    SimulatorV2,
    _condition_records,
    _condition_outcome,
    load_condition_resolution_map,
    make_execution_price_oracle,
    make_real_price_oracle,
    make_random_pool_median_brier,
)


def make_synthetic_traders(n_traders=10, n_markets_per=20, seed=42):
    """Tiny synthetic trader corpus for unit tests.

    Each trader buys at random prices in a series of markets, with outcomes
    independent of price. Resolution timestamps are distinct per market.
    """
    import random
    rng = random.Random(seed)
    traders = []
    for i in range(n_traders):
        wallet = f"0x{i:040x}"
        trades = []
        positions = []
        for j in range(n_markets_per):
            cid = f"0x{(i * 100 + j):064x}"
            asset = str(i * 100 + j)
            entry_price = rng.uniform(0.1, 0.9)
            entry_ts = 1700000000 + j * 86400 + i * 60  # spread per trader
            resolution_ts = entry_ts + 7 * 86400
            outcome = rng.random() < 0.5  # 50/50 independent of price
            trades.append({
                "side": "BUY",
                "asset": asset,
                "conditionId": cid,
                "outcome": "Yes",
                "outcomeIndex": 0,
                "price": entry_price,
                "size": 100,
                "timestamp": entry_ts,
                "transactionHash": f"0xtx_{i}_{j}",
            })
            positions.append({
                "conditionId": cid,
                "asset": asset,
                "outcome": "Yes",
                "outcomeIndex": 0,
                "timestamp": resolution_ts,
                "avgPrice": entry_price,
                "curPrice": 1.0 if outcome else 0.0,
                "totalBought": 100,
                "realizedPnl": 100 * (1.0 / entry_price - 1) if outcome else -100,
            })
        traders.append({
            "wallet": wallet,
            "username": f"trader_{i}",
            "trades": trades,
            "trades_count": len(trades),
            "closed_positions": positions,
            "closed_positions_count": len(positions),
            "open_positions": [],
            "open_positions_count": 0,
        })
    return traders


def test_synthetic_runs_without_error():
    """Sanity: simulator runs and produces a result on tiny synthetic data."""
    traders = make_synthetic_traders(n_traders=10, n_markets_per=15)
    sim = SimulatorV2(k=3, lookback_days=30, min_resolved=2, warmup_days=10)
    result = sim.run(traders, price_oracle=None)
    assert "params" in result
    assert "n_follow_trades" in result
    print(f"  OK: {result['n_follow_trades']} follow trades produced")


def test_repeated_run_does_not_accumulate_trades():
    """Each run must start with an empty follower ledger."""
    traders = make_synthetic_traders(n_traders=10, n_markets_per=15, seed=7)
    sim = SimulatorV2(k=3, lookback_days=60, min_resolved=2, warmup_days=5)

    first = sim.run(traders, price_oracle=None)
    second = sim.run(traders, price_oracle=None)

    assert first["n_follow_trades"] > 0, "fixture must produce follow trades"
    assert second["n_follow_trades"] == first["n_follow_trades"], (
        "SimulatorV2.run() retained follow trades from the previous run: "
        f"first={first['n_follow_trades']}, second={second['n_follow_trades']}"
    )
    assert second["trades"] == first["trades"]


def test_premium_above_maximum_payout_is_infeasible():
    """A premium must not be clamped down into an artificial profitable fill."""
    wallet = "0x" + "c" * 40
    trade_ts = 1700000000
    prior_positions = [
        {
            "conditionId": f"0x{index:064x}",
            "asset": str(index),
            "outcome": "Yes",
            "timestamp": trade_ts - (index + 1) * 86400,
            "avgPrice": 0.5,
            "curPrice": 1.0 if index % 2 else 0.0,
            "totalBought": 100,
            "realizedPnl": 100 if index % 2 else -100,
        }
        for index in range(1, 6)
    ]
    followed_position = {
        "conditionId": "0x" + "f" * 64,
        "asset": "999",
        "outcome": "Yes",
        "timestamp": trade_ts + 86400,
        "avgPrice": 0.995,
        "curPrice": 1.0,
        "totalBought": 100,
        "realizedPnl": 1,
    }
    traders = [{
        "wallet": wallet,
        "trades": [{
            "side": "BUY",
            "asset": "999",
            "conditionId": followed_position["conditionId"],
            "outcome": "Yes",
            "price": 0.995,
            "size": 100,
            "timestamp": trade_ts,
        }],
        "closed_positions": prior_positions + [followed_position],
    }]
    sim = SimulatorV2(
        k=1,
        lookback_days=365,
        min_resolved=5,
        warmup_days=0,
        bid_ask_premium=0.01,
    )
    result = sim.run(traders, price_oracle=None)
    assert result["n_follow_trades"] == 0


def test_synthetic_skill_ground_truth_is_reported():
    traders = make_synthetic_traders(n_traders=10, n_markets_per=15, seed=8)
    for index, trader in enumerate(traders):
        trader["_is_skilled"] = index < 5
    sim = SimulatorV2(k=3, lookback_days=60, min_resolved=2, warmup_days=5)
    result = sim.run(traders, price_oracle=None)
    assert result["n_follow_trades"] > 0
    assert result["n_with_skill_ground_truth"] == result["n_follow_trades"]
    assert 0 <= result["fraction_followed_were_skilled"] <= 1


def test_no_lookahead_in_leader_selection():
    """Verify leader scoreboard at time T only sees resolutions strictly before T.

    Construction: trader A has a perfect-Brier resolution AT exactly T (the
    leader trade time). Under strict-temporal-separation the simulator should
    NOT count that resolution toward A's trailing window when ranking leaders
    at T. So A should not be selected (or no leader should be selected if A is
    the only candidate above min_resolved).
    """
    # Single trader, single trade, single resolution exactly at the trade time
    wallet = "0x" + "a" * 40
    trade_ts = 1700000000
    traders = [{
        "wallet": wallet,
        "username": "edge",
        "trades": [{
            "side": "BUY",
            "asset": "1",
            "conditionId": "0x" + "1" * 64,
            "outcome": "Yes",
            "outcomeIndex": 0,
            "price": 0.5,
            "size": 100,
            "timestamp": trade_ts,
            "transactionHash": "0xtx",
        }],
        "trades_count": 1,
        "closed_positions": [
            # Resolution at exactly the trade time → must be excluded by strict-before-T
            {"conditionId": "0x" + "1" * 64, "asset": "1", "outcome": "Yes",
             "outcomeIndex": 0, "timestamp": trade_ts, "avgPrice": 0.5, "curPrice": 1.0,
             "totalBought": 100, "realizedPnl": 100},
        ],
        "closed_positions_count": 1,
        "open_positions": [],
        "open_positions_count": 0,
    }]
    sim = SimulatorV2(k=10, lookback_days=365, min_resolved=1, warmup_days=0)
    result = sim.run(traders, price_oracle=None)
    # The leader had only 1 resolution and it was AT trade_ts, so the leader
    # should have 0 prior resolutions → not selected → 0 follow trades.
    assert result["n_follow_trades"] == 0, (
        f"Expected 0 follow trades (strict-before-T should exclude resolution at trade_ts); "
        f"got {result['n_follow_trades']}"
    )
    print("  OK: resolution at exactly trade_ts correctly excluded from scoreboard")


def test_leader_metric_changes_pool():
    """Verify that the brier and pnl metrics select different leaders on data
    where they would diverge."""
    traders = make_synthetic_traders(n_traders=15, n_markets_per=20, seed=1)

    sim_brier = SimulatorV2(k=3, lookback_days=60, min_resolved=2,
                             warmup_days=5, leader_metric="brier")
    res_brier = sim_brier.run(traders, price_oracle=None)
    leaders_brier = {t["leader_wallet"] for t in res_brier.get("trades", [])}

    sim_pnl = SimulatorV2(k=3, lookback_days=60, min_resolved=2,
                           warmup_days=5, leader_metric="pnl")
    res_pnl = sim_pnl.run(traders, price_oracle=None)
    leaders_pnl = {t["leader_wallet"] for t in res_pnl.get("trades", [])}

    print(f"  brier leaders: {len(leaders_brier)}; pnl leaders: {len(leaders_pnl)}")
    # In a small synthetic universe, the metrics should pick at least
    # partially different leaders (the test doesn't require complete
    # disjointness, only that the two pools are not identical).
    if leaders_brier and leaders_pnl:
        assert leaders_brier != leaders_pnl, (
            "Brier and PnL metrics produced identical leader pools — unexpected on "
            "synthetic data with high price/outcome variance"
        )
        print("  OK: brier and pnl select different leader pools")


def test_brier_filtered_excludes_low_volume():
    """Verify that mean_brier_filtered excludes follows on low-volume markets.

    Construction: same as base synthetic, but with the volume threshold set
    high enough that no trades qualify. Result should have
    mean_brier_filtered == None and n_brier_filtered == 0.
    """
    traders = make_synthetic_traders(n_traders=10, n_markets_per=15, seed=1)
    # Set the volume filter higher than any market in the synthetic data
    sim = SimulatorV2(k=3, lookback_days=60, min_resolved=2, warmup_days=5,
                      filter_min_volume_usd=1e12)  # absurdly high
    result = sim.run(traders, price_oracle=None)
    # If we have any follow trades but the volume filter is impossibly high,
    # n_brier_filtered should be 0.
    if result["n_follow_trades"] > 0:
        assert result["n_brier_filtered"] == 0
        assert result["mean_brier_filtered"] is None
        print(f"  OK: high volume filter excluded all {result['n_follow_trades']} follows")


def test_random_pool_diagnostic_emits():
    """When a random_pool_median_brier callable is provided, the result
    should populate fraction_above_random_pool_median_brier."""
    traders = make_synthetic_traders(n_traders=10, n_markets_per=15, seed=1)
    rp_traders = make_synthetic_traders(n_traders=10, n_markets_per=15, seed=2)
    rp_median = make_random_pool_median_brier(
        rp_traders, lookback_days=60, min_resolved=2,
    )
    sim = SimulatorV2(k=3, lookback_days=60, min_resolved=2, warmup_days=5)
    result = sim.run(traders, price_oracle=None, random_pool_median_brier=rp_median)
    if result["n_follow_trades"] > 0:
        assert result["fraction_above_random_pool_median_brier"] is not None, (
            "Expected fraction_above_random_pool_median_brier to be populated"
        )
        assert 0 <= result["fraction_above_random_pool_median_brier"] <= 1
        print(
            f"  OK: fraction_above_random_pool_median = "
            f"{result['fraction_above_random_pool_median_brier']:.3f}"
        )


def test_max_follow_per_market_caps():
    """Verify the legacy global market-side cap prevents double-following."""
    # Two leaders both BUY in the same (market, outcome) — only the first
    # qualifying leader should produce a follow record.
    wallet_a = "0x" + "a" * 40
    wallet_b = "0x" + "b" * 40
    cid = "0x" + "1" * 64
    asset = "1"
    base_ts = 1700000000

    def mk_trader(wallet, entry_ts, n_priors=10):
        # n_priors resolved positions BEFORE entry_ts to clear min_resolved
        positions = []
        for i in range(n_priors):
            positions.append({
                "conditionId": f"0x{(i + 1):064x}",
                "asset": str(i + 1),
                "outcome": "Yes",
                "outcomeIndex": 0,
                "timestamp": base_ts - (i + 2) * 86400,
                "avgPrice": 0.5,
                "curPrice": 1.0 if i % 2 == 0 else 0.0,
                "totalBought": 100,
                "realizedPnl": 100 if i % 2 == 0 else -100,
            })
        positions.append({
            # The followed-market resolution
            "conditionId": cid, "asset": asset, "outcome": "Yes",
            "outcomeIndex": 0, "timestamp": entry_ts + 86400, "avgPrice": 0.5,
            "curPrice": 1.0, "totalBought": 100, "realizedPnl": 100,
        })
        return {
            "wallet": wallet,
            "trades": [{
                "side": "BUY", "asset": asset, "conditionId": cid,
                "outcome": "Yes", "outcomeIndex": 0,
                "price": 0.5, "size": 100, "timestamp": entry_ts,
                "transactionHash": f"0xtx_{wallet[2:8]}",
            }],
            "trades_count": 1,
            "closed_positions": positions,
            "closed_positions_count": len(positions),
            "open_positions": [],
            "open_positions_count": 0,
        }

    traders = [
        mk_trader(wallet_a, base_ts),
        mk_trader(wallet_b, base_ts + 60),  # 1 minute later
    ]
    sim = SimulatorV2(k=10, lookback_days=365, min_resolved=5, warmup_days=0,
                      max_follow_per_market=1)
    result = sim.run(traders, price_oracle=None)
    # Only one follow per (cid, outcome) regardless of how many leaders enter
    follows_in_market = [
        t for t in result.get("trades", [])
        if t["conditionId"] == cid and t["outcome_side"] == "Yes"
    ]
    assert len(follows_in_market) <= 1, (
        f"max_follow_per_market=1 violated: {len(follows_in_market)} follows in same (cid, outcome)"
    )
    assert (
        result["resolution_diagnostics"]["follow_events_suppressed_by_follow_cap"]
        == 1
    )
    print(f"  OK: max_follow_per_market enforced ({len(follows_in_market)} follow on same market)")


def test_follow_cap_can_be_scoped_per_leader():
    """The intended per-leader policy must not suppress a second leader."""
    wallet_a = "0x" + "a" * 40
    wallet_b = "0x" + "b" * 40
    cid = "0x" + "1" * 64
    asset = "1"
    base_ts = 1700000000

    def make_trader(wallet, entry_ts):
        priors = [
            {
                "conditionId": f"0x{index + 2:064x}",
                "asset": str(index + 2),
                "outcome": "Yes",
                "timestamp": base_ts - (index + 2) * 86400,
                "avgPrice": 0.5,
                "curPrice": 1.0 if index % 2 == 0 else 0.0,
                "totalBought": 100,
                "realizedPnl": 100 if index % 2 == 0 else -100,
            }
            for index in range(5)
        ]
        followed = {
            "conditionId": cid,
            "asset": asset,
            "outcome": "Yes",
            "timestamp": entry_ts + 86400,
            "avgPrice": 0.5,
            "curPrice": 1.0,
            "totalBought": 100,
            "realizedPnl": 100,
        }
        return {
            "wallet": wallet,
            "trades": [{
                "side": "BUY",
                "asset": asset,
                "conditionId": cid,
                "outcome": "Yes",
                "price": 0.5,
                "size": 100,
                "timestamp": entry_ts,
            }],
            "closed_positions": priors + [followed],
        }

    traders = [
        make_trader(wallet_a, base_ts),
        make_trader(wallet_b, base_ts + 60),
    ]
    simulator = SimulatorV2(
        k=10,
        lookback_days=365,
        min_resolved=5,
        warmup_days=0,
        max_follow_per_market=1,
        follow_cap_scope="leader_market_side",
    )
    result = simulator.run(traders, price_oracle=None)

    assert result["n_follow_trades"] == 2
    assert {trade["leader_wallet"] for trade in result["trades"]} == {
        wallet_a,
        wallet_b,
    }
    assert result["params"]["follow_cap_scope"] == "leader_market_side"


def make_condition_clock_fixture(trade_ts=1700000000):
    """Two wallets with contradictory timestamps for one shared prior market."""
    prior_cid = "0x" + "2" * 64
    target_cid = "0x" + "3" * 64
    traders = []
    for index, wallet_char in enumerate(("a", "b")):
        wallet = "0x" + wallet_char * 40
        traders.append({
            "wallet": wallet,
            "trades": [{
                "side": "BUY",
                "asset": str(100 + index),
                "conditionId": target_cid,
                "outcome": "Yes",
                "outcomeIndex": 0,
                "price": 0.5,
                "size": 100,
                "timestamp": trade_ts + index * 60,
            }],
            "closed_positions": [{
                "conditionId": prior_cid,
                "asset": "99",
                "outcome": "Yes",
                "outcomeIndex": 0,
                "timestamp": trade_ts - 3600 if index == 0 else trade_ts + 3600,
                "avgPrice": 0.5,
                "curPrice": 1.0,
                "totalBought": 100,
                "realizedPnl": 100,
            }],
        })
    return traders, prior_cid, target_cid


def make_condition_map(prior_cid, target_cid, prior_resolution_ts):
    return {
        "schema_version": 1,
        "conditions": {
            prior_cid: {
                "resolution_ts": prior_resolution_ts,
                "clock_source": "gamma_closed_time",
                "outcomes": {"Yes": 1.0, "No": 0.0},
            },
            target_cid: {
                "resolution_ts": prior_resolution_ts + 86400,
                "clock_source": "gamma_closed_time",
                "outcomes": {"Yes": 1.0, "No": 0.0},
            },
        },
    }


def test_schema_condition_map_reuses_normalized_records_without_copying():
    condition_map = make_condition_map("prior", "target", 100)
    condition_map["schema_version"] = 2

    assert _condition_records(condition_map) is condition_map["conditions"]


def test_condition_outcome_accepts_punctuation_normalized_unique_label():
    record = {
        "outcomes": {
            "St. John's Red Storm": 1.0,
            "Seton Hall Pirates": 0.0,
        }
    }

    assert _condition_outcome(record, "St. Johns Red Storm") == 1.0


@pytest.mark.parametrize("index", [-1, 2, 0.5, "invalid"])
def test_condition_outcome_rejects_invalid_index_even_with_valid_label(index):
    record = {
        "outcomes": {"No": 1.0, "Yes": 0.0},
        "outcomes_by_index": [1.0, 0.0],
    }
    assert _condition_outcome(record, "No", index) is None


def test_condition_outcome_rejects_label_index_conflict():
    record = {
        "outcomes": {"No": 1.0, "Yes": 0.0},
        "outcomes_by_index": [1.0, 0.0],
    }
    assert _condition_outcome(record, "Yes", 0) is None
    assert _condition_outcome(record, "No", 0) == 1.0
    assert _condition_outcome(record, "unmapped label", 1) == 0.0


def test_condition_map_loader_streams_requested_subset(tmp_path):
    import gzip
    import json

    condition_map = make_condition_map("prior", "target", 100)
    condition_map["schema_version"] = 2
    path = tmp_path / "condition-map.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as file:
        json.dump(condition_map, file)

    loaded = load_condition_resolution_map(str(path), {"TARGET", "missing"})

    assert loaded["schema_version"] == 2
    assert loaded["subset_requested_conditions"] == 2
    assert loaded["subset_found_conditions"] == 1
    assert set(loaded["conditions"]) == {"target"}


def test_condition_map_uses_one_common_strict_before_clock():
    trade_ts = 1700000000
    traders, prior_cid, target_cid = make_condition_clock_fixture(trade_ts)
    simulator = SimulatorV2(
        k=2,
        lookback_days=365,
        min_resolved=1,
        warmup_days=0,
        bid_ask_premium=0,
        follow_cap_scope="leader_market_side",
        resolution_mode="condition_map",
    )

    unresolved_at_decision = simulator.run(
        traders,
        condition_resolution_map=make_condition_map(
            prior_cid,
            target_cid,
            prior_resolution_ts=trade_ts + 1,
        ),
    )
    assert unresolved_at_decision["n_follow_trades"] == 0

    resolved_before_decision = simulator.run(
        traders,
        condition_resolution_map=make_condition_map(
            prior_cid,
            target_cid,
            prior_resolution_ts=trade_ts - 1,
        ),
    )
    assert resolved_before_decision["n_follow_trades"] == 2
    assert {trade["outcome"] for trade in resolved_before_decision["trades"]} == {1.0}
    assert {
        trade["resolution_clock_source"]
        for trade in resolved_before_decision["trades"]
    } == {"gamma_closed_time"}


def test_equal_leader_scores_use_wallet_address_tie_breaker():
    trade_ts = 1700000000
    target = "target"
    conditions = {
        target: {
            "resolution_ts": trade_ts + 86400,
            "clock_source": "polygon_condition_resolution",
            "outcomes": {"Yes": 1.0, "No": 0.0},
        }
    }
    traders = []
    for wallet_index, prior_offset in ((2, 1), (1, 2)):
        wallet = f"0x{wallet_index:040x}"
        prior = f"prior-{wallet_index}"
        conditions[prior] = {
            "resolution_ts": trade_ts - prior_offset,
            "clock_source": "polygon_condition_resolution",
            "outcomes": {"Yes": 1.0, "No": 0.0},
        }
        traders.append({
            "wallet": wallet,
            "trades": [{
                "side": "BUY",
                "asset": f"asset-{wallet_index}",
                "conditionId": target,
                "outcome": "Yes",
                "price": 0.5,
                "size": 100,
                "timestamp": trade_ts + wallet_index,
            }],
            "closed_positions": [{
                "conditionId": prior,
                "outcome": "Yes",
                "avgPrice": 0.5,
                "totalBought": 100,
                "realizedPnl": 50,
            }],
        })
    simulator = SimulatorV2(
        k=1,
        lookback_days=90,
        min_resolved=1,
        warmup_days=0,
        delta_seconds=0,
        bid_ask_premium=0,
        follow_cap_scope="leader_market_side",
        resolution_mode="condition_map",
    )

    result = simulator.run(
        traders,
        price_oracle=lambda event, entry_ts: {
            "p": 0.5,
            "t": entry_ts,
            "source": "oracle_history",
        },
        condition_resolution_map={"schema_version": 2, "conditions": conditions},
    )

    assert result["n_follow_trades"] == 1
    assert result["trades"][0]["leader_wallet"] == f"0x{1:040x}"


def test_condition_map_outcome_does_not_require_leader_closed_position():
    trade_ts = 1700000000
    traders, prior_cid, target_cid = make_condition_clock_fixture(trade_ts)
    assert all(
        position["conditionId"] != target_cid
        for trader in traders
        for position in trader["closed_positions"]
    )
    simulator = SimulatorV2(
        k=2,
        lookback_days=365,
        min_resolved=1,
        warmup_days=0,
        bid_ask_premium=0,
        follow_cap_scope="leader_market_side",
        resolution_mode="condition_map",
    )
    result = simulator.run(
        traders,
        condition_resolution_map=make_condition_map(
            prior_cid,
            target_cid,
            prior_resolution_ts=trade_ts - 1,
        ),
    )
    assert result["n_follow_trades"] == 2
    assert result["resolution_diagnostics"]["usable_condition_records"] == 2


def test_condition_map_missing_clock_is_excluded_and_counted():
    trade_ts = 1700000000
    traders, prior_cid, target_cid = make_condition_clock_fixture(trade_ts)
    condition_map = make_condition_map(prior_cid, target_cid, trade_ts - 1)
    del condition_map["conditions"][prior_cid]["resolution_ts"]
    simulator = SimulatorV2(
        k=2,
        lookback_days=365,
        min_resolved=1,
        warmup_days=0,
        resolution_mode="condition_map",
    )
    result = simulator.run(traders, condition_resolution_map=condition_map)
    assert result["n_follow_trades"] == 0
    assert result["resolution_diagnostics"]["positions_missing_resolution_clock"] == 2


def test_condition_map_honors_explicit_unusable_flag():
    trade_ts = 1700000000
    traders, prior_cid, target_cid = make_condition_clock_fixture(trade_ts)
    condition_map = make_condition_map(prior_cid, target_cid, trade_ts - 1)
    condition_map["conditions"][prior_cid]["usable_for_simulation"] = False
    simulator = SimulatorV2(
        k=2,
        lookback_days=365,
        min_resolved=1,
        warmup_days=0,
        resolution_mode="condition_map",
    )
    result = simulator.run(traders, condition_resolution_map=condition_map)
    assert result["n_follow_trades"] == 0
    assert result["resolution_diagnostics"]["positions_missing_resolution_clock"] == 2


def test_condition_map_mode_requires_a_map():
    traders, _, _ = make_condition_clock_fixture()
    simulator = SimulatorV2(resolution_mode="condition_map")
    try:
        simulator.run(traders)
    except ValueError as error:
        assert "condition_resolution_map" in str(error)
    else:
        raise AssertionError("condition_map mode accepted a missing map")


def test_condition_map_oracle_fallback_is_wallet_independent():
    condition_id = "0x" + "4" * 64
    resolution_ts = 1700000100

    class EmptyPriceClient:
        def get_price_at(self, asset, entry_ts, condition_id=None):
            return None

    oracle = make_real_price_oracle(
        EmptyPriceClient(),
        condition_resolution_map={
            "conditions": {
                condition_id: {
                    "resolution_ts": resolution_ts,
                    "clock_source": "gamma_closed_time",
                    "outcomes": {"Yes": 1.0, "No": 0.0},
                },
            },
        },
        resolution_mode="condition_map",
    )
    event = {
        "asset": "123",
        "conditionId": condition_id,
        "outcome_side": "No",
        "wallet": "0x" + "f" * 40,
    }
    assert oracle(event, resolution_ts - 1) is None
    assert oracle(event, resolution_ts) is None


def test_execution_price_oracle_preserves_source_and_timestamp():
    class PriceClient:
        def get_price_at(self, asset, entry_ts, condition_id=None):
            assert asset == "target-token"
            assert condition_id == "condition-a"
            assert entry_ts == 100
            return {"p": 0.4, "t": 101, "source": "trades"}

    oracle = make_execution_price_oracle(PriceClient())

    assert oracle(
        {"asset": "target-token", "conditionId": "condition-a"},
        100,
    ) == {
        "p": 0.4,
        "t": 101,
        "source": "oracle_trades_fallback",
    }


def test_condition_map_rejects_entry_at_or_after_resolution():
    trade_ts = 1700000000
    traders, prior_cid, target_cid = make_condition_clock_fixture(trade_ts)
    condition_map = make_condition_map(prior_cid, target_cid, trade_ts - 1)
    condition_map["conditions"][target_cid]["resolution_ts"] = trade_ts + 3600
    simulator = SimulatorV2(
        k=2,
        lookback_days=365,
        min_resolved=1,
        warmup_days=0,
        delta_seconds=3600,
        bid_ask_premium=0,
        follow_cap_scope="leader_market_side",
        resolution_mode="condition_map",
    )

    result = simulator.run(traders, condition_resolution_map=condition_map)

    assert result["n_follow_trades"] == 0
    assert result["resolution_diagnostics"]["follow_events_entry_not_before_resolution"] == 2


def test_condition_map_rejects_price_observed_at_resolution():
    trade_ts = 1700000000
    traders, prior_cid, target_cid = make_condition_clock_fixture(trade_ts)
    condition_map = make_condition_map(prior_cid, target_cid, trade_ts - 1)
    resolution_ts = trade_ts + 7200
    condition_map["conditions"][target_cid]["resolution_ts"] = resolution_ts
    simulator = SimulatorV2(
        k=2,
        lookback_days=365,
        min_resolved=1,
        warmup_days=0,
        delta_seconds=3600,
        bid_ask_premium=0,
        follow_cap_scope="leader_market_side",
        resolution_mode="condition_map",
    )

    def post_resolution_oracle(event, entry_ts):
        return {"p": 0.5, "t": resolution_ts, "source": "oracle_history"}

    result = simulator.run(
        traders,
        price_oracle=post_resolution_oracle,
        condition_resolution_map=condition_map,
    )

    assert result["n_follow_trades"] == 0
    assert result["resolution_diagnostics"]["follow_events_price_not_before_resolution"] == 2


def test_condition_map_rejects_price_without_observation_timestamp():
    trade_ts = 1700000000
    traders, prior_cid, target_cid = make_condition_clock_fixture(trade_ts)
    condition_map = make_condition_map(prior_cid, target_cid, trade_ts - 1)
    condition_map["conditions"][target_cid]["resolution_ts"] = trade_ts + 7200
    simulator = SimulatorV2(
        k=2,
        lookback_days=365,
        min_resolved=1,
        warmup_days=0,
        delta_seconds=3600,
        bid_ask_premium=0,
        follow_cap_scope="leader_market_side",
        resolution_mode="condition_map",
    )

    result = simulator.run(
        traders,
        price_oracle=lambda event, entry_ts: {"p": 0.5, "source": "oracle"},
        condition_resolution_map=condition_map,
    )

    assert result["n_follow_trades"] == 0
    assert result["resolution_diagnostics"]["follow_events_price_timestamp_missing"] == 2


def test_condition_map_rejects_price_observed_before_entry():
    trade_ts = 1700000000
    traders, prior_cid, target_cid = make_condition_clock_fixture(trade_ts)
    condition_map = make_condition_map(prior_cid, target_cid, trade_ts - 1)
    condition_map["conditions"][target_cid]["resolution_ts"] = trade_ts + 7200
    simulator = SimulatorV2(
        k=2,
        lookback_days=365,
        min_resolved=1,
        warmup_days=0,
        delta_seconds=3600,
        bid_ask_premium=0,
        follow_cap_scope="leader_market_side",
        resolution_mode="condition_map",
    )

    result = simulator.run(
        traders,
        price_oracle=lambda event, entry_ts: {
            "p": 0.5,
            "t": entry_ts - 1,
            "source": "oracle_history",
        },
        condition_resolution_map=condition_map,
    )

    assert result["n_follow_trades"] == 0
    assert result["resolution_diagnostics"]["follow_events_price_before_entry"] == 2


def test_condition_map_random_pool_uses_common_clock():
    trade_ts = 1700000000
    traders, prior_cid, target_cid = make_condition_clock_fixture(trade_ts)
    median = make_random_pool_median_brier(
        traders,
        lookback_days=365,
        min_resolved=1,
        condition_resolution_map=make_condition_map(
            prior_cid,
            target_cid,
            prior_resolution_ts=trade_ts - 1,
        ),
        resolution_mode="condition_map",
    )
    assert median(trade_ts) == 0.25


if __name__ == "__main__":
    tests = [
        test_synthetic_runs_without_error,
        test_repeated_run_does_not_accumulate_trades,
        test_premium_above_maximum_payout_is_infeasible,
        test_synthetic_skill_ground_truth_is_reported,
        test_no_lookahead_in_leader_selection,
        test_leader_metric_changes_pool,
        test_brier_filtered_excludes_low_volume,
        test_random_pool_diagnostic_emits,
        test_max_follow_per_market_caps,
        test_follow_cap_can_be_scoped_per_leader,
        test_condition_map_uses_one_common_strict_before_clock,
        test_condition_map_outcome_does_not_require_leader_closed_position,
        test_condition_map_missing_clock_is_excluded_and_counted,
        test_condition_map_honors_explicit_unusable_flag,
        test_condition_map_mode_requires_a_map,
        test_condition_map_oracle_fallback_is_wallet_independent,
        test_condition_map_rejects_entry_at_or_after_resolution,
        test_condition_map_rejects_price_observed_at_resolution,
        test_condition_map_rejects_price_without_observation_timestamp,
        test_condition_map_rejects_price_observed_before_entry,
        test_condition_map_random_pool_uses_common_clock,
    ]
    failed = []
    # Suppress simulator INFO logs during tests
    import logging
    logging.basicConfig(level=logging.WARNING)
    for t in tests:
        print(f"\n[{t.__name__}]")
        try:
            t()
        except AssertionError as e:
            print(f"  FAIL: {e}")
            failed.append((t.__name__, str(e)))
        except Exception as e:
            print(f"  ERROR: {type(e).__name__}: {e}")
            failed.append((t.__name__, f"{type(e).__name__}: {e}"))

    print()
    print("=" * 60)
    if failed:
        print(f"FAILED: {len(failed)} of {len(tests)} tests")
        for name, msg in failed:
            print(f"  {name}: {msg}")
        sys.exit(1)
    else:
        print(f"PASSED: all {len(tests)} tests")
