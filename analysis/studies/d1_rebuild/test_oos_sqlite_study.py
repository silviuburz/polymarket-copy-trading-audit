from __future__ import annotations

import json

import pytest

from analysis.studies.d1_rebuild.oos_sqlite_study import (
    open_event_db,
    run_disk_simulator,
)
from analysis.studies.d1_rebuild.simulator_v2 import SimulatorV2


def test_disk_simulator_uses_pre_window_scores_and_deterministic_ties(tmp_path):
    event_db = tmp_path / "events.sqlite"
    connection = open_event_db(event_db)
    try:
        for key, value in {
            "start_ts": "1000",
            "end_ts": "2000",
            "score_since_ts": "0",
            "source_summary": str(tmp_path / "summary.json"),
        }.items():
            connection.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?)",
                (key, value),
            )
        (tmp_path / "summary.json").write_text("{}", encoding="utf-8")
        wallet_ids = {}
        for wallet_index in range(11, 0, -1):
            wallet = f"0x{wallet_index:040x}"
            cursor = connection.execute(
                """
                INSERT INTO source_wallets(
                    wallet, artifact, complete, n_trades, n_closed_positions,
                    positions_seen, positions_usable,
                    positions_missing_condition, positions_missing_clock,
                    positions_missing_outcome
                ) VALUES (?, '', 1, 1, 10, 10, 10, 0, 0, 0)
                """,
                (wallet,),
            )
            wallet_ids[wallet_index] = cursor.lastrowid
            for prior_index in range(10):
                connection.execute(
                    """
                    INSERT INTO resolution_events(
                        wallet_id, resolution_ts, brier, won,
                        return_per_dollar
                    ) VALUES (?, ?, 0.25, 1.0, 0.5)
                    """,
                    (cursor.lastrowid, 900 + prior_index),
                )
            connection.execute(
                """
                INSERT INTO trade_events(
                    wallet_id, ts, asset, condition_id, outcome_side,
                    leader_price, leader_size, resolution_status,
                    resolution_ts, outcome, clock_source
                ) VALUES (?, ?, ?, 'target', 'Yes', 0.5, 100, 3, 10000, 1.0,
                          'polygon_condition_resolution')
                """,
                (cursor.lastrowid, 1000 + wallet_index, f"asset-{wallet_index}"),
            )
        connection.execute(
            """
            INSERT INTO trade_events(
                wallet_id, ts, asset, condition_id, outcome_side, side,
                leader_price, leader_size, resolution_status,
                resolution_ts, outcome, clock_source
            ) VALUES (?, 1001, 'sell-asset', 'sell-only', 'Yes', 'SELL',
                      0.5, 100, 3, 10000, 1.0,
                      'polygon_condition_resolution')
            """,
            (wallet_ids[1],),
        )
        connection.execute(
            """
            INSERT INTO trade_events(
                wallet_id, ts, asset, condition_id, outcome_side,
                leader_price, leader_size, resolution_status,
                resolution_ts, outcome, clock_source
            ) VALUES (?, 1500, 'asset-1', 'target', 'Yes',
                      0.5, 100, 3, 10000, 1.0,
                      'polygon_condition_resolution')
            """,
            (wallet_ids[1],),
        )
        connection.commit()
    finally:
        connection.close()

    summary = run_disk_simulator(
        event_db,
        tmp_path / "out",
        price_oracle=lambda event, entry_ts: {
            "p": 0.5,
            "t": entry_ts,
            "source": "oracle_history",
        },
        prefetch=False,
    )

    assert summary["cells"]["raw"]["n"] == 10
    with __import__("gzip").open(summary["ledger"], "rt", encoding="utf-8") as file:
        ledger = json.load(file)
    followed_wallets = {trade["leader_wallet"] for trade in ledger["trades"]}
    assert f"0x{11:040x}" not in followed_wallets
    assert followed_wallets == {f"0x{index:040x}" for index in range(1, 11)}
    assert {trade["conditionId"] for trade in ledger["trades"]}.isdisjoint(
        {"sell-only"}
    )
    assert ledger["trades"][0]["entry_ts"] == 4601
    assert summary["input_diagnostics"][
        "follow_events_suppressed_by_same_day_follow_cap"
    ] == 1
    assert summary["candidate_accounting"]["trade_rows_reconciled"]
    assert summary["candidate_accounting"]["selected_candidates_reconciled"]
    assert summary["input_diagnostics"]["trade_events_processed"] == 13
    assert summary["input_diagnostics"]["trade_events_not_buy"] == 1
    assert summary["input_diagnostics"]["buy_events_not_selected"] == 1
    assert summary["input_diagnostics"]["selected_buy_candidates"] == 11

    delayed_summary = run_disk_simulator(
        event_db,
        tmp_path / "out",
        price_oracle=lambda event, entry_ts: {
            "p": 0.5,
            "t": entry_ts,
            "source": "oracle_history",
        },
        prefetch=False,
        delta_seconds=120,
    )
    assert delayed_summary["run_id"] == "complete_wallets_d120"
    assert delayed_summary["params"]["delta_seconds"] == 120
    assert delayed_summary["ledger"] != summary["ledger"]
    with __import__("gzip").open(
        delayed_summary["ledger"], "rt", encoding="utf-8"
    ) as file:
        delayed_ledger = json.load(file)
    assert delayed_ledger["trades"][0]["entry_ts"] == 1121


@pytest.mark.parametrize(("quote", "reason"), [
    (None, "price_missing"),
    ({"p": None, "t": 4600}, "price_missing"),
    ({"p": 0.5}, "price_timestamp_missing"),
    ({"p": 0.5, "t": float("inf")}, "price_timestamp_missing"),
    ({"p": 0.5, "t": 4599}, "price_before_entry"),
    ({"p": 0.5, "t": 10000}, "price_not_before_resolution"),
    ({"p": "invalid", "t": 4600}, "price_value_invalid"),
    ({"p": float("nan"), "t": 4600}, "price_value_invalid"),
    ({"p": -0.001, "t": 4600}, "price_value_invalid"),
    ({"p": 1.0, "t": 4600}, "fill_out_of_bounds"),
])
def test_candidate_accounting_counts_each_price_rejection(tmp_path, quote, reason):
    database = tmp_path / "events.sqlite"
    with open_event_db(database) as connection:
        connection.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            [("start_ts", "1000"), ("end_ts", "2000"), ("score_since_ts", "0"),
             ("source_summary", str(tmp_path / "summary.json"))],
        )
        connection.execute(
            """INSERT INTO source_wallets VALUES
               (1, 'leader', '', 1, 1, 10, 10, 10, 0, 0, 0)"""
        )
        connection.executemany(
            "INSERT INTO resolution_events VALUES (?, 1, ?, 0.25, 1, 0)",
            [(index, 900 + index) for index in range(1, 11)],
        )
        connection.execute(
            """INSERT INTO trade_events VALUES
               (1, 1, 1000, 'token', 'target', 'Yes', 'BUY',
                0.5, 100, 3, 10000, 1, 'polygon_condition_resolution')"""
        )
    (tmp_path / "summary.json").write_text("{}", encoding="utf-8")
    result = run_disk_simulator(
        database, tmp_path / "out", price_oracle=lambda *_: quote, prefetch=False,
    )
    diagnostics = result["input_diagnostics"]
    assert diagnostics[f"follow_events_{reason}"] == 1
    assert diagnostics["follow_events_accepted"] == 0
    assert result["candidate_accounting"]["rejected_candidates"] == 1
    assert result["candidate_accounting"]["selected_candidates_reconciled"]


def test_disk_simulator_matches_in_memory_daily_rank_refresh(tmp_path):
    day = 86400
    start_ts = 10 * day
    event_db = tmp_path / "events.sqlite"
    connection = open_event_db(event_db)
    condition_map = {"schema_version": 2, "conditions": {}}
    traders = []
    try:
        for key, value in {
            "start_ts": str(start_ts),
            "end_ts": str(start_ts + 2 * day),
            "score_since_ts": "0",
            "source_summary": str(tmp_path / "summary.json"),
        }.items():
            connection.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?)",
                (key, value),
            )
        (tmp_path / "summary.json").write_text("{}", encoding="utf-8")
        for wallet_index in range(1, 12):
            wallet = f"0x{wallet_index:040x}"
            cursor = connection.execute(
                """
                INSERT INTO source_wallets(
                    wallet, artifact, complete, n_trades, n_closed_positions,
                    positions_seen, positions_usable,
                    positions_missing_condition, positions_missing_clock,
                    positions_missing_outcome
                ) VALUES (?, '', 1, 2, 11, 11, 11, 0, 0, 0)
                """,
                (wallet,),
            )
            wallet_id = cursor.lastrowid
            positions = []
            for prior_index in range(10):
                condition_id = f"prior-{wallet_index}-{prior_index}"
                resolution_ts = start_ts - day + prior_index
                condition_map["conditions"][condition_id] = {
                    "resolution_ts": resolution_ts,
                    "clock_source": "polygon_condition_resolution",
                    "outcomes": {"Yes": 1.0, "No": 0.0},
                }
                positions.append({
                    "conditionId": condition_id,
                    "outcome": "Yes",
                    "avgPrice": 0.5,
                    "totalBought": 100,
                    "realizedPnl": 50,
                })
                connection.execute(
                    """
                    INSERT INTO resolution_events(
                        wallet_id, resolution_ts, brier, won,
                        return_per_dollar
                    ) VALUES (?, ?, 0.25, 1.0, 0.5)
                    """,
                    (wallet_id, resolution_ts),
                )

            update_id = f"update-{wallet_index}"
            update_outcome = 1.0 if wallet_index == 11 else 0.0
            update_price = 1.0
            update_resolution = start_ts + 12 * 3600
            condition_map["conditions"][update_id] = {
                "resolution_ts": update_resolution,
                "clock_source": "polygon_condition_resolution",
                "outcomes": {"Yes": update_outcome, "No": 1.0 - update_outcome},
            }
            positions.append({
                "conditionId": update_id,
                "outcome": "Yes",
                "avgPrice": update_price,
                "totalBought": 100,
                "realizedPnl": 50 if update_outcome else -50,
            })
            connection.execute(
                """
                INSERT INTO resolution_events(
                    wallet_id, resolution_ts, brier, won,
                    return_per_dollar
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    wallet_id,
                    update_resolution,
                    (update_price - update_outcome) ** 2,
                    update_outcome,
                    0.5 if update_outcome else -0.5,
                ),
            )

            trade_rows = []
            for day_index in range(2):
                condition_id = f"target-{day_index}-{wallet_index}"
                trade_ts = start_ts + day_index * day + wallet_index
                condition_map["conditions"][condition_id] = {
                    "resolution_ts": start_ts + 3 * day,
                    "clock_source": "polygon_condition_resolution",
                    "outcomes": {"Yes": 1.0, "No": 0.0},
                }
                trade_rows.append({
                    "side": "BUY",
                    "asset": f"asset-{day_index}-{wallet_index}",
                    "conditionId": condition_id,
                    "outcome": "Yes",
                    "price": 0.5,
                    "size": 100,
                    "timestamp": trade_ts,
                })
                connection.execute(
                    """
                    INSERT INTO trade_events(
                        wallet_id, ts, asset, condition_id, outcome_side,
                        leader_price, leader_size, resolution_status,
                        resolution_ts, outcome, clock_source
                    ) VALUES (?, ?, ?, ?, 'Yes', 0.5, 100, 3, ?, 1.0,
                              'polygon_condition_resolution')
                    """,
                    (
                        wallet_id,
                        trade_ts,
                        f"asset-{day_index}-{wallet_index}",
                        condition_id,
                        start_ts + 3 * day,
                    ),
                )
            traders.append({
                "wallet": wallet,
                "trades": trade_rows,
                "closed_positions": positions,
            })
        connection.commit()
    finally:
        connection.close()

    oracle = lambda event, entry_ts: {
        "p": 0.5,
        "t": entry_ts,
        "source": "oracle_history",
    }
    disk_summary = run_disk_simulator(
        event_db,
        tmp_path / "disk-out",
        price_oracle=oracle,
        prefetch=False,
    )
    simulator = SimulatorV2(
        k=10,
        lookback_days=90,
        min_resolved=10,
        warmup_days=0,
        delta_seconds=3600,
        bid_ask_premium=0.01,
        position_size=100,
        max_follow_per_market=1,
        follow_cap_scope="leader_market_side",
        resolution_mode="condition_map",
        leader_metric="brier",
    )
    memory_result = simulator.run(
        traders,
        price_oracle=oracle,
        condition_resolution_map=condition_map,
    )
    with __import__("gzip").open(
        disk_summary["ledger"], "rt", encoding="utf-8"
    ) as file:
        disk_trades = json.load(file)["trades"]

    disk_selected = [
        (trade["trade_ts"], trade["leader_wallet"], trade["conditionId"])
        for trade in disk_trades
    ]
    memory_selected = [
        (trade["trade_ts"], trade["leader_wallet"], trade["conditionId"])
        for trade in memory_result["trades"]
    ]
    assert disk_selected == memory_selected
    first_day = {wallet for ts, wallet, _ in disk_selected if ts < start_ts + day}
    second_day = {wallet for ts, wallet, _ in disk_selected if ts >= start_ts + day}
    assert f"0x{11:040x}" not in first_day
    assert f"0x{11:040x}" in second_day