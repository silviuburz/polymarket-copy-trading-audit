from __future__ import annotations

import gzip
import json

from analysis.studies.d1_rebuild.oos_sqlite_study import open_event_db
from analysis.studies.d1_rebuild.wi212_latency_decay_audit import (
    event_key,
    headline_reproduction,
    inference_summary,
    recover_event_inputs,
    reprice_delay,
)


def _key() -> tuple[int, str, str, str]:
    return (1000, "wallet-a", "condition-a", "yes")


def _controlling_row() -> dict:
    return {
        "trade_ts": 1000,
        "entry_ts": 4600,
        "oracle_price_ts": 4600,
        "leader_wallet": "wallet-a",
        "conditionId": "condition-a",
        "outcome_side": "Yes",
        "follower_mid_price": 0.49,
        "follower_fill_price": 0.50,
        "follower_return_pct": 100.0,
        "resolution_ts": 10000,
        "outcome": 1.0,
        "price_source": "oracle_history",
    }


def test_event_key_is_case_normalized():
    row = _controlling_row()
    row["leader_wallet"] = "WALLET-A"
    row["conditionId"] = "CONDITION-A"
    assert event_key(row) == _key()


def test_recover_event_inputs_resolves_exact_token_and_checks_outcome(tmp_path):
    event_db = tmp_path / "events.sqlite"
    connection = open_event_db(event_db)
    try:
        cursor = connection.execute(
            """
            INSERT INTO source_wallets(
                wallet, artifact, complete, n_trades, n_closed_positions,
                positions_seen, positions_usable, positions_missing_condition,
                positions_missing_clock, positions_missing_outcome
            ) VALUES ('wallet-a', '', 1, 1, 1, 1, 1, 0, 0, 0)
            """
        )
        connection.execute(
            """
            INSERT INTO trade_events(
                wallet_id, ts, asset, condition_id, outcome_side, side,
                leader_price, leader_size, resolution_status, resolution_ts,
                outcome, clock_source
            ) VALUES (?, 1000, 'exact-token', 'condition-a', 'Yes', 'BUY',
                      0.4, 10, 3, 10000, 1.0,
                      'polygon_condition_resolution')
            """,
            (cursor.lastrowid,),
        )
        connection.commit()
    finally:
        connection.close()

    events, audit = recover_event_inputs(event_db, {_key(): _controlling_row()})

    assert events[_key()]["asset"] == "exact-token"
    assert audit["events_recovered"] == 1
    assert audit["missing_events"] == 0


def test_reprice_delay_enforces_direct_history_and_resolution_order():
    events = {
        _key(): {
            "trade_ts": 1000,
            "wallet": "wallet-a",
            "asset": "token",
            "conditionId": "condition-a",
            "outcome_side": "Yes",
            "resolution_ts": 5000,
            "outcome": 1.0,
        }
    }

    accepted, coverage = reprice_delay(
        events,
        3600,
        lambda event, entry_ts: {
            "p": 0.49,
            "t": entry_ts,
            "source": "oracle_history",
        },
    )
    assert accepted[_key()]["entry_ts"] == 4600
    assert accepted[_key()]["return_pct"] == 100.0
    assert coverage["accepted"] == 1

    post_resolution, post_coverage = reprice_delay(
        events,
        5000,
        lambda event, entry_ts: {
            "p": 0.49,
            "t": entry_ts,
            "source": "oracle_history",
        },
    )
    assert post_resolution == {}
    assert post_coverage["excluded"] == {"entry_not_before_resolution": 1}

    fallback, fallback_coverage = reprice_delay(
        events,
        3600,
        lambda event, entry_ts: {
            "p": 0.49,
            "t": entry_ts,
            "source": "oracle_trades_fallback",
        },
    )
    assert fallback == {}
    assert fallback_coverage["excluded"] == {"not_direct_history": 1}


def test_headline_reproduction_detects_price_drift():
    controlling = {_key(): _controlling_row()}
    repriced = {
        _key(): {
            "entry_ts": 4600,
            "oracle_price_ts": 4600,
            "mid_price": 0.49,
            "fill_price": 0.50,
            "return_pct": 100.0,
        }
    }
    assert headline_reproduction(controlling, repriced)[
        "exact_within_tolerance"
    ] is True

    repriced[_key()]["return_pct"] = 100.000049
    assert headline_reproduction(controlling, repriced)[
        "exact_within_tolerance"
    ] is True

    repriced[_key()]["mid_price"] = 0.48
    result = headline_reproduction(controlling, repriced)
    assert result["exact_within_tolerance"] is False
    assert result["mismatch_counts"] == {"mid_price": 1}


def test_inference_summary_reports_actual_observation_lag():
    events = {_key(): {"wallet": "wallet-a"}}
    summary = inference_summary(
        [(_key(), {"return_pct": 2.0, "oracle_lag_seconds": 1800})],
        events,
        n_bootstrap=10,
        seed=1,
    )

    assert summary["observation_lag_seconds"] == {
        "median": 1800,
        "p90": 1800,
    }
