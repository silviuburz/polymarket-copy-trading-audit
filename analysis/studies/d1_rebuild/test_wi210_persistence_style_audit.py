from __future__ import annotations

import math
import gzip
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from wi210_persistence_style_audit import (  # noqa: E402
    collect_pool,
    load_sqlite_condition_records,
    mapped_position_values,
    metric_pairs,
    new_half,
)


def _wallet(raw, mid, bins):
    halves = []
    for index in range(2):
        half = new_half()
        half["raw_sum"], half["raw_n"] = raw[index]
        half["mid_sum"], half["mid_n"] = mid[index]
        for key, value in bins[index].items():
            half["bins"][key] = list(value)
        halves.append(half)
    return halves


def test_raw_and_midrange_require_each_half_minimum():
    wallets = {
        "valid": _wallet([(2.0, 20), (4.0, 20)], [(1.0, 20), (3.0, 20)], [{}, {}]),
        "short": _wallet([(1.0, 19), (1.0, 20)], [(1.0, 20), (1.0, 20)], [{}, {}]),
    }
    raw = metric_pairs(wallets, {}, "raw", min_positions=20)
    mid = metric_pairs(wallets, {}, "midrange", min_positions=20)
    assert raw == [(0.1, 0.2)]
    assert len(mid) == 2


def test_price_time_residual_removes_stratum_mean():
    key = ("2025-01", 10)
    global_bins = {key: [6.0, 30]}
    wallets = {
        "better": _wallet(
            [(0, 0), (0, 0)],
            [(0, 0), (0, 0)],
            [{key: (2.0, 20)}, {key: (3.0, 20)}],
        )
    }
    pairs = metric_pairs(wallets, global_bins, "price_time_residual", min_positions=20)
    assert len(pairs) == 1
    assert math.isclose(pairs[0][0], -0.1)
    assert math.isclose(pairs[0][1], -0.05)


def test_mapped_position_ignores_wallet_timestamp_and_cur_price():
    position = {
        "conditionId": "condition-a",
        "outcome": "Yes",
        "outcomeIndex": 0,
        "avgPrice": 0.4,
        "timestamp": 9999999999,
        "curPrice": 0.0,
    }
    records = {
        "condition-a": {
            "resolution_ts": 123,
            "outcomes": {"Yes": 1.0, "No": 0.0},
            "usable_for_simulation": True,
        }
    }

    assert mapped_position_values(position, records) == (123, 0.4, 1.0)


def test_sqlite_condition_records_preserve_mapping_contract():
    connection = sqlite3.connect(":memory:")
    connection.execute(
        """
        CREATE TABLE condition_records (
            condition_id TEXT PRIMARY KEY,
            usable INTEGER NOT NULL,
            resolution_ts INTEGER,
            outcomes_json TEXT NOT NULL,
            outcomes_by_index_json TEXT NOT NULL
        )
        """
    )
    connection.execute(
        "INSERT INTO condition_records VALUES (?, ?, ?, ?, ?)",
        ("condition-a", 1, 123, '{"Yes":1.0,"No":0.0}', "[1.0,0.0]"),
    )

    records = load_sqlite_condition_records(connection, {"condition-a"})
    position = {
        "conditionId": "condition-a",
        "outcome": "Yes",
        "outcomeIndex": 0,
        "avgPrice": 0.4,
    }

    assert mapped_position_values(position, records) == (123, 0.4, 1.0)
    connection.close()


def test_collect_pool_stream_preserves_condition_outcome_fields(tmp_path):
    path = tmp_path / "wallet.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as file:
        json.dump({
            "wallet": "0xabc",
            "trades": [{"irrelevant": True}],
            "closed_positions": [{
                "conditionId": "condition-a",
                "outcome": "Yes",
                "outcomeIndex": 0,
                "avgPrice": 0.4,
                "timestamp": 9999999999,
                "curPrice": 0.0,
            }],
        }, file)
    records = {
        "condition-a": {
            "resolution_ts": 123,
            "outcomes": {"Yes": 1.0, "No": 0.0},
            "outcomes_by_index": [1.0, 0.0],
            "usable_for_simulation": True,
        }
    }

    wallets, _, counts = collect_pool(tmp_path, split_ts=200, condition_records=records)

    assert counts["resolved_positions"] == 1
    assert wallets["0xabc"][0]["raw_n"] == 1
    assert wallets["0xabc"][1]["raw_n"] == 0