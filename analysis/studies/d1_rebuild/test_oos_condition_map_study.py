from __future__ import annotations

import pytest

from analysis.studies.d1_rebuild.oos_condition_map_study import (
    make_oos_simulator,
    require_complete_pool,
    select_artifact_rows,
    sha256_file,
    summarize_cells,
)


def _trade(
    return_pct: float,
    source: str = "oracle_history",
    fill: float = 0.5,
    mid: float = 0.49,
    volume: float = 20000,
    wallet: str = "wallet-a",
    condition: str = "condition-a",
) -> dict:
    return {
        "follower_return_pct": return_pct,
        "follower_fill_price": fill,
        "follower_mid_price": mid,
        "price_source": source,
        "cumvol_at_T_shares": volume,
        "leader_wallet": wallet,
        "conditionId": condition,
    }


def test_oos_cells_use_fixed_nested_definitions():
    trades = [
        _trade(10),
        _trade(-20, source="oracle_trades_fallback"),
        _trade(30, fill=0.98, mid=0.97),
        _trade(-40, volume=100),
    ]

    cells = summarize_cells(trades)

    assert cells["raw"]["n"] == 4
    assert cells["A_oracle_history"]["n"] == 3
    assert cells["AB_asymmetric_fill_le_0_97"]["n"] == 2
    assert cells["ABC_sample_buy_flow_ge_10000"]["n"] == 1
    assert cells["ABC_sample_buy_flow_ge_10000"]["mean_pct"] == 10.0
    assert cells["A_symmetric_mid_0.03_0.97"]["n"] == 3
    assert cells["A_symmetric_mid_0.05_0.95"]["n"] == 2


def test_oos_input_selection_is_fail_closed_by_default():
    summary = {
        "n_pool_wallets": 4,
        "wallets": [
            {"wallet": "a", "artifact": "a.json.gz", "complete": True},
            {"wallet": "b", "artifact": "b.json.gz", "complete": False},
            {"wallet": "c", "error": "timeout"},
        ]
    }

    selected, diagnostics = select_artifact_rows(summary)
    sensitivity, _ = select_artifact_rows(summary, include_incomplete=True)

    assert [row["wallet"] for row in selected] == ["a"]
    assert [row["wallet"] for row in sensitivity] == ["a", "b"]
    assert diagnostics["incomplete_artifacts"] == 1
    assert diagnostics["failed_wallets"] == 1
    assert diagnostics["missing_wallet_rows"] == 1
    with pytest.raises(RuntimeError, match="missing=1 incomplete=1 failed=1"):
        require_complete_pool(
            diagnostics,
            allow_incomplete_pool=False,
            subset_requested=False,
        )
    require_complete_pool(
        diagnostics,
        allow_incomplete_pool=True,
        subset_requested=False,
    )


def test_oos_simulator_uses_pre_window_scores_on_first_candidate_day():
    trade_ts = 1779494400
    target = "target"
    conditions = {
        target: {
            "resolution_ts": trade_ts + 86400,
            "clock_source": "polygon_condition_resolution",
            "outcomes": {"Yes": 1.0, "No": 0.0},
        }
    }
    traders = []
    for wallet_index in range(2):
        wallet = f"0x{wallet_index:040x}"
        positions = []
        for prior_index in range(10):
            condition_id = f"prior-{wallet_index}-{prior_index}"
            conditions[condition_id] = {
                "resolution_ts": trade_ts - 86400 + prior_index,
                "clock_source": "polygon_condition_resolution",
                "outcomes": {"Yes": 1.0, "No": 0.0},
            }
            positions.append({
                "conditionId": condition_id,
                "outcome": "Yes",
                "outcomeIndex": 0,
                "avgPrice": 0.5,
                "totalBought": 100,
                "realizedPnl": 50,
            })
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
            "closed_positions": positions,
        })

    simulator = make_oos_simulator()
    condition_map = {"schema_version": 2, "conditions": conditions}
    result = simulator.run(
        traders,
        price_oracle=lambda event, entry_ts: {
            "p": 0.5,
            "t": entry_ts,
            "source": "oracle_history",
        },
        condition_resolution_map=condition_map,
    )

    assert simulator._params()["warmup_days"] == 0
    assert result["n_follow_trades"] == 2


def test_oos_artifact_hash_is_reproducible(tmp_path):
    path = tmp_path / "artifact.json"
    path.write_bytes(b"corrected-oos")

    assert sha256_file(path) == (
        "75f689a2f0b23d6eb4504ad78fcc83d6784e74516af02665957b77c57cb92317"
    )